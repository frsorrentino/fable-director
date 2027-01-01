#!/usr/bin/env python3
"""Hook PreToolUse (Agent|Task|Workflow): gate deterministico pre-delega.

Chiude il bootstrap gap: l'enforcement 2×/3× dello Stop hook morde solo se
un budget è stato aperto, ma `budget-open` era un'istruzione a livello di
prompt — il modello poteva saltarla e l'intero stack tornava discrezionale.
Questo hook rende l'apertura del budget NON opzionale: ogni chiamata di
delega senza budget aperto per il cwd viene negata, con nel reason il
comando esatto da eseguire. Il modello apre il budget (un turno) e ritenta:
la spesa è bloccata PRIMA, non contata dopo.

Fail-open by design: qualunque errore interno (stdin malformato, budget
file corrotto, filesystem) → exit 0 silenzioso. Un bug del gate non deve
mai negare una delega legittima; il costo del fail-open è tornare al mondo
pre-gate (solo Stop hook), mai peggio.

Casi budget file:
- status=open, dichiarato <24h  → allow (silenzio, zero token) — salvo
  quota guard: NUOVO Workflow con finestra 5h oltre soglia → deny; senza 5 ore
  (quota_pace.py) residuo settimanale di oggi che non regge un agente → deny
  (il resume passa sempre; vedi quota_guard) — e salvo la riserva (1.60):
  la quota di ogni delega viene impegnata nel budget prima che parta;
  impegnato ≥3× la stima → deny `reservation` (vedi budget-reserve.py).
- status=open ma >24h           → deny: budget abbandonato, riaprine uno.
  (Stesso orizzonte dello Stop hook: un task di ieri non autorizza oggi.)
- status=flagged                → deny: post-mortem + budget-close dovuti
  PRIMA di nuove deleghe (altrimenti il blocco 3× si aggira delegando).
- assente / closed / stale / corrotto → deny: apri un budget.
"""
import hashlib
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import quota_pace  # noqa: E402


def pycmd(script):
    """How to launch a plugin script in a message to the model or the user: through py.sh, with forward
    slashes — on Windows `python3` is the Microsoft Store alias and Git Bash eats backslashes."""
    return f'bash "{(Path(__file__).resolve().parent / "py.sh").as_posix()}" "{Path(script).as_posix()}"'

# Windows cp1252: senza utf-8 il deny con ≈ → × crasha e il fail-open lo
# ingoia → ogni delega senza budget passerebbe in silenzio (issue #1).
try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass


def parse_ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


_LAST_RULE = None  # set by log_gate_deny right before each deny()

DENY_TAIL = ("\nTry the safer route named above, and finish the work that does not "
             "depend on this call before stopping to ask the user.")


def deny(reason, rule=None):
    """Same shape as Claude Code 2.1.268 auto-mode denials: the rule that
    blocked the call is named first, the safer route is in the body, and the
    tail asks the model to finish unrelated work before stopping. Capped
    under the harness limit (2000 chars / 20 lines, hook-caps-verify)."""
    rule = rule or _LAST_RULE or "gate"
    text = f"[fable-director rule: {rule}] {reason}{DENY_TAIL}"
    lines = text.splitlines()
    if len(lines) > 18:
        text = "\n".join(lines[:17] + ["…"])
    if len(text) > 1900:
        text = text[:1896] + " […]"
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": text,
        }
    }, ensure_ascii=False))


def ask(reason):
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "ask",
            "permissionDecisionReason": reason,
        }
    }, ensure_ascii=False))


DEFAULT_CEILING = 50_000    # token output attesi oltre cui scatta il checkpoint


def cost_checkpoint(budget):
    """Taglio 1+2: task costoso → l'utente decide in base ai propri rate limit.
    Ritorna un reason (→ `ask`) se il pre-budget dichiara un output atteso sopra
    la soglia e l'utente non ha già dato l'ack; None altrimenti (→ allow).

    Soglia: env FD_COST_CEILING o ~/.claude/fable-director/cost-checkpoint.json
    {output_ceiling, weekly_pct_floor}, default 50k. Se lo statusline ha scritto
    la quota (quota.json) e il residuo weekly è sotto il floor, la soglia si
    abbassa (a quota scarsa anche un task medio merita il checkpoint). Il costo
    non è enforceable sull'inline (nessun tool-call da intercettare) — lì è il
    kernel a far porre la scelta; questo copre la DELEGA. Best-effort/fail-open:
    qualunque errore → None (allow), un bug del checkpoint non blocca mai."""
    try:
        if budget.get("cost_ack"):
            return None  # già presentato e approvato
        exp = int(budget.get("expected_output_tokens") or 0)
        base = Path.home() / ".claude" / "fable-director"
        cfg = {}
        cfile = base / "cost-checkpoint.json"
        if cfile.is_file():
            cfg = json.loads(cfile.read_text())
        env_ceil = os.environ.get("FD_COST_CEILING")
        ceiling = int(env_ceil) if env_ceil else int(cfg.get("output_ceiling", DEFAULT_CEILING))
        floor = float(cfg.get("weekly_pct_floor", 25))

        # Quota residua weekly dal file PER-ACCOUNT scritto dallo statusline
        # (le quote sono del piano attivo: con 2 account un file unico farebbe
        # leggere le soglie dell'account sbagliato). Fallback al legacy
        # quota.json per statusline non ancora aggiornate. Assente →
        # checkpoint solo su soglia assoluta (degrada, come da Known limits).
        weekly_remaining = None
        acct = hashlib.sha256((os.environ.get("CLAUDE_CONFIG_DIR")
                               or str(Path.home() / ".claude")).encode()).hexdigest()[:8]
        qfile = base / f"quota-{acct}.json"
        if not qfile.is_file():
            qfile = base / "quota.json"
        if qfile.is_file():
            try:
                used = json.loads(qfile.read_text()).get("weekly_used_pct")
                if used is not None:
                    weekly_remaining = 100.0 - float(used)
            except (json.JSONDecodeError, OSError, TypeError, ValueError):
                weekly_remaining = None
        if weekly_remaining is None:
            # Interop claude-hud: chi usa claude-hud come statusline non fa mai
            # girare la nostra (un solo slot statusLine) → il ponte quota resta
            # vuoto. claude-hud però può scrivere lo stesso dato in uno snapshot
            # locale (display.externalUsageWritePath): leggilo come fallback,
            # solo se fresco (<10 min — dato stantio peggio di nessun dato).
            try:
                cfgdir = Path(os.environ.get("CLAUDE_CONFIG_DIR")
                              or (Path.home() / ".claude"))
                hcfg = cfgdir / "plugins" / "claude-hud" / "config.json"
                hp = (json.loads(hcfg.read_text()).get("display", {})
                      .get("externalUsageWritePath")) if hcfg.is_file() else None
                if hp and Path(hp).is_file():
                    snap = json.loads(Path(hp).read_text())
                    from datetime import datetime, timezone
                    t = datetime.fromisoformat(
                        str(snap.get("updated_at", "")).replace("Z", "+00:00"))
                    sd = (snap.get("seven_day") or {}).get("used_percentage")
                    if sd is not None and \
                            (datetime.now(timezone.utc) - t).total_seconds() < 600:
                        weekly_remaining = 100.0 - float(sd)
            except Exception:
                weekly_remaining = None

        scarce = weekly_remaining is not None and weekly_remaining < floor
        # A quota scarsa la soglia scende al 30% del ceiling: anche un task medio
        # merita conferma quando resta poco limite.
        eff_ceiling = ceiling * 0.3 if scarce else ceiling
        if exp <= eff_ceiling:
            return None

        def dot(n):  # separatore migliaia "." solo sui numeri, non sul testo
            return f"{n:,.0f}".replace(",", ".")
        q = (f" Quota weekly residua ~{weekly_remaining:.0f}%."
             if weekly_remaining is not None else "")
        return (
            f"⚠ FABLE-DIRECTOR cost checkpoint — this delegation declares "
            f"~{dot(exp)} expected output tokens (threshold {dot(eff_ceiling)}"
            f"{', lowered because quota is scarce' if scarce else ''}).{q}\n"
            "Your call, based on your rate limits. Before proceeding the top "
            "model should have shown you: the estimate, why this cost is "
            "needed, and the alternatives (split the task / cheap executor + "
            "verify / defer to reset).\n"
            "To avoid being asked again on this same task: reopen the budget "
            "with --cost-ack after your ok."
        )
    except Exception:
        return None


QUOTA_GUARD_CEILING = 90.0   # five_hour_used_pct oltre cui un nuovo Workflow è negato
QUOTA_SNAPSHOT_MAX_AGE_S = 600  # snapshot quota più vecchio → nessun check


FAILOVER_WINDOW_PCT = 80.0


