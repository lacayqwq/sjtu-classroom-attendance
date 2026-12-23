#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
python3 -m venv "$ROOT/.venv"
"$ROOT/.venv/bin/pip" install -r "$ROOT/requirements.txt"
"$ROOT/.venv/bin/python" -m unittest discover -s "$ROOT" -v
printf '\n安装完成。下一步：\n'
printf '  %s\n' "$ROOT/.venv/bin/python $ROOT/classroom_attendance.py configure"
printf '  cp %s %s\n' "$ROOT/config.example.json" "$ROOT/config.json"
