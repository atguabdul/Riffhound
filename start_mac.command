#!/bin/bash
cd "$(dirname "$0")"
python3 -m pip install --quiet --user pywebview 2>/dev/null
python3 riffhound.py
