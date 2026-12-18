#!/bin/bash
# Double-click this file on a Mac to start the Day Trader app.
# It opens the app in your browser. Close this window, or press Ctrl+C in it, to stop.
cd "$(dirname "$0")/.." || exit 1
if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 is not installed. Get it from https://www.python.org/downloads/ and try again."
  read -r -p "Press Enter to close."
  exit 1
fi
python3 app/app.py
