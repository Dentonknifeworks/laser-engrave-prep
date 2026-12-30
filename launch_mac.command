#!/bin/zsh
source ~/.zshrc 2>/dev/null
cd "$(dirname "$0")" || exit 1
if [ ! -d .venv ]; then
  python3 -m venv .venv && ./.venv/bin/python -m pip install -r requirements.txt
fi
exec ./.venv/bin/python app.py
