#!/bin/sh
# One-step setup: ./setup.sh "$HOME/Roblox/MyGame" --place lobby=123456 --agent both --startup
set -e
unset CDPATH
# Without arguments in a terminal it is guided: asks the folder, places, agent, startup and API key.
if [ -n "$1" ]; then root=$1; shift
elif [ -t 0 ]; then printf "Game folder [%s]: " "$HOME/Roblox/MyGame"; read -r root; root=${root:-$HOME/Roblox/MyGame}
else echo "usage: ./setup.sh GAME_FOLDER --place alias=PLACE_ID [--agent codex|claude|both] [--startup]"; exit 2; fi
mkdir -p "$root"; root=$(cd "$root" && pwd)
cd "$(dirname "$0")"
git --version >/dev/null 2>&1 || { echo "Install Git before setup; it is required for conflict merges and checkpoints" >&2; exit 1; }
# A venv without pip is what a system lacking its venv package leaves behind.
if ! .venv/bin/python -m pip --version >/dev/null 2>&1; then
    for python in python3 python3.14 python3.13 python3.12 python3.11 ""; do
        [ -z "$python" ] && { echo "Install Python 3.11 or newer before setup" >&2; exit 1; }
        "$python" -c "import sys; sys.exit(sys.version_info < (3, 11))" 2>/dev/null && break
    done
    "$python" -m venv .venv
fi
# Verify this version's tools before pip replaces a working one, so a failed download leaves that one usable.
if [ "${STUDIOWORKFLOW_SKIP_BINARIES:-}" != "1" ]; then
    .venv/bin/python -I -c "import sys; sys.path.insert(0, sys.argv[1]); from studioworkflow.prebuilt import main; main([])" "$PWD"
fi
.venv/bin/python -m pip install --quiet --upgrade .
if [ "${STUDIOWORKFLOW_SKIP_BINARIES:-}" != "1" ]; then
    .venv/bin/python -I -m studioworkflow.prebuilt
fi
.venv/bin/python -I -c "import sys; from pathlib import Path; from studioworkflow.play_video import encoder_status; print('Video encoder:', encoder_status(Path(sys.argv[1]))['status'], file=sys.stderr)" "$root"
.venv/bin/python -I -m studioworkflow --root "$root" init "$@"
