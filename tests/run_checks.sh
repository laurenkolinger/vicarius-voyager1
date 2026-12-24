#!/usr/bin/env bash
# Module: tests/run_checks.sh
# Purpose: the one entry point for this module's checks, named by `checks:` in module.yaml.
# Usage:   bash tests/run_checks.sh quick|full
#          quick: every tests/test_*.py except the smoke test; test_naming.py through pytest.
#          full:  quick plus tests/test_smoke_end_to_end.py, which decodes video with ffmpeg
#                 and decodes on a card when one is visible: run it only when no Voyager 1
#                 run is live.
# Inputs:  PYTHON overrides the interpreter (default /usr/bin/python3).
# Outputs: the name of every failing file; exit 0 when all pass, 1 when any fails, 64 on bad usage.
# No Metashape, no run, no card: CUDA_VISIBLE_DEVICES is emptied and the GPU gate is bypassed.
set -u
TIER="${1:-}"
case "$TIER" in
    quick|full) ;;
    *) echo "usage: bash tests/run_checks.sh quick|full" >&2; exit 64 ;;
esac

cd "$(dirname "$0")/.." || exit 1
export PYTHONPATH="$(pwd)${PYTHONPATH:+:$PYTHONPATH}"
export CUDA_VISIBLE_DEVICES=""
export VICARIUS_GPU_BYPASS=1
if [ -x /usr/bin/python3 ]; then PY="${PYTHON:-/usr/bin/python3}"; else PY="${PYTHON:-python3}"; fi
if ! command -v "$PY" >/dev/null 2>&1; then
    echo "run_checks.sh: no Python interpreter found at $PY; set PYTHON to one." >&2
    exit 1
fi

SMOKE="tests/test_smoke_end_to_end.py"
PYTEST_STYLE="tests/test_naming.py"   # plain classes with assert: a script run executes nothing
failed=0
names=""
fail() { failed=$((failed + 1)); names="$names $1"; echo "SUITE FAIL: $1"; }

for t in tests/test_*.py; do
    [ "$t" = "$PYTEST_STYLE" ] && continue
    if [ "$t" = "$SMOKE" ] && [ "$TIER" = "quick" ]; then continue; fi
    echo "== $t"
    "$PY" "$t" || fail "$t"
done

echo "== $PYTEST_STYLE (pytest)"
if ! "$PY" -c "import pytest" 2>/dev/null; then
    echo "run_checks.sh: pytest is not installed for $PY, so $PYTEST_STYLE cannot run." >&2
    fail "$PYTEST_STYLE"
else
    "$PY" -B -m pytest -q -p no:cacheprovider "$PYTEST_STYLE" || fail "$PYTEST_STYLE"
fi

echo
if [ "$failed" -eq 0 ]; then
    echo "== run_checks $TIER: all suites passed"
    exit 0
fi
echo "== run_checks $TIER: $failed failed --$names"
exit 1
