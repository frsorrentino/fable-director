#!/usr/bin/env python3
"""Verifica deterministica — ogni modello predefinito di Claude Code ha la sua riga.

Task: fable-director-modelli-56-28-12. Claude Code 2.1.354 ha portato Opus 5.6 e
Sonnet 5.6 come predefiniti e il plugin non li conosceva: cache read contata a
0,1x invece di 0,05x, e il consiglio di tornare a Opus 5.5 su ogni sessione 5.6.
Nessun test se n'era accorto, perche' i test nominavano gli stessi id del codice.

La fonte qui e' esterna al plugin: il changelog di Claude Code che il programma
tiene in <config>/cache/changelog.md («Added Claude X (`id`), now the default Y
model»). Per ogni famiglia vale la voce piu' recente.

  D1 il changelog si legge: una voce per opus, sonnet, haiku e fable
  D2 ogni predefinito ha la sua riga in model-economics.json
  D3 advice.py propone l'Opus e il Fable predefiniti, e ne conosce il nome
  D4 il gate risolve ogni alias nel predefinito della sua famiglia
  D5 controprova: un modello inventato, senza righe, viene segnalato in D2-D4 e D6
  D6 model-switch.py sa chi legge i suoi thinking block
     (fable-director-thinking-56-28-12)

Senza changelog (macchina senza Claude Code) D1-D4 e D6 si saltano, e lo si scrive;
D5 gira sempre.

Usage: python3 tests/default-models-verify.py   (exit 0 = all green)
       FD_CC_CHANGELOG=<file> per leggere un altro changelog
"""
import importlib.util
import json
import os
import re
import sys
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent.parent / "fable-director"
FAMILIES = ("fable", "opus", "sonnet", "haiku")
DEFAULT_LINE = re.compile(
    r"^- Added Claude \w+ [\d.]+ \(`(claude-(\w+)-[\d-]+)`\), now the default \w+ model", re.M)

passed, failed = [], []


def check(name, ok, evidence=""):
    (passed if ok else failed).append(name)
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f"\n      {evidence}"))


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, PLUGIN / "scripts" / file)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def changelog():
    if os.environ.get("FD_CC_CHANGELOG"):
        return Path(os.environ["FD_CC_CHANGELOG"])
    dirs = [os.environ.get("CLAUDE_CONFIG_DIR"), Path.home() / ".claude"]
    found = [p for p in (Path(d) / "cache" / "changelog.md" for d in dirs if d) if p.is_file()]
    return max(found, key=lambda p: p.stat().st_mtime, default=None)


def defaults(text):
    """{famiglia: id}: il changelog va dal piu' recente, vince la prima voce."""
    out = {}
    for model, family in DEFAULT_LINE.findall(text):
        out.setdefault(family, model)
    return out


ROWS = json.loads((PLUGIN / "model-economics.json").read_text(encoding="utf-8"))["models"]
adv = load("advice", "advice.py")
gate = load("gate", "pre-delegation-gate.py")
switch = load("switch", "model-switch.py")


def no_economics(d):
    return [m for m in d.values() if m not in ROWS]


def no_advice(d):
    want = {"opus": adv.OPUS, "fable": adv.FABLE}
    return [d[f] for f in want if f in d and (d[f] != want[f] or d[f] not in adv.NAMES)]


def no_alias(d):
    table = getattr(gate, "ALIAS_MODELS", {})
    return [m for f, m in d.items() if table.get(f) != m]


def no_readers(d):
    return [m for m in d.values() if m not in switch.THINKING_READERS]


src = changelog()
if src is None:
    print("SKIP  D1-D4 e D6: nessun changelog di Claude Code su questa macchina")
else:
    d = defaults(src.read_text(encoding="utf-8", errors="replace"))
    check("D1 changelog letto: un predefinito per famiglia", set(FAMILIES) <= set(d), f"{src}: {d}")
    check("D2 ogni predefinito ha la riga in model-economics.json", not no_economics(d),
          f"senza riga: {no_economics(d)}")
    check("D3 advice.py propone l'Opus e il Fable predefiniti", not no_advice(d),
          f"non proposti: {no_advice(d)} (OPUS={adv.OPUS}, FABLE={adv.FABLE})")
    check("D4 il gate risolve gli alias nei predefiniti", not no_alias(d),
          f"non risolti: {no_alias(d)}")
    check("D6 model-switch.py ha la riga di ogni predefinito in THINKING_READERS", not no_readers(d),
          f"senza riga: {no_readers(d)}")

NEW = """## 9.9.1
- Added Claude Opus 9.9 (`claude-opus-9-9`), now the default Opus model on most plans — 1M context
## 9.9.0
- Added Claude Opus 5.6 (`claude-opus-5-6`), now the default Opus model on most plans and providers
"""
n = defaults(NEW)
check("D5 controprova: un predefinito senza righe viene segnalato",
      n == {"opus": "claude-opus-9-9"} and no_economics(n) and no_advice(n) and no_alias(n)
      and no_readers(n),
      f"{n} {no_economics(n)} {no_advice(n)} {no_alias(n)}")

print(f"\n{len(passed)} passed, {len(failed)} failed")
sys.exit(1 if failed else 0)
