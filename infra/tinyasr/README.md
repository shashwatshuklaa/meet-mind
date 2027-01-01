# Official TinyASR Native Library (C API v10)

MeetMind integrates the official Apache-2.0 [`dkaraush/tinyasr`](https://github.com/dkaraush/tinyasr) C API v10 via Python stdlib `ctypes` inside an isolated worker subprocess. It does **not** use the unofficial `GPL-3.0-or-later` PyPI wrapper (`tinyasr-python`).

## Pinned Revision & Verified Artifacts

| Component | Value |
| --- | --- |
| Upstream repository | `https://github.com/dkaraush/tinyasr` (Apache-2.0) |
| Pinned commit (0B.6 validated) | `caecfc07cc1ebc5cc13337642ae7641c56455a6d` |
| Earlier 0B.1 validated commit | `c2e03f26442ab2e4b9e14c3919a85eede2f86d84` (also C API v10) |
| Commits between `c2e03f2` → `caecfc0` | 3 commits ahead, 0 behind: Zapformer trailing-frame fix (`#162`/`#170` in `src/model.rs`), `INTEGRATION.md`, `models.json`, `benchmark.html`, `README.md`. **C API headers (`tinyasr.h`, `tinylid.h`) unchanged — ABI v10 preserved.** |
| Built `libtinyasr.so` size (x86_64) | `7.5 MiB` |
| Verified `libtinyasr.so` SHA-256 (Debian 13.8, `rustc 1.99.1`, `gcc 14.2.0`) | `4f2e2065eab0e86adaecfb6b29dd7ea3433f1395b67c0d05ad9755aaff28b804` |
| Dynamic deps (`ldd`) | `libm.so.6`, `libgcc_s.so.1`, `libc.so.6` only |
| `en-es-it-pt.tzf` (36 MiB, Apache-2.0, `TZF3`) uncompressed SHA-256 | `93d31b5893148bc52012611ad0075fd84d1b51eee5b32bac8fca39fa1c8afdf3` |
| `silero_vad.onnx` v6.3 (2.2 MiB, MIT) uncompressed SHA-256 | `f6f4407b41e05e277e7f5cfd9b9ae957b1dfe763c6076a934734c0b448e09b31` |

## Language Support (Verified from Model Metadata)

Queried directly from `en-es-it-pt.tzf` (`TZF3`) via `tinyasr_lang_count` / `tinyasr_lang`:

- **Supported languages (4):** `en` (English), `es` (Spanish), `it` (Italian), `pt` (Portuguese).
- **Hindi (`hi`):** **NOT supported** by `en-es-it-pt.tzf` (calling `tinyasr_file_new` with `"hi"` returns an error listing `en, es, it, pt`).
- Upstream `models.json` ships Hindi in a **separate** Apache-2.0 model pack (`hi-mr-ur.tzf.gz`, 30.4 MiB, languages `hi`, `hi-Deva`, `mr`, `mr-Deva`, `ur`). Additional models are **not** bundled or downloaded automatically.
- **Note on upstream catalog:** `models.json` lists `["es", "it", "pt"]` for `en-es-it-pt.tzf` (recommending `en-ru-uk.tzf` for English), while the `.tzf` binary metadata itself carries all 4 (`en`, `es`, `it`, `pt`).
- **Extensibility:** The `ctypes` binding, subprocess worker, and database schema already accept arbitrary single language codes dynamically. Switching to another single `.tzf` model works via `TINYASR_MODEL_PATH` with no code change. Serving *multiple* `.tzf` packs concurrently in one worker requires adding a small language-to-model-path config mapping (no architectural redesign).

## Required Toolchain

- Debian 13 (or compatible Linux)
- `git`, `cargo`, `rustc` (`1.99.1` verified), `gcc` (`14.2.0` verified), `sha256sum`, `ldd`, `awk`
- Zero external Rust crate dependencies (`[dependencies]` is empty upstream).

## Build & Checksum Verification

```bash
chmod +x infra/tinyasr/build.sh
./infra/tinyasr/build.sh ./storage/tinyasr
```

`build.sh` **enforces** the expected `libtinyasr.so` SHA-256 (`TINYASR_EXPECTED_SHA256`, defaulting to the verified Debian 13.8 x86_64 hash) and exits non-zero on mismatch. Verify an existing binary without rebuilding:

```bash
./infra/tinyasr/build.sh --verify-only ./storage/tinyasr
```

On a different OS/CPU/toolchain where reproducible hashes legitimately differ, inspect the build and pass `TINYASR_EXPECTED_SHA256=<hash>` (or `TINYASR_SKIP_CHECKSUM_VERIFY=1` with warning). Binaries (`*.so`) and model files are intentionally gitignored.

## Runtime Configuration

Set in `.env`:

```env
TINYASR_LIB_PATH=/absolute/path/to/libtinyasr.so
TINYASR_MODEL_PATH=/absolute/path/to/en-es-it-pt.tzf
TINYASR_VAD_PATH=/absolute/path/to/silero_vad.onnx
TINYASR_THREADS=2
```

Run the sequential worker:

```bash
cd backend
uv run python -m app.worker.runner --once
```

## Real Native Integration Tests

Default `uv run pytest` skips `@pytest.mark.native` tests explicitly when native assets are absent (never silently misrepresented as native passes). To run real native tests locally:

```bash
cd backend
TINYASR_LIB_PATH=/path/to/libtinyasr.so \
TINYASR_MODEL_PATH=/path/to/en-es-it-pt.tzf \
TINYASR_VAD_PATH=/path/to/silero_vad.onnx \
TINYASR_TEST_AUDIO_PATH=/path/to/16k_mono_english.wav \
REQUIRE_NATIVE_TESTS=1 \
uv run pytest -m native -v -ra
```

Omit `TINYASR_TEST_AUDIO_PATH` to run the ABI/error-handling/silence subprocess check while skipping the real-speech check.
