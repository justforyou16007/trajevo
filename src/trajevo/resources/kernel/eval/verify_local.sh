#!/usr/bin/env bash
# Single-command local self-verification for the solver agent:
#   1) AST PyTorch-fallback degradation check (`eval/validate_ascendc_impl.py`)
#   2) Incremental (default) or clean (`--clean`) CMake + Make + wheel build & install
#   3) Strict CANN Bench precision verification (`eval/verify_cannbench_precision.py`)
#
# Replaces calling validate_ascendc_impl.py, evaluate_ascendc.sh (which forced clean rebuilds),
# and verify_cannbench_precision.py across 3 separate turns.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKDIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

TASK=""
NON_COMPUTE=0
TWO_TRIAL=0
CLEAN_BUILD="${ASCENDC_CLEAN_BUILD:-0}"
BUILD_TYPE="${BUILD_TYPE:-Release}"
SOC="${ASCENDC_SOC_VERSION:-${SOC_VERSION:-Ascend910B2}}"
DEVICE="${ASCEND_RT_VISIBLE_DEVICES:-0}"
SKIP_WHEEL=0

usage() {
  cat <<'EOF'
Usage: bash eval/verify_local.sh <output_dir> [options]

One-shot local verification: AST check -> incremental build -> CANN Bench strict precision.

Options:
  --clean          Force clean rebuild (remove kernel/build and kernel/dist first).
                   Default is incremental (ASCENDC_CLEAN_BUILD=0) for fast iteration;
                   use --clean once before final delivery.
  --non-compute    Bit-exact comparison across all dtypes (Cast / Memcpy / layout ops).
  --two-trial      Also run CANN Bench +0.01 perturbed second trial (anti-cache check).
  --skip-wheel     Skip bdist_wheel/pip install during fast debug (model_new loads kernel/build/*.so directly).
  -h, --help       Show this help message.

Environment overrides:
  ASCENDC_SOC_VERSION / SOC_VERSION  Target chip (default: $SOC_VERSION or Ascend910B2)
  ASCEND_RT_VISIBLE_DEVICES          NPU device index (default: 0)
  ASCENDC_CLEAN_BUILD                1 = clean rebuild, 0 = incremental (default: 0)
  BUILD_TYPE                         CMake build type (default: Release)
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help)
      usage
      exit 0
      ;;
    --clean)
      CLEAN_BUILD=1
      shift
      ;;
    --non-compute)
      NON_COMPUTE=1
      shift
      ;;
    --two-trial)
      TWO_TRIAL=1
      shift
      ;;
    --skip-wheel)
      SKIP_WHEEL=1
      shift
      ;;
    -*)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
    *)
      if [[ -z "${TASK}" ]]; then
        TASK="$1"
      else
        echo "Unexpected extra argument: $1" >&2
        exit 2
      fi
      shift
      ;;
  esac
done

if [[ -z "${TASK}" ]]; then
  echo "Error: missing <output_dir> argument." >&2
  usage >&2
  exit 2
fi

if [[ "${TASK}" == /* ]]; then
  TASK_DIR="${TASK}"
else
  TASK_DIR="${WORKDIR}/${TASK}"
fi

if [[ ! -d "${TASK_DIR}" ]]; then
  echo "[FAIL:DIR] Task directory not found: ${TASK_DIR}" >&2
  exit 1
fi
if [[ ! -f "${TASK_DIR}/model_new_ascendc.py" ]]; then
  echo "[FAIL:DIR] Missing ${TASK_DIR}/model_new_ascendc.py" >&2
  exit 1
fi
if [[ ! -d "${TASK_DIR}/kernel" ]]; then
  echo "[FAIL:DIR] Missing ${TASK_DIR}/kernel" >&2
  exit 1
fi

echo "=== [1/3] AST PyTorch-fallback check ==="
python3 "${SCRIPT_DIR}/validate_ascendc_impl.py" "${TASK_DIR}/model_new_ascendc.py"

echo "=== [2/3] Build kernel (clean=${CLEAN_BUILD}, soc=${SOC}, type=${BUILD_TYPE}) ==="
KERNEL_DIR="${TASK_DIR}/kernel"
BUILD_DIR="${KERNEL_DIR}/build"
DIST_DIR="${KERNEL_DIR}/dist"

if [[ -n "${ASCEND_HOME_PATH:-}" && -f "${ASCEND_HOME_PATH}/set_env.sh" ]]; then
  # shellcheck disable=SC1091
  source "${ASCEND_HOME_PATH}/set_env.sh" 2>/dev/null || true
fi

if [[ "${CLEAN_BUILD}" == "1" ]]; then
  rm -rf "${BUILD_DIR}" "${DIST_DIR}"
fi
mkdir -p "${BUILD_DIR}"

# Run CMake configure on first build, clean build, or whenever CMakeLists.txt is newer than cache.
if [[ ! -f "${BUILD_DIR}/CMakeCache.txt" || "${KERNEL_DIR}/CMakeLists.txt" -nt "${BUILD_DIR}/CMakeCache.txt" ]]; then
  cmake -S "${KERNEL_DIR}" -B "${BUILD_DIR}" \
    -DSOC_VERSION="${SOC}" \
    -DASCEND_CANN_PACKAGE_PATH="${ASCEND_HOME_PATH:-}" \
    -DCMAKE_BUILD_TYPE="${BUILD_TYPE}"
fi

NPROC="$(nproc 2>/dev/null || echo 4)"
cmake --build "${BUILD_DIR}" -j "${NPROC}"

if ! ls "${BUILD_DIR}"/*.so >/dev/null 2>&1; then
  echo "[FAIL:BUILD] No .so shared library produced in ${BUILD_DIR}" >&2
  exit 1
fi

if [[ "${SKIP_WHEEL}" != "1" ]]; then
  (
    cd "${KERNEL_DIR}"
    rm -rf "${DIST_DIR}"
    SOC_VERSION="${SOC}" ASCENDC_SOC_VERSION="${SOC}" python3 setup.py bdist_wheel >/dev/null
    python3 -m pip install --force-reinstall --no-deps "${DIST_DIR}"/*.whl >/dev/null
  )
fi

echo "=== [3/3] CANN Bench strict precision check (device=${DEVICE}) ==="
PREC_ARGS=("${TASK_DIR}")
if [[ "${NON_COMPUTE}" == "1" ]]; then
  PREC_ARGS+=(--non-compute)
fi
if [[ "${TWO_TRIAL}" == "1" ]]; then
  PREC_ARGS+=(--two-trial)
fi

ASCEND_RT_VISIBLE_DEVICES="${DEVICE}" \
  PYTHONPATH="${BUILD_DIR}:${TASK_DIR}${PYTHONPATH:+:${PYTHONPATH}}" \
  python3 "${SCRIPT_DIR}/verify_cannbench_precision.py" "${PREC_ARGS[@]}"

echo "=== [PASS] All 3 local gates passed ==="
