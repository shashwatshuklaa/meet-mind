# ADR 0003: Phase 2 Audio Processing Pipeline & TinyASR C API v10 Integration

- **Status:** Accepted (Phase 2 implementation)
- **Date:** 2027-01-01
- **Scope:** Phase 2 — Audio Inspection, Preprocessing, TinyASR Subprocess Transcription, Transcript & Speaker Domain
- **Extends:** [ADR 0001](0001-initial-architecture.md), [ADR 0002](0002-phase1-core-domain-auth.md)

## Decisions

### 1. FFmpeg / `ffprobe` Inspection & Non-Destructive Preprocessing

- Uploaded files are inspected with `ffprobe` (`shell=False`, `-protocol_whitelist file`, timeout-bounded) to validate container format, supported audio codec, duration, sample rate, channel count, and detect corrupt/malformed or video-only files.
- Source audio (`kind='original'`) is preserved immutably. Preprocessed audio is persisted as separate derived `audio_assets` rows linked via `source_asset_id`.
- Before downmixing stereo recordings, we compute per-channel RMS and normalized Pearson cross-correlation. Independent dual-speaker stereo recordings (`abs(correlation) < AUDIO_STEREO_CORRELATION_THRESHOLD` with active signal on both channels) are split into `normalized_ch0` (Left) and `normalized_ch1` (Right) so free 2-speaker separation is preserved.
- Normalization uses FFmpeg `dynaudnorm=f=150:g=15:p=0.90` (benchmarked in Milestone 0B.6 at `-3.0` to `-3.4` WER points in `~0.2 s`).
- All temporary working files live inside `tempfile.TemporaryDirectory` and are removed unconditionally via `finally` cleanup.

### 2. Official TinyASR C API v10 in an Isolated Subprocess

- MeetMind uses the official Apache-2.0 [`dkaraush/tinyasr`](https://github.com/dkaraush/tinyasr) C API v10 (`caecfc07cc1ebc5cc13337642ae7641c56455a6d`), built via [build.sh](../../infra/tinyasr/build.sh) with SHA-256 verification.
- The unofficial `GPL-3.0-or-later` PyPI wrapper (`tinyasr-python`) is explicitly excluded.
- Each 60–75 s chunk runs in an isolated Python subprocess (`python -m app.providers.transcription.tinyasr_worker`) using stdlib `ctypes` over `libtinyasr.so`. Native crashes (`SIGSEGV`/`SIGABRT`), OOM kills, or timeouts terminate only the child process and are recorded cleanly as job failures without impacting FastAPI.
- No database transaction is held open during FFmpeg preprocessing or TinyASR inference.

### 3. Chunking, Timestamp Offsets & Idempotency

- Normalized 16 kHz mono WAV files are split into contiguous ~60–75 s chunks snapped to low-energy pauses (20 ms RMS scan) to avoid chopping words mid-syllable.
- Word-level timestamps returned by TinyASR are offset deterministically by `chunk_offset_ms = round(start_sample / sample_rate * 1000)` before segment grouping.
- Transcript persistence is idempotent per `(meeting_id, audio_asset_id, source='tinyasr')` inside a short final transaction, preventing duplicate transcripts on retry.

### 4. Manual Speaker Attribution & Overlap Indicators

- TinyASR provides **no** automated speaker diarization. Automated diarization (`sherpa-onnx`) remains deferred.
- Split-stereo channels produce default `Speaker Left` / `Speaker Right` labels (`source='auto_channel'`) and mark simultaneous cross-channel speech with `is_overlap=True`.
- Mono recordings leave speakers unassigned until manually labeled by users (`source='manual'`). Segment edits update `display_text` while keeping `raw_text` immutable.