def external_failover(data, budget):
    """C1.4 (1.39): a quota scarsa (finestra 5h ≥ FAILOVER_WINDOW_PCT, o ritmo
    settimanale sotto pressione dove le 5 ore non ci sono) il
    gate non si limita a negare/lasciare passare: PROPONE la rotta esterna
    pronta da eseguire, solo per budget eleggibili — tipo dichiarato, effort
    non alto (asse 2 resta su Claude), data_class non restricted, rotta
    agent/workflow/external — e solo se un provider gratuito ha credito oggi.
    Propone, non esegue: il passaggio passa da budget-amend --route external
    (reversal nel decision record). Ritorna il testo o None."""
    try:
        if data.get("tool_name") not in ("Agent", "Workflow"):
            return None
        if not isinstance(budget, dict) or not budget.get("type"):
            return None
        if budget.get("effort") in ("high", "xhigh", "max"):
            return None
        if budget.get("data_class") == "restricted":
            return None
        if budget.get("route") not in (None, "agent", "workflow", "external"):
            return None
        base = Path.home() / ".claude" / "fable-director"
        acct = hashlib.sha256((os.environ.get("CLAUDE_CONFIG_DIR")
                               or str(Path.home() / ".claude")).encode()).hexdigest()[:8]
        qfile = base / f"quota-{acct}.json"
        if not qfile.is_file():
            qfile = base / "quota.json"
        pace = quota_pace.state()
        if pace and not pace["blind"]:
            if not pace["pressed"]:
                return None
            head = (f"FD ⇄ weekly pace: {pace['burn']:.1f}%/h, week at {pace['weekly']:.0f}%")
            reason = f"weekly pace {pace['burn']:.1f}%/h"
        else:
            if not qfile.is_file() or time.time() - qfile.stat().st_mtime > QUOTA_SNAPSHOT_MAX_AGE_S:
                return None
            used = quota_pace.five_hour_used(json.loads(qfile.read_text()))
            if used is None or float(used) < FAILOVER_WINDOW_PCT:
                return None
            head = f"FD ⇄ five-hour window at {float(used):.0f}%"
            reason = f"quota {float(used):.0f}%"
        cfile = base / "cross-family.json"
        if not cfile.is_file():
            return None
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "external_exec", Path(__file__).with_name("external-exec.py"))
        ext = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ext)
        cfg = json.loads(cfile.read_text())
        prov = ext.best_free_provider(cfg)
        if not prov:
            return None
        ee = Path(__file__).with_name("external-exec.py")
        tel = Path(__file__).with_name("fd-telemetry.py")
        return (f"{head} — this task "
                f"('{budget.get('type')}', effort {budget.get('effort') or 'n/d'}, "
                f"data-class {budget.get('data_class') or 'n/d'}) is eligible for the "
                f"external free route; '{prov}' has credit today. Ready to run per item:\n"
                f"  {pycmd(ee)} --provider {prov} --spec-file SPEC.md --schema-json "
                f"--effort low --type {budget.get('type')} --out OUT.json\n"
                f"and record the switch: {pycmd(tel)} budget-amend --route external "
                f"--reason \"{reason}\". Quality-sensitive items stay on Claude.")
    except Exception:
        return None


def priority_guard(data):
    """D.3.4 (1.39): broker di quota tra sessioni. Se un'ALTRA sessione dello
    stesso account ha aperto un budget `--priority incident` (flag vivo, con
    scadenza) e la finestra 5h e' sopra PRIORITY_WINDOW_PCT, i NUOVI fan-out
    di questa sessione (Agent/Workflow) vengono negati con il nome del task
    che ha la precedenza. I turni singoli restano liberi; il resume passa.
    Snapshot quota assente/stantio → fail-open."""
    try:
        if data.get("tool_name") not in ("Agent", "Workflow"):
            return None
        if (data.get("tool_input") or {}).get("resumeFromRunId"):
            return None
        mod = _fdt_mod()
        if not mod or not hasattr(mod, "priority_active"):
            return None
        pr = mod.priority_active(session_id=data.get("session_id"))
        if not pr:
            return None
        base = Path.home() / ".claude" / "fable-director"
        acct = hashlib.sha256((os.environ.get("CLAUDE_CONFIG_DIR")
                               or str(Path.home() / ".claude")).encode()).hexdigest()[:8]
        qfile = base / f"quota-{acct}.json"
        if not qfile.is_file():
            qfile = base / "quota.json"
        pace = quota_pace.state()
        if pace and not pace["blind"]:
            if not pace["pressed"]:
                return None
            where = f"the weekly pace is under pressure ({pace['burn']:.1f}%/h, week at {pace['weekly']:.0f}%)"
        else:
            if not qfile.is_file() or time.time() - qfile.stat().st_mtime > QUOTA_SNAPSHOT_MAX_AGE_S:
                return None
            used = quota_pace.five_hour_used(json.loads(qfile.read_text()))
            if used is None or float(used) < mod.PRIORITY_WINDOW_PCT:
                return None
            where = f"the five-hour window is at {float(used):.0f}%"
        return (f"✕ FABLE-DIRECTOR priority — another session on this account is "
                f"handling an incident ('{pr.get('task')}', since {str(pr.get('since'))[11:16]} UTC) "
                f"and {where}. New fan-outs "
                f"here wait; single turns are free. The hold expires by itself "
                f"(2 h) or when that budget closes.")
    except Exception:
        return None


_FDT_MOD = None


def _fdt_mod():
    global _FDT_MOD
    if _FDT_MOD is None:
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location(
                "fd_telemetry", Path(__file__).with_name("fd-telemetry.py"))
            m = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(m)
            _FDT_MOD = m
        except Exception:
            _FDT_MOD = False
    return _FDT_MOD or None


def quota_guard(data):
    """Fan-out a finestra 5h quasi esausta = run che muore a metà volo: token
    bruciati, zero deliverable — e il limite colpisce la fase più a valle
    (verify/sintesi), la più preziosa (misurato 2026-07-20: 594k token,
    0/7 agenti completati). Deny deterministico dei NUOVI Workflow quando
    five_hour_used_pct supera la soglia (default 90, override
    five_hour_pct_ceiling in cost-checkpoint.json). Il resume
    (resumeFromRunId) passa sempre: rigioca dalla cache, è il modo giusto di
    chiudere dopo il reset. Snapshot quota stantio (>10 min) o assente →
    nessun check: fail-open, un deny su dati vecchi è peggio di nessun deny.
    Ritorna il reason del deny o None."""
    try:
        if data.get("tool_name") != "Workflow":
            return None
        if (data.get("tool_input") or {}).get("resumeFromRunId"):
            return None
        pace = quota_pace.state()
        if pace and not pace["blind"]:
            return pace_guard(pace)
        base = Path.home() / ".claude" / "fable-director"
        ceiling = QUOTA_GUARD_CEILING
        cfile = base / "cost-checkpoint.json"
        if cfile.is_file():
            try:
                ceiling = float(json.loads(cfile.read_text())
                                .get("five_hour_pct_ceiling", ceiling))
            except (json.JSONDecodeError, OSError, TypeError, ValueError):
                pass
        acct = hashlib.sha256((os.environ.get("CLAUDE_CONFIG_DIR")
                               or str(Path.home() / ".claude")).encode()).hexdigest()[:8]
        qfile = base / f"quota-{acct}.json"
        if not qfile.is_file():
            qfile = base / "quota.json"
        if not qfile.is_file():
            return None
        if time.time() - qfile.stat().st_mtime > QUOTA_SNAPSHOT_MAX_AGE_S:
            return None
        used = quota_pace.five_hour_used(json.loads(qfile.read_text()))
        if used is None or float(used) < ceiling:
            return None
        return (
            f"✕ FABLE-DIRECTOR quota guard — five-hour window at "
            f"{float(used):.0f}% used (ceiling {ceiling:.0f}%): a NEW "
            f"workflow now risks dying mid-flight at the session limit — "
            f"tokens burned, zero deliverable, and the limit hits the most "
            f"valuable downstream phase (verify/synthesis) first.\n"
            f"Options: (a) inline work and closures only until the window "
            f"resets; (b) size the workflow to finish BEFORE the wall; "
            f"(c) resume a previous run — resumeFromRunId is always allowed; "
            f"(d) `/low-priority` — continue now at lower priority on the "
            f"weekly limit: requests wait for capacity instead of dying at "
            f"the wall (slower, not stopped). Never another account."
        )
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Economia dei Workflow (1.40): finestra 5h, igiene del resume, lint dello
# script, thread di lancio. Misure 2026-09-03 (run wf_4798f715, 4 ondate, 49
# agenti, 10,4M eq di agenti + 8,4M eq di main): 15 agenti morti al muro con
# usage zero e ri-pagati dopo il reset, 3 lettori ri-eseguiti per prompt
# diverso al resume, thread di lancio da 600-860k ri-cachato 3 volte. Tutto
# deterministico su file locali; deny solo dove lo spreco e' certo.
# ---------------------------------------------------------------------------
WF_FIT_WARN_RATIO = 1.0      # stima ≥ residuo finestra → avviso
WF_FIT_DENY_RATIO = 2.0      # stima ≥ 2× residuo → deny (nuovo run; resume mai)
WF_LEAN_CTX_TOKENS = 200_000 # contesto del thread oltre cui il lancio e' "pesante"
SNAPSHOT_MAX_AGE_S = 600
WF_RECORDS = Path.home() / ".claude" / "fable-director" / "workflows"
WF_RECORD_TTL_S = 30 * 86400


