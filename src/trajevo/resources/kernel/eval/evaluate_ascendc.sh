#!/usr/bin/env bash
# Build & verify an AscendC operator directory using TrajEvo's verification script.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

find_workdir() {
  if [[ -n "${WORKDIR:-}" ]]; then
    echo "${WORKDIR}"
    return 0
  fi

  local candidate="${SCRIPT_DIR}"
  while [[ "${candidate}" != "/" ]]; do
    if [[ -f "${candidate}/.claude/skills/ascendc-translator/scripts/verify_cannbench_precision.py" ]]; then
      echo "${candidate}"
      return 0
    fi
    candidate="$(cd "${candidate}/.." && pwd)"
  done

  return 1
}

usage() {
  cat <<'USAGE'
Usage: bash <path-to-ascendc-translator>/scripts/evaluate_ascendc.sh [task] [--non-compute]

Arguments:
  task          Task directory to verify. Defaults to current_task.
  --non-compute Use bit-exact comparison across all dtypes.

Environment overrides:
  ASCENDC_SOC_VERSION / SOC_VERSION  SoC version (default: $SOC_VERSION or Ascend910B3)
  ASCEND_RT_VISIBLE_DEVICES          Device id (default: 0)
  ASCENDC_CLEAN_BUILD                Clean build before compiling (default: 1)
  BUILD_TYPE                         CMake build type (default: Release)
USAGE
}

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
  usage
  exit 0
fi

WORKDIR="$(find_workdir)" || {
  echo "Unable to locate repository root containing .claude/skills/ascendc-translator/scripts/verify_cannbench_precision.py" >&2
  exit 1
}

ASCENDC_SOC_VERSION="${ASCENDC_SOC_VERSION:-${SOC_VERSION:-Ascend910B3}}"
ASCEND_RT_VISIBLE_DEVICES="${ASCEND_RT_VISIBLE_DEVICES:-0}"
ASCENDC_CLEAN_BUILD="${ASCENDC_CLEAN_BUILD:-1}"
BUILD_TYPE="${BUILD_TYPE:-Release}"

TASK="${1:-current_task}"
NON_COMPUTE_FLAG=""
for arg in "$@"; do
  if [[ "${arg}" == "--non-compute" ]]; then
    NON_COMPUTE_FLAG="--non-compute"
  fi
done

PYTHONPATH_PREFIX="${WORKDIR}"
if [[ -d "${WORKDIR}/archive_tasks" ]]; then
  PYTHONPATH_PREFIX="${WORKDIR}/archive_tasks:${PYTHONPATH_PREFIX}"
fi
if [[ -d "${WORKDIR}/workflows/templates/archive_tasks" ]]; then
  PYTHONPATH_PREFIX="${WORKDIR}/workflows/templates/archive_tasks:${PYTHONPATH_PREFIX}"
fi

VERIFY_PY="${WORKDIR}/.claude/skills/ascendc-translator/scripts/verify_cannbench_precision.py"
if [[ ! -f "${VERIFY_PY}" ]]; then
  echo "Missing verification script: ${VERIFY_PY}" >&2
  exit 1
fi

if [[ "${TASK}" == /* ]]; then
  TASK_DIR="${TASK}"
else
  TASK_DIR="${WORKDIR}/${TASK}"
fi

if [[ ! -d "${TASK_DIR}" ]]; then
  echo "Task directory not found: ${TASK_DIR}" >&2
  exit 1
fi

if [[ ! -d "${TASK_DIR}/kernel" ]]; then
  echo "Task kernel directory not found: ${TASK_DIR}/kernel" >&2
  exit 1
fi

echo "Building kernel and running local verification"

KERNEL_DIR="${TASK_DIR}/kernel"
BUILD_DIR="${KERNEL_DIR}/build"
DIST_DIR="${KERNEL_DIR}/dist"

if [[ -n "${ASCEND_HOME_PATH:-}" && -f "${ASCEND_HOME_PATH}/set_env.sh" ]]; then
  # shellcheck disable=SC1091
  source "${ASCEND_HOME_PATH}/set_env.sh" 2>/dev/null || true
fi

if [[ "${ASCENDC_CLEAN_BUILD}" == "1" ]]; then
  rm -rf "${BUILD_DIR}" "${DIST_DIR}"
fi
mkdir -p "${BUILD_DIR}"

cd "${BUILD_DIR}"
cmake "${KERNEL_DIR}" \
  -DSOC_VERSION="${ASCENDC_SOC_VERSION}" \
  -DASCEND_CANN_PACKAGE_PATH="${ASCEND_HOME_PATH:-}" \
  -DCMAKE_BUILD_TYPE="${BUILD_TYPE}"

make -j"$(nproc 2>/dev/null || echo 4)"

cd "${KERNEL_DIR}"
rm -rf "${DIST_DIR}"
SOC_VERSION="${ASCENDC_SOC_VERSION}" ASCENDC_SOC_VERSION="${ASCENDC_SOC_VERSION}" python3 setup.py bdist_wheel
python3 -m pip install "${DIST_DIR}"/*.whl --force-reinstall --no-deps

cd "${WORKDIR}"

PYTHONPATH="${BUILD_DIR}:${TASK_DIR}:${PYTHONPATH_PREFIX}${PYTHONPATH:+:${PYTHONPATH}}" \
  ASCEND_RT_VISIBLE_DEVICES="${ASCEND_RT_VISIBLE_DEVICES}" \
  python3 "${VERIFY_PY}" "${TASK_DIR}" ${NON_COMPUTE_FLAG}
