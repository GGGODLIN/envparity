#!/bin/sh
set -eu

cd "$(dirname "$0")"
PYTHON="${PYTHON:-python3}"
"$PYTHON" -c 'import sys; sys.exit("envparity requires Python 3.11 or newer") if sys.version_info < (3, 11) else None'
"$PYTHON" -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
exec .venv/bin/python -m pytest -ra