def _acct_hash():
    return hashlib.sha256((os.environ.get("CLAUDE_CONFIG_DIR")
                           or str(Path.home() / ".claude")).encode()).hexdigest()[:8]


def _read_json(path, max_age=None):
    try:
        pth = Path(path)
        if not pth.is_file():
            return None
        if max_age is not None and time.time() - pth.stat().st_mtime > max_age:
            return None
        return json.loads(pth.read_text())
    except (OSError, ValueError):
        return None


def quota_snapshot():
    """Quota vista dallo statusline (file per-account, fresco ≤10 min)."""
    base = Path.home() / ".claude" / "fable-director"
    q = _read_json(base / f"quota-{_acct_hash()}.json", SNAPSHOT_MAX_AGE_S)
    if q is None:
        q = _read_json(base / "quota.json", SNAPSHOT_MAX_AGE_S)
    return q if isinstance(q, dict) else {}


def session_snapshot(data):
    """sessions/<sid>.json scritto dallo statusline: contesto, modello, effort."""
    sid = str(data.get("session_id") or "")
    if not sid:
        return {}
    snap = _read_json(Path.home() / ".claude" / "fable-director" / "sessions"
                      / (sid.replace("/", "-") + ".json"), SNAPSHOT_MAX_AGE_S)
    return snap if isinstance(snap, dict) else {}


def session_dir(data):
    t = data.get("transcript_path")
    if not t:
        return None
    pth = Path(str(t))
    return pth.with_suffix("") if pth.suffix == ".jsonl" else pth


def script_text(ti):
    """Testo dello script: inline (`script`) o dal file (`scriptPath`)."""
    s = ti.get("script")
    if isinstance(s, str) and s.strip():
        return s
    sp = ti.get("scriptPath")
    if sp:
        try:
            pth = Path(str(sp))
            if pth.is_file() and pth.stat().st_size <= 2_000_000:
                return pth.read_text(errors="replace")
        except OSError:
            pass
    return ""


def local_hhmm(epoch):
    try:
        return time.strftime("%H:%M", time.localtime(int(float(epoch))))
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def fmt_eq(n):
    n = float(n)
    if n >= 1e6:
        return (f"{n / 1e6:.1f}M").replace(".0M", "M")
    return f"{n / 1e3:.0f}k"


def wf_calibration():
    m = _fdt_mod()
    try:
        if m and hasattr(m, "workflow_calibration"):
            return m.workflow_calibration()
    except Exception:
        pass
    return {"agent_eq": 330_000.0, "agent_src": "default",
            "window_eq": 3_500_000.0, "window_src": "default",
            "weekly_eq": 3_500_000.0 / 0.245, "weekly_src": "default",
            "n_agents": 0, "n_pairs": 0}


def _journal_done(data, run_id):
    """Agenti gia' conclusi di un run (righe di journal.jsonl); 0 se assente."""
    try:
        sdir = session_dir(data)
        if not sdir:
            return 0
        j = sdir / "subagents" / "workflows" / str(run_id) / "journal.jsonl"
        if not j.is_file():
            return 0
        return sum(1 for ln in j.read_text(errors="replace").splitlines() if ln.strip())
    except OSError:
        return 0


def sonnet_usd_note(model):
    """La misura sonnet-vs-top del 2026-09-01 (fd-executor, n=3) e' stata fatta
    contro claude-fable-5-1: il messaggio nomina quell'id e, se la sessione
    gira su un altro modello, dice che li' non e' misurata — mai «top model =
    Fable» implicito (Claude Opus 5.5 costa meno di Fable su ogni componente)."""
    m = str(model or "")
    note = "measured 2026-09-01 on fd-executor vs claude-fable-5-1: same eq, 5.5× the USD"
    if m and not m.startswith("claude-fable-5-1"):
        note += f"; not measured on {m}"
    return note


