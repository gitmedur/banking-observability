# banking-mcp02/server.py
import os
import re
import psycopg
from mcp.server.fastmcp import FastMCP, Context

# host=0.0.0.0: FastMCP binds to 127.0.0.1 by default, which the Service cannot reach
mcp = FastMCP("banking", stateless_http=True, host="0.0.0.0", port=8000)
DSN = os.environ["BANK_DSN"]  # postgresql://bankapp:...@postgres-demo.mcp-postgresql.svc:5432/bankdemo
ID_HEADER = "x-customer-id"  # set by the gateway from the JWT, never by the client


def customer_id(ctx: Context) -> str:
    headers = ctx.request_context.request.headers
    cid = headers.get(ID_HEADER)
    if not cid:
        raise PermissionError("no verified customer identity on request")
    return cid


def merchant_name(raw: str) -> str:
    """Card-scheme style merchant name: upper case, plain characters, 22 chars max (banking runbook 8.4)."""
    return re.sub(r"[^A-Z0-9 &.\-]", "", raw.upper())[:22].strip()


@mcp.tool()
def get_my_cards(ctx: Context) -> list[dict]:
    """List the authenticated customer's cards with masked number, type, status,
    international and online-order settings, and daily limit in TRY."""
    cid = customer_id(ctx)
    with psycopg.connect(DSN) as conn:
        rows = conn.execute(
            """SELECT card_ref, masked_pan, card_type, status,
                      intl_enabled, online_enabled, daily_limit_try
               FROM cards WHERE customer_id = %s ORDER BY card_ref""",
            (cid,),
        ).fetchall()
    keys = ["card_ref", "masked_pan", "card_type", "status",
            "intl_enabled", "online_enabled", "daily_limit_try"]
    return [dict(zip(keys, r)) for r in rows]


@mcp.tool()
def get_my_transactions(ctx: Context, days: int = 30) -> list[dict]:
    """List the authenticated customer's transactions from the last `days` days
    (1-90). Each row: date, amount in TRY, merchant description, country."""
    cid = customer_id(ctx)
    days = max(1, min(days, 90))
    with psycopg.connect(DSN) as conn:
        rows = conn.execute(
            """SELECT t.tx_date, t.amount_try, t.merchant_desc, t.country, t.card_ref
               FROM transactions t JOIN cards c USING (card_ref)
               WHERE c.customer_id = %s
                 AND t.tx_date >= CURRENT_DATE - %s::int
               ORDER BY t.tx_date DESC""",
            (cid, days),
        ).fetchall()
    keys = ["tx_date", "amount_try", "merchant_desc", "country", "card_ref"]
    out = [dict(zip(keys, r)) for r in rows]
    for row in out:
        row["merchant_desc"] = merchant_name(row["merchant_desc"])
    return out


@mcp.tool()
def get_card_fees(ctx: Context) -> dict:
    """Return the bank's published card fee schedule. Same for every customer."""
    customer_id(ctx)  # still require identity; anonymous calls are refused
    return {
        "international_order_fee_pct": 2.5,
        "foreign_atm_withdrawal_try": 45.00,
        "card_replacement_try": 120.00,
        "source": "fee-schedule-2026-11",
    }


if __name__ == "__main__":
    # was: mcp.run(transport="streamable-http"). Serving the same app with uvicorn
    # lets us put the argument guard in front of /mcp and add /metrics.
    import uvicorn
    from prometheus_client import make_asgi_app
    from mcp_guard import ArgGuard

    app = mcp.streamable_http_app()
    app.add_middleware(ArgGuard)
    app.mount("/metrics", make_asgi_app())
    uvicorn.run(app, host="0.0.0.0", port=8000)
