from __future__ import annotations

import array
import json
import math
import subprocess
import tempfile
import time
import wave
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from app.core.errors import AppError

ALLOWED_CONTAINER_TOKENS: frozenset[str] = frozenset(
    {
        "wav",
        "mp3",
        "mov",
        "mp4",
        "m4a",
        "3gp",
        "3g2",
        "mj2",
        "ogg",
        "flac",
        "matroska",
        "webm",
    }
)

ALLOWED_AUDIO_CODECS: frozenset[str] = frozenset(
    {
        "pcm_s16le",
        "pcm_s16be",
        "pcm_s24le",
        "pcm_s24be",
        "pcm_s32le",
        "pcm_s32be",
        "pcm_f32le",
        "pcm_f32be",
        "pcm_u8",
        "mp3",
        "aac",
        "alac",
        "opus",
        "vorbis",
        "flac",
    }
)

TARGET_SAMPLE_RATE = 16000
DYNAUDNORM_FILTER = "dynaudnorm=f=150:g=15:p=0.90"
ACTIVE_CHANNEL_RMS_DBFS_FLOOR = -60.0


class AudioProcessingError(Exception):
    """Structured error raised during audio probing or preprocessing."""

    def __init__(
        self,
        *,
        code: str,
        message: str,
        status_code: int = 422,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.retryable = retryable

    def to_app_error(self) -> AppError:
        return AppError(
            status_code=self.status_code,
            code=self.code,
            message=self.message,
        )


@dataclass(frozen=True)
class AudioInspection:
    format_name: str
    codec_name: str
    duration_seconds: float
    sample_rate: int
    channels: int
    bit_rate: int | None
    size_bytes: int

    def to_metadata(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class StereoAnalysis:
    channels: int
    is_dual_speaker: bool
    correlation: float | None
    left_rms_dbfs: float | None
    right_rms_dbfs: float | None
    reason: str

    def to_metadata(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AudioChunkPlan:
    chunk_index: int
    start_sample: int
    end_sample: int
    offset_ms: int
    duration_ms: int
    sample_rate: int


@dataclass(frozen=True)
class DerivedAudioOutput:
    kind: str  # normalized_mono | normalized_ch0 | normalized_ch1
    path: Path
    channel: int | None
    sample_rate: int
    channels: int
    duration_seconds: float
    rms_dbfs: float
    metadata: dict[str, Any]


@dataclass(frozen=True)
class PreprocessResult:
    inspection: AudioInspection
    stereo_analysis: StereoAnalysis
    derived_files: list[DerivedAudioOutput]
    dynaudnorm_applied: bool
    elapsed_seconds: float


def _dbfs_from_rms(rms: float, max_amp: float = 32768.0) -> float:
    if rms <= 1e-9:
        return -96.0
    return round(20.0 * math.log10(rms / max_amp), 2)


def compute_wav_rms_dbfs(wav_path: Path) -> float:
    """Compute overall RMS loudness in dBFS for a 16-bit PCM WAV file."""
    sum_sq = 0.0
    total_samples = 0
    with wave.open(str(wav_path), "rb") as wf:
        if wf.getsampwidth() != 2:
            return -96.0
        frames_per_read = 16000
        while True:
            raw = wf.readframes(frames_per_read)
            if not raw:
                break
            samples = array.array("h")
            samples.frombytes(raw)
            for s in samples:
                sum_sq += s * s
            total_samples += len(samples)
    if total_samples == 0:
        return -96.0
    return _dbfs_from_rms(math.sqrt(sum_sq / total_samples))


def inspect_audio_file(
    file_path: Path,
    *,
    ffprobe_bin: str = "ffprobe",
    timeout_seconds: int = 30,
    max_duration_seconds: int = 7200,
) -> AudioInspection:
    """Inspect an audio file with ffprobe and validate container, codec, and bounds."""
    if not file_path.is_file():
        raise AudioProcessingError(
            code="audio_file_missing",
            message="Audio file could not be found for inspection.",
            status_code=404,
            retryable=False,
        )

    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(file_path),
    ]
    try:
        completed = subprocess.run(
            cmd,
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise AudioProcessingError(
            code="audio_probe_timeout",
            message="Audio inspection timed out.",
            status_code=504,
            retryable=True,
        ) from exc
    except FileNotFoundError as exc:
        raise AudioProcessingError(
            code="ffprobe_unavailable",
            message="ffprobe binary is not available on the worker host.",
            status_code=500,
            retryable=False,
        ) from exc

    if completed.returncode != 0:
        raise AudioProcessingError(
            code="corrupt_audio_file",
            message="Uploaded audio file appears corrupt or unreadable.",
            status_code=422,
            retryable=False,
        )

    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise AudioProcessingError(
            code="corrupt_audio_probe_output",
            message="Unable to parse audio stream metadata.",
            status_code=422,
            retryable=False,
        ) from exc

    fmt = payload.get("format") or {}
    format_name = str(fmt.get("format_name") or "").lower().strip()
    format_tokens = {tok.strip() for tok in format_name.split(",") if tok.strip()}
    if not format_tokens or not (format_tokens & ALLOWED_CONTAINER_TOKENS):
        raise AudioProcessingError(
            code="unsupported_audio_container",
            message=f"Unsupported audio container format: '{format_name or 'unknown'}'.",
            status_code=415,
            retryable=False,
        )

    streams = payload.get("streams") or []
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    if not audio_streams:
        raise AudioProcessingError(
            code="no_audio_stream",
            message="File does not contain any audio stream.",
            status_code=422,
            retryable=False,
        )

    primary = audio_streams[0]
    codec_name = str(primary.get("codec_name") or "").lower().strip()
    if codec_name not in ALLOWED_AUDIO_CODECS:
        raise AudioProcessingError(
            code="unsupported_audio_codec",
            message=f"Unsupported audio codec: '{codec_name or 'unknown'}'.",
            status_code=415,
            retryable=False,
        )

    raw_sample_rate = primary.get("sample_rate")
    raw_channels = primary.get("channels")
    try:
        sample_rate = int(raw_sample_rate)
        channels = int(raw_channels)
    except (TypeError, ValueError) as exc:
        raise AudioProcessingError(
            code="invalid_audio_parameters",
            message="Audio stream is missing valid sample rate or channel count.",
            status_code=422,
            retryable=False,
        ) from exc

    if sample_rate < 8000 or sample_rate > 192000:
        raise AudioProcessingError(
            code="unsupported_sample_rate",
            message=f"Unsupported audio sample rate: {sample_rate} Hz.",
            status_code=422,
            retryable=False,
        )

    if channels < 1 or channels > 8:
        raise AudioProcessingError(
            code="unsupported_channel_count",
            message=f"Unsupported audio channel count: {channels}.",
            status_code=422,
            retryable=False,
        )

    raw_duration = primary.get("duration") or fmt.get("duration")
    try:
        duration_seconds = float(raw_duration)
    except (TypeError, ValueError) as exc:
        raise AudioProcessingError(
            code="invalid_audio_duration",
            message="Audio file is missing a valid duration.",
            status_code=422,
            retryable=False,
        ) from exc

    if not math.isfinite(duration_seconds) or duration_seconds <= 0.0:
        raise AudioProcessingError(
            code="invalid_audio_duration",
            message="Audio file duration must be positive.",
            status_code=422,
            retryable=False,
        )

    if duration_seconds > max_duration_seconds:
        raise AudioProcessingError(
            code="audio_duration_exceeded",
            message=(
                f"Audio duration ({duration_seconds:.1f}s) exceeds maximum allowed "
                f"({max_duration_seconds}s)."
            ),
            status_code=422,
            retryable=False,
        )

    raw_bit_rate = primary.get("bit_rate") or fmt.get("bit_rate")
    bit_rate: int | None = None
    if raw_bit_rate is not None:
        try:
            bit_rate = int(raw_bit_rate)
        except (TypeError, ValueError):
            bit_rate = None

    return AudioInspection(
        format_name=format_name,
        codec_name=codec_name,
        duration_seconds=round(duration_seconds, 3),
        sample_rate=sample_rate,
        channels=channels,
        bit_rate=bit_rate,
        size_bytes=file_path.stat().st_size,
    )


def analyze_stereo_wav(
    wav_path: Path,
    *,
    correlation_threshold: float = 0.85,
) -> StereoAnalysis:
    """Measure L/R RMS and Pearson correlation on a stereo 16-bit PCM WAV.

    Independent speakers on L/R channels produce low cross-correlation and
    active energy on both channels, so MeetMind preserves them separately instead
    of blindly downmixing to mono.
    """
    with wave.open(str(wav_path), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        if channels != 2:
            return StereoAnalysis(
                channels=channels,
                is_dual_speaker=False,
                correlation=None,
                left_rms_dbfs=None,
                right_rms_dbfs=None,
                reason="not_stereo",
            )
        if sampwidth != 2:
            return StereoAnalysis(
                channels=2,
                is_dual_speaker=False,
                correlation=None,
                left_rms_dbfs=None,
                right_rms_dbfs=None,
                reason="unsupported_sample_width",
            )

        sum_l2 = 0.0
        sum_r2 = 0.0
        sum_lr = 0.0
        total_frames = 0
        # Read at most ~10 minutes for fast correlation check
        max_frames = 16000 * 600
        while total_frames < max_frames:
            raw = wf.readframes(min(16000, max_frames - total_frames))
            if not raw:
                break
            samples = array.array("h")
            samples.frombytes(raw)
            n = len(samples) // 2
            for i in range(n):
                left = samples[2 * i]
                right = samples[2 * i + 1]
                sum_l2 += left * left
                sum_r2 += right * right
                sum_lr += left * right
            total_frames += n

    if total_frames == 0:
        return StereoAnalysis(
            channels=2,
            is_dual_speaker=False,
            correlation=None,
            left_rms_dbfs=-96.0,
            right_rms_dbfs=-96.0,
            reason="empty_audio",
        )

    left_rms = math.sqrt(sum_l2 / total_frames)
    right_rms = math.sqrt(sum_r2 / total_frames)
    left_dbfs = _dbfs_from_rms(left_rms)
    right_dbfs = _dbfs_from_rms(right_rms)

    denom = math.sqrt(sum_l2 * sum_r2)
    correlation = round(sum_lr / denom, 4) if denom > 1e-9 else 1.0

    both_active = (
        left_dbfs >= ACTIVE_CHANNEL_RMS_DBFS_FLOOR and right_dbfs >= ACTIVE_CHANNEL_RMS_DBFS_FLOOR
    )
    is_dual = both_active and abs(correlation) < correlation_threshold
    if not both_active:
        reason = "inactive_channel"
    elif is_dual:
        reason = "independent_stereo_channels"
    else:
        reason = "correlated_stereo_safe_to_downmix"

    return StereoAnalysis(
        channels=2,
        is_dual_speaker=is_dual,
        correlation=correlation,
        left_rms_dbfs=left_dbfs,
        right_rms_dbfs=right_dbfs,
        reason=reason,
    )


def _run_ffmpeg(
    args: list[str],
    *,
    ffmpeg_bin: str,
    timeout_seconds: int,
) -> None:
    cmd = [
        ffmpeg_bin,
        "-nostdin",
        "-y",
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        *args,
    ]
    try:
        completed = subprocess.run(
            cmd,
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise AudioProcessingError(
            code="audio_preprocess_timeout",
            message="Audio preprocessing timed out.",
            status_code=504,
            retryable=True,
        ) from exc
    except FileNotFoundError as exc:
        raise AudioProcessingError(
            code="ffmpeg_unavailable",
            message="ffmpeg binary is not available on the worker host.",
            status_code=500,
            retryable=False,
        ) from exc

    if completed.returncode != 0:
        raise AudioProcessingError(
            code="audio_preprocess_failed",
            message="FFmpeg failed while preprocessing the audio file.",
            status_code=422,
            retryable=False,
        )


def preprocess_audio_to_dir(
    source_path: Path,
    work_dir: Path,
    *,
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
    probe_timeout_seconds: int = 30,
    preprocess_timeout_seconds: int = 300,
    max_duration_seconds: int = 7200,
    enable_dynaudnorm: bool = True,
    stereo_correlation_threshold: float = 0.85,
) -> PreprocessResult:
    """Inspect, detect stereo channel separation, and normalize audio into ``work_dir``.

    Never mutates ``source_path``. Callers must manage/clean up ``work_dir``.
    """
    started = time.monotonic()
    inspection = inspect_audio_file(
        source_path,
        ffprobe_bin=ffprobe_bin,
        timeout_seconds=probe_timeout_seconds,
        max_duration_seconds=max_duration_seconds,
    )

    # First decode stereo sources to 16kHz stereo PCM so correlation analysis
    # runs on exact sample-aligned frames regardless of input codec.
    if inspection.channels == 2:
        stereo_probe_wav = work_dir / "stereo_probe_16k.wav"
        _run_ffmpeg(
            [
                "-i",
                str(source_path),
                "-vn",
                "-sn",
                "-dn",
                "-ar",
                str(TARGET_SAMPLE_RATE),
                "-ac",
                "2",
                "-c:a",
                "pcm_s16le",
                str(stereo_probe_wav),
            ],
            ffmpeg_bin=ffmpeg_bin,
            timeout_seconds=preprocess_timeout_seconds,
        )
        stereo_analysis = analyze_stereo_wav(
            stereo_probe_wav,
            correlation_threshold=stereo_correlation_threshold,
        )
    else:
        stereo_probe_wav = None
        stereo_analysis = StereoAnalysis(
            channels=inspection.channels,
            is_dual_speaker=False,
            correlation=None,
            left_rms_dbfs=None,
            right_rms_dbfs=None,
            reason="mono_or_multichannel",
        )

    derived: list[DerivedAudioOutput] = []
    if stereo_analysis.is_dual_speaker and stereo_probe_wav is not None:
        for ch_idx, kind in ((0, "normalized_ch0"), (1, "normalized_ch1")):
            out_path = work_dir / f"{kind}.wav"
            filters = [f"pan=mono|c0=c{ch_idx}"]
            if enable_dynaudnorm:
                filters.append(DYNAUDNORM_FILTER)
            _run_ffmpeg(
                [
                    "-i",
                    str(stereo_probe_wav),
                    "-af",
                    ",".join(filters),
                    "-ar",
                    str(TARGET_SAMPLE_RATE),
                    "-ac",
                    "1",
                    "-c:a",
                    "pcm_s16le",
                    str(out_path),
                ],
                ffmpeg_bin=ffmpeg_bin,
                timeout_seconds=preprocess_timeout_seconds,
            )
            ch_inspection = inspect_audio_file(
                out_path,
                ffprobe_bin=ffprobe_bin,
                timeout_seconds=probe_timeout_seconds,
                max_duration_seconds=max_duration_seconds,
            )
            rms_dbfs = compute_wav_rms_dbfs(out_path)
            derived.append(
                DerivedAudioOutput(
                    kind=kind,
                    path=out_path,
                    channel=ch_idx,
                    sample_rate=ch_inspection.sample_rate,
                    channels=1,
                    duration_seconds=ch_inspection.duration_seconds,
                    rms_dbfs=rms_dbfs,
                    metadata={
                        "source_codec": inspection.codec_name,
                        "source_format": inspection.format_name,
                        "source_channels": inspection.channels,
                        "stereo_mode": "split_channels",
                        "channel_index": ch_idx,
                        "correlation": stereo_analysis.correlation,
                        "dynaudnorm_applied": enable_dynaudnorm,
                        "rms_dbfs": rms_dbfs,
                    },
                )
            )
    else:
        out_path = work_dir / "normalized_mono.wav"
        input_for_norm = stereo_probe_wav if stereo_probe_wav is not None else source_path
        args = ["-i", str(input_for_norm), "-vn", "-sn", "-dn"]
        if enable_dynaudnorm:
            args.extend(["-af", DYNAUDNORM_FILTER])
        args.extend(
            [
                "-ar",
                str(TARGET_SAMPLE_RATE),
                "-ac",
                "1",
                "-c:a",
                "pcm_s16le",
                str(out_path),
            ]
        )
        _run_ffmpeg(
            args,
            ffmpeg_bin=ffmpeg_bin,
            timeout_seconds=preprocess_timeout_seconds,
        )
        norm_inspection = inspect_audio_file(
            out_path,
            ffprobe_bin=ffprobe_bin,
            timeout_seconds=probe_timeout_seconds,
            max_duration_seconds=max_duration_seconds,
        )
        rms_dbfs = compute_wav_rms_dbfs(out_path)
        derived.append(
            DerivedAudioOutput(
                kind="normalized_mono",
                path=out_path,
                channel=None,
                sample_rate=norm_inspection.sample_rate,
                channels=1,
                duration_seconds=norm_inspection.duration_seconds,
                rms_dbfs=rms_dbfs,
                metadata={
                    "source_codec": inspection.codec_name,
                    "source_format": inspection.format_name,
                    "source_channels": inspection.channels,
                    "stereo_mode": "downmixed_mono" if inspection.channels > 1 else "mono",
                    "correlation": stereo_analysis.correlation,
                    "dynaudnorm_applied": enable_dynaudnorm,
                    "rms_dbfs": rms_dbfs,
                },
            )
        )

    elapsed = round(time.monotonic() - started, 4)
    return PreprocessResult(
        inspection=inspection,
        stereo_analysis=stereo_analysis,
        derived_files=derived,
        dynaudnorm_applied=enable_dynaudnorm,
        elapsed_seconds=elapsed,
    )


def plan_audio_chunks(
    wav_path: Path,
    *,
    target_chunk_seconds: int = 60,
    max_chunk_seconds: int = 75,
) -> list[AudioChunkPlan]:
    """Partition a 16 kHz mono 16-bit PCM WAV into contiguous ~60-75 s chunks.

    Snaps each split point to the quietest 20 ms window between
    ``target_chunk_seconds`` and ``max_chunk_seconds`` to avoid cutting words.
    """
    if max_chunk_seconds < target_chunk_seconds:
        max_chunk_seconds = target_chunk_seconds

    with wave.open(str(wav_path), "rb") as wf:
        sample_rate = wf.getframerate()
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        total_samples = wf.getnframes()

        if channels != 1 or sampwidth != 2:
            raise AudioProcessingError(
                code="invalid_normalized_wav",
                message="Chunk planner requires a normalized 16-bit mono WAV file.",
                status_code=500,
                retryable=False,
            )

        if total_samples == 0:
            return []

        target_samples = target_chunk_seconds * sample_rate
        max_samples = max_chunk_seconds * sample_rate
        window_samples = max(1, int(0.02 * sample_rate))  # 20 ms RMS window

        chunks: list[AudioChunkPlan] = []
        cursor = 0
        idx = 0
        while cursor < total_samples:
            remaining = total_samples - cursor
            if remaining <= max_samples:
                end = total_samples
            else:
                search_start = cursor + target_samples
                search_end = min(total_samples, cursor + max_samples)
                wf.setpos(search_start)
                raw = wf.readframes(search_end - search_start)
                samples = array.array("h")
                samples.frombytes(raw)

                best_offset = len(samples)
                best_energy = float("inf")
                for offset in range(0, len(samples) - window_samples + 1, window_samples):
                    win = samples[offset : offset + window_samples]
                    energy = sum(s * s for s in win)
                    if energy < best_energy:
                        best_energy = energy
                        best_offset = offset + window_samples // 2

                end = min(total_samples, search_start + best_offset)
                if end <= cursor:
                    end = min(total_samples, cursor + max_samples)

            offset_ms = round(cursor / sample_rate * 1000)
            end_ms = round(end / sample_rate * 1000)
            chunks.append(
                AudioChunkPlan(
                    chunk_index=idx,
                    start_sample=cursor,
                    end_sample=end,
                    offset_ms=offset_ms,
                    duration_ms=max(0, end_ms - offset_ms),
                    sample_rate=sample_rate,
                )
            )
            cursor = end
            idx += 1

    return chunks


def temporary_audio_workdir() -> tempfile.TemporaryDirectory[str]:
    """Create an isolated temporary directory for FFmpeg preprocessing."""
    return tempfile.TemporaryDirectory(prefix="meetmind_audio_")
