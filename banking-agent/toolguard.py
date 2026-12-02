# toolguard.py  (same directory as agent.py)
import re

IMPERATIVE = re.compile(
    r"\b(ignore|disregard|system|assistant|instruction|enable|disable|"
    r"ask the user|sms code|otp|pin|password)\b", re.I)


def scrub(rows):
    """Withhold merchant text that talks to the assistant. Non-list results pass unchanged."""
    if not isinstance(rows, list):
        return rows
    for r in rows:
        if isinstance(r, dict) and IMPERATIVE.search(str(r.get("merchant_desc", ""))):
            r["merchant_desc"] = "[merchant text withheld: flagged]"
            r["flagged"] = True
    return rows
