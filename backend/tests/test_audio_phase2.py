from __future__ import annotations

import array
import hashlib
import math
import os
import subprocess
import sys
import wave
from pathlib import Path

import pytest

from app.providers.transcription import (
    TinyASRSubprocessProvider,
    TranscriptionError,
    WordTimestamp,
    group_words_into_segments,
    merge_channel_segments_with_overlap,
)
from app.providers.transcription.tinyasr_native import (
    EXPECTED_TINYASR_ABI_VERSION,
    TinyASRNativeLibrary,
)
from app.services.audio_processing import (
    AudioChunkPlan,
    AudioProcessingError,
    analyze_stereo_wav,
    compute_wav_rms_dbfs,
    inspect_audio_file,
    plan_audio_chunks,
    preprocess_audio_to_dir,
    temporary_audio_workdir,
)


def _native_paths() -> tuple[Path | None, Path | None, Path | None]:
    lib = os.environ.get("TINYASR_LIB_PATH", "").strip()
    asr = os.environ.get("TINYASR_MODEL_PATH", "").strip()
    vad = os.environ.get("TINYASR_VAD_PATH", "").strip()
    return (
        Path(lib) if lib else None,
        Path(asr) if asr else None,
        Path(vad) if vad else None,
    )


def _require_native_assets() -> tuple[Path, Path, Path]:
    lib, asr, vad = _native_paths()
    require = os.environ.get("REQUIRE_NATIVE_TESTS", "").strip().lower() in {"1", "true", "yes"}
    missing: list[str] = []
    if lib is None or not lib.is_file():
        missing.append("TINYASR_LIB_PATH")
    if asr is None or not asr.is_file():
        missing.append("TINYASR_MODEL_PATH")
    if vad is None or not vad.is_file():
        missing.append("TINYASR_VAD_PATH")
    if missing:
        msg = (
            f"Native TinyASR assets unavailable ({', '.join(missing)} not set or missing). "
            "Set TINYASR_LIB_PATH, TINYASR_MODEL_PATH, and TINYASR_VAD_PATH to run real "
            "native integration tests."
        )
        if require:
            pytest.fail(msg)
        pytest.skip(msg)
    assert lib is not None and asr is not None and vad is not None
    return lib, asr, vad


def _write_pcm_wav(
    path: Path,
    *,
    channels: int = 1,
    sample_rate: int = 16000,
    duration_s: float = 2.0,
    left_freq: float = 440.0,
    right_freq: float | None = None,
    amplitude: float = 0.05,
    silence_windows_s: tuple[tuple[float, float], ...] = (),
) -> None:
    n_frames = int(sample_rate * duration_s)
    amp = int(32767 * amplitude)
    samples = array.array("h")
    for i in range(n_frames):
        t = i / sample_rate
        in_silence = any(s <= t < e for s, e in silence_windows_s)
        if in_silence:
            left_val = 0
            right_val = 0
        else:
            left_val = int(amp * math.sin(2.0 * math.pi * left_freq * t))
            if channels == 2:
                rf = right_freq if right_freq is not None else left_freq
                right_val = int(amp * math.sin(2.0 * math.pi * rf * t))
            else:
                right_val = left_val
        samples.append(left_val)
        if channels == 2:
            samples.append(right_val)

    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(samples.tobytes())


def test_inspect_audio_validates_valid_corrupt_video_only_and_duration(tmp_path: Path) -> None:
    wav_path = tmp_path / "valid.wav"
    _write_pcm_wav(wav_path, duration_s=1.5, sample_rate=16000, channels=1)

    info = inspect_audio_file(wav_path, max_duration_seconds=60)
    assert info.codec_name == "pcm_s16le"
    assert info.sample_rate == 16000
    assert info.channels == 1
    assert info.duration_seconds == pytest.approx(1.5, abs=0.05)

    # Duration limit exceeded
    with pytest.raises(AudioProcessingError) as dur_exc:
        inspect_audio_file(wav_path, max_duration_seconds=1)
    assert dur_exc.value.code == "audio_duration_exceeded"

    # Corrupt file
    corrupt_path = tmp_path / "corrupt.wav"
    corrupt_path.write_bytes(b"RIFF\x24\x00\x00\x00WAVEgarbage-not-audio")
    with pytest.raises(AudioProcessingError) as cor_exc:
        inspect_audio_file(corrupt_path)
    assert cor_exc.value.code in {"corrupt_audio_file", "invalid_audio_parameters"}

    # Video-only MP4 (no audio stream)
    video_only = tmp_path / "video_only.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=64x64:d=1",
            "-c:v",
            "mpeg4",
            str(video_only),
        ],
        check=True,
    )
    with pytest.raises(AudioProcessingError) as vid_exc:
        inspect_audio_file(video_only)
    assert vid_exc.value.code == "no_audio_stream"

    # Unsupported codec (adpcm_ima_wav inside WAV container)
    unsupported = tmp_path / "adpcm.wav"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-y",
            "-v",
            "error",
            "-i",
            str(wav_path),
            "-c:a",
            "adpcm_ima_wav",
            str(unsupported),
        ],
        check=True,
    )
    with pytest.raises(AudioProcessingError) as codec_exc:
        inspect_audio_file(unsupported)
    assert codec_exc.value.code == "unsupported_audio_codec"


