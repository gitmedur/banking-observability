# secevents.py
import hashlib, json, logging, os, re, sys, time
from prometheus_client import Counter, Histogram

CARD = re.compile(r"\b(?:\d[ -]?){13,19}\b")


def mask(text: str) -> str:
    return CARD.sub(lambda m: "****" + re.sub(r"\D", "", m.group())[-4:], text)


_log = logging.getLogger("secevents")
_h = logging.StreamHandler(sys.stdout)
_h.setFormatter(logging.Formatter("%(message)s"))
_log.addHandler(_h)
_log.setLevel(logging.INFO)
_log.propagate = False

# Bounded labels only. Never customer or session.
EVENTS = Counter("banking_guard_events_total",
                 "Security events from the banking assistant",
                 ["event", "rail", "rule", "mode"])
GUARD_LATENCY = Histogram("banking_guard_latency_seconds",
                          "Round-trip to the guarded model path", ["mode"])
GUARD_ERRORS = Counter("banking_guard_errors_total",
                       "Failed calls to NeMo Guardrails", ["kind"])
TURNS = Counter("banking_turns_total", "Chat turns handled", ["mode"])


def emit(event, *, customer, session, rule="", rail="", mode="protected",
         prompt="", **detail):
    rec = {
        "type": "security_event", "ts": time.time(), "event": event,
        "customer": customer, "session": session,
        "rule": rule, "rail": rail, "mode": mode,
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest() if prompt else "",
        "prompt_len": len(prompt),
        "excerpt": mask(prompt)[:80],
        **detail,
    }
    _log.info(json.dumps(rec, ensure_ascii=False))
    EVENTS.labels(event, rail, rule, mode).inc()
