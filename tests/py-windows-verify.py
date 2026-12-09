#!/usr/bin/env python3
"""Su Windows nativo, senza un Python vero, il SessionStart dice in una riga cosa installare e come togliere l'alias
dello Store (09/12/2026, fd-installazione-windows-16-11).

Due colleghi si erano fermati all'installazione su Windows («manca qualcosa che riguarda linux o mac»): py.sh diceva
solo «install Python 3.8+ from python.org», uguale con Python assente e con il solo alias del Microsoft Store, che
esiste sul PATH come python3 e python, stampa un invito allo Store ed esce 9009/49. Simulato qui su Linux: `uname`
finto che risponde MINGW64 (Git Bash), stub dello Store in una cartella WindowsApps/, PATH minimi.

  W1 solo l'alias dello Store (python3 e python): una riga su stdout, exit 0; dice che è l'alias, da dove installare
     (python.org/downloads, Add python.exe to PATH) e dove spegnere l'alias (App execution aliases, python.exe e
     python3.exe); chiede al modello di dirlo all'utente
  W2 nessun Python nel PATH: una riga, python.org/downloads e Add python.exe to PATH, niente alias da spegnere
  W3 il comando SessionStart vero di hooks.json (py.sh session-kernel.py), nei due casi: la stessa riga, niente
     messaggio dello Store, nessun kernel
  W4 Linux senza Python: la riga generica di prima, senza istruzioni Windows
  W5 il testo dei messaggi in py.sh senza parentesi né `;` (il validatore della directory legge il testo quotato
     di echo come un comando, 1.65.4)
  W6 README (Windows) e ONBOARDING danno i passi: python.org/downloads, Add python.exe to PATH, App execution aliases
"""
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PLUGIN = REPO / "fable-director"
PYSH = PLUGIN / "scripts" / "py.sh"
BASH = shutil.which("bash") or "/bin/bash"
STORE_MSG = "Python non è stato trovato"
URL = "https://www.python.org/downloads/"

passed = failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"PASS  {name}")
    else:
        failed += 1
        print(f"FAIL  {name}  {detail}")


def bindir(d, windows):
    """Una cartella con i soli comandi di base (symlink ai veri), senza Python; con windows, un uname da Git Bash."""
    d.mkdir(parents=True)
    for t in ["bash", "cat", "mkdir", "rm", "dirname", "sed", "head", "tr"]:
        w = shutil.which(t)
        if w:
            (d / t).symlink_to(w)
    if windows:
        (d / "uname").write_text("#!/bin/sh\necho MINGW64_NT-10.0-26100\n")
        (d / "uname").chmod(0o755)
    elif shutil.which("uname"):
        (d / "uname").symlink_to(shutil.which("uname"))
    return d


def run(argv, path, home, stdin=""):
    env = {"HOME": str(home), "PATH": path, "CLAUDE_PLUGIN_ROOT": str(PLUGIN)}
    return subprocess.run(argv, env=env, input=stdin, capture_output=True, text=True, timeout=120)


def session_start_argv():
    hooks = json.loads((PLUGIN / "hooks" / "hooks.json").read_text())
    cmd = next(h["command"] for e in hooks["hooks"]["SessionStart"] for h in e["hooks"] if "session-kernel" in h["command"])
    return [BASH, "-c", cmd]


tmp = Path(tempfile.mkdtemp(prefix="fd-pywin-test-"))
try:
    home = tmp / "home"
    home.mkdir()
    store = tmp / "WindowsApps"
    store.mkdir()
    for name in ("python3", "python"):
        s = store / name
        s.write_text(f"#!/bin/sh\necho \"{STORE_MSG}; eseguire senza argomenti da installare dal Microsoft Store\" >&2\nexit 49\n")
        s.chmod(0o755)
    win = bindir(tmp / "win", windows=True)
    lin = bindir(tmp / "lin", windows=False)

    # W1
    r = run([BASH, str(PYSH), "-c", "print(1)"], f"{win}:{store}", home)
    out = r.stdout
    check("W1 solo alias dello Store: exit 0, una riga su stdout, stderr vuoto",
          r.returncode == 0 and r.stderr == "" and out.count("\n") == 1, repr((r.returncode, out, r.stderr)))
    check("W1 dice che è l'alias dello Store e cosa installare (python.org/downloads, Add python.exe to PATH)",
          "Microsoft Store alias" in out and URL in out and "Add python.exe to PATH" in out, out)
    check("W1 dice dove spegnere l'alias (App execution aliases, python.exe e python3.exe) e di riavviare",
          "App execution aliases" in out and "python.exe and python3.exe" in out and "restart Claude Code" in out, out)
    check("W1 chiede al modello di dirlo all'utente; gate spenti nel frattempo",
          "tell the user" in out and "gates, telemetry and statusline stay off" in out and "no Python 3 found" in out, out)

    # W2
    r = run([BASH, str(PYSH), "-c", "print(1)"], f"{win}", home)
    out2 = r.stdout
    check("W2 nessun Python: exit 0, una riga, python.org/downloads e Add python.exe to PATH",
          r.returncode == 0 and out2.count("\n") == 1 and URL in out2 and "Add python.exe to PATH" in out2
          and "tell the user" in out2 and "restart Claude Code" in out2, repr((r.returncode, out2, r.stderr)))
    check("W2 nessun Python: niente alias da spegnere", "App execution aliases" not in out2 and "Store" not in out2, out2)

    # W3
    for label, path, want in (("alias", f"{win}:{store}", out), ("assente", f"{win}", out2)):
        h = tmp / f"h3-{label}"
        h.mkdir()
        r = run(session_start_argv(), path, h, stdin='{"source":"startup","hook_event_name":"SessionStart"}')
        check(f"W3 SessionStart vero ({label}): la stessa riga, exit 0, niente kernel né messaggio dello Store",
              r.returncode == 0 and r.stdout == want and "FABLE-DIRECTOR KERNEL" not in r.stdout
              and STORE_MSG not in r.stdout + r.stderr, repr((r.returncode, r.stdout[-300:], r.stderr[-300:])))

    # W4
    r = run([BASH, str(PYSH), "-c", "print(1)"], f"{lin}", home)
    check("W4 Linux senza Python: la riga generica, senza istruzioni Windows",
          r.returncode == 0 and r.stdout.count("\n") == 1 and "no Python 3 found" in r.stdout
          and "python.exe" not in r.stdout and "Store" not in r.stdout, repr(r.stdout))

    # W5
    msgs = [m for line in PYSH.read_text().splitlines() if not line.lstrip().startswith("#")
            for m in re.findall(r'"(fable-director:[^"]*)"', line)]
    check("W5 messaggi di py.sh senza parentesi né ;", len(msgs) >= 3 and not any(c in m for m in msgs for c in "();"), msgs)

    # W6
    readme = (REPO / "README.md").read_text()
    win_sec = readme.split("### Windows", 1)[1].split("\n## ", 1)[0] if "### Windows" in readme else ""
    onb = (REPO / "ONBOARDING.md").read_text()
    for name, text in (("README § Windows", win_sec), ("ONBOARDING", onb)):
        check(f"W6 {name}: python.org/downloads, Add python.exe to PATH, App execution aliases, Git for Windows",
              all(s in text for s in (URL, "Add python.exe to PATH", "App execution aliases", "Git for Windows")), name)
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
