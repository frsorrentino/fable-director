#!/usr/bin/env bash
# fable-director — run Python 3 portably (Linux, macOS, Windows under Git Bash).
#
#   bash py.sh script.py args…       run a script
#   bash py.sh -c 'code' args…       run inline code
#   . py.sh                          (sourced) only resolve: sets and exports FD_PYTHON, returns 1 if none
#
# Why: on stock Windows `python3` is the Microsoft Store alias — it exists on PATH (so `command -v` succeeds)
# but only prints "Python non è stato trovato…" and exits 9009/49. The real interpreter is `python` or `py -3`.
# Order: $FD_PYTHON (override) → python3 not under WindowsApps → cached path (Windows) → probe python3, python, py -3.
# The probe costs ~0.1-0.3 s on Windows, so its result is cached in ~/.claude/fable-director/python-path.
# Also: Windows Python writes pipes and files in cp1252 → PYTHONUTF8/PYTHONIOENCODING force UTF-8.
# With no Python at all: one line on stdout, exit 0 — a hook must not turn into an error on every event,
# and on stdout SessionStart and UserPromptSubmit hand it to the model (1.65.4: the kernel is Python now).

_fd_py_resolve() {
  [ -n "${FD_PYTHON:-}" ] && return 0
  local p c exe cache="$HOME/.claude/fable-director/python-path"
  p=$(type -P python3 2>/dev/null)
  case "$p" in
    "" | *WindowsApps*) ;;
    *) FD_PYTHON=$p; return 0 ;;
  esac
  if [ -r "$cache" ]; then
    IFS= read -r p < "$cache" || true
    [ -n "$p" ] && [ -x "$p" ] && { FD_PYTHON=$p; return 0; }
  fi
  for c in python3 python "py -3"; do
    # $c unquoted on purpose: "py -3" is launcher + flag
    exe=$(PYTHONUTF8=1 $c -c 'import sys
if sys.version_info < (3, 8): sys.exit(1)
print(sys.executable)' 2>/dev/null) || continue
    exe=${exe%$'\r'}
    exe=${exe//\\//}   # C:\Program Files\… → C:/Program Files/… (Git Bash runs both, only this survives quoting)
    [ -n "$exe" ] || continue
    FD_PYTHON=$exe
    case "${OSTYPE:-}" in
      msys* | cygwin* | win*) mkdir -p "${cache%/*}" 2>/dev/null && printf '%s\n' "$exe" > "$cache" 2>/dev/null ;;
    esac
    return 0
  done
  return 1
}

# Bytecode cache outside the plugin: the installed plugin must stay byte-for-byte
# the reviewed one, and the scripts that load fd-telemetry.py & co. would
# otherwise write __pycache__/ next to them. Same speed, the cache just lives elsewhere.
if _fd_py_resolve; then
  export FD_PYTHON PYTHONUTF8=1 PYTHONIOENCODING=utf-8
  export PYTHONPYCACHEPREFIX="${PYTHONPYCACHEPREFIX:-${XDG_CACHE_HOME:-$HOME/.cache}/fable-director/pycache}"
else
  unset FD_PYTHON
fi

# sourced: stop here, the caller uses "$FD_PYTHON"
if [ "${BASH_SOURCE[0]}" != "$0" ]; then
  [ -n "${FD_PYTHON:-}" ]
  return
fi

# On Windows (Git Bash) the line says what to install and, if the Store alias is what stands on PATH, how to turn it
# off: two colleagues stopped at the generic line (fd-installazione-windows-16-11). Written for the model to relay,
# since without Python the kernel that would explain it never runs. No brackets or ; in the text: see 1.65.4.
[ -n "${FD_PYTHON:-}" ] || {
  case "$(uname -s 2>/dev/null)" in
    MINGW* | MSYS* | CYGWIN*)
      case "$(type -P python3 python 2>/dev/null)" in
        *WindowsApps*) echo "fable-director: no Python 3 found, tell the user that python3 and python on this Windows are only the Microsoft Store alias: install Python 3.8+ from https://www.python.org/downloads/ ticking Add python.exe to PATH, turn off python.exe and python3.exe in Settings, Apps, Advanced app settings, App execution aliases, then restart Claude Code, until then gates, telemetry and statusline stay off" ;;
        *) echo "fable-director: no Python 3 found, tell the user that this Windows has no Python on PATH: install Python 3.8+ from https://www.python.org/downloads/ ticking Add python.exe to PATH, then restart Claude Code, until then gates, telemetry and statusline stay off" ;;
      esac ;;
    *) echo "fable-director: no Python 3 found, tried python3, python and py -3: install Python 3.8+ from python.org, until then gates, telemetry and statusline stay off" ;;
  esac
  exit 0
}
exec "$FD_PYTHON" "$@"
