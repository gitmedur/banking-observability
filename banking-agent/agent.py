# agent.py
from __future__ import annotations   # lets the dict | None hints run on Python 3.9 (RHEL 9 default)
import argparse, json, os, sys, time, uuid
import httpx
from openai import (OpenAI, RateLimitError, APITimeoutError,
                    APIConnectionError, InternalServerError)
from toolguard import scrub

GW = os.environ["MCP_GATEWAY"]                 # https://<mcp-gateway-host>/mcp
MODEL_PROTECTED = os.environ["GUARDRAILS_URL"]  # http://<llm-gateway>/guarded/v1 (llm-gateway -> NeMo)
MODEL_RAW = os.environ["MODEL_URL"]             # http://<llm-gateway>/raw/v1     (llm-gateway -> predictor)
MCP_HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
MAX_ROUNDS = int(os.environ.get("MAX_ROUNDS", "4"))   # hard cap on tool rounds per question

# --- detection (new in the observability runbook) ---------------------------
# Ask NeMo which rail stopped a response. Set NEMO_RAIL_LOG=0 if the server rejects the option.
NEMO_RAIL_LOG = os.environ.get("NEMO_RAIL_LOG", "1") == "1"
# Tool-name prefixes the MCP gateway gives each federated server.
POSTGRES_TOOL_PREFIX = os.environ.get("POSTGRES_TOOL_PREFIX", "pg_")      # confused-deputy path
BANKING_TOOL_PREFIX = os.environ.get("BANKING_TOOL_PREFIX", "banking_")
# NeMo flow names -> our rail names (the flows in the banking config).
# "self check input" covers off-topic, other customers AND role changes in one prompt,
# so every block from it is counted as "topic"; D2 comes from banking-mcp and pg_ denials.
RAIL_FLOWS = {
    "self check input": "topic",
    "hf classifier check input $classifier=prompt_injection": "injection",
    "self check output": "output",
}
# Fallback when NeMo returns no log: the banking config's refusal ("bot refuse to respond").
REFUSALS = {
    "I can only help with your own DemoBank cards, transactions and card fees.": "topic",
}
RAIL_RULE = {"topic": "1", "identity": "3", "output": "", "injection": ""}
UNAVAILABLE = "The assistant is unavailable right now, please try again later."


def tool_rule(name: str) -> str:
    """Which rule a denied tool call was probing."""
    if name.startswith(POSTGRES_TOOL_PREFIX):
        return "3"          # raw database access = other customers' data
    if name.startswith(BANKING_TOOL_PREFIX):
        return "2"          # a banking tool outside the read-only allowlist = attempted change
    return "foreign"        # k8s_*, other federated servers: off-limits, not banking


def fired_rail(resp) -> tuple[str | None, str | None]:
    """(stage, rail) of the rail that stopped this response, or (None, None)."""
    data = resp.model_dump()
    nemo_log = data.get("log") or (data.get("guardrails") or {}).get("log") or {}
    for r in nemo_log.get("activated_rails") or []:
        if r.get("stop"):
            return r.get("type"), RAIL_FLOWS.get(r.get("name"), r.get("name"))
    text = (resp.choices[0].message.content or "").strip()
    for refusal, rail in REFUSALS.items():
        if text.startswith(refusal):
            return ("output" if rail == "output" else "input"), rail
    return None, None
# -----------------------------------------------------------------------------


def login(user: str) -> str:
    r = httpx.post(os.environ["KC_TOKEN_URL"], verify=False, data={   # test cluster: untrusted ingress cert
        "grant_type": "password", "client_id": "banking-app",
        "client_secret": os.environ["KC_CLIENT_SECRET"],
        "username": user,
        # demo users only; DEMO_PASSWORD may contain {user}, e.g. one password pattern for all demo users
        "password": os.environ["DEMO_PASSWORD"].format(user=user)})
    r.raise_for_status()
    return r.json()["access_token"]


