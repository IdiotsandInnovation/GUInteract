#!/usr/bin/env bash
# Creates .venv (with access to the system's PyGObject/GStreamer bindings) and installs deps.
set -euo pipefail
cd "$(dirname "$0")"
PY=/usr/bin/python3
"$PY" -c 'import gi; gi.require_version("Gst","1.0"); from gi.repository import Gst; Gst.init(None); assert Gst.ElementFactory.find("pipewiresrc"), "missing gstreamer1.0-pipewire"' \
  || { echo "Install: sudo apt install python3-gi gir1.2-gstreamer-1.0 gstreamer1.0-pipewire"; exit 1; }
if command -v uv >/dev/null; then
  [ -d .venv ] || uv venv --python "$PY" --system-site-packages .venv
  uv pip install --python .venv/bin/python -e .
else
  [ -d .venv ] || "$PY" -m venv --system-site-packages .venv
  .venv/bin/pip install -e .
fi
if ! id -nG | grep -qw input; then
  echo
  echo "NOTE: the ESC kill switch needs to read your keyboard. Run:"
  echo "    sudo usermod -aG input \$USER"
  echo "then log out and back in. Until then the server refuses to control the desktop."
fi
echo "Done. Register with Claude Code:"
echo "    claude mcp add --scope user guinteract -- $(pwd)/.venv/bin/python -m guinteract"