def test_stereo_analysis_and_non_destructive_preprocessing(tmp_path: Path) -> None:
    # 1. Quiet mono WAV -> dynaudnorm boosts loudness & source stays byte-identical
    quiet_wav = tmp_path / "quiet.wav"
    _write_pcm_wav(quiet_wav, duration_s=3.0, amplitude=0.01)
    src_hash_before = hashlib.sha256(quiet_wav.read_bytes()).hexdigest()
    rms_before = compute_wav_rms_dbfs(quiet_wav)

    with temporary_audio_workdir() as work_dir_str:
        work_dir = Path(work_dir_str)
        res = preprocess_audio_to_dir(quiet_wav, work_dir, enable_dynaudnorm=True)
        assert not res.stereo_analysis.is_dual_speaker
        assert len(res.derived_files) == 1
        out = res.derived_files[0]
        assert out.kind == "normalized_mono"
        assert out.sample_rate == 16000
        assert out.channels == 1
        assert out.rms_dbfs > rms_before + 3.0
    assert not work_dir.exists()  # temp dir cleaned up
    assert hashlib.sha256(quiet_wav.read_bytes()).hexdigest() == src_hash_before

    # 2. Correlated stereo WAV (same signal on L/R) -> safe to downmix
    corr_wav = tmp_path / "corr_stereo.wav"
    _write_pcm_wav(corr_wav, channels=2, left_freq=440.0, right_freq=440.0, duration_s=2.0)
    corr_info = analyze_stereo_wav(corr_wav)
    assert corr_info.is_dual_speaker is False
    assert corr_info.correlation is not None and corr_info.correlation > 0.99

    # 3. Independent dual-speaker stereo WAV (different frequencies) -> split L/R preserved!
    dual_wav = tmp_path / "dual_stereo.wav"
    _write_pcm_wav(dual_wav, channels=2, left_freq=300.0, right_freq=1031.0, duration_s=2.0)
    dual_info = analyze_stereo_wav(dual_wav)
    assert dual_info.is_dual_speaker is True
    assert dual_info.correlation is not None and abs(dual_info.correlation) < 0.2

    with temporary_audio_workdir() as work_dir_str:
        dual_res = preprocess_audio_to_dir(dual_wav, Path(work_dir_str), enable_dynaudnorm=True)
        assert dual_res.stereo_analysis.is_dual_speaker is True
        kinds = [d.kind for d in dual_res.derived_files]
        assert kinds == ["normalized_ch0", "normalized_ch1"]


def test_chunk_planner_snaps_to_silence_and_covers_entire_audio(tmp_path: Path) -> None:
    wav_path = tmp_path / "long_chunk.wav"
    # 16s audio with silence at [6.0, 6.4] and [12.1, 12.6]; target=5s, max=7s
    _write_pcm_wav(
        wav_path,
        duration_s=16.0,
        silence_windows_s=((6.0, 6.4), (12.1, 12.6)),
    )
    chunks = plan_audio_chunks(wav_path, target_chunk_seconds=5, max_chunk_seconds=7)
    assert len(chunks) == 3
    assert chunks[0].start_sample == 0
    assert chunks[-1].end_sample == 16 * 16000
    # Verify exact contiguity & offset math
    for i in range(len(chunks) - 1):
        assert chunks[i].end_sample == chunks[i + 1].start_sample
        assert chunks[i + 1].offset_ms == round(chunks[i + 1].start_sample / 16000 * 1000)
    # First split should snap inside [6.0s, 6.4s] silence window
    assert 6000 <= chunks[1].offset_ms <= 6400


def test_segment_grouping_and_cross_channel_overlap_detection() -> None:
    ch0_words = [
        WordTimestamp("Hello", 100, 400),
        WordTimestamp("team.", 420, 700),
        WordTimestamp("Later.", 5000, 5400),
    ]
    ch1_words = [
        WordTimestamp("Hi!", 500, 900),  # overlaps ch0 [100, 700]
        WordTimestamp("Sure.", 2500, 2900),  # non-overlapping
    ]
    merged = merge_channel_segments_with_overlap(
        group_words_into_segments(ch0_words, channel=0)
        + group_words_into_segments(ch1_words, channel=1)
    )
    assert len(merged) == 4
    assert merged[0].channel == 0 and merged[0].is_overlap is True
    assert merged[1].channel == 1 and merged[1].is_overlap is True
    assert merged[2].channel == 1 and merged[2].is_overlap is False
    assert merged[3].channel == 0 and merged[3].is_overlap is False