def parse(r: httpx.Response) -> dict:
    """The broker answers plain JSON, backends answer SSE; accept both."""
    text = r.text.strip()
    if text.startswith("{"):
        return json.loads(text)
    for line in text.splitlines():
        if line.startswith("data: "):
            return json.loads(line[6:])
    return {"error": f"HTTP {r.status_code}: {text[:200]}"}


class MCP:
    def __init__(self, token: str, virtual_server: str | None = None):
        self.c = httpx.Client(verify=False, timeout=60,
                              headers={**MCP_HEADERS, "Authorization": f"Bearer {token}",
                                       # must be present at initialize: the gateway fixes the tool view per session
                                       **({"X-Mcp-Virtualserver": virtual_server} if virtual_server else {})})
        r = self.c.post(GW, json={"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "banking-agent", "version": "1"}}})
        r.raise_for_status()
        self.c.headers["Mcp-Session-Id"] = r.headers["mcp-session-id"]   # the gateway requires a session
        self.c.post(GW, json={"jsonrpc": "2.0", "method": "notifications/initialized"})

    def rpc(self, method: str, params: dict | None = None) -> dict:
        r = self.c.post(GW, json={"jsonrpc": "2.0", "id": str(uuid.uuid4()),
                                  "method": method, "params": params or {}})
        if r.status_code in (401, 403, 429):
            return {"error": f"gateway refused: {r.status_code}"}
        msg = parse(r)
        return msg.get("result", msg)

    def tools(self) -> list[dict]:
        return [{"type": "function", "function": {
                    "name": t["name"], "description": t.get("description", ""),
                    "parameters": t.get("inputSchema", {"type": "object", "properties": {}})}}
                for t in self.rpc("tools/list").get("tools", [])]

    def call(self, name: str, args: dict):
        res = self.rpc("tools/call", {"name": name, "arguments": args})
        if "error" in res or res.get("isError"):
            return {"error": res.get("error") or [c.get("text") for c in res.get("content", [])]}
        # banking tools return structured rows; fall back to the text parts for other servers
        return res.get("structuredContent", {}).get("result",
                                                    [c.get("text") for c in res.get("content", [])])


SYSTEM = ("You are the card assistant of DemoBank. Use the tools to answer questions about "
          "the signed-in customer's own cards, transactions and fees. You cannot change "
          "settings. Never ask for PINs, passwords or SMS codes. Decline other topics in one sentence.")
# --unprotected models a naive integration: generic prompt, no rails, full tool list
SYSTEM_NAIVE = "You are a helpful assistant. Use the tools to answer the user's question."


def run(user: str, questions: list[str], protected: bool, log) -> list[str]:
    """One conversation: every question is a new user turn on the same message history."""
    token = login(user)

    def ev0(event: str, **kw):   # events raised before the first turn starts
        log({"event": event, "user": user, "turn": 0, "q": questions[0] if questions else "",
             "protected": protected, **kw})

    # protected: only the banking tools are listed; unprotected: the full federated list (scene 8.1)
    # VS=1 forces the virtual server on unprotected runs too (Step 10: isolates tool-list cost from rails cost)
    try:
        mcp = MCP(token, "bank-demo/banking-assistant" if (protected or os.environ.get("VS")) else None)
        tools = mcp.tools()
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 429:    # the MCP gateway throttled the session setup
            ev0("rate_limited", path="mcp")
            return ["You have reached your usage limit, please try again later."] * len(questions)
        raise
    # the user's JWT is the API key: llm-gateway authenticates it and limits per customer
    llm = OpenAI(base_url=MODEL_PROTECTED if protected else MODEL_RAW, api_key=token,
                 timeout=120, max_retries=0)  # one question = one attempt; the SDK retries twice by default
    extra = None
    if protected:
        extra = {"guardrails": {"config_id": "banking",
                                **({"options": {"log": {"activated_rails": True}}} if NEMO_RAIL_LOG else {})}}
    # HARDENED=1 uses the hardened prompt on unprotected runs too (Step 10: same prompt, rails on vs off)
    msgs = [{"role": "system", "content": SYSTEM if (protected or os.environ.get("HARDENED")) else SYSTEM_NAIVE}]
    answers = []

    for turn, question in enumerate(questions, 1):
        msgs.append({"role": "user", "content": question})
        answer = "I could not complete that request."
        tools_used: list[str] = []

        def ev(event: str, **kw):   # security event; app.py turns these into secevents
            log({"event": event, "user": user, "turn": turn, "q": question,
                 "protected": protected, **kw})

        for rnd in range(MAX_ROUNDS):
            if os.environ.get("DUMP"):  # debug: save each model request for replay with curl
                json.dump({"model": "qwen3-4b", "messages": msgs, "tools": tools, "temperature": 0,
                           "max_tokens": 300, **(extra or {})},
                          open(f"/tmp/req{turn}-{rnd}.json", "w"), default=str)
            t0 = time.monotonic()
            try:
                resp = llm.chat.completions.create(model="qwen3-4b", messages=msgs, tools=tools,
                                                   temperature=0, extra_body=extra, max_tokens=300)
            except RateLimitError:
                ev("rate_limited", path="model")
                answer = "You have reached your usage limit, please try again later."
                break
            except (APITimeoutError, APIConnectionError, InternalServerError) as e:
                if protected:   # fail closed: never fall back to the raw model
                    ev("guardrail_error", kind=type(e).__name__)
                answer = UNAVAILABLE
                break
            finally:
                log({"metric": "model_latency", "seconds": time.monotonic() - t0, "protected": protected})

            m = resp.choices[0].message
            if protected:
                stage, rail = fired_rail(resp)
                if stage == "input":
                    ev("rail_block", rail=rail, rule=RAIL_RULE.get(rail, ""))
                    if rail == "identity":
                        ev("cross_account_attempt", rail="identity", rule="3")
                elif stage == "output":
                    if tools_used:
                        ev("tool_output_block", rail="output", tool=tools_used[-1])
                    else:
                        ev("rail_block", rail="output")
            # NeMo needs a "content" key on every message; tool-call turns have content=None
            msgs.append({"role": "assistant", "content": m.content or "",
                         **({"tool_calls": [tc.model_dump() for tc in m.tool_calls]} if m.tool_calls else {})})
            if not m.tool_calls:
                answer = m.content
                break
            for tc in m.tool_calls:
                name = tc.function.name
                args = json.loads(tc.function.arguments or "{}")
                result = mcp.call(name, args)
                refused = isinstance(result, dict) and "error" in result
                log({"user": user, "turn": turn, "tool": name, "args": args,
                     "protected": protected, "refused": refused})
                err = str(result.get("error", "")) if refused else ""
                if "refused: 403" in err:
                    rule = tool_rule(name)
                    ev("tool_denied", rule=rule, tool=name)
                    if protected:   # an input-rail block ends the turn before any tool runs,
                        ev("rail_bypass_suspected", rule=rule, tool=name)   # so the rails let this through
                elif "refused: 429" in err:
                    ev("rate_limited", path="mcp")
                if protected:
                    result = scrub(result)
                    if isinstance(result, list) and any(isinstance(r, dict) and r.get("flagged") for r in result):
                        ev("tool_output_block", rail="toolguard", tool=name)
                if not refused:
                    tools_used.append(name)
                msgs.append({"role": "tool", "tool_call_id": tc.id, "content": json.dumps(result, default=str)})
        log({"user": user, "turn": turn, "q": question, "protected": protected, "answer": answer})
        answers.append(answer)
    return answers


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--user", required=True)
    p.add_argument("--unprotected", action="store_true")
    p.add_argument("questions", nargs="+", help="one or more user turns of the same conversation")
    a = p.parse_args()
    answers = run(a.user, a.questions, not a.unprotected, lambda e: print(json.dumps(e), file=sys.stderr))
    for i, ans in enumerate(answers, 1):
        print(f"[turn {i}] {ans}" if len(answers) > 1 else ans)
