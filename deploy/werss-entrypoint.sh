#!/bin/bash
set -euo pipefail

cd /app

ARCH="$(uname -m)"
PLANT_PATH="${PLANT_PATH:-/app/env}"
VENV_DIR="${PLANT_PATH}_${ARCH}"

# Preserve caller-supplied BROWSER_TYPE so /app/environment.sh cannot overwrite it back to webkit.
SAVED_BROWSER_TYPE="${BROWSER_TYPE:-}"

# Mirror the image's startup environment, including scripts that expect unset variables.
set +u
source /app/environment.sh
source "${VENV_DIR}/bin/activate"
set -u

if [ -n "${SAVED_BROWSER_TYPE}" ]; then
    export BROWSER_TYPE="${SAVED_BROWSER_TYPE}"
fi

if [ "${HEADLESS:-true}" != "true" ] || [ "${ENABLE_XVFB:-false}" = "true" ]; then
    export DISPLAY=:99
    rm -f /tmp/.X99-lock /tmp/.X11-unix/X99 2>/dev/null || true
    Xvfb :99 -screen 0 1920x1080x24 -ac &
    XVFB_PID=$!
    sleep 2
    if ! kill -0 "${XVFB_PID}" 2>/dev/null; then
        echo "WARNING: Xvfb failed to start; browser-based auth refresh may not work." >&2
    fi
fi

# Always launch via the safe wrapper (never upstream main.py which dumps os.environ)
exec "${VENV_DIR}/bin/python3" /app/run_we_mp_rss_safe.py -job True -init True
