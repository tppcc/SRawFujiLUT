#!/bin/bash
# Install the Capture One entry points of the SRawFujiLUT panel (macOS).
#
#   ./install.sh                  # finds a Python that can import srawfujilut
#   ./install.sh /path/to/python  # or name it explicitly (e.g. a venv's bin/python)
#
# Installs
#   ~/Library/Scripts/Capture One Scripts/SRawFujiLUT Panel.scpt   (Capture One Scripts menu)
#   ~/Applications/SRawFujiLUT Panel.app                           (droplet for Open With)
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
PY="${1:-}"
if [ -z "$PY" ]; then
  for c in "$HERE/../.venv/bin/python" "$(command -v python3 || true)" "$(command -v python || true)"; do
    if [ -n "$c" ] && [ -x "$c" ] && "$c" -c "import srawfujilut" >/dev/null 2>&1; then PY="$c"; break; fi
  done
fi
if [ -z "$PY" ] || ! "$PY" -c "import srawfujilut.panel" >/dev/null 2>&1; then
  echo "No Python that can import srawfujilut.panel was found."
  echo "Install the package (python -m pip install -e .) and run: $0 /path/to/python" >&2
  exit 1
fi
# absolute path, but keep a venv's bin/python symlink unresolved (it selects the venv)
PY="$(cd "$(dirname "$PY")" && pwd)/$(basename "$PY")"
"$PY" -c "import srawfujilut, sys; print('using srawfujilut', srawfujilut.__version__, 'with', sys.executable)"

# do shell script runs with a minimal PATH: keep the user's (exiftool, Homebrew, ...)
SHELL_PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
"$PY" - "$HERE/SRawFujiLUT Panel.applescript" "$TMP/panel.applescript" "$PY" "$SHELL_PATH" <<'PYEOF'
import sys
src, dst, py, path = sys.argv[1:]
esc = lambda s: s.replace("\\", "\\\\").replace('"', '\\"')  # AppleScript string literal
text = open(src, encoding="utf-8").read()
assert "@PYTHON@" in text and "@PATH@" in text
open(dst, "w", encoding="utf-8").write(text.replace("@PYTHON@", esc(py)).replace("@PATH@", esc(path)))
PYEOF

SCRIPTS="$HOME/Library/Scripts/Capture One Scripts"
mkdir -p "$SCRIPTS" "$HOME/Applications"
osacompile -o "$SCRIPTS/SRawFujiLUT Panel.scpt" "$TMP/panel.applescript"
rm -rf "$HOME/Applications/SRawFujiLUT Panel.app"
osacompile -o "$HOME/Applications/SRawFujiLUT Panel.app" "$TMP/panel.applescript"

cat <<MSG

Installed:
  $SCRIPTS/SRawFujiLUT Panel.scpt
  $HOME/Applications/SRawFujiLUT Panel.app

In Capture One:
  1. Scripts > Update Script Menu (once)
  2. select raw images, then Scripts > SRawFujiLUT Panel
     (or Image > Open With > Other... > ~/Applications/SRawFujiLUT Panel.app)
  macOS asks once to let Capture One / the app control "Capture One": allow it.
Log: ~/Library/Logs/SRawFujiLUT/panel.log
MSG
