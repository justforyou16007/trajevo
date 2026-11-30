#!/usr/bin/env bash
# Where this machine's CANN toolkit is, for a lease of an Ascend device.
#
# The broker runs this in a new lease and reads `NAME=value` lines from its output; they become the
# lease's environment, so what the toolkit needs is already set when a task compiles, without the
# task sourcing anything. The broker knows nothing about CANN: it runs what the device kind names
# and passes on what it prints.
#
# Printing nothing and failing is the right answer on a machine without a toolkit: every compile
# would fail there anyway, and a lease that refuses to start says so once, where it can be read.
set -u

candidates=(
    "${ASCEND_HOME_PATH:-}"
    "${ASCEND_TOOLKIT_HOME:-}"
    /usr/local/Ascend/ascend-toolkit/latest
    "${HOME:-/root}/Ascend/ascend-toolkit/latest"
    /opt/Ascend/ascend-toolkit/latest
)

home=""
for base in "${candidates[@]}"; do
    [ -n "$base" ] || continue
    # `set_env.sh` is the toolkit's own entry point; a directory without it is not an install.
    if [ -f "$base/set_env.sh" ]; then
        home="$base"
        break
    fi
done

if [ -z "$home" ]; then
    printf 'no CANN toolkit found. Looked at: %s\n' "${candidates[*]}" >&2
    exit 1
fi

# Let the toolkit set up its own variables, then report the ones it owns. Reading them back from a
# real `set_env.sh` beats guessing the layout, which differs between CANN versions.
# shellcheck disable=SC1090,SC1091
. "$home/set_env.sh" >/dev/null 2>&1 || true

for name in ASCEND_HOME_PATH ASCEND_TOOLKIT_HOME ASCEND_OPP_PATH ASCEND_AICPU_PATH \
            ASCEND_CUSTOM_OPP_PATH TOOLCHAIN_HOME ASCEND_OPP_KERNEL_PATH \
            LD_LIBRARY_PATH PYTHONPATH PATH; do
    value="${!name:-}"
    # A value with a newline cannot be reported a line at a time, and no toolkit path has one.
    case "$value" in
        "" | *$'\n'*) continue ;;
    esac
    printf '%s=%s\n' "$name" "$value"
done

# `set_env.sh` may not export ASCEND_HOME_PATH itself on older toolkits; it is the one variable the
# rest of the work needs by name, so it is always reported.
if [ -z "${ASCEND_HOME_PATH:-}" ]; then
    printf 'ASCEND_HOME_PATH=%s\n' "$home"
fi
