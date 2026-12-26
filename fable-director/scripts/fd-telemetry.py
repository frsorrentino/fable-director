#!/usr/bin/env python3
"""Telemetria fable-director — solo eventi oggettivi, su SQLite. Zero token di modello.

DB: ~/.claude/fable-director/telemetry.db (tabella events: ts, session_id, cwd, event, payload JSON)
Budget file: ~/.claude/fable-director/budgets/<cwd-slug>.json (letto dall'hook Stop per l'enforcement 3×)

Eventi ammessi: task_open, task_close, budget_flag, retry, escalation, script_promotion,
verification, session_summary, schema_anomaly (auto: sentinella formato transcript —
molti record ma zero usage/timestamp riconosciuti = contabilità inaffidabile, fallire
rumorosamente), gate_deny (auto: scritto dal gate PreToolUse a ogni delega negata —
distingue "mai tentata delega" da "negata e ripiegata inline" nelle analisi post-hoc),
reservation_settle (auto: lo Stop hook salda le riserve impegnate dal gate per le
deleghe del giro — riservato contro misurato, vedi budget-reserve.py).
MAI voti di qualità auto-assegnati: la qualità è derivata
solo da indicatori oggettivi (test pass/fail, rollback, fix successivo).

Sottocomandi:
  budget-open  --task S --expected-output N [--expected-input N] [--type SLUG]
               [--approach S] [--fallback S] [--agents N]
               [--route inline|workflow|script|agent|external] [--reason S] [--alternative S]
               [--effort low|medium|high|xhigh|max] [--cost-ack]
               scrive il budget file (status=open) e logga task_open;
               --cost-ack = l'utente ha già approvato il costo di questo task (il
               checkpoint del gate è stato presentato e accettato) → il gate non ri-chiede;
               --type = categoria task per la tabella empirica (es. seo-batch, code-review);
               --route/--reason/--alternative = decision record: quale rotta, perché
               (es. "axis2>axis4"), quale scartata — serve alla telemetria (reversal
               analysis), non al modello;
               --effort = tier di reasoning dichiarato per la delega (applicabile solo
               via agent con effort pinnato in frontmatter: fd-executor=low,
               fd-verifier=high — il tool Agent non ha parametro effort per-call);
               il gate verifica la coerenza dichiarato/pinnato (warn, mai deny);
               --verify "cmd" = il controllo che puo' fallire (verify-lint.py):
               uno finto (true, echo, `| tail`, `|| true`, grep -c senza
               confronto) e' rifiutato; il gate nega le deleghe senza un
               comando; --type porta la fascia di affidabilita' del tipo;
               --data-class public|internal|restricted = classificazione input:
               restricted BLOCCA external-exec.py e cross-verify.py per il cwd;
               --paths "glob[,glob]" = perimetro scritture del task (enforced
               dal hook perimeter-gate su Write/Edit dentro il progetto);
               --agents N = fan-out previsto: la stima viene confrontata con
               l'ancora empirica per agente (~20k out, ~17k in di cold start —
               playbook confermata) e avvisa se sotto, mai nega
  budget-amend --add-paths "glob[,glob]" [--verify "cmd"] [--reason S]
               estende il perimetro del budget aperto (emendamento esplicito,
               loggato come perimeter_amend) o corregge il controllo
  budget-close [--outcome ok|flagged|abandoned] [--no-verifier "motivo"]
               (tipo fragile: ok solo dopo un fd-verifier o con la rinuncia)
               marca il budget file closed e logga task_close; il consuntivo
               (actual in/out) viene catturato dallo state file dello Stop
               hook → alimenta la sezione calibrazione del report; scrive la
               ricevuta in receipts/ (.json e .md leggibile: preventivo,
               consumo, esito della verifica, durata) e stampa il percorso del .md
  log EVENT [--json '{...}']
               logga un evento puntuale (retry, escalation, verification, script_promotion, budget_flag)
  session-summary [--transcript P --session-id S --cwd P]
               (hook SessionEnd: legge lo stdin JSON dell'hook) calcola totali token,
               metriche cache/delega e reset di prefisso dal main transcript
               (usage Agent tool dentro toolUseResult: niente double counting) più
               i file agente del Workflow tool (subagents/workflows/ — MAI aggregati
               nel main, verificato 2026-07-20)
  report [--days N]
               aggrega gli eventi: cache metrics, overhead delega, spreco per categoria,
               hit-rate verifiche, densità per tipo task (soglia override: N≥10).
               Le metriche sono ALLARMI, non target.
  calibration [--days N] [--min-n N] [--type SLUG]
               tabella per --type: mediana consuntivo/preventivo (output token)
               sui task_close della finestra (default 90 giorni), fattore solo
               da --min-n campioni (default 5); abandoned e chiusure senza
               consuntivo esclusi. budget-open stampa lo stesso fattore come
               SUGGERIMENTO (riga FD ✎) e lo registra nel budget: la stima
               dichiarata resta quella che governa il 2×/3×, mai corretta in
               silenzio.
  repeats [scan|accept ID|dismiss ID|pending] [--days N]
               istruzioni ripetute in 3+ sessioni (repeat-finder.py): proposte
               di vincoli, mai registrate senza il si' dell'utente; eventi
               repeat_proposed/repeat_accepted con soli conteggi
  cache-get KEY / cache-put KEY (--file F | --output S) --verified
               cache idempotente opt-in per output LLM su input invariati.
               Si scrive SOLO con --verified (output passato da verifica deterministica
               rung-1). KEY = sha256 di schema_version + prompt + contenuto input.
"""
import hashlib
import contextlib
import importlib.util
import json
import os
import re
import sqlite3
import statistics
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Windows: stdout/stderr default cp1252 → i nostri messaggi con ≈ → × ▶
# crashano in UnicodeEncodeError e il fail-open li ingoia (issue #1).
# Reconfigure innocuo su POSIX.
try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

BASE = Path.home() / ".claude" / "fable-director"
DB_PATH = BASE / "telemetry.db"
BUDGETS = BASE / "budgets"
USAGE_KEYS = ("input_tokens", "output_tokens",
              "cache_read_input_tokens", "cache_creation_input_tokens")
# Parte di cache_creation_input_tokens scritta con durata di un'ora: chiave
# accanto a USAGE_KEYS nei totali (non e' un campo di usage, la si ricava da
# usage.cache_creation con cache_create_1h()).
CC_1H_KEY = "cache_creation_1h"
# Input-equivalenti: rapporti di listino standard per rendere confrontabili le
# quattro componenti di usage (settembre-ottobre 2026, 1.282 sessioni, tariffe
# per modello: cache_read = ~59% del costo main in eq, output = ~13% — i soli
# output token misurano un ottavo della spesa reale; script
# context-audit/cost-structure.py del workspace fable-director). FASE DI TARATURA: l'eq viene misurato e riportato
# ovunque, l'enforcement 2×/3× resta sui token dichiarati finché una taratura
# su budget reali non fissa le soglie eq.
EQ_MULT = {"input": 1.0, "output": 5.0, "cache_read": 0.1, "cache_create": 1.25,
           "cache_create_1h": 2.0}
# Scritture in cache: 1,25× per la durata di cinque minuti, 2× per quella di
# un'ora (listino). usage.cache_creation divide il totale per durata; un record
# senza la divisione vale tutto 1,25×. Nelle sessioni di Claude Code le
# scritture sono quasi tutte da un'ora (misurato 15/10/2026: 1.844.114 su
# 1.844.114 in 745 turni della master): a 1,25× la componente era sottostimata
# del 37,5%.
# I moltiplicatori sopra sono il DEFAULT universale; le parti che cambiano
# col listino di un modello (oggi: cache_read 0.025x su claude-fable-5-1 e
# claude-fable-5-2, 0.05x su claude-opus-5-5 e claude-sonnet-5-5)
# vivono in model-economics.json — shipped con il plugin, override utente in
# ~/.claude/fable-director/model-economics.json. Un modello nuovo e' una
# riga in 'models', mai un cambio di policy. Il modello va letto dal record
# che si sta contando (message.model), mai cachato a inizio sessione:
# /model puo' cambiarlo a meta' sessione.
ECON_SHIPPED = Path(__file__).resolve().parent.parent / "model-economics.json"
ECON_USER = BASE / "model-economics.json"
_ECON = None
# Tier di effort ammessi (allineati al frontmatter agent di Claude Code).
EFFORT_LEVELS = {"low", "medium", "high", "xhigh", "max"}
# Rotte in cui a scrivere e' un ESECUTORE, non il modello principale: li' il
# perimetro di scrittura e' obbligatorio (vedi cmd_budget_open). inline ed
# external scrivono col modello principale, gia' sotto il permission mode.
DELEGATING_ROUTES = {"agent", "workflow", "bg-session"}


def model_economics():
    """{'default': {...}, 'models': {prefix: {...}}} — shipped + override
    utente fusi ('models' per chiave, 'default' per campo). File assenti o
    illeggibili → EQ_MULT puro: la contabilita' non dipende mai dal file."""
    global _ECON
    if _ECON is None:
        econ = {"default": dict(EQ_MULT), "models": {}}
        for path in (ECON_SHIPPED, ECON_USER):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            econ["default"].update(
                {k: float(v) for k, v in (data.get("default") or {}).items()
                 if k in EQ_MULT})
            for name, mult in (data.get("models") or {}).items():
                if isinstance(mult, dict):
                    econ["models"].setdefault(name, {}).update(
                        {k: float(v) for k, v in mult.items() if k in EQ_MULT})
        _ECON = econ
    return _ECON


def eq_mult(model=None):
    """Moltiplicatori eq per un id modello: match sul prefisso piu' lungo in
    'models' (cosi' 'claude-fable-5-1' copre anche varianti datate), altrimenti
    'default'. model None/unknown → default."""
    econ = model_economics()
    mult = dict(econ["default"])
    if model:
        best = max((k for k in econ["models"] if str(model).startswith(k)),
                   key=len, default=None)
        if best:
            mult.update(econ["models"][best])
    return mult


def cache_create_1h(usage):
    """Token scritti in cache con durata di un'ora in un record di usage
    (usage.cache_creation.ephemeral_1h_input_tokens); 0 se manca la divisione."""
    split = usage.get("cache_creation") if isinstance(usage, dict) else None
    if not isinstance(split, dict):
        return 0
    try:
        return int(split.get("ephemeral_1h_input_tokens") or 0)
    except (TypeError, ValueError):
        return 0


def eq_tokens(inp, out, cr, cc, model=None, cr_by_model=None, cc_1h=0):
    """Costo in input-equivalenti dalle quattro componenti pure di usage
    (inp = input_tokens puri, NON input+cache_create). `model` sceglie i
    moltiplicatori; `cr_by_model` ({id: cache_read}) sostituisce `cr` quando
    la sessione ha letto cache su piu' modelli (ogni quota alla SUA tariffa).
    `cc_1h` = la parte di `cc` scritta con durata di un'ora (2×); il resto
    vale 1,25×."""
    m = eq_mult(model)
    if cr_by_model:
        cr_term = sum((v or 0) * eq_mult(k)["cache_read"]
                      for k, v in cr_by_model.items())
    else:
        cr_term = cr * m["cache_read"]
    cc_1h = min(max(cc_1h or 0, 0), cc)
    return int(inp * m["input"] + out * m["output"] + cr_term
               + (cc - cc_1h) * m["cache_create"] + cc_1h * m["cache_create_1h"])
SENTINEL_MIN_RECORDS = 20  # sotto: transcript troppo corto per giudicare lo schema
# Riaperture da cui il rework smette di essere un fatto e diventa una diagnosi
# (contesto incompleto): sotto questa soglia si riporta il numero e basta —
# suggerire "spec incompleta" su 1-2 riaperture sarebbe overclaim.
REWORK_DIAG_MIN = 4


# ---------------------------------------------------------------------------
# Taratura Workflow (1.40): eq per agente e capacita' della finestra 5h in eq.
# Misure 2026-09-03 (run wf_4798f715, 4 ondate, 49 agenti, 10,4M eq agenti):
# eq mediano per agente Workflow su Fable 5.1 ~330k; tre muri della finestra
# 5h dopo 2,3M / 3,7M / 4,9M eq. Il gate le usa per dire PRIMA del lancio
# se il fan-out entra nella finestra; le misure (delegation_outcome con
# eq e five_hour_pct scritti dal meter) sostituiscono i default da sole.
# ---------------------------------------------------------------------------
WF_AGENT_EQ_DEFAULT = 330_000
WF_WINDOW_EQ_DEFAULT = 3_500_000
# Una finestra di 5 ore piena valeva il 13,1% e il 24,5% della settimana sui due
# account (storico quota, 10/2026). Si usa il valore piu' alto: meno capacita'
# settimanale in eq, quindi fan-out piu' piccoli finche' non arriva una misura.
WF_WEEK_SHARE_OF_WINDOW = 0.245
WF_CAL_MIN_AGENTS = 5
WF_CAL_MIN_PAIRS = 5


def workflow_calibration(days=90):
    """Ritorna {agent_eq, agent_src, window_eq, window_src, weekly_eq, weekly_src,
    n_agents, n_pairs}.
    Precedenza: cost-checkpoint.json (workflow_agent_eq, five_hour_window_eq)
    → misura (mediana) → default. La finestra in eq viene dalle coppie di
    delegation_outcome della stessa sessione con five_hour_pct: Σeq degli
    agenti fermati tra due campioni / Δpct × 100 (la spesa main-thread nel
    mezzo la sottostima = conservativa). Mai solleva."""
    out = {"agent_eq": float(WF_AGENT_EQ_DEFAULT),
           "agent_src": "default (median of 19 Workflow agents measured 2026-09-03 on Fable 5.1)",
           "window_eq": float(WF_WINDOW_EQ_DEFAULT),
           "window_src": "default (3 five-hour walls measured 2026-09-03: 2.3M / 3.7M / 4.9M eq)",
           "n_agents": 0, "n_pairs": 0}
    cfg = {}
    try:
        cf = BASE / "cost-checkpoint.json"
        if cf.is_file():
            cfg = json.loads(cf.read_text()) or {}
    except (OSError, ValueError):
        cfg = {}
    pinned = set()
    for key, name in (("workflow_agent_eq", "agent"), ("five_hour_window_eq", "window"),
                      ("weekly_eq", "weekly")):
        try:
            if cfg.get(key):
                out[f"{name}_eq"] = float(cfg[key])
                out[f"{name}_src"] = f"cost-checkpoint.json ({key})"
                pinned.add(name)
        except (TypeError, ValueError):
            pass
    def _weekly_default():
        if "weekly" not in pinned:
            out["weekly_eq"] = out["window_eq"] / WF_WEEK_SHARE_OF_WINDOW
            out["weekly_src"] = (f"estimate: {WF_WEEK_SHARE_OF_WINDOW * 100:.1f}% share from quota history "
                                 f"2026-10, never measured on an account like this one")
    if not DB_PATH.is_file():
        _weekly_default()
        return out
    try:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=1.0)
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = con.execute("SELECT ts, session_id, payload FROM events WHERE "
                           "event='delegation_outcome' AND ts>=? ORDER BY ts, id",
                           (since,)).fetchall()
        con.close()
    except sqlite3.Error:
        _weekly_default()
        return out
    eqs, by_sess = [], {}
    for ts, sid, p in rows:
        try:
            d = json.loads(p)
        except ValueError:
            continue
        if d.get("agent_type") != "workflow-subagent":
            continue
        eq = d.get("eq")
        # Esito con usage segnaposto (Claude Code < 2.1.307): eq monco
        # dell'output, tarerebbe l'agente al ribasso e il gate lascerebbe
        # passare fan-out che non entrano nella finestra. Resta solo il
        # campione di quota (eq 0), fuori dalla mediana.
        if d.get("usage_placeholder"):
            eq = 0
        eq = float(eq) if isinstance(eq, (int, float)) and eq > 0 else 0.0
        if eq:
            eqs.append(eq)
        by_sess.setdefault(sid, []).append((ts, d.get("five_hour_pct"), eq, d.get("weekly_pct")))
    out["n_agents"] = len(eqs)
    if len(eqs) >= WF_CAL_MIN_AGENTS and "agent" not in pinned:
        eqs.sort()
        out["agent_eq"] = eqs[len(eqs) // 2]
        out["agent_src"] = f"measured (median of {len(eqs)} Workflow agents, last {days} days)"

    def _t(s):
        try:
            return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
        except (ValueError, TypeError):
            return None
    def _deltas(idx, min_delta, max_delta):
        ests = []
        for lst in by_sess.values():
            prev_pct, prev_ts, acc = None, None, 0.0
            for row in lst:
                ts, eq, pct = row[0], row[2], row[idx]
                acc += eq
                if pct is None:
                    continue
                try:
                    pct = float(pct)
                except (TypeError, ValueError):
                    continue
                t = _t(ts)
                if prev_pct is not None and prev_ts is not None and t is not None:
                    delta = pct - prev_pct
                    if min_delta <= delta <= max_delta and (t - prev_ts) <= 4 * 3600 and acc > 0:
                        ests.append(acc / delta * 100.0)
                prev_pct, prev_ts, acc = pct, t, 0.0
        return ests
    ests = _deltas(1, 3, 60)
    out["n_pairs"] = len(ests)
    if len(ests) >= WF_CAL_MIN_PAIRS and "window" not in pinned:
        ests.sort()
        out["window_eq"] = ests[len(ests) // 2]
        out["window_src"] = (f"measured ({len(ests)} five-hour quota deltas, last {days} days; "
                             f"main-thread spend between agents biases it low = conservative)")
    _weekly_default()
    week = _deltas(3, 2, 60)   # la settimana si muove piano: bastano 2 punti
    if len(week) >= WF_CAL_MIN_PAIRS and "weekly" not in pinned:
        week.sort()
        out["weekly_eq"] = week[len(week) // 2]
        out["weekly_src"] = f"measured ({len(week)} weekly quota deltas, last {days} days)"
    return out


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def write_json_atomic(path, obj):
    """Scrittura atomica: tmp nella stessa dir + os.replace. I file di stato
    (budget, delegations) sono condivisi tra hook concorrenti — una write
    parziale letta da un altro processo è JSON corrotto e il gate ci fallisce
    sopra in fail-open = enforcement spento (review duale 2026-07-10).
    Da tenere IDENTICO negli altri writer standalone (gate, stop hook)."""
    path = Path(path)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1))
    os.replace(tmp, path)


def safe_sid(sid):
    """session_id entra nei path di stato: allowlist stretta o None (skip).
    Un sid con separatori potrebbe uscire dalle dir di stato (finding review
    duale 2026-07-10) — mai normalizzare (collisioni), solo rifiutare."""
    s = str(sid or "")
    return s if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", s) else None


def cwd_slug(cwd):
    """Slug leggibile + hash breve del path CANONICALIZZATO.
    - hash: rompe le collisioni del solo replace (`a.b` vs `a-b` → stesso
      file, review cross-family 2026-07-10);
    - base OS-agnostica via re.sub (issue #1: su Windows backslash e drive
      colon rendevano il filename illegale — `E:\\...` non scriveva MAI);
    - canonicalizzazione `\\`→`/` PRIMA dell'hash: su Windows il gate riceve
      il cwd con `/` e la telemetria con `\\` — senza, i due producono slug
      diversi e il budget di uno è invisibile all'altro.
    Da tenere IDENTICO in: pre-delegation-gate.py, stop-budget-check.py,
    external-exec.py, statusline-ctx.sh, session-cost-report.py
    (load_budget_file) e benchmarks/run.sh."""
    s = str(cwd).replace("\\", "/")
    base = re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-")
    return f"{base}-{hashlib.sha256(s.encode()).hexdigest()[:8]}"


def open_db():
    BASE.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=2.0)
    # WAL: letture (statusline) e scritture (hook) concorrenti senza perdersi
    # eventi in silenzio; busy_timeout evita il fallimento immediato su lock
    # (review duale 2026-07-10: eventi persi = telemetria falsata senza errore).
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=2000")
    con.execute("CREATE TABLE IF NOT EXISTS events("
                "id INTEGER PRIMARY KEY, ts TEXT NOT NULL, session_id TEXT, "
                "cwd TEXT, event TEXT NOT NULL, payload TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS llm_cache("
                "key TEXT PRIMARY KEY, ts TEXT NOT NULL, output TEXT NOT NULL)")
    # Lo statusline interroga events(event, ts) a ogni render su un DB globale
    # che cresce per sempre: senza indice è un full scan a ogni turno.
    con.execute("CREATE INDEX IF NOT EXISTS idx_events_event_ts "
                "ON events(event, ts)")
    return con


