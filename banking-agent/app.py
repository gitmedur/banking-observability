# app.py: banking-agent as a service. Demo only: it logs in as the named user
# with the demo password, so never expose it with a Route.
import json, uuid
from fastapi import FastAPI
from pydantic import BaseModel
from prometheus_client import make_asgi_app
import agent
from secevents import emit, GUARD_ERRORS, GUARD_LATENCY, TURNS

app = FastAPI()
app.mount("/metrics", make_asgi_app())

DETAIL_KEYS = ("tool", "path", "kind")
PRIVATE_KEYS = ("q", "answer", "args")   # never in the trace lines


class ChatIn(BaseModel):
    user: str                      # alice, bob
    questions: list[str]           # one conversation, one or more turns
    mode: str = "protected"        # or "unprotected"
    session: str | None = None


@app.post("/chat")
def chat(body: ChatIn):
    protected = body.mode == "protected"
    mode = "protected" if protected else "unprotected"
    session = body.session or str(uuid.uuid4())
    TURNS.labels(mode).inc(len(body.questions))

    def log(e: dict):
        if e.get("metric") == "model_latency":
            GUARD_LATENCY.labels(mode).observe(e["seconds"])
            return
        event = e.get("event")
        if not event:   # ordinary trace line, minus anything the customer typed
            print(json.dumps({"type": "agent_trace", "session": session,
                              **{k: v for k, v in e.items() if k not in PRIVATE_KEYS}},
                             default=str), flush=True)
            return
        if event == "guardrail_error":
            GUARD_ERRORS.labels(e.get("kind", "")).inc()
        emit(event, customer=body.user, session=session, mode=mode,
             prompt=e.get("q", ""), rail=e.get("rail") or "", rule=e.get("rule", ""),
             **{k: e[k] for k in DETAIL_KEYS if k in e})

    answers = agent.run(body.user, body.questions, protected, log)
    return {"session": session, "answers": answers}


@app.get("/healthz")
def healthz():
    return {"ok": True}