def workflow_fit(data, budget):
    """Il fan-out dichiarato (--agents) entra nel residuo della finestra 5h?
    stima = max(N × eq mediano per agente, eq dichiarato nel budget); residuo
    = (100 − usato%) × finestra in eq (taratura: fd-telemetry
    workflow_calibration). Ritorna (deny_reason, warn_line): deny solo per un
    run NUOVO oltre 2× il residuo — un'ondata che muore al muro si paga per
    intero e si ripaga dopo il reset; il resume passa sempre (avviso al piu').
    Snapshot quota assente/stantio o --agents non dichiarato → silenzio."""
    try:
        if data.get("tool_name") != "Workflow":
            return None, None
        ti = data.get("tool_input") or {}
        pace = quota_pace.state()
        if pace and not pace["blind"]:
            return pace_fit(data, budget, pace)
        q = quota_snapshot()
        used = quota_pace.five_hour_used(q)
        if used is None:
            return None, None
        n = (budget or {}).get("agents")
        if not n:
            return None, None
        n = int(n)
        run_id = ti.get("resumeFromRunId")
        if run_id:
            n = max(n - _journal_done(data, run_id), 0)
            if n == 0:
                return None, None
        cal = wf_calibration()
        per = float(cal["agent_eq"]) or 330_000.0
        exp_out = int((budget or {}).get("expected_output_tokens") or 0)
        exp_in = int((budget or {}).get("expected_input_tokens") or 0)
        declared_eq = 0.0 if run_id else exp_out * 5.0 + exp_in * 1.25
        est = max(n * per, declared_eq)
        remaining_pct = max(100.0 - float(used), 0.0)
        remaining = remaining_pct / 100.0 * float(cal["window_eq"])
        if remaining <= 0:
            return None, None  # ≥100%: e' il quota_guard a parlare
        ratio = est / remaining
        if ratio < WF_FIT_WARN_RATIO:
            return None, None
        fit = int(remaining // per)
        reset = local_hhmm(q.get("five_hour_resets_at"))
        reset_s = f" at {reset}" if reset else ""
        head = (f"{'resume: ' if run_id else ''}{n} agents{' still to run' if run_id else ''} "
                f"× ~{fmt_eq(per)} eq ≈ {fmt_eq(est)} eq against {remaining_pct:.0f}% of the "
                f"five-hour window left ≈ {fmt_eq(remaining)} eq ({ratio:.1f}×)")
        opts = (f"(a) chunk: at most {fit} agents fit now — run those, resume the rest after "
                f"the reset{reset_s} (resumeFromRunId, identical args, unchanged script prefix); "
                f"(b) reading/fetching/extracting stages on `model: 'sonnet'` "
                f"({sonnet_usd_note(session_snapshot(data).get('model'))}); "
                f"(c) wait for the reset{reset_s}.")
        srcs = (f"agent eq {cal['agent_src']}; window eq {cal['window_src']}; override in "
                f"cost-checkpoint.json (workflow_agent_eq, five_hour_window_eq)")
        if ratio >= WF_FIT_DENY_RATIO and not run_id:
            return (f"✕ FABLE-DIRECTOR window fit — this workflow cannot finish in the current "
                    f"five-hour window: {head}. A wave that dies at the wall is paid in full and "
                    f"paid again after the reset (measured 2026-09-03: 15 agents lost, ~5.6M eq "
                    f"re-run).\nOptions: {opts}\nSources: {srcs}."), None
        return None, (f"FD ⚠ window fit tight — {head}: the last agents risk the wall. "
                      f"Options: {opts} Sources: {srcs}. Delegation allowed.")
    except Exception:
        return None, None


def _weekly_reset_text(pace):
    return time.strftime("%d/%m %H:%M", time.localtime(pace["resets_at"]))


def pace_guard(pace):
    """Quota guard senza finestra di 5 ore: nega il Workflow nuovo quando il
    residuo di oggi non regge neanche un agente. Il resume passa sempre."""
    cal = wf_calibration()
    per = float(cal["agent_eq"]) or 330_000.0
    remaining = pace["residue"] / 100.0 * float(cal["weekly_eq"])
    if remaining >= per:
        return None
    return (f"✕ FABLE-DIRECTOR weekly pace — {pace['remaining']:.0f}% of the week left over "
            f"{pace['days']:.1f} days = {pace['residue']:.1f}%/day ≈ {fmt_eq(remaining)} eq: not "
            f"enough for one agent (~{fmt_eq(per)} eq). On this account the weekly limit is the "
            f"only wall, and it stays up until {_weekly_reset_text(pace)}.\n"
            f"Options: (a) inline work and closures only until the reset; (b) resume a previous "
            f"run — resumeFromRunId is always allowed; (c) tell the user, never another account.")


def pace_fit(data, budget, pace):
    """Il fan-out dichiarato entra nel residuo di oggi? Stessa stima del window
    fit; il deny scatta appena la stima supera il residuo, non a 2×: qui nessun
    muro ferma il run a meta', e una stima oltre il ritmo si paga sui giorni dopo.
    Il resume passa sempre, con un avviso."""
    ti = data.get("tool_input") or {}
    cal = wf_calibration()
    per = float(cal["agent_eq"]) or 330_000.0
    run_id = ti.get("resumeFromRunId")
    n = int((budget or {}).get("agents") or 0)
    if run_id:
        n = max(n - _journal_done(data, run_id), 0)
    exp_out = int((budget or {}).get("expected_output_tokens") or 0)
    exp_in = int((budget or {}).get("expected_input_tokens") or 0)
    est = max(n * per, 0.0 if run_id else exp_out * 5.0 + exp_in * 1.25)
    remaining = pace["residue"] / 100.0 * float(cal["weekly_eq"])
    if est <= remaining or est <= 0:
        return None, None
    ratio = est / remaining if remaining > 0 else float("inf")
    head = (f"{'resume: ' if run_id else ''}{n} agents × ~{fmt_eq(per)} eq ≈ {fmt_eq(est)} eq "
            f"against {pace['remaining']:.0f}% of the week left over {pace['days']:.1f} days = "
            f"{pace['residue']:.1f}%/day ≈ {fmt_eq(remaining)} eq ({ratio:.1f}×)")
    srcs = (f"agent eq {cal['agent_src']}; weekly eq {cal['weekly_src']}; override in "
            f"cost-checkpoint.json (workflow_agent_eq, weekly_eq)")
    if run_id:
        return None, f"FD ⚠ weekly pace — {head}. Resume allowed. Sources: {srcs}."
    fit = int(remaining // per)
    return (f"✕ FABLE-DIRECTOR weekly pace — this workflow is over today's share of the weekly "
            f"limit: {head}. No shorter window stops a run on this account: what it burns today "
            f"comes off the coming days.\nOptions: (a) chunk: at most {fit} agents now, resume "
            f"the rest tomorrow (resumeFromRunId, identical args, unchanged script prefix); "
            f"(b) reading/fetching/extracting stages on `model: 'sonnet'` "
            f"({sonnet_usd_note(session_snapshot(data).get('model'))}); (c) wait for the weekly "
            f"reset ({_weekly_reset_text(pace)}).\nSources: {srcs}."), None


def pace_notice(data):
    """Avviso per ogni delega sugli account senza 5 ore: consumo orario sopra
    soglia (quota_pace.BURN_CEILING_PCT_H, il perche' sta li'), o nessun dato."""
    try:
        if data.get("tool_name") not in ("Agent", "Workflow"):
            return None
        pace = quota_pace.state()
        if not pace:
            return None
        if pace["blind"]:
            return ("FD ⚠ no live quota data for this account (no five-hour window, no weekly "
                    "figure with a future reset): fan-outs are not being sized.")
        if not pace["over"]:
            return None
        hours = pace["remaining"] / pace["burn"]
        return (f"FD ⚠ weekly pace — burning {pace['burn']:.1f}%/h in the last hour, ceiling "
                f"{pace['ceiling']:.0f}%/h: at this speed the {pace['remaining']:.0f}% left lasts "
                f"{hours:.0f} h, reset in {pace['days']:.1f} days. A runaway run is the likely "
                f"cause, and no shorter window will stop it. Delegation allowed.")
    except Exception:
        return None


def _first_diff_line(a, b):
    la, lb = a.splitlines(), b.splitlines()
    for i, (x, y) in enumerate(zip(la, lb), 1):
        if x != y:
            return i
    return min(len(la), len(lb)) + 1


def record_workflow_launch(data):
    """PostToolUse Workflow: persiste per runId lo script e gli args con cui
    il run e' PARTITO (o ripreso: l'ultimo lancio e' la verita' della cache).
    Serve a resume_hygiene: il resume rigioca dalla cache solo il prefisso
    di chiamate agent() con prompt identico — args in forma diversa o script
    modificato prima della prima chiamata = tutto ri-eseguito."""
    try:
        if data.get("tool_name") != "Workflow":
            return
        ti = data.get("tool_input") or {}
        resp = data.get("tool_response")
        run_id = None
        if isinstance(resp, dict) and resp.get("runId"):
            run_id = str(resp["runId"])
        else:
            blob = resp if isinstance(resp, str) else json.dumps(resp, ensure_ascii=False)
            m = re.search(r"\b(wf_[A-Za-z0-9-]{6,})\b", blob or "")
            run_id = m.group(1) if m else None
        if not run_id:
            return
        rec = {"run_id": run_id,
               "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
               "session_id": data.get("session_id"), "cwd": data.get("cwd"),
               "scriptPath": ti.get("scriptPath")
               or (resp.get("scriptPath") if isinstance(resp, dict) else None),
               "args": ti.get("args") if "args" in ti else None,
               "resumed": bool(ti.get("resumeFromRunId")),
               "script": script_text(ti)[:600_000]}
        WF_RECORDS.mkdir(parents=True, exist_ok=True)
        out = WF_RECORDS / f"{run_id}.json"
        tmp = out.with_name(f"{out.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(rec, ensure_ascii=False))
        os.replace(tmp, out)
        now = time.time()
        for old in WF_RECORDS.glob("wf_*.json"):
            try:
                if now - old.stat().st_mtime > WF_RECORD_TTL_S:
                    old.unlink()
            except OSError:
                pass
    except Exception:
        return


def resume_hygiene(data):
    """Resume con args diversi o script cambiato = cache di ripresa persa
    (prefisso). Confronta con il record del lancio; avviso, mai deny (una
    modifica puo' essere voluta). Ritorna la riga o None."""
    try:
        if data.get("tool_name") != "Workflow":
            return None
        ti = data.get("tool_input") or {}
        run_id = ti.get("resumeFromRunId")
        if not run_id:
            return None
        rec = _read_json(WF_RECORDS / f"{run_id}.json")
        if not isinstance(rec, dict):
            return None
        bits = []
        cur_args = ti.get("args") if "args" in ti else None
        old_args = rec.get("args")
        if (json.dumps(cur_args, sort_keys=True, ensure_ascii=False)
                != json.dumps(old_args, sort_keys=True, ensure_ascii=False)):
            bits.append(f"args differ from the last launch of {run_id} "
                        f"({json.dumps(old_args, ensure_ascii=False)} then, "
                        f"{json.dumps(cur_args, ensure_ascii=False)} now): every agent whose "
                        f"prompt depends on args re-runs — pass args exactly as before")
        old_script = rec.get("script") or ""
        cur_script = script_text(ti) if (ti.get("script") or ti.get("scriptPath")) else ""
        if old_script and cur_script and old_script != cur_script:
            ln = _first_diff_line(old_script, cur_script)
            bits.append(f"script changed since the last launch (first difference at line {ln}): "
                        f"cached results replay only for the agent() calls BEFORE the first "
                        f"changed one — everything from it onward runs again")
        if not bits:
            return None
        return "FD ⚠ resume hygiene — " + "; ".join(bits) + ". Delegation allowed."
    except Exception:
        return None


WF_LONG_AGENTS = 10   # fan-out dichiarato (--agents) da cui un Workflow e' "lungo"


def _is_top_model(m):
    m = str(m or "").strip().lower()
    return m.startswith(("claude-fable", "claude-opus", "claude-mythos")) \
        or m.split("[")[0] in ("fable", "opus", "best", "mythos")


def workflow_lint(data, budget=None):
    """Lint deterministico dello script al lancio: agent() senza model: su
    sessione top-tier, effort max diffuso, PDF letti dagli agenti, args
    come stringa JSON. Solo avviso con il costo misurato accanto."""
    try:
        if data.get("tool_name") != "Workflow":
            return None
        ti = data.get("tool_input") or {}
        if ti.get("resumeFromRunId"):
            return None
        bits = []
        args = ti.get("args")
        if isinstance(args, str) and args.strip()[:1] in ("{", "["):
            bits.append("args passed as a JSON string: the script receives a string "
                        "(`args.data` is undefined) and a resume launched with the object "
                        "re-runs every agent whose prompt depends on args — pass the object")
        text = script_text(ti)
        if text:
            n_calls = len(re.findall(r"\bagent\s*\(", text))
            n_model = len(re.findall(r"\bmodel\s*:", text))
            n_max = len(re.findall(r"\beffort\s*:\s*['\"](?:max|xhigh)['\"]", text))
            # Match only from a token start: unanchored, every position of a long
            # run of path characters rescanned the whole run (O(n²): a 32 KB
            # comment took 5 s, a 400 KB script kept the gate busy for minutes).
            pdfs = (sorted(set(m.lower() for m in re.findall(r"(?<![\w./\\-])[\w./\\-]+\.pdf\b", text, re.I)))
                    if ".pdf" in text.lower() else [])
            model = str(session_snapshot(data).get("model") or "")
            top = model.startswith(("claude-fable", "claude-opus", "claude-mythos"))
            # Claude Code 2.1.296: con CLAUDE_CODE_WORKFLOW_SUBAGENT_MODEL ogni agente
            # del Workflow gira su quel modello e il `model:` di agent() e' ignorato
            # (verificato nel binario 2.1.301: «Workflow agent model … ignored»).
            forced = os.environ.get("CLAUDE_CODE_WORKFLOW_SUBAGENT_MODEL", "").strip()
            if n_calls and forced:
                if _is_top_model(forced):
                    bits.append(f"CLAUDE_CODE_WORKFLOW_SUBAGENT_MODEL={forced}: every workflow agent "
                                f"runs on {forced} and `model:` in agent() is ignored — the reading, "
                                f"fetching and extracting stages pay top-model rates too; point it "
                                f"at sonnet or unset it")
            elif n_calls and n_calls > n_model and (top or not model):
                inh = f"the session model ({model})" if model else "the session model"
                n_ag = int((budget or {}).get("agents") or 0)
                tip = (f"; for a fan-out of {n_ag} agents, `CLAUDE_CODE_WORKFLOW_SUBAGENT_MODEL=sonnet` "
                       f"in the environment (Claude Code 2.1.296+) puts every workflow agent on "
                       f"one model — it overrides `model:` in agent(), judgment stages included"
                       if n_ag >= WF_LONG_AGENTS else "")
                bits.append(f"{n_calls} agent() calls, {n_calls - n_model} without `model:` inherit "
                            f"{inh}: stages that read, fetch or extract (axis 3-5) belong on "
                            f"`model: 'sonnet'` ({sonnet_usd_note(model)}); keep the top "
                            f"model for the judgment stages{tip}")
            if n_max >= 2:
                bits.append(f"effort max/xhigh on {n_max} agent() calls: measured 2026-09-03, judges "
                            f"at max produced 33-68k output tokens each — 40-60% of their cost at "
                            f"the 5× output multiplier; 'high' for panels, 'max' for the one synthesis")
            if pdfs:
                have = [t for t in ("ocrmypdf", "pdftotext") if shutil.which(t)]
                tool = f"`{have[0]}`" if have else "pdftotext/ocrmypdf"
                bits.append(f"{len(pdfs)} .pdf path(s) in the script: a scanned PDF read by an agent "
                            f"costs ~1.5k tokens per page as images, PER agent (measured: 49 page "
                            f"images ≈ 75k tokens in one judge) — convert once with {tool} (zero "
                            f"model tokens) and point the prompts at the .txt")
        if not bits:
            return None
        return "FD ⚠ workflow lint — " + "; ".join(bits) + ". Delegation allowed."
    except Exception:
        return None


def lean_thread(data):
    """Lancio o resume da un thread con contesto grande: ogni ripresa dopo il
    muro (>1h) ri-cachea tutto il contesto, oppure (Claude Code >= 2.1.299, sopra
    200k) lo trova gia' riassunto dalla compattazione a sessione ferma. Avviso
    con il costo in agenti."""
    try:
        if data.get("tool_name") != "Workflow":
            return None
        snap = session_snapshot(data)
        ctx = int(snap.get("ctx_tokens") or 0)
        if ctx < WF_LEAN_CTX_TOKENS:
            return None
        cal = wf_calibration()
        # Le scritture in cache del thread principale durano un'ora: 2× l'input
        # (EQ_MULT["cache_create_1h"] in fd-telemetry.py), non 1,25×.
        recache = ctx * 2.0
        n_ag = recache / (float(cal["agent_eq"]) or 330_000.0)
        return (f"FD ⚠ heavy launcher — this session's context is {fmt_eq(ctx)} tokens: every "
                f"resume after the wall (>1h idle) re-caches it, ~{fmt_eq(recache)} eq ≈ {n_ag:.0f} "
                f"Workflow agents each time (measured 2026-09-03: 3 resumes ≈ 1.8M tokens "
                f"re-cached, a whole wave of judges). Since Claude Code 2.1.299 a context over "
                f"200k left idle ~54 min is compacted instead: a cheaper resume, but the summary "
                f"drops the detail the judgment stages need (`\"idleCompaction\": false` in "
                f"settings.json, or from 2.1.302 the \"Idle compaction\" row in /config, keeps it whole, CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS moves the "
                f"threshold). Long workflows belong to a fresh session with a 2k distillate "
                f"(`budget-open --route bg-session`, or the nuova-sessione skill); close this one "
                f"at a verified boundary. Delegation allowed.")
    except Exception:
        return None


_RSV_MOD = None


def _reserve_mod():
    """budget-reserve.py caricato una volta per processo; None su errore
    (la riserva degrada in silenzio, il gate resta quello di prima)."""
    global _RSV_MOD
    if _RSV_MOD is None:
        try:
            spec = importlib.util.spec_from_file_location(
                "budget_reserve", Path(__file__).with_name("budget-reserve.py"))
            m = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(m)
            _RSV_MOD = m
        except Exception:
            _RSV_MOD = False
    return _RSV_MOD or None


def reservation(data, budget, bfile):
    """(1.60) Riserva: impegna la quota di questa delega nel budget aperto
    PRIMA che parta — N agenti nello stesso messaggio spendono tutti prima che
    lo Stop hook possa contarli, e con i soli contatori a consuntivo un
    fan-out concorrente sfora il tetto senza che nessun controllo scatti.
    Impegnato = consuntivo saldato + max(consumo nuovo, riserva aperta) +
    questa delega: ≥3× la stima → deny (regola `reservation`, lo stesso tetto
    del blocco 3× dello Stop hook); ≥2× → avviso una volta per giro. Lo Stop
    hook salda a fine turno (budget-reserve.settle). Ritorna (deny_reason,
    warn_line). Fail-open: qualunque errore → (None, None)."""
    try:
        mod = _reserve_mod()
        if not mod:
            return None, None
        tool = data.get("tool_name")
        ti = data.get("tool_input") or {}
        n_done, script = 0, ""
        if tool == "Workflow":
            run_id = ti.get("resumeFromRunId")
            if run_id:
                n_done = _journal_done(data, run_id)
            script = script_text(ti)
        n = mod.fanout(budget, tool, n_done, script)
        entry_id = data.get("tool_use_id") or f"{int(time.time() * 1000)}-{os.getpid()}"
        view = mod.reserve(bfile, entry_id, tool, n,
                           n_inflight=mod.inflight_count(data.get("session_id")))
        if not view:
            return None, None
        if view.get("decision") == "deny":
            return mod.deny_text(view), None
        return None, (mod.warn_text(view) if view.get("warn") else None)
    except Exception:
        return None, None


def log_gate_deny(data, kind, budget=None):
    global _LAST_RULE
    _LAST_RULE = kind
    """Evento telemetria `gate_deny`: senza, l'analisi post-hoc non distingue
    "mai tentata delega" da "delega negata e ripiegata inline" (emerso dal
    benchmark shape 04). Scrittura sqlite diretta via log_gate_event
    (fd-telemetry.py sarebbe importabile via importlib, come fa cross-verify.py,
    ma il gate resta autonomo: hot path PreToolUse, zero dipendenze da caricare
    — lo schema events va tenuto allineato a open_db() in fd-telemetry.py).
    Best-effort: un errore qui non deve mai impedire il deny."""
    try:
        ti = data.get("tool_input") or {}
        payload = {
            "kind": kind,  # no_budget | stale_budget | flagged | quota_guard | verify_* | reservation | executor_model
            "tool": data.get("tool_name"),
            "subagent_type": ti.get("subagent_type"),
            "model": ti.get("model") or "inherit",
        }
        if isinstance(budget, dict):
            payload["task"] = budget.get("task")
            payload["effort"] = budget.get("effort")
        log_gate_event(data, "gate_deny", payload)
    except Exception:
        pass


def log_gate_event(data, event, payload):
    """Canale unico degli eventi del gate (`gate_deny`, `nested_spawn`,
    `effort_mismatch`), con retry+backoff: sotto contesa vera — un fan-out in
    cui molti hook scrivono nello stesso istante — il solo busy_timeout scade e
    l'evento sparisce in silenzio. È la perdita già misurata sulla telemetria
    (113/800 eventi con 8 writer, stress test 2026-07-11): lì risolta col retry,
    qui era rimasta scoperta perché il gate scrive su sqlite per conto suo (hot
    path PreToolUse, zero dipendenze da caricare). Schema allineato a open_db()
    in fd-telemetry.py. Best-effort: esauriti i tentativi si rinuncia in
    silenzio, un errore qui non deve mai impedire il deny."""
    import random
    import time
    row = (datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           data.get("session_id"), str(data.get("cwd") or os.getcwd()),
           str(event), json.dumps(payload, ensure_ascii=False))
    for attempt in range(6):
        con = None
        try:
            base = Path.home() / ".claude" / "fable-director"
            base.mkdir(parents=True, exist_ok=True)
            con = sqlite3.connect(base / "telemetry.db", timeout=1.0)
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA busy_timeout=1000")
            con.execute("CREATE TABLE IF NOT EXISTS events("
                        "id INTEGER PRIMARY KEY, ts TEXT NOT NULL, session_id TEXT, "
                        "cwd TEXT, event TEXT NOT NULL, payload TEXT)")
            con.execute(
                "INSERT INTO events(ts, session_id, cwd, event, payload) "
                "VALUES(?,?,?,?,?)", row)
            con.commit()
            return
        except Exception:
            time.sleep(0.05 * (2 ** attempt) * (0.5 + random.random()))
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass


def record_delegation(data):
    """Registro deleghe di sessione per il segmento [DLG] dello statusline:
    conteggio per modello DICHIARATO ('inherit' = modello di sessione).
    Registra alla richiesta (pre): se l'utente nega la permission dopo,
    sovrastima di 1 — accettabile per un indicatore live. Best-effort:
    mai bloccare il gate. Il file muore a SessionEnd (reap in telemetria)."""
    try:
        # sid entra nel path: allowlist stretta o skip — mai normalizzare
        # (collisioni), mai fidarsi di input esterno nei path (review 2026-07-10)
        sid = str(data.get("session_id") or "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", sid):
            return
        model = (data.get("tool_input") or {}).get("model") or "inherit"
        d = Path.home() / ".claude" / "fable-director" / "delegations"
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{sid}.json"
        counts = json.loads(f.read_text()) if f.is_file() else {}
        counts[model] = counts.get(model, 0) + 1
        tmp = f.with_name(f"{f.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(counts))
        os.replace(tmp, f)  # atomico: il file è condiviso con lo statusline
    except Exception:
        pass


def announce_model(data):
    """Delega con modello dichiarato ESPLICITO (≠ inherit): rendila visibile
    in sessione. Inherit = stesso modello del main loop → silenzio, così i
    fan-out omogenei non producono N righe di rumore. Mostra il modello
    DICHIARATO: quello effettivo può degradare in silenzio (quiet fallback
    di Claude Code, vedi Known limits) — la verità post-task è
    session-cost-report.py (rendiconto per modello effettivo).
    Ritorna la riga (o None): il chiamante stampa UN solo systemMessage."""
    ti = data.get("tool_input") or {}
    model = ti.get("model")
    if not model:
        return None
    target = ti.get("subagent_type") or data.get("tool_name") or "delega"
    return (f"FD ▶ delegating to explicit model: {target} → {model} "
            f"(as declared; verify the effective model post-task with "
            f"session-cost-report.py)")


def agent_frontmatter(subagent_type, key):
    """Valore di `key` nel frontmatter dell'agent shipped col plugin (agents/).
    Parse a runtime invece di mappa hardcoded: zero drift se il frontmatter
    cambia. Solo agent fd-* del plugin; per tutti gli altri ritorna None."""
    if not subagent_type:
        return None
    name = str(subagent_type).split(":")[-1]
    f = Path(__file__).resolve().parent.parent / "agents" / f"{name}.md"
    if not f.is_file():
        return None
    in_fm = False
    for line in f.read_text(errors="replace").splitlines():
        if line.strip() == "---":
            if in_fm:
                break
            in_fm = True
            continue
        if in_fm and line.startswith(key + ":"):
            return line.split(":", 1)[1].strip() or None
    return None


def agent_pinned_effort(subagent_type):
    """Effort pinnato nel frontmatter di un agent fd-*; None per gli altri."""
    return agent_frontmatter(subagent_type, "effort")


MODEL_FAMILIES = ("fable", "opus", "sonnet", "haiku")


def model_family(model):
    """Famiglia di un modello (alias o id): 'claude-sonnet-5-5' e 'sonnet'
    sono la stessa. None per 'inherit', vuoto o sconosciuto."""
    m = str(model or "").strip().lower()
    if not m or m == "inherit":
        return None
    for fam in MODEL_FAMILIES:
        if fam in m:
            return fam
    return m


# Il modello che un alias indica in Claude Code (2.1.354): i predefiniti di ogni
# famiglia. Un predefinito nuovo che manca qui fa fallire
# tests/default-models-verify.py.
ALIAS_MODELS = {"fable": "claude-fable-5-2", "opus": "claude-opus-5-6",
                "sonnet": "claude-sonnet-5-6", "haiku": "claude-haiku-5-5"}


def canonical_model(model):
    """Nome canonico di un modello, quello delle voci di `modelSettings`: alias
    risolto (ANTHROPIC_DEFAULT_<FAMIGLIA>_MODEL vince sul predefinito), via il
    prefisso del fornitore, [1m], la data e la versione del fornitore."""
    m = str(model or "").strip().lower().split("[", 1)[0]
    if m in ALIAS_MODELS:
        m = (os.environ.get(f"ANTHROPIC_DEFAULT_{m.upper()}_MODEL") or "").strip().lower() \
            or ALIAS_MODELS[m]
    found = re.search(r"claude-[a-z]+(?:-\d{1,2})+(?!\d)", m)
    return found.group(0) if found else m


EXECUTOR_PIN = {"fable-director:fd-executor": "sonnet"}


def executor_model(data):
    """1.65.0: fd-executor runs on sonnet. The agent file says `model: sonnet`,
    but a model passed in the Agent call wins over the file. Until 1.64.9 the
    hooks module rewrote that call's model; the directory review asks a mod to
    leave agent.spawn unchanged, so the pin is now a deny here, and the caller
    retries without the model. A resumed agent keeps the model it runs on.
    Workflow agent() calls do not pass through this hook."""
    if data.get("tool_name") not in ("Agent", "Task"):
        return None
    ti = data.get("tool_input") or {}
    if ti.get("resume") is not None:
        return None
    st = str(ti.get("subagent_type") or "")
    want = EXECUTOR_PIN.get(st)
    asked = ti.get("model")
    if not want or not asked or model_family(asked) == want:
        return None
    return (f"✕ FABLE-DIRECTOR delegation DENIED — {st} runs on {want}, the "
            f"call asks model \"{asked}\".\n"
            f"Retry the same call without the model parameter (the agent file "
            f"pins {want}), or pass model \"{want}\". For work that needs a "
            f"stronger model, use another agent type.")


def session_model(data):
    """Modello della sessione: il payload PreToolUse non lo porta (misurato su
    2.1.317), lo scrive lo statusline in sessions/<sid>.json."""
    return session_snapshot(data).get("model") or os.environ.get("ANTHROPIC_MODEL")


def saved_model_effort(model, cwd):
    """Effort salvato per un modello: `modelSettings.<modello>.effortLevel`
    nei settings (utente, progetto, locale; vince l'ultimo). E' la tabella che
    Claude Code 2.1.317 legge per un subagente su un modello diverso dalla
    sessione. None se nessun file la nomina. Vale la voce del modello esatto:
    il livello salvato per Sonnet 5.5 non passa a Sonnet 5.6 (2.1.354)."""
    want = canonical_model(model)
    cfg = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))
    files = [cfg / "settings.json"]
    if cwd:
        files += [Path(cwd) / ".claude" / "settings.json",
                  Path(cwd) / ".claude" / "settings.local.json"]
    found = None
    for f in files:
        try:
            ms = json.loads(f.read_text()).get("modelSettings")
        except (OSError, ValueError, AttributeError):
            continue
        if not isinstance(ms, dict):
            continue
        for k, v in ms.items():
            lvl = v.get("effortLevel") if isinstance(v, dict) else None
            if canonical_model(k) == want and isinstance(lvl, str) and lvl.strip():
                found = lvl.strip().lower()
    return found


EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max")


def effort_coherence(data, budget):
    """Coerenza effort dichiarato (budget --effort) vs pinnato (frontmatter
    agent fd-*). Mismatch → warn + evento telemetria `effort_mismatch`,
    MAI deny: l'effort dichiarato è un decision record, non un vincolo di
    selezione (bloccare qui sarebbe il Goodhart del budget). Ritorna la riga
    di warn o None. Best-effort: qualunque errore → None."""
    try:
        declared = (budget or {}).get("effort")
        ti = data.get("tool_input") or {}
        pinned = agent_pinned_effort(ti.get("subagent_type"))
        # Effort REALE del subagente, nell'ordine di Claude Code 2.1.317
        # (letto dal binario, misurato con un hook di cattura):
        # pin nel frontmatter > CLAUDE_CODE_SUBAGENT_EFFORT (2.1.316) >
        # se il modello del subagente e' di un'altra famiglia rispetto alla
        # sessione, l'effort salvato per quel modello o il suo default (non
        # piu' quello della sessione) > effort della sessione. Il payload
        # porta `effort.level`, l'effort della sessione (anche in
        # $CLAUDE_EFFORT). CLAUDE_CODE_EFFORT_LEVEL, se impostato, vince su
        # tutto, chiamata compresa.
        session_eff = ((data.get("effort") or {}).get("level")
                       if isinstance(data.get("effort"), dict) else None)
        session_eff = session_eff or os.environ.get("CLAUDE_EFFORT") or None
        sub_env = str(os.environ.get("CLAUDE_CODE_SUBAGENT_EFFORT") or "").strip().lower()
        target_model = ti.get("model") or agent_frontmatter(ti.get("subagent_type"), "model")
        t_fam, s_fam = model_family(target_model), model_family(session_model(data))
        if pinned:
            effective, origin = pinned, "frontmatter"
        elif sub_env in EFFORT_ORDER:
            effective, origin = sub_env, "env"
        elif t_fam and s_fam and t_fam != s_fam:
            effective = saved_model_effort(target_model, data.get("cwd"))
            origin = "model_saved" if effective else "model_default"
        else:
            effective, origin = session_eff, "session"
        # Claude Code 2.1.292: l'Agent tool accetta `effort`. Un livello col
        # nome vince su frontmatter e sessione; "lower"/"higher" sono un passo
        # dall'effort che l'agente avrebbe avuto (di solito il pin o la sessione).
        asked = str(ti.get("effort") or "").strip().lower() or None
        if asked in EFFORT_ORDER:
            effective, origin = asked, "call"
        elif asked in ("lower", "higher") and effective in EFFORT_ORDER:
            i = EFFORT_ORDER.index(effective) + (1 if asked == "higher" else -1)
            effective = EFFORT_ORDER[min(max(i, 0), len(EFFORT_ORDER) - 1)]
            origin = "call"
        forced = str(os.environ.get("CLAUDE_CODE_EFFORT_LEVEL") or "").strip().lower()
        if forced in EFFORT_ORDER:
            effective, origin = forced, "env_forced"
        lines = []
        # Una chiamata che alza un esecutore pinnato (fd-executor: low) lo fa
        # ragionare e costare di piu' di quanto il pin garantisce: avviso
        # sempre, budget con o senza --effort.
        if origin == "call" and pinned in EFFORT_ORDER \
                and EFFORT_ORDER.index(effective) > EFFORT_ORDER.index(pinned):
            try:
                log_gate_event(data, "effort_raised",
                               {"pinned": pinned, "requested": asked,
                                "effective": effective,
                                "subagent_type": ti.get("subagent_type"),
                                "task": (budget or {}).get("task")})
            except Exception:
                pass
            lines.append(f"FD ⚠ effort raised — the call runs {ti.get('subagent_type')} at "
                         f"'{effective}' (asked: '{asked}'), above the '{pinned}' pinned in its "
                         f"frontmatter: more reasoning and cost than the pin guarantees. Delegation "
                         f"allowed — drop `effort` from the call unless the user asked for it.")
        # (1.39) Nessun effort effettivo noto → nessun mismatch: 9 dei 16
        # eventi misurati erano "low≠None", rumore del gate, non un segnale.
        # Eccezione: modello diverso senza effort salvato → gira al default
        # del suo modello, non a quello della sessione; un budget che
        # dichiara l'effort della sessione va avvisato.
        if origin == "model_default":
            if not declared or declared != session_eff:
                return "\n".join(lines) or None
        elif not declared or not effective or effective == declared:
            return "\n".join(lines) or None
        try:
            payload = {"declared": declared, "pinned": pinned,
                       "effective": effective, "origin": origin,
                       "session_effort": session_eff,
                       "target_model": target_model,
                       "subagent_type": ti.get("subagent_type"),
                       "task": (budget or {}).get("task")}
            log_gate_event(data, "effort_mismatch", payload)
        except Exception:
            pass
        where = {
            "call": f"runs at '{effective}' as the call asks (`effort`)",
            "frontmatter": f"has effort pinned to '{pinned}' (frontmatter)",
            "env": f"runs at '{effective}' from CLAUDE_CODE_SUBAGENT_EFFORT",
            "env_forced": f"runs at '{effective}' from CLAUDE_CODE_EFFORT_LEVEL",
            "model_saved": f"runs on {target_model}, not the session model: it uses the "
                           f"effort saved for that model '{effective}' (modelSettings), "
                           f"not the session's '{session_eff}'",
            "model_default": f"runs on {target_model}, not the session model: it uses "
                             f"that model's default effort, not the session's "
                             f"'{session_eff}' (Claude Code 2.1.317; the real level is in "
                             f"the SubagentStop log)",
        }.get(origin, f"inherits the session effort '{effective}' (no pinned tier)")
        lines.append(f"FD ⚠ effort mismatch — the budget declares '{declared}' but "
                     f"{ti.get('subagent_type') or 'the target'} {where}. "
                     f"Delegation allowed — double-check the route or reopen the "
                     f"budget with the right effort.")
        return "\n".join(lines)
    except Exception:
        return None


def nested_notice(data):
    """Delega di secondo livello: il payload porta `agent_id` solo DENTRO un
    subagent, quindi un Agent/Task/Workflow chiesto qui è un nipote, non un
    figlio. Da Claude Code 2.1.219 la profondità di default è 3 (prima 1): un
    fan-out annidato può moltiplicare il costo sotto un unico budget dichiarato
    per il primo livello. Nessun deny — il budget del cwd lo copre già — ma
    l'evento va scritto, altrimenti resta invisibile fino alla bolletta.
    Backstop nativo complementare: CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH."""
    try:
        aid = data.get("agent_id")
        if not aid:
            return None
        parent = data.get("agent_type") or "?"
        target = ((data.get("tool_input") or {}).get("subagent_type")
                  or data.get("tool_name") or "delega")
        try:
            log_gate_event(data, "nested_spawn",
                           {"parent_agent_type": parent, "target": target})
        except Exception:
            pass
        return (f"FD ⇊ nested delegation — '{parent}' is spawning '{target}' "
                f"from inside a subagent (depth ≥2). It runs under THIS cwd's "
                f"budget: re-estimate if the fan-out was declared for one level "
                f"only.")
    except Exception:
        return None


def verify_gate(budget, open_cmd_hint):
    """Controllo obbligatorio e vero (A, 03/10/2026, «Loops and Graphs»): ogni
    compito delegato porta un --verify che PUO' fallire. Fino alla 1.53 era
    un avviso una tantum; misurato il 03/10 su 30 giorni: 37 budget su 161
    senza verify e circa meta' dei restanti in prosa, che nessun hook esegue.
    Ritorna (kind, messaggio) da negare, o None. Fail-open: un lint che non
    si carica non nega niente."""
    try:
        spec = importlib.util.spec_from_file_location(
            "verify_lint", Path(__file__).with_name("verify-lint.py"))
        vl = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(vl)
        kind, reason = vl.classify(budget.get("verify"), budget.get("cwd"))
    except Exception:
        return None
    if kind == "command":
        return None
    return (f"verify_{kind}",
            "✕ FABLE-DIRECTOR delegation DENIED — the open budget has no check "
            f"that can fail.\n{reason}\nFix it without closing the budget, then "
            f"retry:\n{open_cmd_hint} budget-amend --verify \"<command>\"")


def reliability_notice(data, budget):
    """Tipo di compito fragile (B): ricorda a ogni delega che non e' gia' la
    verifica che l'«ok» finale chiede un fd-verifier. None altrimenti."""
    rel = budget.get("reliability") or {}
    if rel.get("tier") != "fragile":
        return None
    st = str((data.get("tool_input") or {}).get("subagent_type") or "")
    if st.endswith("fd-verifier"):
        return None
    return (f"FD ⚖ task type '{budget.get('type')}' is fragile "
            f"({rel.get('failed')} of the last {rel.get('n')} failed, "
            f"{rel.get('strained')} more had a hard path): budget-close --outcome ok "
            f"will need an fable-director:fd-verifier run on the result.")


CONTRACT_PARTS = (
    ("Objective", r"\b(objective|obiettivo)\b"),
    ("Files", r"\b(files?|file in scope)\b"),
    ("Interfaces", r"\b(interfaces?|interfacc[ei]|output format|schema)\b"),
    ("Constraints", r"\b(constraints?|vincol[io])\b"),
    ("Verification", r"\b(verification|verifica|verify)\b"),
)
STATUS_TOKENS_RE = re.compile(r"\b(DONE|BLOCKED|ABSTAIN|NEEDS_CONTEXT)\b")
LINT_EXEMPT_TYPES = {"fork", "Explore", "Plan", "claude-code-guide"}
LINT_MIN_PROMPT = 200


def contract_lint(data):
    """C1.5 (1.39): linter deterministico del contratto a 5 parti sul prompt
    di ogni Agent. La regola era solo prosa nella skill; il costo del
    contratto incompleto e' misurato (93 riaperture di file in 21 giorni,
    189k input freschi per agente Workflow, incidente 4,9×). Solo AVVISO,
    mai deny; esenti fork (eredita il contesto), Explore/Plan (ricerca) e i
    prompt brevi. Ritorna la riga o None."""
    try:
        if data.get("tool_name") != "Agent":
            return None
        ti = data.get("tool_input") or {}
        if (ti.get("subagent_type") or "") in LINT_EXEMPT_TYPES:
            return None
        prompt = str(ti.get("prompt") or "")
        if len(prompt) < LINT_MIN_PROMPT:
            return None
        low = prompt.lower()
        missing = [name for name, rx in CONTRACT_PARTS
                   if not re.search(rx, low, re.I)]
        no_status = not STATUS_TOKENS_RE.search(prompt)
        if not missing and not no_status:
            return None
        bits = []
        if missing:
            bits.append("missing " + ", ".join(missing))
        if no_status:
            bits.append("no status token asked (DONE / BLOCKED / NEEDS_CONTEXT / ABSTAIN)")
        return ("FD ⚠ delegation contract incomplete — " + "; ".join(bits)
                + ". A spec the executor can run without shared context is the "
                  "test that the route is delegable; ship file surfaces with "
                  "tools/skeleton.py when the executor only consumes them. "
                  "Delegation allowed.")
    except Exception:
        return None


def xf_advisory(budget):
    """Advisory rotta esterna, mai deny/ask, max UNA nota al giorno. Due
    trigger in ordine di forza:
    1. tipo CONFERMATO dai dati: il --type del budget ha ok-rate ≥0.9 con
       N≥10 su un provider esterno (stessa soglia DENSE del report) →
       suggerisci quella rotta con i numeri. Proattivo per-task, data-driven,
       zero hardcode.
    2. crediti dormienti: esterni configurati ma zero chiamate oggi (i free
       tier si resettano ogni giorno — il credito non usato è capacita persa).
    Solo su deleghe dove la rotta esterna è plausibile: effort non-high
    (asse 2 e verify restano su Claude), route workflow/agent/external.
    Anti-Goodhart: propone dove la qualità non paga pedaggio, non spinge a
    bruciare crediti. Best-effort: qualunque errore → None."""
    try:
        base = Path.home() / ".claude" / "fable-director"
        if not (base / "cross-family.json").is_file():
            return None
        if (budget or {}).get("effort") in ("high", "xhigh", "max"):
            return None
        route = (budget or {}).get("route")
        if route not in (None, "", "workflow", "agent", "external"):
            return None
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        mark = base / "xf-nudge.json"
        try:
            if json.loads(mark.read_text()).get("date") == today:
                return None
        except (OSError, json.JSONDecodeError, ValueError):
            pass
        used_today = 0
        by_prov = {}  # provider → [n, ok] per il --type del budget
        btype = (budget or {}).get("type")
        con = sqlite3.connect(base / "telemetry.db", timeout=0.5)
        con.execute("PRAGMA busy_timeout=500")
        for ev, ts, pl in con.execute(
                "SELECT event, ts, payload FROM events WHERE event IN "
                "('external_exec','verification')"):
            try:
                p = json.loads(pl or "{}")
            except json.JSONDecodeError:
                continue
            if ev == "verification" and p.get("kind") != "cross-family":
                continue
            if not p.get("provider"):
                continue
            if str(ts) >= today:
                used_today += 1
            if ev == "external_exec" and btype and p.get("type") == btype:
                by_prov.setdefault(p["provider"], [0, 0])
                by_prov[p["provider"]][0] += 1
                if p.get("ok"):
                    by_prov[p["provider"]][1] += 1
        con.close()
        msg = None
        for prov, (n, ok) in sorted(by_prov.items(), key=lambda x: -x[1][0]):
            if n >= 10 and ok / n >= 0.9:
                msg = (f"FD note: type '{btype}' is CONFIRMED on external "
                       f"executor '{prov}' (ok {ok}/{n}, DENSE cell) — "
                       f"advantageous route for non-quality-sensitive items: "
                       f"scripts/external-exec.py --provider {prov} --type "
                       f"{btype}. Off the Claude quota. Advisory only.")
                break
        if msg is None and used_today == 0:
            msg = ("FD note (1×/day): external executors are configured but "
                   "0 calls today — free tiers reset daily. If this "
                   "delegation's items are not quality-sensitive (axis 4, "
                   "never axis 2), consider scripts/external-exec.py. "
                   "Advisory only.")
        if msg is None:
            return None
        tmp = mark.with_name(f"{mark.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"date": today}))
        os.replace(tmp, mark)  # atomico: letto da gate concorrenti
        return msg
    except Exception:
        return None


def main():
    try:
        data = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        return
    if data.get("hook_event_name") == "PostToolUse" or "tool_response" in data:
        record_workflow_launch(data)  # record del lancio per resume_hygiene
        return
    cwd = data.get("cwd") or os.getcwd()
    # Slug: identico a cwd_slug() in fd-telemetry.py (canonico + hash)
    s = str(cwd).replace("\\", "/")
    slug = (re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-")
            + "-" + hashlib.sha256(s.encode()).hexdigest()[:8])
    bfile = Path.home() / ".claude" / "fable-director" / "budgets" / f"{slug}.json"
    telemetry = Path(__file__).with_name("fd-telemetry.py")
    # --paths e --verify stanno fuori dalle quadre: su queste rotte budget-open
    # li pretende. Senza, chi copiava il comando veniva rifiutato due volte.
    open_cmd = (f'{pycmd(telemetry)} budget-open --task "..." --expected-output N '
                f'--route agent|workflow --paths "glob,glob"|none '
                f'--verify "<command that can fail>" '
                f'[--expected-input N] [--type slug] [--reason "axis..."]')

    budget = None
    if bfile.is_file():
        try:
            budget = json.loads(bfile.read_text())
        except (json.JSONDecodeError, OSError):
            budget = None

    if isinstance(budget, dict) and budget.get("status") == "open":
        declared = parse_ts(budget.get("declared_at"))
        if declared is None:
            # declared_at assente/malformato ≠ budget vecchio: diagnosi onesta
            # (file editato a mano o schema estraneo), non "più vecchio di 24h".
            log_gate_deny(data, "no_budget", budget)
            deny(
                "✕ FABLE-DIRECTOR delegation DENIED — this cwd's budget has "
                "no valid declared_at (corrupted file or foreign schema).\n"
                f"Reopen the current task's pre-budget and retry:\n{open_cmd}"
            )
            return
        now = datetime.now(timezone.utc)
        if (now - declared).total_seconds() <= 86400:
            pin = executor_model(data)
            if pin:
                log_gate_deny(data, "executor_model", budget)
                deny(pin)
                return
            # Quota guard PRIMA del registro [DLG]: un Workflow negato qui non
            # è una delega avvenuta, contarla gonfierebbe il segmento a ogni
            # retry post-reset.
            guard = quota_guard(data)
            if guard:
                log_gate_deny(data, "quota_guard", budget)
                fo = external_failover(data, budget)
                deny(guard + ("\n" + fo if fo else ""))
                return
            # Window fit (1.40): fan-out dichiarato contro il residuo della
            # finestra 5h — deny solo per un run nuovo oltre 2× il residuo.
            fit_deny, fit_warn = workflow_fit(data, budget)
            if fit_deny:
                log_gate_deny(data, "window_fit", budget)
                deny(fit_deny)
                return
            hold = priority_guard(data)
            if hold:
                log_gate_deny(data, "priority_hold", budget)
                deny(hold)
                return
            vdeny = verify_gate(budget, pycmd(telemetry))
            if vdeny:
                log_gate_deny(data, vdeny[0], budget)
                deny(vdeny[1])
                return
            # Riserva (1.60): la quota di questa delega entra nel budget qui,
            # prima del registro e del checkpoint (una delega negata non e'
            # una delega; una approvata dopo l'ask non ripassa dall'hook).
            rsv_deny, rsv_warn = reservation(data, budget, bfile)
            if rsv_deny:
                log_gate_deny(data, "reservation", budget)
                deny(rsv_deny)
                return
            # Registro PRIMA del checkpoint: se l'ask viene approvato l'hook non
            # gira di nuovo — senza questo, proprio le deleghe più costose
            # sparirebbero dal [DLG]. Se l'utente nega, sovrastima di 1: stesso
            # tradeoff già accettato in record_delegation (registra alla richiesta).
            record_delegation(data)  # registro per lo statusline [DLG]
            checkpoint = cost_checkpoint(budget)
            if checkpoint:
                ask(checkpoint)  # task costoso: l'utente decide sui suoi limiti
                return
            # UN solo systemMessage: due print JSON separati romperebbero il
            # parsing dell'output hook.
            msgs = [m for m in (rsv_warn,
                                pace_notice(data),
                                announce_model(data),
                                nested_notice(data),
                                effort_coherence(data, budget),
                                reliability_notice(data, budget),
                                (None if (budget.get("reliability") or {}).get("tier")
                                 == "reliable" else contract_lint(data)),
                                fit_warn,
                                resume_hygiene(data),
                                workflow_lint(data, budget),
                                lean_thread(data),
                                external_failover(data, budget),
                                xf_advisory(budget)) if m]
            if msgs:
                print(json.dumps({"systemMessage": "\n".join(msgs)},
                                 ensure_ascii=False))
            return  # budget valido: allow
        log_gate_deny(data, "stale_budget", budget)
        deny(
            "✕ FABLE-DIRECTOR delegation DENIED — this cwd's open budget is "
            f"older than 24h (abandoned task: '{budget.get('task')}').\n"
            "Close it (`fd-telemetry.py budget-close --outcome abandoned`), "
            f"open the current task's pre-budget, then retry:\n{open_cmd}"
        )
        return

    if isinstance(budget, dict) and budget.get("status") == "flagged":
        log_gate_deny(data, "flagged", budget)
        deny(
            "✕ FABLE-DIRECTOR delegation DENIED — this cwd's budget is "
            f"FLAGGED (≥3× bust on task '{budget.get('task')}').\n"
            "New delegations stay denied until the post-mortem is closed:\n"
            "(1) diagnose the broken assumption → [candidate] playbook entry\n"
            "(2) fd-telemetry.py budget-close --outcome flagged\n"
            "(3) open the new pre-budget and retry."
        )
        return

    log_gate_deny(data, "no_budget")
    deny(
        "✕ FABLE-DIRECTOR delegation DENIED — no open pre-budget for this "
        "cwd.\n"
        "Every delegation/orchestration requires the machine-readable "
        "pre-budget BEFORE the call (skill fable-director:delega-efficiente, "
        "'Falsifiable pre-budget').\n"
        "Anchor the estimate (input ≈ bytes to read ÷ 4 × passes; output ≈ "
        f"deliverable only), then run and retry the call:\n{open_cmd}"
    )


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass  # fail-open: un bug del gate non nega mai una delega
