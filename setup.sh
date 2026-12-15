#!/bin/sh
# One-step setup: ./setup.sh "$HOME/Roblox/MyGame" --place lobby=123456 --agent both --startup
set -e
# Without arguments in a terminal it is guided: asks the folder, places, agent, startup and API key.
if [ -n "$1" ]; then root=$1; shift
elif [ -t 0 ]; then printf "Game folder [%s]: " "$HOME/Roblox/MyGame"; read -r root; root=${root:-$HOME/Roblox/MyGame}
else echo "usage: ./setup.sh GAME_FOLDER --place alias=PLACE_ID [--agent codex|claude|both] [--startup]"; exit 2; fi
mkdir -p "$root"; root=$(cd "$root" && pwd)
cd "$(dirname "$0")"
[ -x .venv/bin/python ] || python3 -m venv .venv
.venv/bin/python -m pip install --quiet --upgrade .
.venv/bin/python -m studioworkflow --root "$root" init "$@"
