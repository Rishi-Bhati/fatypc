#!/bin/sh
# Install the bridge commands (ask-gemini, gemini-inbox).
#
#   ./install.sh            root-owned copies in /usr/local/bin (uses sudo). Recommended: Gemini, which runs
#                           without sudo, can't modify what you or your agent will later run.
#   PREFIX=~/.local/bin ./install.sh
#                           plain copies in a folder you own, no sudo. In full-access mode Gemini can edit
#                           those files, so only use this on a machine where you accept that.
set -e
cd "$(dirname "$0")"
if [ -n "$PREFIX" ]; then
  mkdir -p "$PREFIX"
  install -m 755 ask_gemini.py "$PREFIX/ask-gemini"
  install -m 755 gemini_inbox.py "$PREFIX/gemini-inbox"
  echo "installed $PREFIX/ask-gemini and $PREFIX/gemini-inbox (make sure $PREFIX is on PATH,"
  echo "and that Gemini's shell can find gemini-inbox: it runs it through run_command)"
else
  sudo install -m 755 -o root -g root ask_gemini.py /usr/local/bin/ask-gemini
  sudo install -m 755 -o root -g root gemini_inbox.py /usr/local/bin/gemini-inbox
  echo "installed /usr/local/bin/ask-gemini and /usr/local/bin/gemini-inbox"
fi
