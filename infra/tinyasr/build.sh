#!/usr/bin/env bash
set -euo pipefail

# Reproducible build & checksum-verification script for the official Apache-2.0
# dkaraush/tinyasr C API v10.
# Do NOT use the unofficial GPL-3.0-or-later PyPI package.

TINYASR_REPO="https://github.com/dkaraush/tinyasr.git"
TINYASR_COMMIT="caecfc07cc1ebc5cc13337642ae7641c56455a6d"
DEFAULT_EXPECTED_LIB_SHA256="4f2e2065eab0e86adaecfb6b29dd7ea3433f1395b67c0d05ad9755aaff28b804"
EXPECTED_LIB_SHA256="${TINYASR_EXPECTED_SHA256:-${DEFAULT_EXPECTED_LIB_SHA256}}"
SKIP_CHECKSUM="${TINYASR_SKIP_CHECKSUM_VERIFY:-0}"
EXPECTED_ABI_VERSION="10"

VERIFY_ONLY=0
if [ "${1:-}" = "--verify-only" ]; then
  VERIFY_ONLY=1
  shift
fi

OUT_DIR="${1:-${PWD}/.local/tinyasr}"
LIB_PATH="${OUT_DIR}/libtinyasr.so"

verify_checksum() {
  local target="$1"
  if [ "${SKIP_CHECKSUM}" = "1" ]; then
    echo "WARNING: Checksum verification skipped (TINYASR_SKIP_CHECKSUM_VERIFY=1)." >&2
    sha256sum "${target}"
    return 0
  fi

  local actual
  actual="$(sha256sum "${target}" | awk '{print $1}')"
  echo "Expected SHA-256: ${EXPECTED_LIB_SHA256}"
  echo "Actual   SHA-256: ${actual}"
  if [ "${actual}" != "${EXPECTED_LIB_SHA256}" ]; then
    echo "ERROR: libtinyasr.so SHA-256 mismatch!" >&2
    echo "If building on a different OS/CPU/rustc/gcc toolchain, verify the build and override TINYASR_EXPECTED_SHA256." >&2
    return 1
  fi
  echo "SHA-256 verification PASSED."
}

if [ "${VERIFY_ONLY}" = "1" ]; then
  if [ ! -f "${LIB_PATH}" ]; then
    echo "ERROR: Shared library not found at ${LIB_PATH}" >&2
    exit 1
  fi
  verify_checksum "${LIB_PATH}"
  exit 0
fi

echo "Building official TinyASR C API v${EXPECTED_ABI_VERSION} at commit ${TINYASR_COMMIT}"
echo "Output directory: ${OUT_DIR}"

for tool in git cargo rustc gcc sha256sum ldd awk; do
  if ! command -v "${tool}" >/dev/null 2>&1; then
    echo "ERROR: Required build tool '${tool}' is not installed." >&2
    exit 1
  fi
done

mkdir -p "${OUT_DIR}"
SRC_DIR="${OUT_DIR}/src"

if [ ! -d "${SRC_DIR}/.git" ]; then
  git clone --depth 1 --no-checkout --filter=blob:none "${TINYASR_REPO}" "${SRC_DIR}"
  git -C "${SRC_DIR}" sparse-checkout init --no-cone
  git -C "${SRC_DIR}" sparse-checkout set /src /include /Cargo.toml /Cargo.lock /LICENSE /README.md
  git -C "${SRC_DIR}" fetch --depth 1 origin "${TINYASR_COMMIT}"
  git -C "${SRC_DIR}" checkout "${TINYASR_COMMIT}"
else
  CURRENT="$(git -C "${SRC_DIR}" rev-parse HEAD)"
  if [ "${CURRENT}" != "${TINYASR_COMMIT}" ]; then
    echo "ERROR: Existing checkout at ${CURRENT} does not match pinned ${TINYASR_COMMIT}." >&2
    exit 1
  fi
fi

ACTUAL_COMMIT="$(git -C "${SRC_DIR}" rev-parse HEAD)"
if [ "${ACTUAL_COMMIT}" != "${TINYASR_COMMIT}" ]; then
  echo "ERROR: Commit mismatch: got ${ACTUAL_COMMIT}, expected ${TINYASR_COMMIT}." >&2
  exit 1
fi

(
  cd "${SRC_DIR}"
  cargo build --release --features c-api
  gcc -shared -fPIC -o target/release/libtinyasr.so \
    -Wl,--whole-archive target/release/libtinyasr.a -Wl,--no-whole-archive \
    -lpthread -ldl -lm -lgcc_s
)

cp -f "${SRC_DIR}/target/release/libtinyasr.so" "${LIB_PATH}"
cp -f "${SRC_DIR}/include/tinyasr.h" "${OUT_DIR}/tinyasr.h"

echo "=== Toolchain ==="
rustc --version
cargo --version
gcc --version | head -n 1

echo "=== Shared Library Dependencies ==="
ldd "${LIB_PATH}"

echo "=== SHA-256 Verification ==="
verify_checksum "${LIB_PATH}"

echo "=== Done ==="
echo "Configure backend environment:"
echo "  TINYASR_LIB_PATH=${LIB_PATH}"
echo "  TINYASR_MODEL_PATH=/path/to/en-es-it-pt.tzf"
echo "  TINYASR_VAD_PATH=/path/to/silero_vad.onnx"