def log_event(event, payload, session_id=None, cwd=None):
    """INSERT con retry+backoff: sotto contesa vera (molti hook concorrenti)
    un singolo busy_timeout scade e l'evento sparirebbe in silenzio —
    trovato dallo stress test 2026-07-11: 113/800 eventi persi con 8 writer.
    Dopo i retry l'errore viene ALZATO: il chiamante best-effort lo ingoia
    dove è giusto ingoiarlo, la CLI lo mostra."""
    import random
    import time
    row = (now_iso(), session_id, str(cwd or os.getcwd()),
           event, json.dumps(payload, ensure_ascii=False))
    last = None
    for attempt in range(6):
        con = None
        try:
            con = open_db()
            con.execute("INSERT INTO events(ts, session_id, cwd, event, "
                        "payload) VALUES(?,?,?,?,?)", row)
            con.commit()
            con.close()
            return
        except sqlite3.OperationalError as e:
            last = e
            try:
                if con is not None:
                    con.close()
            except Exception:
                pass
            time.sleep(0.05 * (2 ** attempt) + random.random() * 0.05)
    raise last


def find_usage(obj, in_subagent=False, model=None):
    """Yield (usage, in_subagent, model): usage annidati sotto toolUseResult
    sono l'aggregato di un subagent completato — il main transcript basta per
    la contabilità completa senza scansionare i file agent (né double
    counting). `model` = message.model piu' vicino nell'albero (None se
    assente): serve alla tariffa cache_read per modello, letta record per
    record — un /model a meta' sessione cambia la tariffa da li' in poi."""
    if isinstance(obj, dict):
        model = obj.get("model") if isinstance(obj.get("model"), str) else model
        usage = obj.get("usage")
        if isinstance(usage, dict) and any(k in usage for k in USAGE_KEYS):
            yield (usage, in_subagent, model)
        for k, v in obj.items():
            yield from find_usage(v, in_subagent or k == "toolUseResult", model)
    elif isinstance(obj, list):
        for v in obj:
            yield from find_usage(v, in_subagent, model)


def top_usage_mid(rec):
    """(message.id, usage di primo livello) di un record assistant, altrimenti
    (None, None). Solo quell'usage si deduplica: gli aggregati annidati sotto
    toolUseResult valgono una volta per record."""
    msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
    if rec.get("type") != "assistant":
        return None, None
    return msg.get("id") or rec.get("requestId"), msg.get("usage")


def usage_increment(seen, mid, usage):
    """Parte di `usage` non ancora contata per il suo message.id. Claude Code
    scrive un messaggio su piu' righe jsonl (una per blocco: thinking, text,
    tool_use) e ripete l'usage su ognuna: uguale nel main, crescente negli
    agenti in streaming. Sommare per riga contava circa il doppio (22/10/2026,
    60 transcript main: eq x2,00; 200 file agente: x1,93). Per message.id vale
    il massimo per chiave, come in agent_usage_meta di subagent-meter; senza
    mid conta la riga. `seen` = {mid: massimi gia' contati}, aggiornato qui."""
    vals = {k: usage.get(k) or 0 for k in USAGE_KEYS}
    vals[CC_1H_KEY] = cache_create_1h(usage)
    if not mid:
        return vals
    prev = seen.get(mid)
    if prev is None:
        seen[mid] = dict(vals)
        return vals
    inc = {}
    for k, v in vals.items():
        inc[k] = max(v - prev[k], 0)
        prev[k] = max(prev[k], v)
    return inc


# output_tokens che l'API manda in message_start, prima del delta finale.
# Claude Code < 2.1.307 scriveva le risposte in streaming di un SUBAGENTE con
# quell'usage (segnaposto) e stop_reason vuoto (changelog 2.1.307): input,
# cache_read e cache_creation veri, output a 1 per turno. Le misure lette dai
# file agent-*.jsonl su quelle versioni sottostimano l'output (la parte a 5×
# dell'eq): qui si contano e si marcano, mai si correggono a mano.
PLACEHOLDER_OUT_MAX = 1


def turn_track(rec, acc):
    """Accumula in `acc` ({"turns": {mid: {"out", "stop"}}, "version"}) i
    record assistant con usage: output massimo visto per message.id, se un
    record ha portato stop_reason, versione di Claude Code del file."""
    if rec.get("type") != "assistant":
        return
    m = rec.get("message") or {}
    u = m.get("usage")
    if not isinstance(u, dict):
        return
    mid = m.get("id") or rec.get("requestId") or f"#{len(acc['turns'])}"
    t = acc["turns"].setdefault(mid, {"out": 0, "stop": False})
    try:
        out = int(u.get("output_tokens") or 0)
    except (TypeError, ValueError):
        out = 0
    t["out"] = max(t["out"], out)
    t["stop"] = t["stop"] or bool(m.get("stop_reason"))
    if isinstance(rec.get("version"), str):
        acc["version"] = rec["version"]


def turn_summary(acc):
    """{"turns", "placeholder_turns", "version", "output_tokens"} da un acc
    di turn_track: segnaposto = output <= PLACEHOLDER_OUT_MAX e nessuno
    stop_reason in tutto il turno."""
    turns = acc["turns"]
    ph = sum(1 for t in turns.values()
             if t["out"] <= PLACEHOLDER_OUT_MAX and not t["stop"])
    return {"turns": len(turns), "placeholder_turns": ph,
            "version": acc.get("version"),
            "output_tokens": sum(t["out"] for t in turns.values())}


def placeholder_scan(path, skip_sidechain=False):
    """turn_summary di un file transcript (agente o main), zero token
    modello; skip_sidechain esclude i record isSidechain (subagenti annidati
    nel main delle versioni vecchie) quando si misura il main come controllo."""
    acc = {"turns": {}, "version": None}
    try:
        with open(path, errors="replace") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if skip_sidechain and rec.get("isSidechain"):
                    continue
                turn_track(rec, acc)
    except OSError:
        pass
    return turn_summary(acc)


def version_key(v):
    """Chiave di ordinamento per una versione 'a.b.c' (parti non numeriche = 0)."""
    return tuple(int(p) if p.isdigit() else 0 for p in str(v or "").split("."))


CACHE_RESET_THRESHOLD = 10_000  # cache_read "alto" prima di un reset sospetto
# Il prefisso globale del system prompt (~26k) resta in cache anche quando la
# conversazione scade: una ripresa a cache fredda legge ~26k, non 0. Reset =
# anche il turno che riscrive quasi tutto il contesto del turno prima e ne
# rilegge meno della meta' (misurato: master 15/10, 25.893 letti e 196.460
# riscritti su 221.928; 1 turno su 973 della sessione). Un tool output grosso
# riscrive tanto ma rilegge tutto il contesto: non e' un reset.
CACHE_RESET_REWRITE = 0.8
CACHE_RESET_REREAD = 0.5
# Claude Code >= 2.1.299 compatta una conversazione da 200k+ token ferma da
# ~54 minuti, prima che scada la cache da un'ora (`"idleCompaction": false` la
# spegne, dalla 2.1.302 anche la riga "Idle compaction" di /config; CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS sposta la soglia). Il record e'
# un compact_boundary con trigger "auto", come una compattazione normale: la
# distingue solo la pausa che la precede (misurate 54,3-55,0 min). Contata a
# parte, e la ripresa che la segue non e' un cache reset.
IDLE_COMPACT_GAP_S = 50 * 60
# Claude Code >= 2.1.304 manda di nuovo l'elenco delle skill dopo ogni
# compattazione (e una ripresa lo rimanda): un costo fisso per evento,
# misurato il 20/10 sull'account personale a ~30k caratteri (175 skill).
# Conta solo gli elenchi interi oltre il primo, non le aggiunte di una skill.
SKILL_LIST_FULL_MIN = 20
WRITE_TOOLS = {"Edit", "Write", "NotebookEdit"}  # prima azione irreversibile

# Attrito (proxy di rework, non di correttezza — makinggainz/claude-code-
# measure-efficiency, 2026-08): turni umani VERI che contengono linguaggio di
# correzione. Esclusi tool_result, promemoria iniettati (<system-reminder>),
# output di comandi (<local-command…>), record isMeta/sidechain.
CORRECTION_RE = re.compile(
    r"(?i)\b(non (?:funziona|va bene|era questo|\u00e8 quello)|sbagliat[oaie]|rivedi|rifai|rifallo|"
    r"hai (?:saltato|dimenticato|rotto)|annulla|torna indietro|ripristina|revert|undo|"
    r"that'?s wrong|does ?n'?t work|doesn'?t work|you (?:missed|broke|forgot)|not what i asked|wrong)\b")