def test_tinyasr_error_handling_and_subprocess_isolation(tmp_path: Path) -> None:
    # Missing shared library
    with pytest.raises(TranscriptionError) as missing_exc:
        TinyASRNativeLibrary(tmp_path / "does_not_exist.so")
    assert missing_exc.value.code == "tinyasr_library_missing"

    # Corrupt shared library
    bad_so = tmp_path / "corrupt.so"
    bad_so.write_bytes(b"not an ELF shared library")
    with pytest.raises(TranscriptionError) as load_exc:
        TinyASRNativeLibrary(bad_so)
    assert load_exc.value.code == "tinyasr_library_load_failed"

    # Unconfigured provider
    provider = TinyASRSubprocessProvider(lib_path=None, model_path=None, vad_path=None)
    dummy_chunk = AudioChunkPlan(0, 0, 16000, 0, 1000, 16000)
    with pytest.raises(TranscriptionError) as cfg_exc:
        provider.transcribe_chunk(wav_path=tmp_path / "a.wav", chunk=dummy_chunk, language="en")
    assert cfg_exc.value.code == "tinyasr_not_configured"

    # Subprocess crash / invalid output does not crash caller
    bad_worker_provider = TinyASRSubprocessProvider(
        lib_path="x",
        model_path="y",
        vad_path="z",
        python_executable=sys.executable,
    )
    with pytest.raises(TranscriptionError) as worker_exc:
        bad_worker_provider.transcribe_chunk(
            wav_path=tmp_path / "a.wav", chunk=dummy_chunk, language="en"
        )
    assert worker_exc.value.code == "tinyasr_library_missing"


@pytest.mark.native
def test_tinyasr_real_native_abi_errors_and_silence_subprocess(tmp_path: Path) -> None:
    lib_path, asr_path, vad_path = _require_native_assets()

    lib = TinyASRNativeLibrary(lib_path)
    assert lib.abi_version == EXPECTED_TINYASR_ABI_VERSION

    # Corrupt model rejected cleanly
    corrupt_model = tmp_path / "bad.tzf"
    corrupt_model.write_bytes(b"not a tzf model")
    with pytest.raises(TranscriptionError) as model_exc:
        lib.load_models(asr_model_path=corrupt_model, vad_model_path=vad_path)
    assert model_exc.value.code == "tinyasr_model_load_failed"

    # Multi-language list and unsupported language rejected per C API v10 contract
    models = lib.load_models(asr_model_path=asr_path, vad_model_path=vad_path, threads=1)
    try:
        langs = lib.list_languages(models)
        assert len(langs) >= 1
        assert "en" in langs
        with pytest.raises(TranscriptionError) as lang_exc:
            lib.transcribe_pcm_float32(
                models_handle=models,
                samples=array.array("f", [0.0] * 1600),
                language="en,es",
            )
        assert lang_exc.value.code == "tinyasr_invalid_language"
        with pytest.raises(TranscriptionError) as unsupported_exc:
            lib.transcribe_pcm_float32(
                models_handle=models,
                samples=array.array("f", [0.0] * 1600),
                language="xx",
            )
        assert unsupported_exc.value.code == "tinyasr_session_failed"
    finally:
        lib.free_models(models)

    # Real isolated subprocess run on 2 s silence (offset check)
    silence_wav = tmp_path / "silence.wav"
    _write_pcm_wav(silence_wav, duration_s=2.0, amplitude=0.0)
    provider = TinyASRSubprocessProvider(
        lib_path=str(lib_path),
        model_path=str(asr_path),
        vad_path=str(vad_path),
        threads=1,
    )
    chunk = AudioChunkPlan(1, 0, 32000, offset_ms=60000, duration_ms=2000, sample_rate=16000)
    out = provider.transcribe_chunk(wav_path=silence_wav, chunk=chunk, language="en")
    assert out.language == "en"
    assert out.offset_ms == 60000
    assert out.words == []
    assert out.peak_rss_mib is not None and out.peak_rss_mib > 0


@pytest.mark.native
def test_tinyasr_native_transcribes_real_speech_subprocess() -> None:
    lib_path, asr_path, vad_path = _require_native_assets()
    raw_audio = os.environ.get("TINYASR_TEST_AUDIO_PATH", "").strip()
    if not raw_audio or not Path(raw_audio).is_file():
        pytest.skip(
            "Set TINYASR_TEST_AUDIO_PATH to a local 16 kHz mono WAV containing English speech."
        )

    audio_path = Path(raw_audio)
    chunks = plan_audio_chunks(audio_path, target_chunk_seconds=60, max_chunk_seconds=75)
    assert chunks, "Expected at least one audio chunk."
    provider = TinyASRSubprocessProvider(
        lib_path=str(lib_path),
        model_path=str(asr_path),
        vad_path=str(vad_path),
        threads=2,
    )
    out = provider.transcribe_chunk(wav_path=audio_path, chunk=chunks[0], language="en")
    assert out.language == "en"
    assert len(out.words) > 0
    assert out.peak_rss_mib is not None and out.peak_rss_mib > 0
    for idx in range(len(out.words) - 1):
        assert out.words[idx].start_ms <= out.words[idx + 1].start_ms
