#!/usr/bin/env bash
# Solver-side local verification entry point.
# Delegates to the same measure.py/cases.py/compare.py used by the verifier, via
# verify_cannbench_precision.py; the only difference is public_cases.json (public split)
# instead of the verifier's prepared_cases.json (full public + private suite).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKDIR="${WORKDIR:-$(cd "${SCRIPT_DIR}/.." && pwd)}"

ASCENDC_SOC_VERSION="${ASCENDC_SOC_VERSION:-${SOC_VERSION:-Ascend910B2}}"
ASCEND_RT_VISIBLE_DEVICES="${ASCEND_RT_VISIBLE_DEVICES:-0}"
PYTHONWARNINGS="${PYTHONWARNINGS:-ignore}"
export ASCENDC_SOC_VERSION ASCEND_RT_VISIBLE_DEVICES PYTHONWARNINGS

usage() {
  cat <<'EOF'
Usage: bash eval/evaluate_ascendc.sh [task] [--non-compute] [--cpu] [--two-trial]

Arguments:
  task          Task directory to verify. Defaults to current_task.
  --non-compute Require bit-exact comparison across all dtypes.
  --cpu         Allow CPU execution (local dry-run without NPU).
  --two-trial   Accepted for compatibility (measure.py always runs the fresh-input probe).
EOF
}

TASK=""
NON_COMPUTE_FLAG=""
EXTRA_FLAGS=()
for arg in "$@"; do
  case "${arg}" in
    -h|--help) usage; exit 0 ;;
    --non-compute) NON_COMPUTE_FLAG="--non-compute" ;;
    --cpu|--two-trial) EXTRA_FLAGS+=("${arg}") ;;
    --*) EXTRA_FLAGS+=("${arg}") ;;
    *) if [[ -z "${TASK}" ]]; then TASK="${arg}"; fi ;;
  esac
done
TASK="${TASK:-current_task}"

if [[ "${TASK}" == /* ]]; then
  TASK_DIR="${TASK}"
elif [[ -d "${TASK}" && "${TASK}" != "current_task" ]]; then
  TASK_DIR="$(cd "${TASK}" && pwd)"
else
  TASK_DIR="${WORKDIR}/${TASK}"
fi

if [[ ! -d "${TASK_DIR}" ]]; then
  echo "Task directory not found: ${TASK_DIR}" >&2
  exit 2
fi

if [[ -n "${ASCEND_HOME_PATH:-}" && -f "${ASCEND_HOME_PATH}/set_env.sh" ]]; then
  source "${ASCEND_HOME_PATH}/set_env.sh" 2>/dev/null || true
fi

PYTHON_BIN="${PYTHON:-}"
if [[ -z "${PYTHON_BIN}" ]]; then
  PYTHON_BIN="$(command -v python3 || command -v python || true)"
fi
if [[ -z "${PYTHON_BIN}" ]]; then
  echo "No python interpreter found" >&2
  exit 2
fi

exec "${PYTHON_BIN}" "${SCRIPT_DIR}/verify_cannbench_precision.py" "${TASK_DIR}" ${NON_COMPUTE_FLAG} ${EXTRA_FLAGS[@]+"${EXTRA_FLAGS[@]}"}