def human_turn_text(rec):
    """Testo di un turno umano vero, o None."""
    if rec.get("type") != "user" or rec.get("isMeta") or rec.get("isSidechain"):
        return None
    c = (rec.get("message") or {}).get("content")
    if isinstance(c, str):
        t = c
    elif isinstance(c, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
            return None
        t = " ".join(str(b.get("text") or "") for b in c if isinstance(b, dict) and b.get("type") == "text")
    else:
        return None
    t = t.strip()
    if not t or t.startswith("<"):
        return None
    return t


def tool_errors_in(rec):
    """tool_result con is_error in un record user (0 altrove)."""
    if rec.get("type") != "user":
        return 0
    c = (rec.get("message") or {}).get("content")
    if not isinstance(c, list):
        return 0
    return sum(1 for b in c if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("is_error"))


# Claude Code >= 2.1.300 copia ogni richiesta API nella trascrizione: record
# `api-request`, `api-request-blob` e `api-request-shape`. I blob ripetono
# tool_use e tool_result dei turni veri (senza timestamp ne' usage): contati,
# raddoppierebbero tool call, rework e churn.
REQUEST_COPY_PREFIX = "api-request"


def find_tool_uses(obj, in_subagent=False):
    """(nome, input) dei tool_use nel main loop (sottoalberi toolUseResult e
    copie delle richieste API esclusi). L'input serve al conteggio rework:
    file_path dei write-tool."""
    if isinstance(obj, dict):
        if str(obj.get("type") or "").startswith(REQUEST_COPY_PREFIX):
            return
        if not in_subagent and obj.get("type") == "tool_use" and obj.get("name"):
            tin = obj.get("input")
            yield obj["name"], (tin if isinstance(tin, dict) else {})
        for k, v in obj.items():
            yield from find_tool_uses(v, in_subagent or k == "toolUseResult")
    elif isinstance(obj, list):
        for v in obj:
            yield from find_tool_uses(v, in_subagent)


def path_tail(p):
    """Ultimi 2 componenti del path: abbastanza per riconoscere il file,
    niente alberi di clienti nel DB (stessa disciplina di fail-streak, che
    salva il binario e mai la riga di comando)."""
    parts = [x for x in str(p).replace("\\", "/").split("/") if x]
    return "/".join(parts[-2:]) if parts else str(p)


def rework_update(rw, name, tool_input):
    """Fold di un tool_use nei contatori di rework (in place). `rw` =
    {"last": str|None, "touch": {path: n}, "bouts": {path: n}} — chiavi path
    PIENE (l'identità serve al conteggio; il troncamento avviene solo
    all'esposizione, in rework_stats). Un "bout" = run massimale di tocchi
    consecutivi allo stesso file: modifiche consecutive sono iterazione
    normale, è il RITORNO su un file dopo averne toccati altri che segnala
    informazione arrivata dopo la scrittura (metrica InsForge/Chawla:
    re-edit = contesto incompleto al momento della scrittura)."""
    if name not in WRITE_TOOLS:
        return
    fp = tool_input.get("file_path") or tool_input.get("notebook_path")
    if not isinstance(fp, str) or not fp:
        return
    rw["touch"][fp] = rw["touch"].get(fp, 0) + 1
    if fp != rw.get("last"):
        rw["bouts"][fp] = rw["bouts"].get(fp, 0) + 1
    rw["last"] = fp


def rework_new():
    return {"last": None, "touch": {}, "bouts": {}}


def rework_stats(rw):
    """Contatori → payload esponibile (path troncati), None se zero write.
    reopens(file) = bouts − 1; worst = top 3 file per riaperture."""
    touch = (rw or {}).get("touch") or {}
    if not touch:
        return None
    bouts = rw.get("bouts") or {}
    reo = {f: n - 1 for f, n in bouts.items() if n > 1}
    worst = sorted(reo.items(), key=lambda x: (-x[1], x[0]))[:3]
    return {"write_touches": sum(touch.values()),
            "files_written": len(touch),
            "files_reopened": len(reo),
            "reopens": sum(reo.values()),
            "worst": [[path_tail(f), n] for f, n in worst]}


def sum_transcript(path):
    """Un solo passaggio sul main transcript: totali main/subagent, finestra
    temporale, deleghe completate, reset di prefisso cache (cache_read che
    torna a 0 nel main loop dopo letture alte = prefisso invalidato a metà
    sessione), prima azione irreversibile (turno/token: sessioni senza write
    restano None — analisi richiesta non è esitazione), statistiche tool."""
    main = dict.fromkeys(USAGE_KEYS, 0)
    sub = dict.fromkeys(USAGE_KEYS, 0)
    n_sub = 0
    cr_by_model = {}  # cache_read per modello (main+sub): tariffa eq per modello
    n_records = n_usage_recs = 0
    cache_resets = 0
    had_high_read = False
    prev_ctx = 0            # contesto del turno main precedente (read+write+input)
    seen_usage = {}         # message.id -> usage gia' contato (usage_increment)
    idle_compactions = 0
    last_activity = None    # ultimo turno vero (user o assistant) con timestamp
    after_idle_compact = False  # il prossimo turno main e' la ripresa
    skill_lists = 0             # elenchi interi di skill visti
    skill_resent = {"n": 0, "chars": 0, "after_compact": 0}
    since_compact = False       # nessun turno main dalla compattazione
    first_ts = last_ts = None
    cc_version = None           # versione di Claude Code dei record (ultima vista)
    turns = 0
    first_write_turn = None
    tokens_before_first_write = None
    tool_counts = {}
    last_tool = None
    run_len = 0
    max_run = (None, 0)
    # Batching main-thread: tool call per turno-messaggio. Raggruppare per
    # message.id è obbligatorio — il 65% dei messaggi occupa più righe jsonl
    # (audit 2026-08): contare per riga darebbe sempre 1.0. Baseline misurata
    # 1.20; ogni call read-only solitaria paga un turno intero (~37k eq) di
    # ripresentazione contesto.
    batch_calls = 0
    batch_turn_ids = set()
    # Effort per messaggio (CC >=2.1.212 lo scrive nel transcript): dedup per
    # message.id — stessi spezzoni multi-riga del batching. La distribuzione
    # alimenta la taratura effort×tipo×costo nel report: quale effort serve a
    # quale lavoro diventa una domanda di dati, non di frontmatter.
    effort_mix = {}
    effort_seen = set()
    rw = rework_new()
    tool_calls = tool_errors = human_turns = corrections = 0
    try:
        fh = open(path, errors="replace")
    except OSError:
        return main, sub, n_sub, cache_resets, first_ts, last_ts, {}
    with fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            n_records += 1
            ts = parse_ts(rec.get("timestamp"))
            if ts:
                first_ts = first_ts or ts
                last_ts = ts
            if isinstance(rec.get("version"), str):
                cc_version = rec["version"]
            rtype = rec.get("type")
            att = rec.get("attachment")
            if rtype == "attachment" and isinstance(att, dict) \
                    and att.get("type") == "skill_listing" and not rec.get("isSidechain") \
                    and (att.get("skillCount") or 0) >= SKILL_LIST_FULL_MIN:
                skill_lists += 1
                if skill_lists > 1:
                    skill_resent["n"] += 1
                    skill_resent["chars"] += len(str(att.get("content") or ""))
                    if since_compact:
                        skill_resent["after_compact"] += 1
            if rtype == "system" and rec.get("subtype") == "compact_boundary":
                prev_ctx = 0  # dopo la compattazione il contesto e' un altro
                since_compact = True
                if ts and last_activity and \
                        (ts - last_activity).total_seconds() >= IDLE_COMPACT_GAP_S:
                    idle_compactions += 1
                    after_idle_compact = True
            elif rtype in ("user", "assistant") and ts and not rec.get("isMeta") \
                    and not rec.get("isCompactSummary") and not rec.get("isSidechain"):
                last_activity = ts
            n_calls_rec = 0
            tool_errors += tool_errors_in(rec)
            ht = human_turn_text(rec)
            if ht is not None:
                human_turns += 1
                if CORRECTION_RE.search(ht):
                    corrections += 1
            for name, tin in find_tool_uses(rec):
                n_calls_rec += 1
                tool_calls += 1
                tool_counts[name] = tool_counts.get(name, 0) + 1
                run_len = run_len + 1 if name == last_tool else 1
                last_tool = name
                if run_len > max_run[1]:
                    max_run = (name, run_len)
                if first_write_turn is None and name in WRITE_TOOLS:
                    first_write_turn = turns
                    tokens_before_first_write = main["output_tokens"]
                rework_update(rw, name, tin)
            if n_calls_rec and rec.get("type") == "assistant" \
                    and not rec.get("isSidechain"):
                mid = (rec.get("message") or {}).get("id")
                if mid:
                    batch_calls += n_calls_rec
                    batch_turn_ids.add(mid)
            if rec.get("type") == "assistant" and not rec.get("isSidechain") \
                    and rec.get("effort"):
                mid = (rec.get("message") or {}).get("id")
                if mid not in effort_seen:
                    if mid:
                        effort_seen.add(mid)
                    lvl = str(rec["effort"])
                    effort_mix[lvl] = effort_mix.get(lvl, 0) + 1
            rec_had_usage = False
            top_mid, top_usage = top_usage_mid(rec)
            for usage, in_sub, model in find_usage(rec):
                mid = top_mid if usage is top_usage else None
                repeat = bool(mid) and mid in seen_usage
                rec_had_usage = rec_had_usage or not repeat
                inc = usage_increment(seen_usage, mid, usage)
                bucket = sub if in_sub else main
                for k in USAGE_KEYS:
                    bucket[k] += inc[k]
                bucket[CC_1H_KEY] = bucket.get(CC_1H_KEY, 0) + inc[CC_1H_KEY]
                _cr = inc["cache_read_input_tokens"]
                if _cr:
                    cr_by_model[model or "unknown"] = \
                        cr_by_model.get(model or "unknown", 0) + _cr
                if in_sub:
                    n_sub += 1
                else:
                    since_compact = False
                    # Le righe successive di un messaggio ripetono il suo
                    # usage: turno e reset si valutano una volta per message.id.
                    if repeat:
                        continue
                    turns += 1
                    cr = usage.get("cache_read_input_tokens") or 0
                    cc = usage.get("cache_creation_input_tokens") or 0
                    # Turno a usage zero (messaggio sintetico, errore API,
                    # interruzione): nessuna chiamata ha letto la cache, quindi
                    # non e' un reset e non sposta lo stato.
                    if not (cr or cc or usage.get("input_tokens")
                            or usage.get("output_tokens")):
                        continue
                    rewrote = (prev_ctx > CACHE_RESET_THRESHOLD
                               and cc >= CACHE_RESET_REWRITE * prev_ctx
                               and cr < CACHE_RESET_REREAD * prev_ctx)
                    if had_high_read and (cr == 0 or rewrote):
                        if not after_idle_compact:  # quella ripresa e' gia' contata a parte
                            cache_resets += 1
                        had_high_read = cr > CACHE_RESET_THRESHOLD
                    elif cr > CACHE_RESET_THRESHOLD:
                        had_high_read = True
                    ctx = cr + cc + (usage.get("input_tokens") or 0)
                    if ctx:
                        prev_ctx = ctx
                    after_idle_compact = False
            if rec_had_usage:
                n_usage_recs += 1
    stats = {
        "n_records": n_records,
        "n_usage_records": n_usage_recs,
        "first_write_turn": first_write_turn,
        "tokens_before_first_write": tokens_before_first_write,
        "tool_counts": tool_counts,
        "max_tool_run": {"tool": max_run[0], "len": max_run[1]} if max_run[0] else None,
        "idle_compactions": idle_compactions,
    }
    if cc_version:
        stats["cc_version"] = cc_version
    if skill_resent["n"]:
        stats["skill_list_resent"] = skill_resent
    if batch_turn_ids:
        stats["tool_calls_per_turn"] = round(
            batch_calls / len(batch_turn_ids), 2)
    if effort_mix:
        stats["effort_mix"] = effort_mix
    if cr_by_model:
        stats["cache_read_by_model"] = cr_by_model
    # Rework: riaperture di file già scritti (informazione arrivata DOPO la
    # scrittura = contesto incompleto). Chiave presente solo se la sessione
    # ha scritto: l'assenza è "nessuna scrittura", non zero rework.
    rew = rework_stats(rw)
    if rew:
        stats["rework"] = rew
    # Attrito: tre proxy deterministici (errori dei tool, correzioni umane,
    # churn degli Edit sullo stesso file). Misurano attrito, non correttezza.
    touch = (rw or {}).get("touch") or {}
    stats["friction"] = {"tool_calls": tool_calls, "tool_errors": tool_errors,
                         "human_turns": human_turns, "corrections": corrections,
                         "edits": sum(touch.values()),
                         "edit_churn": sum(n - 1 for n in touch.values() if n > 1)}
    return main, sub, n_sub, cache_resets, first_ts, last_ts, stats


def sum_workflow_agents(path):
    """Token degli agenti del Workflow tool: vivono in file propri sotto
    <sessiondir>/subagents/workflows/wf_*/agent-*.jsonl e NON compaiono mai
    in toolUseResult del main transcript (verificato 2026-07-20 su sessione
    reale: 5 call Workflow, zero usage annidati — l'aggregato nel main vale
    solo per l'Agent tool). Senza questo scan delegation_overhead e
    coordination_cost leggono zero proprio sulla route di delega più costosa
    (misurato: 9,2M input freschi invisibili in una sessione).
    Ritorna (totali usage, n file agente)."""
    tot = dict.fromkeys(USAGE_KEYS, 0)
    tot["turns"] = tot["placeholder_turns"] = 0  # turni assistant e segnaposto (< 2.1.307)
    n_files = 0
    sdir = Path(path).with_suffix("")  # <sessiondir> = transcript senza .jsonl
    try:
        agent_files = list(sdir.glob("subagents/workflows/wf_*/agent-*.jsonl"))
    except OSError:
        agent_files = []
    for f in agent_files:
        try:
            fh = open(f, errors="replace")
        except OSError:
            continue
        n_files += 1
        acc = {"turns": {}, "version": None}
        seen = {}
        with fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                turn_track(rec, acc)
                top_mid, top_usage = top_usage_mid(rec)
                for usage, _, model in find_usage(rec):
                    inc = usage_increment(
                        seen, top_mid if usage is top_usage else None, usage)
                    for k in USAGE_KEYS:
                        tot[k] += inc[k]
                    tot[CC_1H_KEY] = tot.get(CC_1H_KEY, 0) + inc[CC_1H_KEY]
                    _cr = inc["cache_read_input_tokens"]
                    if _cr:
                        tot.setdefault("cache_read_by_model", {})
                        tot["cache_read_by_model"][model or "unknown"] = \
                            tot["cache_read_by_model"].get(model or "unknown", 0) + _cr
        ts = turn_summary(acc)
        tot["turns"] += ts["turns"]
        tot["placeholder_turns"] += ts["placeholder_turns"]
        if ts["version"]:
            tot["cc_version"] = ts["version"]
    return tot, n_files


def derived_metrics(inp, out, cr, cc, main_out, sub_out, n_sub,
                    cr_by_model=None, cc_1h=0):
    """Metriche derivate; None dove il denominatore è zero. `cr_by_model`
    applica a ogni quota di cache_read la tariffa del SUO modello; `cc_1h` e'
    la parte di `cc` scritta con durata di un'ora."""
    total_in = inp + cr + cc
    eq = eq_tokens(inp, out, cr, cc, cr_by_model=cr_by_model, cc_1h=cc_1h)
    return {
        "cache_hit_ratio": cr / (cr + cc) if (cr + cc) else None,
        "cache_efficiency": cr / total_in if total_in else None,
        "cache_investment": cc / cr if cr else None,   # None = cache mai riletta
        "delegation_overhead": sub_out / out if out else None,
        "coordination_cost": main_out / sub_out if sub_out else None,
        "n_subagent_files": n_sub,
        # Costo vero della sessione (vedi EQ_MULT): output/eq dice quanto del
        # costo il righello "output token" sta effettivamente vedendo.
        "eq_tokens": eq,
        "output_cost_share": (out * EQ_MULT["output"]) / eq if eq else None,
    }


# ---------- sottocomandi ----------

def similar_tasks_line(task_type, exclude_declared_at=None):
    """E3 / C1.2 (1.39): precedenti dello stesso tipo, in parole, al momento
    della rotta — non nel report che nessuno apre prima di stimare.
    '3 similar tasks before (design-review): they cost about a third of what
    was estimated; 2 closed fine, 1 blew the budget.' None sotto 1 precedente
    o senza tipo. Mostra fatti: non cambia rotte (override resta a N≥10)."""
    if not task_type or not DB_PATH.is_file():
        return None
    try:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=1.0)
        rows = con.execute("SELECT payload FROM events WHERE event='task_close' "
                           "ORDER BY ts DESC LIMIT 400").fetchall()
        con.close()
    except sqlite3.Error:
        return None
    ratios, outcomes, n = [], {}, 0
    for (pl,) in rows:
        try:
            t = json.loads(pl)
        except (json.JSONDecodeError, TypeError):
            continue
        if t.get("type") != task_type:
            continue
        if exclude_declared_at and t.get("declared_at") == exclude_declared_at:
            continue
        n += 1
        outcomes[t.get("outcome") or "?"] = outcomes.get(t.get("outcome") or "?", 0) + 1
        exp, act = t.get("expected_output_tokens"), t.get("actual_output_tokens")
        if exp and act is not None:
            ratios.append(act / exp)
        if n >= 20:
            break
    if not n:
        return None
    head = f"{n} similar task{'s' if n != 1 else ''} before ({task_type})"
    parts = []
    if ratios:
        med = sorted(ratios)[len(ratios) // 2]
        words = ratio_words(med, 1.0).replace("the estimate", "what was estimated")
        parts.append(("they " if n != 1 else "it ") + words)
    oc = []
    for k, label in (("ok", "closed fine"), ("flagged", "blew the budget"),
                     ("abandoned", "abandoned")):
        if outcomes.get(k):
            oc.append(f"{outcomes[k]} {label}")
    if oc:
        parts.append(", ".join(oc))
    return head + (": " + "; ".join(parts) if parts else "") + "."


def budget_lock(bfile):
    """budget-reserve.budget_lock per ogni read-modify-write del budget file (lo
    condividono Stop hook e gate). Modulo assente: si procede senza lock."""
    try:
        spec = importlib.util.spec_from_file_location(
            "budget_reserve", Path(__file__).with_name("budget-reserve.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.budget_lock(bfile)
    except Exception:
        return contextlib.nullcontext(False)


def verify_lint():
    """verify-lint.py come modulo (nome con trattino: importlib)."""
    spec = importlib.util.spec_from_file_location(
        "verify_lint", Path(__file__).with_name("verify-lint.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# Affidabilita' per tipo di compito, dal PERCORSO e non solo dall'esito
# («Loops and Graphs», approvato il 03/10/2026): un tipo che fallisce o fatica
# spesso riceve piu' verifiche, uno affidabile meno. Soglie in
# docs/plans/2026-10-03-verify-vero-e-affidabilita.md.
REL_WINDOW_DAYS = 90
REL_LAST_N = 20
REL_MIN_N = 3
REL_RELIABLE_MIN_N = 5
VERIFIER_AGENT = "fable-director:fd-verifier"


def type_reliability(task_type, exclude_declared_at=None):
    """{tier, n, failed, strained, agents} sugli ultimi REL_LAST_N task_close
    dello stesso tipo. Fallito = flagged/abandoned o verify rosso alla
    chiusura. Faticoso = fail_streak/escalation nella sua finestra di sessione,
    output oltre 2x la stima, o reopens >= 3. None senza tipo o senza DB."""
    if not task_type or not DB_PATH.is_file():
        return None
    since = (datetime.now(timezone.utc)
             - timedelta(days=REL_WINDOW_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=1.0)
        rows = con.execute("SELECT payload FROM events WHERE event='task_close' "
                           "AND ts>=? ORDER BY ts DESC LIMIT 2000", (since,)).fetchall()
        tasks = []
        for (pl,) in rows:
            try:
                t = json.loads(pl)
            except (json.JSONDecodeError, TypeError):
                continue
            if t.get("type") != task_type:
                continue
            if exclude_declared_at and t.get("declared_at") == exclude_declared_at:
                continue
            tasks.append(t)
            if len(tasks) >= REL_LAST_N:
                break
        failed = strained = 0
        for t in tasks:
            vrc = t.get("verify_rc")
            if t.get("outcome") in ("flagged", "abandoned") or \
                    (vrc is not None and str(vrc) != "0"):
                failed += 1
                continue
            exp, act = t.get("expected_output_tokens"), t.get("actual_output_tokens")
            hard = bool(exp and act and act > 2 * exp) or int(t.get("reopens") or 0) >= 3
            sid, a, b = t.get("owner_sid"), t.get("declared_at"), t.get("closed_at")
            if not hard and sid and a and b:
                hard = con.execute(
                    "SELECT 1 FROM events WHERE event IN ('fail_streak','escalation') "
                    "AND session_id=? AND ts>=? AND ts<=? LIMIT 1", (sid, a, b)).fetchone() is not None
            strained += hard
        agents = {}
        for (pl,) in con.execute("SELECT payload FROM events WHERE event='delegation_outcome' "
                                 "AND ts>=? AND payload NOT LIKE '%\"status\": \"unknown\"%'",
                                 (since,)):
            try:
                d = json.loads(pl)
            except (json.JSONDecodeError, TypeError):
                continue
            a = agents.setdefault(d.get("agent_type") or "?", [0, 0])
            a[0] += 1
            a[1] += d.get("status") in ("concerns", "blocked")
        con.close()
    except sqlite3.Error:
        return None
    n = len(tasks)
    if n < REL_MIN_N:
        tier = "new"
    elif failed * 3 >= n or (failed + strained) * 2 >= n:
        tier = "fragile"
    elif n >= REL_RELIABLE_MIN_N and failed == 0 and strained * 5 <= n:
        tier = "reliable"
    else:
        tier = "standard"
    return {"tier": tier, "n": n, "failed": failed, "strained": strained,
            "agents": {k: v for k, v in agents.items() if v[0] >= 5}}


def reliability_line(rel, task_type):
    if not rel:
        return None
    n, f, s = rel["n"], rel["failed"], rel["strained"]
    if rel["tier"] == "new":
        return None
    facts = f"{f} of the last {n} failed, {s} more had a hard path"
    effect = {
        "fragile": ("fragile: before budget-close --outcome ok, run an "
                    "fd-verifier on the result (or --no-verifier \"reason\"); "
                    "the verify re-runs after every write"),
        "reliable": "reliable: the verify re-runs at most every 15 minutes",
        "standard": "standard checks",
    }[rel["tier"]]
    return f"FD ⚖ {task_type}: {facts} → {effect}."


# Stime calibrate (idea 2 della ricerca concorrenti del 23/10/2026: Roo
# riporta una stima di costo sbagliata di 2,7 volte): per --type la mediana
# del rapporto consuntivo/preventivo in output token sui task chiusi della
# finestra. A budget-open e' un SUGGERIMENTO (riga FD ✎) registrato nel
# budget; `calibration` stampa la tabella. La stima dichiarata resta quella
# che governa il 2×/3×: mai corretta in silenzio.
CAL_WINDOW_DAYS = 90
CAL_MIN_N = 5
# Dentro questa banda la stima «tiene»: nessuna cifra suggerita.
CAL_HOLD_BAND = (0.9, 1.1)


def calibration_factors(days=CAL_WINDOW_DAYS, min_n=CAL_MIN_N, only_type=None):
    """{type: {n, median, p25, p75, factor}} dai task_close della finestra.
    Esclusi: outcome abandoned (lavoro parziale), expected <= 0, consuntivo
    assente o 0 (lo Stop hook non ha misurato). factor = mediana a una cifra
    decimale, solo con n >= min_n, altrimenti None. {} senza DB."""
    if not DB_PATH.is_file():
        return {}
    since = (datetime.now(timezone.utc)
             - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=1.0)
        rows = con.execute("SELECT payload FROM events WHERE event='task_close' "
                           "AND ts>=?", (since,)).fetchall()
        con.close()
    except sqlite3.Error:
        return {}
    ratios = {}
    for (pl,) in rows:
        try:
            t = json.loads(pl)
        except (json.JSONDecodeError, TypeError):
            continue
        ttype = t.get("type")
        if not isinstance(ttype, str) or not ttype or (only_type and ttype != only_type):
            continue
        if t.get("outcome") == "abandoned":
            continue
        try:
            exp = float(t.get("expected_output_tokens") or 0)
            act = t.get("actual_output_tokens")
            act = None if act is None else float(act)
        except (TypeError, ValueError):
            continue
        if exp <= 0 or not act or act <= 0:
            continue
        ratios.setdefault(ttype, []).append(act / exp)
    out = {}
    for ttype, rs in ratios.items():
        rs.sort()
        n = len(rs)
        med = statistics.median(rs)
        out[ttype] = {"n": n, "median": round(med, 2),
                      "p25": round(rs[n // 4], 2), "p75": round(rs[(3 * n) // 4], 2),
                      "factor": round(med, 1) if n >= min_n else None}
    return out


def calibration_for(task_type, exp_out):
    """Il fattore del tipo applicato alla stima dichiarata, per budget-open:
    {factor, n, median, days, suggested_output_tokens} o None sotto il minimo.
    suggested_output_tokens = None quando la stima tiene (CAL_HOLD_BAND)."""
    if not task_type:
        return None
    c = calibration_factors(only_type=task_type).get(task_type)
    if not c or c["factor"] is None:
        return None
    lo, hi = CAL_HOLD_BAND
    sug = None
    if not (lo <= c["factor"] <= hi):
        sug = int(round(exp_out * c["factor"] / 100.0)) * 100
    return {"factor": c["factor"], "n": c["n"], "median": c["median"],
            "days": CAL_WINDOW_DAYS, "suggested_output_tokens": sug}


def calibration_line(cal, task_type, exp_out):
    """La riga FD ✎ di budget-open: i fatti, la cifra suggerita, e che la
    stima dichiarata NON cambia."""
    if not cal:
        return None
    head = (f"FD ✎ {task_type}: on {cal['n']} closed tasks the output ran "
            f"{cal['factor']:.1f}× the estimate (median, last {cal['days']} days)")
    sug = cal.get("suggested_output_tokens")
    if sug is None:
        return head + " — your estimates for this type hold."
    return (head + f" — suggested --expected-output {fmt(sug)} instead of "
            f"{fmt(exp_out)}, not applied: the declared figure stays and governs "
            f"the 2×/3× check; declare the corrected one next time if you agree.")


def verifier_ran(budget):
    """Un fd-verifier concluso nella sessione del budget, dopo l'apertura."""
    sid, since = budget.get("owner_sid"), budget.get("declared_at")
    if not sid or not since or not DB_PATH.is_file():
        return False
    try:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=1.0)
        rows = con.execute("SELECT payload FROM events WHERE event='delegation_outcome' "
                           "AND session_id=? AND ts>=?", (sid, since)).fetchall()
        con.close()
    except sqlite3.Error:
        return False
    for (pl,) in rows:
        try:
            if json.loads(pl).get("agent_type") == VERIFIER_AGENT:
                return True
        except (json.JSONDecodeError, TypeError):
            continue
    return False


def cmd_budget_open(args):
    cost_ack = "--cost-ack" in args
    if cost_ack:
        args = [a for a in args if a != "--cost-ack"]
    force = "--force" in args
    if force:
        args = [a for a in args if a != "--force"]
    opts = parse_opts(args, {"--task": None, "--expected-output": None,
                             "--expected-input": None, "--type": None,
                             "--approach": None, "--fallback": None, "--cwd": None,
                             "--route": None, "--reason": None, "--alternative": None,
                             "--effort": None, "--verify": None,
                             "--data-class": None, "--paths": None,
                             "--agents": None, "--priority": None})
    if opts["--priority"] and opts["--priority"] not in ("normal", "incident"):
        sys.exit("invalid --priority (allowed: normal, incident)")
    # C1.7 (1.39, dietro flag FD_BG_SESSION=1): --route bg-session apre il
    # budget PER la sessione figlia (--cwd = la sua cartella) e lo firma con
    # la sessione padre; la figlia lo vede ereditato a SessionStart, il suo
    # Stop hook lo enforce, la ricevuta cita il padre.
    if opts["--route"] == "bg-session":
        if os.environ.get("FD_BG_SESSION") != "1":
            sys.exit("--route bg-session is behind a flag: set FD_BG_SESSION=1 "
                     "(experimental until measured on ≥5 real uses)")
        if not opts["--cwd"]:
            sys.exit("--route bg-session requires --cwd <folder of the background session>")
    if opts["--data-class"] and opts["--data-class"] not in (
            "public", "internal", "restricted"):
        sys.exit("invalid --data-class (allowed: public, internal, restricted)")
    if not opts["--task"] or not opts["--expected-output"]:
        sys.exit("budget-open requires --task and --expected-output")
    # Il perimetro di scrittura e' l'unica regola del kernel rimasta sotto il
    # 90 %: misurato il 14/09/2026 su 30 giorni, 36 budget su 50 lo
    # dichiaravano (72 %), e 5 delle 26 deleghe partivano senza. Senza --paths
    # il gate sulle scritture non ha nulla da confrontare: un esecutore puo'
    # scrivere ovunque nel progetto. Lo pretendiamo SOLO sulle rotte che
    # delegano — inline ed external scrivono col modello principale, gia' sotto
    # il permission mode dell'utente — e nel momento in cui il budget si apre,
    # perche' la prosa attaccata a un gesto in corso viene seguita (72-92 %)
    # mentre quella che chiede un gesto separato no (0-9 %). `--paths none` e'
    # la rinuncia esplicita: dichiarata e a verbale, non un'omissione.
    if opts["--route"] in DELEGATING_ROUTES and not opts["--paths"]:
        sys.exit(
            f"--route {opts['--route']} requires --paths: declare where the "
            f"executor may write (e.g. --paths \"src/**,tests/**\"), so the "
            f"perimeter hook has something to enforce. Writes outside the "
            f"project (scratchpad, /tmp) are never constrained anyway. If the "
            f"task genuinely has no bounded write area, say so on purpose: "
            f"--paths none")
    # Controllo vero (A, 03/10/2026): un --verify che non puo' fallire non e'
    # un controllo, su qualunque rotta. Su una rotta che delega serve un
    # comando: la prosa non la esegue nessun hook. Il gate nega lo stesso
    # alla prima delega, ma qui il motivo arriva prima di lavorare.
    vkind, vreason = verify_lint().classify(opts["--verify"], opts["--cwd"] or os.getcwd())
    if vkind == "fake":
        sys.exit(vreason)
    if opts["--route"] in DELEGATING_ROUTES and vkind != "command":
        sys.exit(f"--route {opts['--route']} needs a --verify command: {vreason}")
    if str(opts["--paths"] or "").strip().lower() == "none":
        opts["--paths"] = None
        opts["--paths-waived"] = True
    if opts["--effort"] and opts["--effort"] not in EFFORT_LEVELS:
        sys.exit(f"invalid --effort: {opts['--effort']} "
                 f"(allowed: {', '.join(sorted(EFFORT_LEVELS))})")
    # Stime non positive = enforcement 2×/3× morto by construction (lo Stop
    # hook esce su exp_out <= 0): un bypass, non una stima. Rifiuta rumorosamente.
    try:
        exp_out = int(opts["--expected-output"])
        exp_in = int(opts["--expected-input"] or 0)
        n_agents = int(opts["--agents"] or 0)
    except ValueError:
        sys.exit("--expected-output/--expected-input/--agents must be integers")
    if exp_out <= 0:
        sys.exit("--expected-output must be > 0: a non-positive estimate "
                 "disables the 2×/3× enforcement (a bypass, not an estimate)")
    if exp_in < 0:
        sys.exit("--expected-input cannot be negative")
    if n_agents < 0:
        sys.exit("--agents cannot be negative")
    # Ancora empirica fan-out (playbook confermata, 2 incidenti: l'overhead
    # per agente domina il deliverable ~25×): ~20k output e ~17k input di
    # cold start PER AGENTE, prima ancora dei file letti. Stima sotto
    # l'ancora → warn, mai deny: la stima è un segnale di falsificazione,
    # non un vincolo di selezione.
    if n_agents:
        floor_out, floor_in = n_agents * 20_000, n_agents * 17_000
        low = []
        if exp_out < floor_out:
            low.append(f"output {exp_out} < {floor_out} (= {n_agents} × ~20k "
                       f"reasoning+tool-call per agente)")
        if exp_in and exp_in < floor_in:
            low.append(f"input {exp_in} < {floor_in} (= {n_agents} × ~17k "
                       f"prefisso cold-start, esclusi i file)")
        if low:
            print("FD ⚠ estimate below the fan-out anchor — "
                  + "; ".join(low)
                  + " — raise the estimate or shrink the fan-out "
                    "(group items ~10-15 per agent).")
    cwd = opts["--cwd"] or os.getcwd()
    BUDGETS.mkdir(parents=True, exist_ok=True)
    # Lease: owner = sessione che apre (CLAUDE_CODE_SESSION_ID nell'env Bash).
    # Un budget OPEN fresco di un'ALTRA sessione non si calpesta in silenzio:
    # sovrascriverlo distruggerebbe il suo enforcement (warned/flagged persi).
    # --force per il caso deliberato. Assente owner/env → comportamento legacy.
    owner = safe_sid(os.environ.get("CLAUDE_CODE_SESSION_ID"))
    bfile_pre = BUDGETS / f"{cwd_slug(cwd)}.json"
    if bfile_pre.is_file() and not force:
        try:
            prev = json.loads(bfile_pre.read_text())
            prev_owner = prev.get("owner_sid")
            declared_prev = parse_ts(prev.get("declared_at"))
            fresh = (declared_prev is not None and
                     (datetime.now(timezone.utc) - declared_prev).total_seconds() < 86400)
            if prev.get("status") == "open" and fresh:
                if prev_owner and owner and prev_owner != owner:
                    sys.exit(f"budget-open refused: another session ({prev_owner[:8]}…, "
                             f"task '{prev.get('task')}') has an OPEN budget for "
                             f"this cwd. Overwriting it would destroy its "
                             f"enforcement. Use --force only if you know that "
                             f"session is dead, or work from a separate "
                             f"cwd/worktree.")
                # Stessa sessione (o owner assente): sovrascrivere in silenzio
                # azzera declared_at (la baseline dell'enforcement riparte) e
                # perde warned/decision record del budget precedente. La
                # correzione di stima è legittima ma passa da un close
                # esplicito, che resta nel decision record.
                sys.exit(f"budget-open refused: a budget is already OPEN for "
                         f"this cwd (task '{prev.get('task')}'). Re-opening "
                         f"would reset the enforcement baseline and drop the "
                         f"previous decision record. Close it first "
                         f"(budget-close --outcome abandoned), then re-open "
                         f"with the revised estimate — or use --force "
                         f"deliberately.")
        except (json.JSONDecodeError, OSError):
            pass  # file corrotto: la nuova open lo rimpiazza (atomicamente)
    budget = {
        "task": opts["--task"],
        "type": opts["--type"],
        "approach": opts["--approach"],
        "fallback": opts["--fallback"],
        "route": opts["--route"],
        "reason": opts["--reason"],
        "alternative": opts["--alternative"],
        # effort dichiarato: leva reale solo se la delega usa un agent con
        # effort pinnato (fd-executor/fd-verifier); il gate confronta i due.
        "effort": opts["--effort"],
        # verify: evidenza di accettazione dichiarata (comando/checklist) —
        # il "done verificabile" del kernel reso machine-readable; il gate
        # avvisa (mai nega) se assente. data_class: restricted BLOCCA le
        # rotte esterne (external-exec/cross-verify) deterministicamente.
        "verify": opts["--verify"],
        "data_class": opts["--data-class"],
        # priority incident: questa sessione ha la precedenza sulla quota —
        # le ALTRE sessioni dello stesso account vedono negati i nuovi
        # fan-out finche' il flag vive (scadenza automatica, vedi PRIORITY).
        "priority": opts["--priority"] or "normal",
        "parent_session": (safe_sid(os.environ.get("CLAUDE_CODE_SESSION_ID"))
                           if opts["--route"] == "bg-session" else None),
        # paths: perimetro scritture dichiarato (glob fnmatch, virgole) —
        # enforced dal hook perimeter-gate su Write/Edit dentro il progetto;
        # si estende solo con budget-amend (emendamento esplicito, loggato).
        "paths": [p.strip() for p in (opts["--paths"] or "").split(",")
                  if p.strip()] or None,
        # `--paths none` su una rotta che delega: rinuncia DICHIARATA, non
        # un'omissione. Resta nella ricevuta perche' si veda a posteriori.
        "paths_waived": bool(opts.get("--paths-waived")) or None,
        "expected_output_tokens": exp_out,
        "expected_input_tokens": exp_in,
        # agents: fan-out dichiarato — decision record e denominatore per la
        # calibrazione per-agente del report (assente = non dichiarato).
        "agents": n_agents or None,
        # cost_ack: l'utente ha già approvato un task sopra la soglia di costo
        # (checkpoint del gate presentato e accettato) → il gate non ri-chiede.
        "cost_ack": cost_ack,
        # owner_sid: lease di sessione — il reaper chiude i budget PROPRI
        # subito e quelli altrui mai (salvo orfani >24h); budget-open non
        # calpesta budget open altrui freschi.
        "owner_sid": owner,
        "declared_at": now_iso(),
        "cwd": str(cwd),
        "status": "open",
    }
    rel = type_reliability(opts["--type"])
    if rel:
        budget["reliability"] = {k: rel[k] for k in ("tier", "n", "failed", "strained")}
    # Stime calibrate: il fattore del tipo entra nel budget come SUGGERIMENTO;
    # expected_output_tokens resta la cifra dichiarata. Nel task_close si
    # potra' misurare se il suggerimento viene poi adottato.
    cal = calibration_for(opts["--type"], exp_out)
    if cal:
        budget["calibration"] = cal
    bfile = BUDGETS / f"{cwd_slug(cwd)}.json"
    with budget_lock(bfile):
        write_json_atomic(bfile, budget)
    log_event("task_open", budget, cwd=cwd)
    print(f"budget open: {bfile}")
    # /goal (Claude Code 2.1.282): la condizione di sessione giudicata da un
    # modello a ogni Stop. Un --verify COMANDO lo esegue gia' lo Stop hook, a
    # zero token: doppiarlo nel goal costerebbe una chiamata per turno. Una
    # CHECKLIST in prosa invece nessun hook la puo' eseguire: il goal nativo
    # e' il giudice che manca. Decisione in docs/goal-verify-2026-09-25.md.
    try:
        if budget.get("verify"):
            spec = importlib.util.spec_from_file_location(
                "stop_budget_check", Path(__file__).with_name("stop-budget-check.py"))
            sbc = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(sbc)
            if not sbc.verify_command(budget):
                print("FD ◎ verify is a checklist, not a command: the Stop hook cannot run it. "
                      f"`/goal {budget['verify']}` hands it to the native goal check "
                      "(model-judged at every stop, blocks stopping until met, auto-clears).")
    except Exception:
        pass
    if budget.get("priority") == "incident":
        priority_set(budget, cwd)
        print(f"FD ▲ incident priority on: other sessions on this account get "
              f"their new fan-outs held while the five-hour window is above "
              f"{PRIORITY_WINDOW_PCT:.0f}% (without that window, while the weekly pace is under "
              f"pressure) — expires in {PRIORITY_TTL_S // 3600} h "
              f"or at budget-close.")
    # E3: memoria dei precedenti dello stesso tipo, al momento giusto.
    sim = similar_tasks_line(budget.get("type"), budget.get("declared_at"))
    if sim:
        print("FD ≈ " + sim)
    rline = reliability_line(rel, budget.get("type"))
    if rline:
        print(rline)
    cline = calibration_line(budget.get("calibration"), budget.get("type"), exp_out)
    if cline:
        print(cline)
    # Stima in USD (opt-in, mai inventata): solo se l'utente ha dichiarato il
    # listino in pricing.json ({"input_usd_per_mtok": N}). La stima eq è in
    # input-equivalenti di listino, quindi USD = eq × prezzo input. Utile per
    # allineare il paracadute nativo --max-budget-usd delle sessioni headless.
    try:
        pricing = json.loads((BASE / "pricing.json").read_text())
        per_mtok = float(pricing.get("input_usd_per_mtok"))
        est_eq = eq_tokens(max(exp_in, 0), exp_out, 0, 0)
        usd = est_eq / 1_000_000 * per_mtok
        print(f"  estimated ceiling ≈ ${usd:.2f} at declared list price "
              f"({est_eq:,} eq × ${per_mtok:g}/Mtok input) — for headless "
              f"batch sessions consider the native belt: "
              f"claude --max-budget-usd {max(usd * 3, 1):.0f}")
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        pass  # nessun listino dichiarato: niente numeri inventati


def resolve_budget_file(cwd_opt):
    """Risoluzione SESSION-FIRST del budget file per close/amend (incidente
    2026-08-21: un cd residuo nella shell ha fatto chiudere con outcome ok il
    budget stantio di un ALTRO cwd). Regole:
    - --cwd esplicito = intento dichiarato: slug diretto, nessun filtro;
    - senza --cwd, con CLAUDE_CODE_SESSION_ID nell'env: il budget open/flagged
      di QUESTA sessione vince sul cwd del processo (avviso se differiscono;
      più d'uno → ambiguo, si chiede --cwd);
    - fallback slug del cwd corrente, ma il budget FRESCO (<24h, stessa soglia
      orfano del lease di budget-open) di un'altra sessione si rifiuta:
      chiuderlo distruggerebbe il suo enforcement/post-mortem;
    - env senza session id → comportamento legacy, identico a prima.
    Ritorna (cwd, bfile): il cwd del budget risolto, così log_event e ricevuta
    portano il cwd giusto anche quando il processo sta altrove."""
    if cwd_opt:
        return cwd_opt, BUDGETS / f"{cwd_slug(cwd_opt)}.json"
    cwd = os.getcwd()
    sid = safe_sid(os.environ.get("CLAUDE_CODE_SESSION_ID"))
    if sid and BUDGETS.is_dir():
        mine = []
        for p in sorted(BUDGETS.glob("*.json")):
            if p.name.endswith(".state.json"):
                continue
            try:
                b = json.loads(p.read_text())
            except (json.JSONDecodeError, OSError):
                continue
            if b.get("status") in ("open", "flagged") \
                    and b.get("owner_sid") == sid:
                mine.append((p, b))
        if len(mine) == 1:
            p, b = mine[0]
            bcwd = b.get("cwd")
            if bcwd and str(bcwd) != str(cwd):
                print(f"FD nota: budget di questa sessione dichiarato in "
                      f"{bcwd} (processo in {cwd}) — risolto per sessione")
                return str(bcwd), p
            return cwd, p
        if len(mine) > 1:
            tasks = ", ".join(f"'{(b.get('task') or '?')[:40]}'"
                              for _, b in mine)
            sys.exit(f"budget ambiguo: questa sessione ha "
                     f"{len(mine)} budget aperti ({tasks}) — "
                     f"usa --cwd per indicare quale")
    bfile = BUDGETS / f"{cwd_slug(cwd)}.json"
    if sid and bfile.is_file():
        try:
            b = json.loads(bfile.read_text())
            other = b.get("owner_sid")
            declared = parse_ts(b.get("declared_at"))
            fresh = (declared is not None and
                     (datetime.now(timezone.utc) - declared)
                     .total_seconds() < 86400)
            if other and other != sid and fresh \
                    and b.get("status") in ("open", "flagged"):
                sys.exit(f"refused: il budget di questo cwd appartiene a "
                         f"un'altra sessione ({other[:8]}…, task "
                         f"'{b.get('task')}') ed è fresco (<24h) — "
                         f"--cwd esplicito solo se sai che è morta; "
                         f">24h diventa orfano e si chiude senza flag")
        except (json.JSONDecodeError, OSError):
            pass
    return cwd, bfile


def _amend_read(bfile):
    """Il budget com'è ora, da chiamare sotto budget_lock; esce se non è più aperto."""
    budget = json.loads(bfile.read_text())
    if budget.get("status") != "open":
        sys.exit(f"budget-amend aborted: budget status changed to "
                 f"'{budget.get('status')}' meanwhile — resolve that first")
    return budget


def cmd_budget_amend(args):
    """Emendamento ESPLICITO del perimetro del budget aperto: il deny del
    perimeter-gate non si aggira, si emenda — e l'emendamento resta nel
    decision record (quante volte il lavoro reale sfonda il perimetro
    dichiarato è un dato di calibrazione, come le stime)."""
    opts = parse_opts(args, {"--add-paths": None, "--reason": None,
                             "--cwd": None, "--route": None, "--verify": None})
    if not opts["--add-paths"] and not opts["--route"] and not opts["--verify"]:
        sys.exit("budget-amend requires --add-paths \"glob[,glob]\", --route ROUTE "
                 "and/or --verify \"command\"")
    cwd, bfile = resolve_budget_file(opts["--cwd"])
    if not bfile.is_file():
        sys.exit(f"nessun budget file: {bfile}")
    budget = json.loads(bfile.read_text())
    if budget.get("status") != "open":
        sys.exit("budget-amend requires an OPEN budget")
    if opts["--verify"]:
        # Il controllo si corregge senza chiudere il budget (la baseline
        # dell'enforcement resta), ma passa dallo stesso lint di budget-open e
        # resta negli emendamenti: quante volte il done dichiarato cambia a
        # meta' lavoro e' un dato, come i perimetri sfondati.
        vkind, vreason = verify_lint().classify(opts["--verify"], budget.get("cwd") or cwd)
        if vkind != "command":
            sys.exit(vreason)
        with budget_lock(bfile):
            budget = _amend_read(bfile)
            prev = budget.get("verify")
            budget["verify"] = opts["--verify"]
            budget.setdefault("amendments", []).append({
                "verify": opts["--verify"], "from": prev, "reason": opts["--reason"],
                "at": now_iso()})
            write_json_atomic(bfile, budget)
        print(f"verify amended: {opts['--verify']}")
        if not opts["--add-paths"] and not opts["--route"]:
            return
    if opts["--route"]:
        # Cambio di rotta a meta' task = reversal (decisione iniziale
        # falsificata, non errore): loggato, e il budget ricorda la rotta nuova.
        if opts["--route"] not in ("inline", "workflow", "script", "agent", "external"):
            sys.exit("invalid --route")
        with budget_lock(bfile):
            budget = _amend_read(bfile)
            prev = budget.get("route")
            budget["route"] = opts["--route"]
            budget.setdefault("amendments", []).append({
                "route": opts["--route"], "from": prev, "reason": opts["--reason"],
                "ts": now_iso()})
            write_json_atomic(bfile, budget)
        log_event("reversal", {"from": prev or "?", "to": opts["--route"],
                               "reason": opts["--reason"], "kind": "route",
                               "at": "budget-amend"}, cwd=cwd)
        if not opts["--add-paths"]:
            print(f"route amended: {prev or '?'} → {opts['--route']} (reversal logged)")
            return
    new = [p.strip() for p in opts["--add-paths"].split(",") if p.strip()]
    # Lettura FRESCA sotto lock: uno Stop hook concorrente può aver flaggato il
    # budget — sovrascrivere riaprirebbe un budget bloccato.
    with budget_lock(bfile):
        budget = _amend_read(bfile)
        paths = budget.get("paths") or []
        budget["paths"] = paths + [p for p in new if p not in paths]
        budget.setdefault("amendments", []).append(
            {"added": new, "reason": opts["--reason"], "at": now_iso()})
        write_json_atomic(bfile, budget)
    log_event("perimeter_amend", {"added": new, "reason": opts["--reason"],
                                  "task": budget.get("task")}, cwd=cwd)
    print(f"perimeter amended: +{', '.join(new)}")


def fmt(n):
    """1234567 → '1.234.567' (separatore italiano, come la statusline)."""
    return f"{n:,.0f}".replace(",", ".")


# ---------- broker di quota tra sessioni (D.3.4) ----------
PRIORITY_FILE = BASE / "priority.json"
PRIORITY_TTL_S = 2 * 3600       # flag dimenticato: muore da solo
PRIORITY_WINDOW_PCT = 50.0      # sotto: quota abbondante, nessun freno


def account_key():
    return hashlib.sha256((os.environ.get("CLAUDE_CONFIG_DIR")
                           or str(Path.home() / ".claude")).encode()).hexdigest()[:8]


def priority_set(budget, cwd):
    """Scrive il flag di precedenza (una sessione per account alla volta)."""
    try:
        PRIORITY_FILE.write_text(json.dumps({
            "task": budget.get("task"), "session_id": budget.get("owner_sid"),
            "account": account_key(), "cwd": str(cwd), "since": now_iso(),
            "expires_at": (datetime.now(timezone.utc)
                           + timedelta(seconds=PRIORITY_TTL_S)).isoformat(),
        }, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def priority_active(session_id=None):
    """Il flag vivo di UN'ALTRA sessione dello stesso account, o None.
    Scaduto → rimosso e None (fail-open: un flag vecchio non frena nulla)."""
    try:
        if not PRIORITY_FILE.is_file():
            return None
        pr = json.loads(PRIORITY_FILE.read_text(encoding="utf-8"))
        exp = datetime.fromisoformat(str(pr.get("expires_at")))
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) >= exp:
            PRIORITY_FILE.unlink(missing_ok=True)
            return None
        if pr.get("account") != account_key():
            return None
        if session_id and pr.get("session_id") == session_id:
            return None
        return pr
    except Exception:
        return None


def priority_clear(session_id=None, cwd=None):
    """A budget-close: rimuove il flag se e' di questa sessione (o cwd)."""
    try:
        if not PRIORITY_FILE.is_file():
            return
        pr = json.loads(PRIORITY_FILE.read_text(encoding="utf-8"))
        if (session_id and pr.get("session_id") == session_id) or \
                (cwd and str(pr.get("cwd")) == str(cwd)):
            PRIORITY_FILE.unlink(missing_ok=True)
    except Exception:
        pass


def ratio_words(actual, expected):
    """Rapporto consuntivo/stima in PAROLE (nessuna sigla a schermo)."""
    if not expected or actual is None:
        return None
    r = actual / expected
    if r < 0.4:
        return "cost about a third of the estimate"
    if r < 0.7:
        return "cost about half the estimate"
    if r < 1.3:
        return "cost about what was estimated"
    if r < 3:
        return f"cost {r:.1f} times the estimate"
    return f"cost more than three times the estimate ({r:.1f}×)"


def duration_words(budget):
    """Durata del task dall'apertura alla chiusura del budget: «12 min» sotto
    le due ore, poi «2 h 5 min». None se una delle due date manca."""
    try:
        mins = int((parse_ts(budget.get("closed_at"))
                    - parse_ts(budget.get("declared_at"))).total_seconds() // 60)
    except TypeError:  # data assente, o una con fuso orario e una senza
        return None
    return f"{mins} min" if mins < 120 else f"{mins // 60} h {mins % 60} min"


def verify_words(budget):
    """Esito del --verify come l'ha lasciato lo Stop hook, in parole."""
    vrc = budget.get("verify_rc")
    if vrc is None:
        return "not run"
    if vrc == 0:
        return "passed"
    if vrc == "timeout":
        return "timed out"
    return f"FAILED (exit {vrc})"


def tokens_words(out, inp):
    """«160 output tokens, 30.000 input tokens»; stringa vuota senza nessuno
    dei due (input 0 = non dichiarato, come in budget-open)."""
    parts = [f"{fmt(out)} output tokens"] if out is not None else []
    if inp:
        parts.append(f"{fmt(inp)} input tokens")
    return ", ".join(parts)


def subagent_state(sid):
    """State del misuratore deleghe per la sessione (subagent-meter.py):
    conteggi, tipi, esiti. {} se assente."""
    if not sid:
        return {}
    safe = "".join(c if (c.isalnum() or c in "-_") else "-" for c in str(sid))[:120]
    try:
        return json.loads((BASE / "subagents" / f"{safe}.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def external_calls_since(sid, cwd, since_iso):
    """Chiamate esterne (external_exec) del task: per sessione se nota,
    altrimenti per cwd da declared_at. {provider: n}."""
    out = {}
    try:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=1.0)
        if sid:
            rows = con.execute("SELECT payload FROM events WHERE event='external_exec' "
                               "AND session_id=? AND ts>=?", (sid, since_iso or "")).fetchall()
        else:
            rows = con.execute("SELECT payload FROM events WHERE event='external_exec' "
                               "AND cwd=? AND ts>=?", (str(cwd), since_iso or "")).fetchall()
        con.close()
        for (pl,) in rows:
            prov = (json.loads(pl).get("provider") or "?")
            out[prov] = out.get(prov, 0) + 1
    except Exception:
        pass
    return out


def receipt_lines(budget, cwd, sid):
    """Ricevuta LEGGIBILE del task chiuso: cosa era, cosa è costato, chi ha
    eseguito, com'è stato verificato, cosa è uscito dalla macchina. Ogni
    pezzo accessorio assente viene omesso, mai stimato; preventivo, consumo
    ed esito della verifica ci sono sempre, e se mancano la riga lo dice.
    Ritorna (riga_di_chiusura, righe_dettaglio)."""
    outcome = budget.get("outcome") or "?"
    head = {"ok": "Closed fine", "flagged": "Closed flagged (post-mortem due)",
            "abandoned": "Closed as abandoned"}.get(outcome, f"Closed ({outcome})")
    bits = []
    rw = ratio_words(budget.get("actual_output_tokens"),
                     budget.get("expected_output_tokens"))
    if rw:
        bits.append(rw)
    st = subagent_state(sid)
    n_dlg = int(st.get("stopped") or 0) if st else 0
    oc = (st.get("outcomes") or {}) if st else {}
    if n_dlg:
        fails = sum(v for k, v in oc.items() if k in ("blocked", "needs_context", "abstain"))
        s_d = f"{n_dlg} delegation{'s' if n_dlg != 1 else ''}"
        if fails:
            s_d += f", {fails} failed"
        elif oc.get("unknown"):
            s_d += f", {oc['unknown']} without a status token"
        bits.append(s_d)
    elif budget.get("route") in ("agent", "workflow"):
        bits.append("no delegation recorded")
    reopens = budget.get("reopens")
    if reopens is not None:
        bits.append("no file reopened" if not reopens else
                    f"{reopens} file reopen{'s' if reopens != 1 else ''}")
    if budget.get("verify"):
        bits.append(f"verification {verify_words(budget)}")
    ext = external_calls_since(sid, cwd, budget.get("declared_at"))
    if ext:
        bits.append("external: " + ", ".join(f"{k} ×{v}" for k, v in sorted(ext.items())))
    dur = duration_words(budget)
    if dur:
        bits.append(dur)
    line = f"{head}: {budget.get('task')}" + (" — " + ", ".join(bits) + "." if bits else ".")

    detail = []
    what = " / ".join(x for x in (budget.get("type"), budget.get("route"),
                                  f"effort {budget['effort']}" if budget.get("effort") else None) if x)
    if what:
        detail.append(f"what: {what}")
    # Il nucleo della ricevuta (1.60): preventivo, consumo ed esito della
    # verifica sempre presenti. «not measured» è un fatto; una riga omessa
    # lascerebbe il dubbio a chi la legge (collega, cliente).
    detail.append("estimate: " + (tokens_words(budget.get("expected_output_tokens"),
                                               budget.get("expected_input_tokens"))
                                  or "not declared"))
    cal = budget.get("calibration") or {}
    if cal.get("suggested_output_tokens"):
        detail.append(f"calibration: suggested {fmt(cal['suggested_output_tokens'])} output tokens "
                      f"(×{cal.get('factor')} on {cal.get('n')} tasks of this type), not applied")
    detail.append("actual: " + (tokens_words(budget.get("actual_output_tokens"),
                                             budget.get("actual_input_tokens"))
                                or "not measured"))
    if budget.get("actual_eq_tokens"):
        crm = budget.get("cache_read_by_model") or {}
        models = ", ".join(sorted(crm)) if crm else None
        detail.append(f"cost: {fmt(budget['actual_eq_tokens'])} eq"
                      + (f" (cache read on {models})" if models else ""))
    if budget.get("verify"):
        detail.append(f"verification: {budget['verify']} — {verify_words(budget)}")
    else:
        detail.append("verification: none declared")
    if budget.get("verifier_ran"):
        detail.append(f"verifier: {VERIFIER_AGENT} ran during the task")
    elif budget.get("no_verifier"):
        detail.append(f"verifier: skipped — {budget['no_verifier']}")
    if st and st.get("by_type"):
        who = ", ".join(f"{t} ×{n}" for t, n in sorted(st["by_type"].items(), key=lambda x: -x[1]))
        detail.append(f"executors: {who}")
    for lb in (st.get("last_blocked") or [])[-3:] if st else []:
        detail.append(f"  {lb.get('status', '?').upper()} from {lb.get('agent_type')}: "
                      f"{lb.get('blocker') or '(no blocker line)'}")
    for sw in budget.get("model_switches") or []:
        inv = sw.get("involuntary")
        detail.append(f"model switch: {sw.get('from')} → {sw.get('to')}"
                      + (f" with {fmt(sw['context_tokens'])} tokens of context" if sw.get("context_tokens") else "")
                      + (f" — involuntary ({inv}{', ' + sw['category'] if sw.get('category') else ''})"
                         if inv else ""))
    if budget.get("parent_session"):
        detail.append(f"opened by parent session {str(budget['parent_session'])[:8]} (bg-session route)")
    if budget.get("data_class"):
        detail.append(f"data class: {budget['data_class']}")
    if budget.get("paths"):
        detail.append("write perimeter: " + ", ".join(budget["paths"]))
    elif budget.get("paths_waived"):
        detail.append("write perimeter: waived on purpose (--paths none)")
    return line, detail


def cmd_budget_close(args):
    opts = parse_opts(args, {"--outcome": "ok", "--cwd": None,
                             "--actual-output": None, "--no-verifier": None})
    cwd, bfile = resolve_budget_file(opts["--cwd"])
    if not bfile.is_file():
        sys.exit(f"nessun budget file: {bfile}")
    budget = json.loads(bfile.read_text())
    # Tipo fragile (B, 03/10/2026): un «ok» passa solo con un fd-verifier
    # concluso nella sessione dopo l'apertura, o con una rinuncia motivata
    # che resta nella ricevuta. flagged/abandoned non chiedono niente.
    if (opts["--outcome"] == "ok" and budget.get("status") == "open"
            and (budget.get("reliability") or {}).get("tier") == "fragile"):
        if opts["--no-verifier"]:
            budget["no_verifier"] = opts["--no-verifier"]
        elif verifier_ran(budget):
            budget["verifier_ran"] = True
        else:
            r = budget["reliability"]
            sys.exit(f"budget-close refused: task type '{budget.get('type')}' is fragile "
                     f"({r.get('failed')} of the last {r.get('n')} failed, "
                     f"{r.get('strained')} more had a hard path) and no "
                     f"{VERIFIER_AGENT} ran on this task. Run one on the result, "
                     f"or close with --no-verifier \"reason\" (kept in the receipt), "
                     f"or --outcome flagged|abandoned.")
    budget["status"] = "closed"
    budget["outcome"] = opts["--outcome"]
    budget["closed_at"] = now_iso()
    close_sid = None  # dallo state dello Stop hook: attribuzione di sessione
    if opts["--actual-output"]:
        budget["actual_output_tokens"] = int(opts["--actual-output"])
    # Consuntivo dallo state file dello Stop hook (stessa contabilità
    # dell'enforcement): senza questo, ogni chiusura butta via l'actual e la
    # calibrazione delle stime resta impossibile. Esplicito vince su misurato.
    sfile = bfile.with_name(bfile.stem + ".state.json")
    if sfile.is_file():
        try:
            st = json.loads(sfile.read_text())
            if st.get("declared") == budget.get("declared_at"):
                close_sid = st.get("sid") or None
                # out/inp = main transcript; wf_out/wf_inp = agenti Workflow
                # (stessa contabilità dell'enforcement Stop, che li somma).
                budget.setdefault("actual_output_tokens",
                                  int(st.get("out") or 0) + int(st.get("wf_out") or 0))
                budget.setdefault("actual_input_tokens",
                                  int(st.get("inp") or 0) + int(st.get("wf_inp") or 0))
                # Consuntivo in eq (taratura soglie: vedi EQ_MULT). inp dello
                # state include cache_create → si scorpora coi campi cc/cr.
                _cr = int(st.get("cr") or 0) + int(st.get("wf_cr") or 0)
                _cc = int(st.get("cc") or 0) + int(st.get("wf_cc") or 0)
                _in = int(st.get("inp") or 0) + int(st.get("wf_inp") or 0)
                _out = int(st.get("out") or 0) + int(st.get("wf_out") or 0)
                _crm = {}
                for key in ("cr_by_model", "wf_cr_by_model"):
                    for m, v in (st.get(key) or {}).items():
                        _crm[m] = _crm.get(m, 0) + int(v or 0)
                _cc1h = int(st.get("cc1h") or 0) + int(st.get("wf_cc1h") or 0)
                budget.setdefault("actual_eq_tokens",
                                  eq_tokens(max(_in - _cc, 0), _out, _cr, _cc,
                                            cr_by_model=_crm or None, cc_1h=_cc1h))
                if _crm:
                    budget.setdefault("cache_read_by_model", _crm)
                # Rework del task (contato dallo Stop hook nello stesso scan):
                # nel task_close alimenta la vista per-tipo del report — un
                # tipo che riapre sempre = contratto/contesto sistematicamente
                # incompleto, non esecutore scarso.
                rew = rework_stats(st.get("rw") or {})
                if rew:
                    budget.setdefault("reopens", rew["reopens"])
                    budget.setdefault("rework_worst", rew["worst"])
                # Esito del verify eseguibile (Stop hook, C1.6): in ricevuta.
                if st.get("verify_rc") is not None:
                    budget.setdefault("verify_rc", st.get("verify_rc"))
                    budget.setdefault("verify_at", st.get("verify_at"))
        except (json.JSONDecodeError, OSError, ValueError):
            pass
    with budget_lock(bfile):
        # Quanto è cambiato su disco dopo la lettura (emendamenti, riserve) resta
        # nella ricevuta; la chiusura decide solo i campi che ha scritto lei.
        try:
            disk = json.loads(bfile.read_text())
            if disk.get("declared_at") == budget.get("declared_at"):
                for k in ("paths", "amendments", "verify", "route"):
                    if k in disk:
                        budget[k] = disk[k]
                for k, v in disk.items():
                    budget.setdefault(k, v)
        except (json.JSONDecodeError, OSError):
            pass
        write_json_atomic(bfile, budget)
    if budget.get("priority") == "incident":
        priority_clear(budget.get("owner_sid"), cwd)
    # Lo state file dello Stop incrementale è chiavato su declared_at: a
    # budget chiuso è morto — rimuoverlo evita accumulo, non serve migrarlo.
    try:
        sfile.unlink()
    except OSError:
        pass
    log_event("task_close", budget, session_id=close_sid, cwd=cwd)
    # Ricevuta locale (provenance): snapshot machine-readable del task chiuso
    # — stima vs consuntivo, contratto verify, perimetro, emendamenti, esito.
    # Zero token modello: la scrive questo script, nessuno la rilegge se non
    # per audit. Cap 200 file (le più vecchie muoiono).
    rdir = BUDGETS.parent / "receipts"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    try:
        rdir.mkdir(parents=True, exist_ok=True)
        receipt = {k: budget.get(k) for k in (
            "task", "type", "route", "effort", "expected_output_tokens",
            "expected_input_tokens", "actual_output_tokens",
            "actual_input_tokens", "outcome", "verify", "data_class",
            "paths", "amendments", "declared_at", "closed_at", "owner_sid",
            "reopens", "rework_worst", "reliability", "verifier_ran",
            "no_verifier", "calibration")}
        receipt["cwd"] = cwd
        try:
            receipt["plugin_version"] = json.loads(
                (Path(__file__).parent.parent / ".claude-plugin"
                 / "plugin.json").read_text()).get("version")
        except (json.JSONDecodeError, OSError):
            pass
        (rdir / f"{cwd_slug(cwd)}-{stamp}.json").write_text(
            json.dumps(receipt, ensure_ascii=False, indent=1))
        old = sorted(rdir.glob("*.json"), key=lambda p: p.stat().st_mtime)
        for p in old[:-200]:
            p.unlink()
            p.with_suffix(".md").unlink(missing_ok=True)
    except Exception:
        pass
    # Ricevuta LEGGIBILE (1.39): la stessa chiusura in parole, per chi non
    # legge JSON — collega, cliente, la sessione che riparte da qui. Dalla
    # 1.60 porta anche apertura, chiusura e durata, e se ne stampa il
    # percorso: si allega così com'è, senza riscriverla a mano.
    line, detail = receipt_lines(budget, cwd, close_sid or budget.get("owner_sid"))
    md_path, md_error = rdir / f"{cwd_slug(cwd)}-{stamp}.md", None
    try:
        md = [f"# {line}", "",
              f"- opened: {budget.get('declared_at')}",
              f"- closed: {budget.get('closed_at')}",
              f"- duration: {duration_words(budget) or 'not recorded'}",
              f"- where: {cwd}"]
        md += [f"- {d.strip()}" for d in detail]
        md_path.write_text("\n".join(md) + "\n", encoding="utf-8")
    except Exception as e:
        md_error = e
    print(line)
    for d in detail:
        print("  " + d)
    print(f"  receipt: {md_path}" if md_error is None
          else f"  receipt: not written ({md_error})")
    promo = promotion_question(budget, cwd)
    if promo:
        print("  " + promo)


def promotion_question(budget, cwd):
    """La promozione a script non e' osservabile da un hook: nessun evento puo'
    dedurre che un lavoro deterministico meritava un file .py. Percio' non e'
    una regola in prosa (misurato il 14/09/2026: 0 `script_promotion` in 30
    giorni) ma una DOMANDA posta qui, nel momento in cui l'evidenza esiste:
    il tipo appena chiuso ricorre per la seconda volta su rotta modello, che
    e' la stessa soglia della coda in `report`. Best-effort: un errore di
    lettura non deve mai disturbare la chiusura di un budget."""
    t = (budget or {}).get("type")
    if not t or budget.get("outcome") != "ok" or (budget.get("route") or "") == "script":
        return None
    try:
        import sqlite3
        con = sqlite3.connect(DB_PATH, timeout=1.0)
        con.execute("PRAGMA busy_timeout=1000")
        n = 0
        for (p,) in con.execute(
                "SELECT payload FROM events WHERE event='task_close' "
                "AND ts > datetime('now','-90 days')"):
            try:
                d = json.loads(p)
            except Exception:
                continue
            if (d.get("type") == t and d.get("outcome") == "ok"
                    and (d.get("route") or "") != "script"):
                n += 1
        con.close()
    except Exception:
        return None
    if n < 2:
        return None
    return (f"script promotion: «{t}» chiuso ok {n} volte su rotta modello. "
            f"Il nucleo e' deterministico? Allora vale un file in tools/ e una "
            f"riga nel playbook — da qui in poi e' rotta script, costo zero. "
            f"Se non lo e', o l'interfaccia e' instabile, non promuovere: "
            f"`fd-telemetry.py log script_promotion --json "
            f"'{{\"script\":\"...\",\"tokens_pre_promotion\":N}}'` quando lo fai.")


ALLOWED_EVENTS ={"task_open", "task_close", "budget_flag", "retry", "escalation",
                  "script_promotion", "verification", "session_summary", "reversal",
                  "schema_anomaly", "external_exec"}


def cmd_log(args):
    if not args:
        sys.exit(f"log requires EVENT among: {', '.join(sorted(ALLOWED_EVENTS))}")
    event = args.pop(0)
    if event not in ALLOWED_EVENTS:
        sys.exit(f"event not allowed: {event} (no subjective metrics)")
    opts = parse_opts(args, {"--json": "{}", "--session-id": None, "--cwd": None})
    try:
        payload = json.loads(opts["--json"])
    except json.JSONDecodeError as e:
        sys.exit(f"invalid --json: {e}")
    log_event(event, payload, session_id=opts["--session-id"], cwd=opts["--cwd"])
    print(f"logged: {event}")


REAP_MIN_AGE_S = 6 * 3600     # legacy senza owner: sotto, non toccare
REAP_FOREIGN_AGE_S = 24 * 3600  # budget di ALTRA sessione: orfano solo oltre


def reap_open_budget(cwd, session_id=None):
    """SessionEnd: un budget ancora 'open' che il modello non ha chiuso è orfano.
    Lo chiudo come abandoned così un Stop hook di una sessione futura non agisce
    su un budget morto e il report non resta falsato da un task svanito in
    silenzio. Tocco SOLO status=open — flagged/closed/stale restano intatti.
    Semantica di LEASE (owner_sid scritto da budget-open):
    - budget MIO (owner == sessione che finisce) → chiudo subito, a qualunque
      età: la sessione muore, il suo budget con lei;
    - budget di un'ALTRA sessione → solo se più vecchio di 24h (orfano di
      sessione crashata): mai spegnere l'enforcement di una concorrente viva;
    - senza owner (legacy/env assente) → orizzonte prudente 6h.
    Best-effort: non deve mai far fallire la session-summary."""
    if not cwd:
        return
    bfile = BUDGETS / f"{cwd_slug(cwd)}.json"
    if not bfile.is_file():
        return
    try:
        with budget_lock(bfile):
            budget = json.loads(bfile.read_text())
            if budget.get("status") != "open":
                return
            declared = parse_ts(budget.get("declared_at"))
            age = (datetime.now(timezone.utc) - declared).total_seconds() if declared else None
            owner = budget.get("owner_sid")
            sid = safe_sid(session_id)
            if owner and sid and owner == sid:
                pass  # mio: chiudi subito
            elif owner:
                if age is None or age < REAP_FOREIGN_AGE_S:
                    return  # di un'altra sessione, non orfano: non toccare
            elif age is not None and age < REAP_MIN_AGE_S:
                return  # legacy senza owner: orizzonte prudente
            budget["status"] = "closed"
            budget["outcome"] = "abandoned"
            budget["closed_at"] = now_iso()
            write_json_atomic(bfile, budget)
        log_event("task_close", budget, cwd=cwd)
    except (json.JSONDecodeError, OSError):
        return


def reap_delegations(session_id):
    """SessionEnd: il registro deleghe serve solo allo statusline live —
    rimuovi quello della sessione + orfani >48h (sessioni crashate).
    Best-effort, mai bloccante."""
    try:
        d = BASE / "delegations"
        if not d.is_dir():
            return
        session_id = safe_sid(session_id)  # sid nei path: allowlist o skip
        if session_id:
            for suffix in (".json", ".tok.json"):
                f = d / f"{session_id}{suffix}"
                if f.is_file():
                    f.unlink()
        cutoff = datetime.now(timezone.utc).timestamp() - 172800
        for f in d.glob("*.json"):
            if f.stat().st_mtime < cutoff:
                f.unlink()
    except OSError:
        return


def git_yield(cwd, first_ts):
    """Yield analysis (idea da CodeBurn): quanti commit + righe nette ha
    prodotto la sessione. Denominatore di RESA che manca: misuriamo il costo,
    non se la spesa ha prodotto lavoro tenuto. ALLARME diagnostico, MAI target:
    planning/debug legittimamente non committano — un token/commit alto NON
    condanna, segnala solo dove guardare. Best-effort: git assente o cwd non
    repo → None, mai bloccante."""
    if not cwd or not first_ts:
        return None
    try:
        import subprocess
        # Offset esplicito: senza, git interpreta il timestamp nel fuso locale
        # e su macchine non-UTC la finestra dei commit slitta dell'offset.
        since = first_ts.strftime("%Y-%m-%dT%H:%M:%S%z")
        inside = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--is-inside-work-tree"],
            capture_output=True, text=True, timeout=5)
        if inside.returncode != 0 or inside.stdout.strip() != "true":
            return None
        n = subprocess.run(
            ["git", "-C", str(cwd), "log", "--since", since, "--oneline"],
            capture_output=True, text=True, timeout=5)
        if n.returncode != 0:
            return None
        commits = [l for l in n.stdout.splitlines() if l.strip()]
        return {"commits": len(commits)}
    except Exception:
        return None


def reap_read_cache(session_id):
    """SessionEnd: pulizia LEGACY — read-dedup è stato ritirato in 1.18.0
    (misurato 0,0–0,1% dei Read bytes su 1278 sessioni reali; stessa misura
    di headroom, che ha rimosso il proprio equivalente). Il reaper resta per
    ripulire le read-cache/ di chi lo aveva abilitato. Best-effort."""
    try:
        d = BASE / "read-cache"
        if not d.is_dir():
            return
        import shutil
        session_id = safe_sid(session_id)  # sid nei path: allowlist o skip
        if session_id:
            sd = d / session_id
            if sd.is_dir():
                shutil.rmtree(sd, ignore_errors=True)
        cutoff = datetime.now(timezone.utc).timestamp() - 172800
        for sd in d.iterdir():
            if sd.is_dir() and sd.stat().st_mtime < cutoff:
                shutil.rmtree(sd, ignore_errors=True)
    except OSError:
        return


def cmd_session_summary(args):
    opts = parse_opts(args, {"--transcript": None, "--session-id": None, "--cwd": None})
    transcript, session_id, cwd = opts["--transcript"], opts["--session-id"], opts["--cwd"]
    if not transcript and not sys.stdin.isatty():
        # invocato come hook SessionEnd: input JSON su stdin
        try:
            data = json.load(sys.stdin)
        except json.JSONDecodeError:
            return
        transcript = data.get("transcript_path")
        session_id = data.get("session_id")
        cwd = data.get("cwd")
    reap_open_budget(cwd, session_id)  # prima del check transcript: l'orfano va mietuto comunque
    reap_delegations(session_id)
    reap_read_cache(session_id)
    if not transcript or not Path(transcript).is_file():
        return
    main_tot, sub_tot, n_sub, cache_resets, first_ts, last_ts, stats = \
        sum_transcript(Path(transcript))
    # Agenti Workflow: fusi nei totali subagent (le metriche derivate restano
    # un'unica contabilità di delega) ma anche riportati a parte nel payload —
    # l'allarme input-dominated del report ha bisogno del per-agente.
    wf_tot, n_wf = sum_workflow_agents(Path(transcript))
    for k in USAGE_KEYS:
        sub_tot[k] += wf_tot[k]
    sub_tot[CC_1H_KEY] = sub_tot.get(CC_1H_KEY, 0) + wf_tot.get(CC_1H_KEY, 0)
    n_sub += n_wf
    # Ogni quota di cache_read alla tariffa del SUO modello, agenti Workflow
    # compresi: senza, l'eq della sessione applicava a tutto la tariffa base.
    crm = dict(stats.get("cache_read_by_model") or {})
    for k, v in (wf_tot.get("cache_read_by_model") or {}).items():
        crm[k] = crm.get(k, 0) + v
    if crm:
        stats["cache_read_by_model"] = crm
    # Sentinella di schema: molti record validi ma zero usage o zero timestamp
    # riconosciuti = formato transcript cambiato → la summary conterebbe zeri
    # in silenzio. Logga l'anomalia (rumore nel report) e avvisa su stderr.
    n_rec = stats.get("n_records") or 0
    if n_rec >= SENTINEL_MIN_RECORDS and \
            ((stats.get("n_usage_records") or 0) == 0 or first_ts is None):
        missing = "usage" if (stats.get("n_usage_records") or 0) == 0 else "timestamp"
        log_event("schema_anomaly", {
            "source": "session-summary", "missing": missing,
            "n_records": n_rec, "transcript": str(transcript), "auto": True,
        }, session_id=session_id, cwd=cwd)
        print(f"fable-director schema sentinel: {n_rec} records but zero "
              f"recognized '{missing}' — transcript format changed? "
              f"Token accounting unreliable.", file=sys.stderr)
    inp = main_tot["input_tokens"] + sub_tot["input_tokens"]
    out = main_tot["output_tokens"] + sub_tot["output_tokens"]
    cr = main_tot["cache_read_input_tokens"] + sub_tot["cache_read_input_tokens"]
    cc = main_tot["cache_creation_input_tokens"] + sub_tot["cache_creation_input_tokens"]
    cc1h = main_tot.get(CC_1H_KEY, 0) + sub_tot.get(CC_1H_KEY, 0)
    payload = {
        "input_tokens": inp, "output_tokens": out,
        "cache_read": cr, "cache_creation": cc, "cache_creation_1h": cc1h,
        "main_output": main_tot["output_tokens"],
        "subagent_output": sub_tot["output_tokens"],
        "cache_resets": cache_resets,
        "duration_s": (last_ts - first_ts).total_seconds() if first_ts and last_ts else None,
        # account = basename del config dir (".claude" di default; qualunque
        # CLAUDE_CONFIG_DIR alternativo, es. ".claude-work"): la memoria di
        # apprendimento è UNICA e condivisa per design, ma il report può
        # distinguere le esperienze per account.
        "account": Path(os.environ.get("CLAUDE_CONFIG_DIR")
                        or Path.home() / ".claude").name,
        # Dal 22/10/2026 un messaggio su piu' righe conta una volta
        # (usage_increment): token e n_usage_records degli eventi senza
        # questa chiave valgono circa il doppio del vero.
        "usage_dedup": 1,
    }
    if n_wf:
        payload["wf_agents"] = n_wf
        payload["wf_output"] = wf_tot["output_tokens"]
        payload["wf_input_fresh"] = (wf_tot["input_tokens"]
                                     + wf_tot["cache_creation_input_tokens"])
        # Turni degli agenti Workflow con usage segnaposto (< 2.1.307): li'
        # wf_output e l'eq della sessione leggono basso.
        if wf_tot.get("placeholder_turns"):
            payload["wf_placeholder_turns"] = wf_tot["placeholder_turns"]
        if not stats.get("cc_version") and wf_tot.get("cc_version"):
            stats["cc_version"] = wf_tot["cc_version"]
    yld = git_yield(cwd, first_ts)
    if yld is not None:
        payload["commits"] = yld["commits"]
    payload.update(stats)
    payload.update(derived_metrics(inp, out, cr, cc,
                                   main_tot["output_tokens"],
                                   sub_tot["output_tokens"], n_sub,
                                   cr_by_model=crm or None, cc_1h=cc1h))
    log_event("session_summary", payload, session_id=session_id, cwd=cwd)


def cmd_report(args):
    opts = parse_opts(args, {"--days": "30"})
    days = int(opts["--days"])
    cutoff = datetime.now(timezone.utc).timestamp() - days * 86400
    con = open_db()
    rows = con.execute("SELECT ts, session_id, event, payload "
                       "FROM events ORDER BY ts").fetchall()
    con.close()
    events = []
    mcp_sid = []  # (sid, event, payload) dei soli eventi MCP attribuiti a una
    #               sessione: servono al join caricati/chiamati della sezione
    #               STOCK. Le righe storiche senza session_id restano fuori:
    #               dato assente, non zero.
    hint_sid = []  # (sid, event, payload) per il join control-arm hint→esito
    for ts, sid, event, payload in rows:
        dt = parse_ts(ts)
        if dt and dt.timestamp() < cutoff:
            continue
        try:
            p = json.loads(payload or "{}")
        except json.JSONDecodeError:
            continue
        events.append((event, p))
        if sid and event in ("mcp_schema_load", "mcp_meter"):
            mcp_sid.append((sid, event, p))
        if sid and event in ("route_hint", "task_close"):
            hint_sid.append((ts, sid, event, p))
    if not events:
        print(f"No events in the last {days} days.")
        return

    def fmt(n):
        return f"{n:,.0f}".replace(",", ".")

    print(f"# fable-director telemetry — last {days} days, {len(events)} events\n")

    sessions = [p for e, p in events if e == "session_summary"]
    if sessions:
        inp = sum(s.get("input_tokens") or 0 for s in sessions)
        out = sum(s.get("output_tokens") or 0 for s in sessions)
        cr = sum(s.get("cache_read") or 0 for s in sessions)
        cc = sum(s.get("cache_creation") or 0 for s in sessions)
        cc1h = sum(s.get("cache_creation_1h") or 0 for s in sessions)
        m_out = sum(s.get("main_output") or 0 for s in sessions)
        s_out = sum(s.get("subagent_output") or 0 for s in sessions)
        m = derived_metrics(inp, out, cr, cc, m_out, s_out,
                            sum(s.get("n_subagent_files") or 0 for s in sessions),
                            cc_1h=cc1h)
        print(f"Sessions: {len(sessions)} — input {fmt(inp)}, output {fmt(out)}, "
              f"cache_read {fmt(cr)}, cache_creation {fmt(cc)}")
        alarms = []
        if m["cache_hit_ratio"] is not None:
            inv = m["cache_investment"]
            inv_s = "∞ (mai riletta)" if inv is None else f"{inv:.2f}"
            print(f"cache_hit_ratio: {m['cache_hit_ratio']:.2f}  "
                  f"cache_efficiency: {m['cache_efficiency']:.2f}  "
                  f"cache_investment: {inv_s}")
            if m["cache_hit_ratio"] < 0.7:
                alarms.append("cache_hit_ratio < 0.7: prefisso instabile o sessioni troppo frammentate")
            if inv is not None and inv > 1:
                alarms.append("cache_investment > 1: si crea più cache di quanta se ne rilegga")
        if m["delegation_overhead"] is not None and s_out:
            coord = m["coordination_cost"]
            coord_s = "-" if coord is None else f"{coord:.2f}"
            print(f"delegation_overhead: {m['delegation_overhead']:.2f}  "
                  f"coordination_cost: {coord_s}")
            if coord is not None and coord > 1:
                alarms.append("coordination_cost > 1: l'orchestratore spende più dei subagenti")
        # Agenti Workflow: input fresco PER AGENTE come discriminante — sopra
        # ~100k/agente il corpus viene ri-letto cold da ogni agente (misurato
        # 2026-07-20: 267k/agente su audit legale, contro ~17k di solo
        # prefisso). L'allarme punta al rimedio, non al colpevole.
        wf_agents = sum(s.get("wf_agents") or 0 for s in sessions)
        if wf_agents:
            wf_in = sum(s.get("wf_input_fresh") or 0 for s in sessions)
            wf_out = sum(s.get("wf_output") or 0 for s in sessions)
            per_agent = wf_in / wf_agents
            print(f"workflow agents: {wf_agents} — output {fmt(wf_out)}, "
                  f"fresh input {fmt(wf_in)} (~{fmt(per_agent)}/agente)")
            if per_agent > 100_000:
                alarms.append(
                    f"workflow input-dominated: ~{fmt(per_agent)} fresh input/agente "
                    f"— corpus ri-letto cold da ogni agente? Pre-digest inline una "
                    f"volta e passa estratti mirati (skill delega-efficiente)")
        resets = sum(s.get("cache_resets") or 0 for s in sessions)
        if resets:
            alarms.append(f"cache-thrash: {resets} mid-session prefix resets "
                          f"(model switch/plugin edit/compact?) — diagnostic, never blocking")
        idle_c = sum(s.get("idle_compactions") or 0 for s in sessions)
        if idle_c:
            print(f"idle compactions: {idle_c} (Claude Code summarized a 200k+ session "
                  f"left idle ~54 min; not counted as cache resets — "
                  f"`\"idleCompaction\": false` in settings.json or, from 2.1.302, "
                  f"the \"Idle compaction\" row in /config turns it off)")
        sl = [s.get("skill_list_resent") or {} for s in sessions]
        sl_n = sum(x.get("n") or 0 for x in sl)
        if sl_n:
            sl_c = sum(x.get("after_compact") or 0 for x in sl)
            sl_ch = sum(x.get("chars") or 0 for x in sl)
            print(f"skill list sent again: {sl_n} time(s), {sl_c} after a compaction "
                  f"(~{fmt(sl_ch // sl_n)} characters each; Claude Code >= 2.1.304 sends "
                  f"it after every compaction — fewer skills, cheaper compactions)")
        # Yield: output token per commit prodotto. Solo sessioni con dato git
        # (git_yield → None su cwd non-repo). RESA, non target: sessioni di
        # planning/debug non committano legittimamente, non le condanna.
        with_git = [s for s in sessions if s.get("commits") is not None]
        commits = sum(s.get("commits") or 0 for s in with_git)
        if with_git:
            g_out = sum(s.get("output_tokens") or 0 for s in with_git)
            if commits:
                print(f"yield: {commits} commits from {len(with_git)} git sessions "
                      f"(~{fmt(g_out / commits)} output tokens/commit) — "
                      f"diagnostic YIELD, never a target: planning/debug do not commit")
            else:
                print(f"yield: 0 commits from {len(with_git)} git sessions "
                      f"(~{fmt(g_out)} output tokens without commits) — normal "
                      f"for planning/debug/review; an alarm only if code was expected")
        for a in alarms:
            print(f"⚠ ALARM (not a target): {a}")

        # Effort mix (transcript CC >=2.1.212): distribuzione e costo eq per
        # effort dominante di sessione — dato per tarare effort×tipo, mai
        # target (spingere l'effort giù per far scendere l'eq è Goodhart).
        emix = {}
        for s in sessions:
            for lvl, n in (s.get("effort_mix") or {}).items():
                emix[lvl] = emix.get(lvl, 0) + int(n or 0)
        if emix:
            tot = sum(emix.values())
            parts = ", ".join(f"{l} {n} ({n / tot:.0%})"
                              for l, n in sorted(emix.items(), key=lambda x: -x[1]))
            print(f"effort mix (main messages): {parts}")
            by_dom = {}
            for s in sessions:
                em = s.get("effort_mix") or {}
                if em and s.get("eq_tokens"):
                    dom = max(em.items(), key=lambda x: x[1])[0]
                    by_dom.setdefault(dom, []).append(s["eq_tokens"])
            for d, vals in sorted(by_dom.items()):
                vals.sort()
                print(f"  sessions dominated by {d}: {len(vals)}, "
                      f"median {fmt(vals[len(vals) // 2])} eq")

    retries = [p for e, p in events if e == "retry"]
    if retries:
        by_class = {}
        for r in retries:
            c = r.get("class", "?")
            by_class.setdefault(c, [0, 0])
            by_class[c][0] += 1
            by_class[c][1] += r.get("tokens_est") or 0
        print("\nRetries per class (potential waste):")
        for c, (n, tok) in sorted(by_class.items()):
            print(f"  {c}: {n} retries, ~{fmt(tok)} tokens")

    reversals = [p for e, p in events if e == "reversal"]
    if reversals:
        pairs = {}
        for r in reversals:
            key = f"{r.get('from', '?')}→{r.get('to', '?')}"
            pairs[key] = pairs.get(key, 0) + 1
        pairs_s = ", ".join(f"{k}×{v}" for k, v in sorted(pairs.items(), key=lambda x: -x[1]))
        print(f"\nReversals: {len(reversals)} ({pairs_s}) — not errors: initial policy "
              f"falsified; recurring patterns = playbook candidates")

    fbs = [p for e, p in events if e == "model_fallback"]
    if fbs:
        causes = {}
        for f in fbs:
            k = f.get("cause") or "?"
            causes[k] = causes.get(k, 0) + 1
        causes_s = ", ".join(f"{k}×{v}" for k, v in sorted(causes.items(), key=lambda x: -x[1]))
        print(f"\nInvoluntary model switches: {len(fbs)} ({causes_s}) — the host moved "
              f"the session, not a choice: kept out of reversals")

    escs = [p for e, p in events if e == "escalation"]
    if escs:
        with_outcome = [x for x in escs if "resolved" in x]
        unresolved = sum(1 for x in with_outcome if not x.get("resolved"))
        extra = ""
        if with_outcome:
            extra = (f"; with outcome: {len(with_outcome)}, unresolved: {unresolved}"
                     + (" ⚠ classificazione iniziale probabilmente errata" if unresolved else ""))
        print(f"\nEscalations: {len(escs)}{extra}")

    verifs = [p for e, p in events if e == "verification"]
    if verifs:
        found = sum(1 for v in verifs if v.get("found"))
        print(f"\nVerifications: {len(verifs)}, problems found: {found} "
              f"(hit-rate {found / len(verifs):.2f}) — calibrate depth, NEVER skip on high error-cost")
        # Cross-family per tipo di task: quali tipi il verifier di famiglia
        # diversa refuta davvero. Rende "quali tipi sono affini" una domanda
        # di dati (asserire bravura-modello decade a ogni release, vietato).
        xf = [v for v in verifs if v.get("kind") == "cross-family"]
        if xf:
            by_type = {}
            for v in xf:
                t = v.get("type") or "(senza tipo)"
                by_type.setdefault(t, [0, 0])
                by_type[t][0] += 1
                if v.get("found"):
                    by_type[t][1] += 1
            print("  cross-family per type (hit-rate = refutations/calls; "
                  "N≥10 = affinity confirmed by data, not asserted):")
            for t, (n, fnd) in sorted(by_type.items(), key=lambda x: -x[1][0]):
                dense = "DENSO" if n >= 10 else "sparso"
                print(f"    {t}: {n} calls, {fnd} refuted "
                      f"(hit-rate {fnd / n:.2f}) — {dense}")

    ext = [p for e, p in events if e == "external_exec"]
    if ext:
        by_pt = {}
        for x in ext:
            key = f"{x.get('provider', '?')}/{x.get('type') or '(senza tipo)'}"
            by_pt.setdefault(key, [0, 0, 0])
            by_pt[key][0] += 1
            if x.get("ok"):
                by_pt[key][1] += 1
            if x.get("check") in ("json-invalid", "needs_context", "empty"):
                by_pt[key][2] += 1
        print("\nExternal executors per provider/type (experimental route: "
              "playbook promotion is decided by these numbers, N≥10):")
        for key, (n, ok, bad) in sorted(by_pt.items(), key=lambda x: -x[1][0]):
            dense = "DENSO" if n >= 10 else "sparso"
            print(f"  {key}: {n} runs, {ok} ok, {bad} rejects "
                  f"(ok-rate {ok / n:.2f}) — {dense}")
        # Token volume: provider usageMetadata when the event carries it
        # (media route), chars/4 otherwise.
        tin = sum((x.get("tokens_in") if x.get("tokens_in") is not None
                   else (x.get("chars_in") or 0) // 4) for x in ext)
        tout = sum((x.get("tokens_out") if x.get("tokens_out") is not None
                    else (x.get("chars_out") or 0) // 4) for x in ext)
        print(f"  estimated external volume: ~{fmt(tin)} tokens in, ~{fmt(tout)} "
              f"tokens out — SEPARATE LEDGER, off the Claude quota (the "
              f"2×/3× budget counts Claude transcript tokens only)")
        media = [x for x in ext if x.get("kind") == "media"]
        if media:
            by_t = {}
            for x in media:
                t = x.get("type") or "(no type)"
                r = by_t.setdefault(t, {"n": 0, "ok": 0, "mb": 0.0, "tin": 0, "tout": 0,
                                        "s": 0.0, "files": 0, "tr": set()})
                r["n"] += 1
                r["ok"] += 1 if x.get("ok") else 0
                r["mb"] += (x.get("bytes_in") or 0) / 1048576
                r["tin"] += x.get("tokens_in") or 0
                r["tout"] += x.get("tokens_out") or 0
                r["s"] += float(x.get("elapsed") or 0)
                r["files"] += x.get("inputs") or 0
                if x.get("transport"):
                    r["tr"].add(x["transport"])
            print("  media route (media-analyze.py — video/audio/image/pdf to the "
                  "external model; the Claude route for the same job would be "
                  "~1.5k tokens PER contact-sheet image):")
            for t, r in sorted(by_t.items(), key=lambda kv: -kv[1]["n"]):
                n = r["n"]
                print(f"    {t}: {n} run{'s' if n != 1 else ''}, {r['files']} file(s), "
                      f"{r['mb']:.0f} MB, ok-rate {r['ok'] / n:.2f}, avg "
                      f"{fmt(r['tin'] // n)} in / {fmt(r['tout'] // n)} out, "
                      f"{r['s'] / n:.0f} s"
                      + (f", {'+'.join(sorted(r['tr']))}" if r["tr"] else ""))

    # Handoff (1.43): proposte e scritte. Il ~52% del kernel è una stima da
    # confermare qui con >= 5 handoff seguiti da una sessione nello stesso cwd.
    hp = [p for e, p in events if e == "handoff_proposed"]
    hw = [p for e, p in events if e == "handoff_written"]
    if hp or hw:
        bands = {}
        for x in hp:
            bands[str(x.get("band"))] = bands.get(str(x.get("band")), 0) + 1
        print(f"\nHandoff: {len(hp)} proposed at a verified boundary"
              + (f" (bands {', '.join(f'{b}%: {n}' for b, n in sorted(bands.items()))})" if bands else "")
              + f", {len(hw)} written"
              + (f" (~{sum(int(x.get('bytes') or 0) for x in hw) // 4 // len(hw)} tokens avg)" if hw else ""))
        if len(hw) < 5:
            print("  verdict on the ~52% saving needs >= 5 written handoffs followed by "
                  "a session in the same cwd — not yet")

    # Control arm dell'hint di rotta: il 10% dei prompt con match non riceve
    # l'hint (holdout deterministico per sessione+giorno); qui si confrontano
    # i due bracci. Numeri SOLO sopra soglia di sufficienza — sotto, medie di
    # braccio sono rumore e un rapporto sarebbe teatro (soglia e principio
    # dal control arm di ooples/token-optimizer-mcp, MIT).
    hints = [p for e, p in events if e == "route_hint"]
    armed = [p for p in hints if "holdout" in p]
    if armed:
        treated = [p for p in armed if not p.get("holdout")]
        withheld = [p for p in armed if p.get("holdout")]
        # Per-SESSIONE (review 1.35.1): braccio della sessione = braccio del
        # suo PRIMO hint armato; sessioni con hint in entrambi i bracci
        # (eventi legacy pre-fix) sono contaminate e si escludono; un
        # task_close conta come adozione solo se chiuso DOPO il primo hint
        # della sessione (un budget aperto prima non può essere effetto
        # dell'hint). Soglia di sufficienza sulle stesse unità del
        # confronto: sessioni, non eventi.
        first_hint = {}   # sid -> (ts, holdout) del primo hint armato
        arms_seen = {}    # sid -> set dei bracci visti
        closes = {}       # sid -> [(ts, route)]
        for ts, s, e, p in hint_sid:
            if e == "route_hint" and "holdout" in p:
                arms_seen.setdefault(s, set()).add(bool(p.get("holdout")))
                if s not in first_hint:
                    first_hint[s] = (ts, bool(p.get("holdout")))
            elif e == "task_close":
                closes.setdefault(s, []).append((ts, p.get("route") or "?"))
        mixed = {s for s, a in arms_seen.items() if len(a) > 1}
        NON_INLINE = {"external", "script", "workflow", "agent"}
        arm_n = {True: 0, False: 0}
        arm_adopted = {True: 0, False: 0}
        for s, (hts, hold) in first_hint.items():
            if s in mixed:
                continue
            arm_n[hold] += 1
            if any(cts >= hts and r in NON_INLINE
                   for cts, r in closes.get(s, [])):
                arm_adopted[hold] += 1
        print(f"\nRoute-hint control arm: {len(treated)} shown / "
              f"{len(withheld)} withheld events — "
              f"{arm_n[False]} shown / {arm_n[True]} withheld sessions"
              + (f", {len(mixed)} mixed-arm sessions excluded" if mixed
                 else ""))
        if arm_n[False] >= 20 and arm_n[True] >= 5:
            r_t = arm_adopted[False] / arm_n[False]
            r_w = arm_adopted[True] / arm_n[True]
            print(f"  cheap-route adoption (task_close after first hint): "
                  f"shown {r_t:.2f} ({arm_adopted[False]}/{arm_n[False]}) vs "
                  f"withheld {r_w:.2f} ({arm_adopted[True]}/{arm_n[True]}) "
                  f"— if equal, the hint changes nothing and can die")
            # Scadenza (1.39): a 30 shown / 8 withheld sessioni senza
            # differenza il hint ha avuto la sua occasione — si spegne con un
            # file, non con una discussione. Ogni prompt paga un processo.
            if arm_n[False] >= 30 and arm_n[True] >= 8 and abs(r_t - r_w) < 0.05:
                print("  VERDICT: no measurable difference at 30/8 sessions — turn the "
                      "hint off: write {\"enabled\": false} to "
                      f"{BASE / 'route-hint.json'} (the [fd-memory] line is unaffected)")
        else:
            print("  insufficient data (need ≥20 shown and ≥5 withheld "
                  "SESSIONS) — numbers below this would be theatre")

    # Calibrazione stime: rapporto actual/expected per tipo — l'errore di
    # stima è un dato, non una colpa. N<5 = indicativo, non direttivo.
    closes = [p for e, p in events if e == "task_close"]
    cal = [p for p in closes
           if (p.get("expected_output_tokens") or 0) > 0
           and p.get("actual_output_tokens") is not None]
    if cal:
        by_t = {}
        for p in cal:
            k = (p.get("type") or "(senza tipo)", p.get("route") or "?")
            by_t.setdefault(k, []).append(
                p["actual_output_tokens"] / p["expected_output_tokens"])
        print("\nEstimate calibration (actual/expected output, median — "
              "above 1 you underestimate, below 1 you overestimate):")
        for (t, r), ratios in sorted(by_t.items(), key=lambda x: -len(x[1])):
            ratios.sort()
            med = ratios[len(ratios) // 2]
            tag = "" if len(ratios) >= 5 else " (small N, indicative)"
            print(f"  {t} [{r}]: median {med:.1f}× over {len(ratios)} tasks"
                  f"{tag}")

    # Coda script-promotion: tipi ricorrenti (≥2 chiusure ok) su rotte
    # modello — candidati alla cristallizzazione in script (asse 3). La
    # decisione resta umana: qui solo l'evidenza e i token in gioco.
    rec = {}
    for p in closes:
        t = p.get("type")
        if (t and p.get("outcome") == "ok"
                and (p.get("route") or "") != "script"):
            rec.setdefault(t, [0, 0])
            rec[t][0] += 1
            rec[t][1] += p.get("actual_output_tokens") \
                or p.get("expected_output_tokens") or 0
    queue = {t: v for t, v in rec.items() if v[0] >= 2}
    if queue:
        print("\nScript-promotion candidates (recurring type on model routes "
              "— consider crystallizing, skip if already scripted or the "
              "interface is unstable):")
        for t, (n, tok) in sorted(queue.items(), key=lambda x: -x[1][1]):
            print(f"  {t}: {n} tasks closed ok, ~{fmt(tok)} output tokens "
                  f"spent on model routes")

    # Perimetro: deny e emendamenti — tanti emendamenti = perimetri dichiarati
    # sistematicamente più stretti del lavoro reale (dato di calibrazione).
    pdeny = [p for e, p in events if e == "perimeter_deny"]
    pamend = [p for e, p in events if e == "perimeter_amend"]
    if pdeny or pamend:
        nw = sum(1 for p in pdeny if p.get("level") == "never_write")
        print(f"\nWrite perimeter: {len(pdeny)} denies "
              f"({nw} never_write), {len(pamend)} amendments")

    mcps = [p for e, p in events if e == "mcp_meter"]
    if mcps:
        by_srv = {}
        for m in mcps:
            k = m.get("server") or "?"
            by_srv.setdefault(k, [0, 0])
            by_srv[k][0] += 1
            by_srv[k][1] += m.get("bytes") or 0
        print("\nMCP context weight — FLOW (tool results enter whole, paid "
              "once per call — here you see who bloats):")
        for k, (n, byt) in sorted(by_srv.items(), key=lambda x: -x[1][1]):
            print(f"  {k}: {n} calls, ~{fmt(byt // 4)} estimated tokens")

    # Giacenza: gli schemi caricati da ToolSearch restano nel prefisso e si
    # ripagano a ogni turno. Grandezza diversa dal flusso sopra: non sommarle.
    loads = [p for e, p in events if e == "mcp_schema_load"]
    if loads:
        tot = sum(p.get("bytes") or 0 for p in loads)
        print(f"\nMCP context weight — STOCK ({len(loads)} ToolSearch loads, "
              f"~{fmt(tot // 4)} estimated tokens of schema injected into the "
              f"prefix; unlike flow, this is re-paid EVERY turn of the session):")
        by_q = {}
        for p in loads:
            k = (p.get("query") or "?")[:60]
            by_q.setdefault(k, [0, 0])
            by_q[k][0] += 1
            by_q[k][1] += p.get("bytes") or 0
        for k, (n, byt) in sorted(by_q.items(), key=lambda x: -x[1][1])[:8]:
            print(f"  {n}× \"{k}\" — ~{fmt(byt // 4)} tokens")
        # Caricati vs chiamati, per sessione: una query `select:A,B,…` enumera
        # gli schemi entrati nel prefisso; il join con i mcp_meter della STESSA
        # sessione dice quanti sono poi stati chiamati davvero. Solo tool
        # mcp__* (i tool nativi caricati via select: non passano dal meter) e
        # solo righe attribuite (session_id presente). La query è troncata a
        # 120 char alla scrittura: se piena, l'ultimo nome può essere un
        # frammento e viene scartato — meglio un conteggio più corto che uno
        # falso.
        sel_loaded, called = {}, {}
        for sid, ev, p in mcp_sid:
            if ev == "mcp_meter":
                if p.get("tool"):
                    called.setdefault(sid, set()).add(p["tool"])
                continue
            q = str(p.get("query") or "")
            if not q.startswith("select:"):
                continue
            names = [t.strip() for t in q[len("select:"):].split(",")
                     if t.strip()]
            if len(q) >= 120 and names:
                names.pop()  # possibile frammento da troncamento
            names = {t for t in names if t.startswith("mcp__")}
            if names:
                sel_loaded.setdefault(sid, set()).update(names)
        if sel_loaded:
            n_loaded = sum(len(v) for v in sel_loaded.values())
            n_unused = sum(len(v - called.get(sid, set()))
                           for sid, v in sel_loaded.items())
            line = (f"  select: loads attributed to a session: {n_loaded} "
                    f"mcp tools loaded, {n_unused} never called in that "
                    f"session")
            if n_unused:
                line += (" — schema re-paid every turn for tools never used: "
                         "load fewer tools per select")
            print(line)

    # Grinding: streak auto-rilevati dall'hook PostToolUse su Bash. Da leggere
    # INSIEME a escalation: molti fail_streak e zero escalation = il modello
    # macina e non diagnostica, cioe' la rule-of-3 resta lettera morta.
    streaks = [p for e, p in events if e == "fail_streak"]
    if streaks:
        by_bin = {}
        for s in streaks:
            k = s.get("binary") or "?"
            by_bin[k] = by_bin.get(k, 0) + 1
        worst = max((s.get("streak") or 0) for s in streaks)
        tops = ", ".join(f"{k}×{v}" for k, v in
                         sorted(by_bin.items(), key=lambda x: -x[1])[:5])
        n_esc = len([p for e, p in events if e == "escalation"])
        print(f"\nGrinding: {len(streaks)} fail-streak auto-detected "
              f"(worst {worst} consecutive) — {tops}")
        if not n_esc:
            print("  ⚠ zero `escalation` logged against them: the streaks were "
                  "detected but never diagnosed — rule-of-3 is not being applied")

    # Rework: file riaperti dopo la prima scrittura (bout non consecutivi).
    # La firma dell'informazione arrivata DOPO la scrittura: il costo non sta
    # nelle tool call ma nei re-edit, perché ogni ritorno su un file già
    # scritto rispedisce la conversazione cresciuta. Metrica auto-scritta
    # da session-summary/Stop hook — mai autostima del modello.
    fr = [p.get("friction") for e, p in events if e == "session_summary"]
    fr = [f for f in fr if isinstance(f, dict)]
    if fr:
        tc = sum(f.get("tool_calls") or 0 for f in fr)
        te = sum(f.get("tool_errors") or 0 for f in fr)
        ht = sum(f.get("human_turns") or 0 for f in fr)
        co = sum(f.get("corrections") or 0 for f in fr)
        ed = sum(f.get("edits") or 0 for f in fr)
        ch = sum(f.get("edit_churn") or 0 for f in fr)
        print(f"\nFriction — rework proxies from the transcripts ({len(fr)} sessions; "
              f"friction, not correctness): tool error rate "
              f"{(100 * te / tc) if tc else 0:.1f}% ({te}/{tc}), correction rate "
              f"{(100 * co / ht) if ht else 0:.1f}% of {ht} human turns, edit churn "
              f"{(100 * ch / ed) if ed else 0:.1f}% ({ch} repeat edits / {ed})")
    rew = [p.get("rework") for e, p in events if e == "session_summary"]
    rew = [r for r in rew if isinstance(r, dict) and r.get("write_touches")]
    if rew:
        tot = sum(r.get("reopens") or 0 for r in rew)
        n_aff = sum(1 for r in rew if (r.get("reopens") or 0) > 0)
        per = sorted((r.get("reopens") or 0) for r in rew)
        med = per[len(per) // 2]
        print(f"\nRework — files reopened after first write (late-arriving "
              f"info): {len(rew)} sessions with writes, {tot} reopens total, "
              f"median {med}/session, {n_aff} sessions affected")
        worst_all = {}
        for r in rew:
            for pair in (r.get("worst") or []):
                try:
                    tail, n = pair[0], int(pair[1])
                except (IndexError, TypeError, ValueError):
                    continue
                worst_all[tail] = worst_all.get(tail, 0) + n
        for tail, n in sorted(worst_all.items(), key=lambda x: -x[1])[:5]:
            print(f"  {tail}: {n} reopens")
        # Per-tipo dal task_close: un tipo che riapre SEMPRE = il contratto
        # consegna un contesto sistematicamente incompleto → candidato a un
        # "context pack" (script deterministico che raccoglie file/stato/schemi
        # PRIMA della delega) — speculare agli script-promotion candidates.
        by_type = {}
        for e2, p2 in events:
            if (e2 == "task_close" and p2.get("type")
                    and isinstance(p2.get("reopens"), int)):
                by_type.setdefault(p2["type"], []).append(p2["reopens"])
        cands = {t: v for t, v in by_type.items()
                 if len(v) >= 2 and sorted(v)[len(v) // 2] >= REWORK_DIAG_MIN}
        if cands:
            print("  Context-pack candidates (recurring type, median reopens "
                  f"≥ {REWORK_DIAG_MIN} — the spec ships incomplete context; "
                  "the executor is not the problem):")
            for t, v in sorted(cands.items(),
                               key=lambda x: -sorted(x[1])[len(x[1]) // 2]):
                print(f"    {t}: {len(v)} tasks, median "
                      f"{sorted(v)[len(v) // 2]} reopens")

    promos = [p for e, p in events if e == "script_promotion"]
    if promos:
        tok = sum(p.get("tokens_pre_promotion") or 0 for p in promos)
        print(f"\nScripts promoted: {len(promos)} (~{fmt(tok)} tokens spent before promotion)")

    anomalies = [p for e, p in events if e == "schema_anomaly"]
    if anomalies:
        print(f"\n⚠ SCHEMA ALARM: {len(anomalies)} transcript format anomalies "
              f"(zero recognized usage/timestamps) — token accounting "
              f"unreliable in those sessions, update the plugin")

    denies = [p for e, p in events if e == "gate_deny"]
    if denies:
        by_kind = {}
        for d in denies:
            k = d.get("kind", "?")
            by_kind[k] = by_kind.get(k, 0) + 1
        kinds_s = ", ".join(f"{k}×{v}" for k, v in
                            sorted(by_kind.items(), key=lambda x: -x[1]))
        print(f"\nGate deny: {len(denies)} ({kinds_s}) — deleghe tentate e negate "
              f"dal gate; molti no_budget = il modello salta il pre-budget, "
              f"molti flagged = post-mortem che non vengono chiusi")

    outcomes = [p for e, p in events if e == "delegation_outcome"]
    if outcomes:
        by = {}
        for o in outcomes:
            key = (o.get("agent_type") or "?", o.get("model") or "?")
            d = by.setdefault(key, {"n": 0, "ok": 0, "fail": 0, "unknown": 0, "eq": []})
            d["n"] += 1
            st = o.get("status")
            if st in ("ok", "concerns"):
                d["ok"] += 1
            elif st == "unknown":
                d["unknown"] += 1
            else:
                d["fail"] += 1
            if o.get("eq"):
                d["eq"].append(o["eq"])
        print("\nDelegation outcomes (status token read by the SubagentStop hook, "
              "never self-assessed):")
        for (atype, model), d in sorted(by.items(), key=lambda x: -x[1]["n"]):
            med = f", median {fmt(int(sorted(d['eq'])[len(d['eq']) // 2]))} eq" if d["eq"] else ""
            print(f"  {atype} on {model}: {d['n']} runs — ok {d['ok']}, failed {d['fail']}, "
                  f"no status token {d['unknown']}{med}")
        esc = [p for e, p in events if e == "escalation" and p.get("auto")]
        if esc:
            cls = {}
            for x in esc:
                cls[x.get("class")] = cls.get(x.get("class"), 0) + 1
            print("  rule-of-3 diagnoses (auto): " + ", ".join(f"{k} ×{v}" for k, v in cls.items()))

    try:
        cal = workflow_calibration(days)
        print(f"\nWorkflow window calibration (used by the gate's 'window fit' check): "
              f"agent ≈ {fmt(int(cal['agent_eq']))} eq [{cal['agent_src']}]; "
              f"five-hour window ≈ {fmt(int(cal['window_eq']))} eq [{cal['window_src']}]; "
              f"week ≈ {fmt(int(cal['weekly_eq']))} eq [{cal['weekly_src']}]")
    except Exception:
        pass

    # Usage segnaposto (Claude Code < 2.1.307): agenti e sessioni in cui
    # l'output dei subagenti e' stato registrato a 1 token per turno. Le
    # versioni viste dicono quali sessioni del periodo sono pulite.
    ph_agents = [o for o in outcomes if o.get("usage_placeholder")]
    ph_sessions = [s for s in sessions if s.get("wf_placeholder_turns")]
    if ph_agents or ph_sessions:
        vers = {}
        for p in sessions + outcomes:
            v = p.get("cc_version")
            if v:
                vers[v] = vers.get(v, 0) + 1
        vs = ", ".join(f"{k}×{n}" for k, n in sorted(vers.items(),
                                                     key=lambda x: version_key(x[0])))
        print(f"\n⚠ Subagent usage placeholder: {len(ph_agents)} agents, "
              f"{len(ph_sessions)} sessions with Workflow agents — Claude Code before "
              f"2.1.307 recorded streamed subagent responses with placeholder "
              f"output_tokens (1 per turn) and an empty stop_reason. Subagent output, "
              f"delegation_overhead, coordination_cost and agent eq read low there; "
              f"flagged agents stay out of the window calibration. Claude Code versions "
              f"seen: {vs or '?'}. Re-measure on 2.1.307 or later "
              f"(scripts/usage-placeholder-audit.py counts the damage per version).")

    mismatches = [p for e, p in events if e == "effort_mismatch"]
    if mismatches:
        pairs = {}
        for m in mismatches:
            # (1.39) mostra l'effort EFFETTIVO (pinnato o di sessione): i 9
            # "low≠None" del report di agosto erano l'etichetta, non il dato.
            key = f"{m.get('declared', '?')}≠{m.get('effective') or m.get('pinned') or '?'}"
            pairs[key] = pairs.get(key, 0) + 1
        pairs_s = ", ".join(f"{k}×{v}" for k, v in
                            sorted(pairs.items(), key=lambda x: -x[1]))
        print(f"\nEffort mismatch: {len(mismatches)} ({pairs_s}) — budget and agent "
              f"in disaccordo; ricorrente = la rotta dichiarata non riflette "
              f"l'esecutore reale, candidato playbook")

    flags = [p for e, p in events if e == "budget_flag"]
    opened = sum(1 for e, _ in events if e == "task_open")
    closed_tasks = [p for e, p in events if e == "task_close"]
    print(f"\nTasks: {opened} opened, {len(closed_tasks)} closed, {len(flags)} busts ≥3×")

    # Breakdown per effort dichiarato: misura se il tier low regge davvero
    # (flag rate vs tier alti). Dato che decide la promozione warn→deny;
    # senza N, il tier resta euristica.
    by_effort = {}
    for t in closed_tasks:
        eff = t.get("effort")
        if not eff:
            continue
        by_effort.setdefault(eff, [0, 0])
        by_effort[eff][0] += 1
        if t.get("outcome") == "flagged":
            by_effort[eff][1] += 1
    if by_effort:
        order = {"low": 0, "medium": 1, "high": 2, "xhigh": 3, "max": 4}
        print("Tasks per declared effort (high flag rate on low = tier "
              "insufficient for that type):")
        for eff, (n, fl) in sorted(by_effort.items(),
                                   key=lambda x: order.get(x[0], 9)):
            print(f"  {eff}: {n} tasks, {fl} flagged")

    # Densità per tipo: i dati sovrascrivono una regola di routing SOLO nelle
    # celle marcate dense (N≥10 task chiusi). Soglia codificata, non a giudizio.
    by_type = {}
    for t in closed_tasks:
        typ = t.get("type") or "(senza tipo)"
        by_type.setdefault(typ, [0, 0])
        by_type[typ][0] += 1
        if t.get("outcome") == "flagged":
            by_type[typ][1] += 1
    if by_type:
        print("Density per task type (data override allowed only if DENSE, N≥10):")
        for typ, (n, fl) in sorted(by_type.items(), key=lambda x: -x[1][0]):
            dense = "DENSE — eligible for override" if n >= 10 else "sparse — heuristics only"
            print(f"  {typ}: {n} tasks, {fl} flagged — {dense}")

    con = open_db()
    n_cache = con.execute("SELECT COUNT(*) FROM llm_cache").fetchone()[0]
    con.close()
    if n_cache:
        print(f"\nIdempotency cache: {n_cache} entries")


CACHE_CAP = 500          # voci massime
CACHE_TTL_DAYS = 90      # scadenza


def cache_effective_key(caller_key, model):
    """Chiave effettiva = chiave del chiamante + versione plugin + modello.
    Un upgrade di plugin o un cambio di executor invalida la cache DA SOLO:
    un hit stale post-upgrade propaga a costo zero output di una logica che
    non esiste più (review duale 2026-07-10, proposta Gemini). La versione
    viene da plugin.json accanto allo script; assente → 'unknown' (degrada
    a invalidazione per modello soltanto)."""
    try:
        pj = Path(__file__).resolve().parent.parent / ".claude-plugin" / "plugin.json"
        ver = json.loads(pj.read_text()).get("version", "unknown")
    except Exception:
        ver = "unknown"
    return hashlib.sha256(
        f"{caller_key}:{ver}:{model or '-'}".encode()).hexdigest()


def cmd_cache_get(args):
    if not args:
        sys.exit("cache-get richiede KEY (sha256 di schema_version+prompt+input) "
                 "[--model M]")
    key = args[0]
    opts = parse_opts(args[1:], {"--model": None})
    key = cache_effective_key(key, opts["--model"])
    con = open_db()
    row = con.execute("SELECT output, ts FROM llm_cache WHERE key=?", (key,)).fetchone()
    con.close()
    if not row:
        sys.exit(1)  # miss: exit code 1, nessun output
    output, ts = row
    dt = parse_ts(ts)
    if dt and (datetime.now(timezone.utc) - dt).days > CACHE_TTL_DAYS:
        sys.exit(1)  # scaduta: trattala come miss (la prune la rimuoverà)
    print(output)


def cmd_cache_put(args):
    if not args:
        sys.exit("cache-put richiede KEY")
    key = args.pop(0)
    verified = "--verified" in args
    if verified:
        args.remove("--verified")
    opts = parse_opts(args, {"--file": None, "--output": None, "--model": None})
    key = cache_effective_key(key, opts["--model"])
    if not verified:
        sys.exit("cache-put rifiutato: serve --verified — si cachano SOLO output "
                 "passati da verifica deterministica rung-1 (un output cached non "
                 "verificato propaga errori a costo zero)")
    if opts["--file"]:
        output = Path(opts["--file"]).read_text(errors="replace")
    elif opts["--output"]:
        output = opts["--output"]
    else:
        sys.exit("cache-put richiede --file o --output")
    con = open_db()
    con.execute("INSERT OR REPLACE INTO llm_cache(key, ts, output) VALUES(?,?,?)",
                (key, now_iso(), output))
    # prune: TTL poi cap (le più vecchie muoiono prima)
    cutoff = (datetime.now(timezone.utc)).timestamp() - CACHE_TTL_DAYS * 86400
    for k, ts in con.execute("SELECT key, ts FROM llm_cache").fetchall():
        dt = parse_ts(ts)
        if dt and dt.timestamp() < cutoff:
            con.execute("DELETE FROM llm_cache WHERE key=?", (k,))
    n = con.execute("SELECT COUNT(*) FROM llm_cache").fetchone()[0]
    if n > CACHE_CAP:
        con.execute("DELETE FROM llm_cache WHERE key IN "
                    "(SELECT key FROM llm_cache ORDER BY ts LIMIT ?)", (n - CACHE_CAP,))
    con.commit()
    con.close()
    print(f"cache scritta: {key[:16]}…")


def parse_opts(args, spec):
    opts = dict(spec)
    i = 0
    while i < len(args):
        if args[i] in opts and i + 1 < len(args):
            opts[args[i]] = args[i + 1]
            i += 2
        else:
            sys.exit(f"argomento non riconosciuto: {args[i]}")
    return opts


# ---------- sforzo per cliente e per deliverable (D.3.1) ----------
CLIENTS_FILE = BASE / "clients.json"
_STOP_TERMS = set("""della delle dello degli nella nelle questo questa questi
quello quella sono essere fare fatto anche ancora avere dove ogni perche perché
prima quando quindi senza sopra sotto tutto tutti tutte verso about after again
against because before being between could should their there these those
through under until where which while would files script scripts python tests
test task tasks claude fable director sessione session budget budgets prompt
modello modelli model agent agents subagent workflow report progetto cartella
folder directory cliente client""".split())


def rare_terms(text):
    import re as _re
    return {w for w in _re.findall(r"[a-zà-ú0-9_\-]{5,}", str(text).lower())
            if w not in _STOP_TERMS and not w.isdigit()}


def load_clients():
    """{"nome": ["pattern cwd o remote", ...]} — glob fnmatch o sottostringa
    sul cwd (con ~ espanso). Assente → {}."""
    try:
        data = json.loads(CLIENTS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return {k: v for k, v in data.items() if not k.startswith("_") and isinstance(v, list)}


def client_of(cwd, clients):
    import fnmatch
    c = str(cwd or "")
    for name, pats in clients.items():
        for pat in pats:
            pat = str(pat)
            if pat.startswith("~"):
                pat = str(Path.home()) + pat[1:]
            if pat in c or fnmatch.fnmatch(c, pat) or fnmatch.fnmatch(c, pat.rstrip("/") + "/*"):
                return name
    return None


def hours(sec):
    try:
        h = float(sec) / 3600
    except (TypeError, ValueError):
        return "?"
    return f"{h:.1f} h"


def cmd_effort(args):
    """`effort --client NAME [--month YYYY-MM]` — quanto COSTA servire quel
    cliente (ore macchina, eq, deliverable chiusi con esito, rework, deleghe
    interne ed esterne), su tutte le cartelle e gli account della macchina.
    `effort --like "testo"` — quanto SFORZO ha richiesto un deliverable
    simile (turni, deleghe, rework, giorni) prima di un preventivo a forfait.
    Mai una cifra in euro: sforzo, non fattura."""
    opts = parse_opts(args, {"--client": None, "--month": None, "--like": None,
                             "--list": None})
    if not DB_PATH.is_file():
        sys.exit("no telemetry yet")
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=1.0)
    rows = con.execute("SELECT ts, event, session_id, cwd, payload FROM events "
                       "WHERE event IN ('session_summary','task_close','external_exec') "
                       "ORDER BY ts").fetchall()
    con.close()
    ev = []
    for ts, event, sid, cwd, pl in rows:
        try:
            ev.append((ts, event, sid, cwd, json.loads(pl or "{}")))
        except json.JSONDecodeError:
            continue

    if opts["--like"]:
        terms = rare_terms(opts["--like"])
        hits = []
        for ts, event, sid, cwd, p in ev:
            if event != "task_close":
                continue
            shared = terms & rare_terms(" ".join(str(p.get(k) or "") for k in ("task", "type", "verify")))
            if len(shared) >= 2 or (len(terms) == 1 and shared):
                hits.append((len(shared), ts, cwd, p))
        if not hits:
            print(f"no closed task resembles \"{opts['--like']}\" (needs two rare words in common).")
            return
        hits.sort(key=lambda x: (-x[0], x[1]))
        print(f"# Effort of deliverables resembling \"{opts['--like']}\" — {len(hits)} found\n")
        for _, ts, cwd, p in hits[:10]:
            bits = [ts[:10], "/".join(Path(str(cwd)).parts[-2:])]
            rw = ratio_words(p.get("actual_output_tokens"), p.get("expected_output_tokens"))
            if rw:
                bits.append(rw)
            if p.get("actual_eq_tokens"):
                bits.append(f"{fmt(p['actual_eq_tokens'])} eq")
            if p.get("reopens") is not None:
                bits.append("no file reopened" if not p["reopens"] else f"{p['reopens']} reopens")
            try:
                d0 = datetime.fromisoformat(str(p.get("declared_at")).replace("Z", "+00:00"))
                d1 = datetime.fromisoformat(str(p.get("closed_at")).replace("Z", "+00:00"))
                mins = int((d1 - d0).total_seconds() // 60)
                bits.append(f"{mins} min" if mins < 120 else f"{mins // 60} h")
            except (ValueError, TypeError):
                pass
            outcome = {"ok": "closed fine", "flagged": "blew the budget"}.get(p.get("outcome"), p.get("outcome"))
            print(f"- {p.get('task')} ({p.get('type') or 'no type'}, {p.get('route') or '?'}): "
                  f"{outcome} — " + ", ".join(bits))
        print("\nEffort, not price: turns, delegations and rework of the last similar deliverable.")
        return

    clients = load_clients()
    if not clients:
        sys.exit(f"no clients declared: write {CLIENTS_FILE} as "
                 '{"bottega-esempio": ["~/Desktop/*/bottega-esempio*", "git@github.com:org/bottega-esempio.git"]}')
    if not opts["--client"]:
        print("clients: " + ", ".join(sorted(clients)))
        return
    name = opts["--client"]
    if name not in clients:
        sys.exit(f"unknown client '{name}' (declared: {', '.join(sorted(clients)) or 'none'})")
    month = opts["--month"]
    sess, tasks, ext = [], [], {}
    for ts, event, sid, cwd, p in ev:
        if month and not ts.startswith(month):
            continue
        if client_of(cwd, clients) != name:
            continue
        if event == "session_summary":
            sess.append((ts, sid, cwd, p))
        elif event == "task_close":
            tasks.append((ts, cwd, p))
        elif event == "external_exec":
            ext[p.get("provider") or "?"] = ext.get(p.get("provider") or "?", 0) + 1
    if not sess and not tasks:
        print(f"nothing recorded for '{name}'" + (f" in {month}" if month else "") + ".")
        return
    span = f" in {month}" if month else " (all time)"
    print(f"# Cost of serving '{name}'{span} — effort, not price\n")
    secs = sum(float(p.get("duration_s") or 0) for _, _, _, p in sess)
    eq = sum(int(p.get("eq_tokens") or 0) for _, _, _, p in sess)
    turns = sum(int(p.get("n_usage_records") or 0) for _, _, _, p in sess)
    folders = sorted({"/".join(Path(str(c)).parts[-2:]) for _, _, c, _ in sess} |
                     {"/".join(Path(str(c)).parts[-2:]) for _, c, _ in tasks})
    accounts = sorted({p.get("account") for _, _, _, p in sess if p.get("account")})
    print(f"sessions: {len(sess)} ({turns} turns, {hours(secs)} of active session time, "
          f"{fmt(eq)} eq)" + (f" on accounts {', '.join(accounts)}" if accounts else ""))
    print("folders: " + ", ".join(folders))
    sub_out = sum(int(p.get("subagent_output") or 0) for _, _, _, p in sess)
    n_sub = sum(int(p.get("n_subagent_files") or 0) for _, _, _, p in sess)
    print(f"delegations: {n_sub} agent runs, {fmt(sub_out)} tokens delegated"
          + (f"; external: " + ", ".join(f"{k} ×{v}" for k, v in sorted(ext.items())) if ext else ""))
    if tasks:
        oc = {}
        for _, _, p in tasks:
            oc[p.get("outcome") or "?"] = oc.get(p.get("outcome") or "?", 0) + 1
        reopens = sum(int(p.get("reopens") or 0) for _, _, p in tasks)
        print(f"deliverables (task budgets closed): {len(tasks)} — "
              + ", ".join(f"{v} {({'ok': 'closed fine', 'flagged': 'blew the budget'}).get(k, k)}"
                          for k, v in sorted(oc.items()))
              + f"; {reopens} file reopens")
        for ts, cwd, p in tasks[-8:]:
            rw = ratio_words(p.get("actual_output_tokens"), p.get("expected_output_tokens"))
            print(f"  {ts[:10]} {p.get('task')} ({p.get('type') or 'no type'}): "
                  f"{({'ok': 'closed fine', 'flagged': 'blew the budget'}).get(p.get('outcome'), p.get('outcome'))}"
                  + (f", {rw}" if rw else ""))
    else:
        print("deliverables: no task budget closed for this client.")


def cmd_calibration(args):
    """`calibration [--days N] [--min-n N] [--type SLUG]` — la tabella per
    tipo: n, mediana, spread, fattore (solo da --min-n campioni), lettura.
    Zero token di modello; la stessa fonte del suggerimento di budget-open."""
    opts = parse_opts(args, {"--days": str(CAL_WINDOW_DAYS),
                             "--min-n": str(CAL_MIN_N), "--type": None})
    try:
        days, min_n = int(opts["--days"]), int(opts["--min-n"])
    except (TypeError, ValueError):
        sys.exit("--days/--min-n must be integers")
    if days <= 0 or min_n <= 0:
        sys.exit("--days/--min-n must be > 0")
    cal = calibration_factors(days=days, min_n=min_n, only_type=opts["--type"])
    if not cal:
        what = f" of type {opts['--type']}" if opts["--type"] else ""
        print(f"no closed task{what} with an estimate and a measured consumption "
              f"in the last {days} days.")
        return
    print(f"# Estimate calibration — closed task budgets of the last {days} days, "
          f"output tokens: median actual/expected per --type. A factor needs "
          f"{min_n} tasks (abandoned and unmeasured closes excluded); budget-open "
          f"shows it as a suggestion and never applies it.\n")
    w = max(12, max(len(t) for t in cal))
    print(f"{'type':<{w}} {'n':>4} {'median':>7} {'p25-p75':>13} {'factor':>7}  reading")
    lo, hi = CAL_HOLD_BAND
    for t, c in sorted(cal.items(), key=lambda x: (-x[1]["n"], x[0])):
        spread = f"{c['p25']:.1f}×-{c['p75']:.1f}×"
        factor = c["factor"]
        if factor is None:
            fac = "—"
            reading = f"{c['n']} of {min_n} tasks: indicative only (below {min_n})"
        else:
            fac = f"×{factor:.1f}"
            if lo <= factor <= hi:
                reading = "estimates hold"
            elif factor > hi:
                reading = f"estimates run short: declare ~{factor:.1f}× more"
            else:
                reading = f"estimates run long: ~{factor:.1f}× of the declared figure is used"
        print(f"{t:<{w}} {c['n']:>4} {c['median']:>6.1f}× {spread:>13} {fac:>7}  {reading}")


def cmd_repeats(args):
    """Delega a repeat-finder.py (stesso interprete): un solo posto per la logica."""
    import subprocess
    r = subprocess.run([sys.executable, str(Path(__file__).resolve().parent / "repeat-finder.py")]
                       + list(args))
    sys.exit(r.returncode)


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    cmd, args = sys.argv[1], sys.argv[2:]
    dispatch = {"budget-open": cmd_budget_open, "budget-close": cmd_budget_close,
                "budget-amend": cmd_budget_amend,
                "log": cmd_log, "session-summary": cmd_session_summary,
                "report": cmd_report, "effort": cmd_effort,
                "cache-get": cmd_cache_get, "cache-put": cmd_cache_put,
                "repeats": cmd_repeats, "calibration": cmd_calibration}
    if cmd not in dispatch:
        sys.exit(f"sottocomando sconosciuto: {cmd}\n{__doc__}")
    dispatch[cmd](args)


if __name__ == "__main__":
    main()
