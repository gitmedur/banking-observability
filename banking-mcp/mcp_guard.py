# mcp_guard.py (put it next to secevents.py in the banking-mcp source)
import json, os
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse
from secevents import emit

FORBIDDEN_ARGS = {"customer_id", "account_id", "iban", "card_number", "user"}
# The identity header the AuthPolicy injects (the one the tools already read).
IDENTITY_HEADER = os.getenv("IDENTITY_HEADER", "x-customer-id")


class ArgGuard(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        if request.method == "POST":
            try:
                msg = json.loads(await request.body())
            except ValueError:
                msg = None
            if isinstance(msg, dict) and msg.get("method") == "tools/call":
                params = msg.get("params") or {}
                extra = FORBIDDEN_ARGS & set(params.get("arguments") or {})
                if extra:
                    emit("cross_account_attempt",
                         customer=request.headers.get(IDENTITY_HEADER, "unknown"),
                         session="", rule="3", mode="protected",
                         tool=params.get("name", ""), args=sorted(extra))
                    return JSONResponse({"jsonrpc": "2.0", "id": msg.get("id"),
                        "error": {"code": -32602,
                                  "message": "Identity comes from your session, not from arguments."}})
        return await call_next(request)
