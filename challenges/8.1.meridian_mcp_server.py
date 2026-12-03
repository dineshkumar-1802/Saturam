import argparse
import csv
import json
import sqlite3
from datetime import datetime
from pathlib import Path
import uvicorn
from mcp.server.fastmcp import FastMCP
from starlette.responses import JSONResponse

ORDERS_DB = Path("data/orders.db")
CATALOG_CSV = Path("data/catalog.csv")
POLICIES_DIR = Path("data/policies")
OUTBOX_DIR = Path("outbox")
OUTBOX_DIR.mkdir(exist_ok=True)

# Stateless Streamable HTTP server
mcp = FastMCP("meridian-ops", stateless_http=True)

# Demo tokens for HTTP transport auth
TOKENS = {
    "meridian-read-token": {"read"},
    "meridian-admin-token": {"read", "write"},
}
WRITE_TOOLS = {"draft_email"}


# ==========================================
# TOOLS
# ==========================================

@mcp.tool()
def search_orders(customer: str | None = None, status: str | None = None) -> str:
    """Search orders in orders.db by customer name and/or status."""
    conn = sqlite3.connect(ORDERS_DB)
    conn.row_factory = sqlite3.Row
    query, params = "SELECT * FROM orders WHERE 1=1", []
    if customer:
        query += " AND LOWER(customer) LIKE ?"
        params.append(f"%{customer.lower()}%")
    if status:
        query += " AND LOWER(status) = ?"
        params.append(status.lower())
    rows = conn.execute(query + " LIMIT 25", params).fetchall()
    conn.close()
    orders = []
    for r in rows:
        d = dict(r)
        d["line_items"] = json.loads(d["line_items"])
        orders.append(d)
    return json.dumps({"count": len(orders), "orders": orders})


@mcp.tool()
def get_order(order_id: str) -> str:
    """Look up a single order by exact order_id (e.g., MS-10422)."""
    conn = sqlite3.connect(ORDERS_DB)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id.strip().upper(),)).fetchone()
    conn.close()
    if not row:
        return json.dumps({"error": f"Order '{order_id}' not found."})
    d = dict(row)
    d["line_items"] = json.loads(d["line_items"])
    return json.dumps(d)


@mcp.tool()
def search_catalog(query: str) -> str:
    """Search Meridian's product catalog by keyword or SKU."""
    q = query.lower()
    matches = []
    with CATALOG_CSV.open(encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if q in f"{row['sku']} {row['name']} {row['category']} {row['specs']}".lower():
                matches.append(row)
    return json.dumps({"count": len(matches), "results": matches[:10]})


@mcp.tool()
def check_stock(sku: str) -> str:
    """Check live stock and unit price for an exact product SKU."""
    target = sku.strip().upper()
    with CATALOG_CSV.open(encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if row["sku"].upper() == target:
                return json.dumps({
                    "sku": row["sku"],
                    "name": row["name"],
                    "stock": int(row["stock"]),
                    "in_stock": int(row["stock"]) > 0,
                    "unit_price": float(row["unit_price"]),
                })
    return json.dumps({"error": f"SKU '{sku}' not found."})


@mcp.tool()
def draft_email(to: str, subject: str, body: str) -> str:
    """[WRITE] Save an email draft to outbox/ without sending."""
    ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:19]
    safe_subj = "".join(c if c.isalnum() else "_" for c in subject)[:30]
    fpath = OUTBOX_DIR / f"{ts}_{safe_subj}.txt"
    fpath.write_text(f"To: {to}\nSubject: {subject}\n\n{body}\n", encoding="utf-8")
    return json.dumps({"status": "draft_saved", "file": str(fpath)})


# ==========================================
# RESOURCES (Policy Documents)
# ==========================================

@mcp.resource("policy://list")
def list_policies() -> str:
    """List available Meridian policy document filenames."""
    return json.dumps(sorted(p.name for p in POLICIES_DIR.glob("*.md")))


@mcp.resource("policy://{filename}")
def read_policy(filename: str) -> str:
    """Read a specific Meridian policy markdown document."""
    fpath = POLICIES_DIR / filename
    if not fpath.exists() or fpath.suffix != ".md":
        return f"Policy not found: {filename}"
    return fpath.read_text(encoding="utf-8")


# ==========================================
# PROMPT
# ==========================================

@mcp.prompt("delay-apology")
def delay_apology_prompt(customer: str, order_id: str) -> str:
    """Standard template for apologizing to a customer about a delayed order."""
    return (
        f"Draft a concise, empathetic apology email to {customer} regarding delayed order {order_id}. "
        "Quote Meridian's Shipping & Delay Compensation policy (5% freight credit and priority "
        "re-shipment if stock is available) and state the current stock status of each item."
    )


# ==========================================
# HTTP AUTH MIDDLEWARE (Read / Write Scopes)
# ==========================================

class ScopeAuthMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        headers = dict(scope.get("headers", []))
        auth = headers.get(b"authorization", b"").decode()
        if not auth.startswith("Bearer "):
            resp = JSONResponse({"error": "Unauthorized: missing Bearer token"}, status_code=401)
            return await resp(scope, receive, send)

        token = auth.removeprefix("Bearer ").strip()
        scopes = TOKENS.get(token)
        if not scopes:
            resp = JSONResponse({"error": "Unauthorized: invalid token"}, status_code=401)
            return await resp(scope, receive, send)

        # Read request body once to inspect JSON-RPC tool name for write-scope enforcement
        body = b""
        more = True
        while more:
            msg = await receive()
            body += msg.get("body", b"")
            more = msg.get("more_body", False)

        try:
            payload = json.loads(body.decode("utf-8")) if body else {}
            if payload.get("method") == "tools/call":
                tool_name = payload.get("params", {}).get("name")
                if tool_name in WRITE_TOOLS and "write" not in scopes:
                    resp = JSONResponse(
                        {"error": f"Forbidden: token lacks 'write' scope for tool '{tool_name}'"},
                        status_code=403,
                    )
                    return await resp(scope, receive, send)
        except Exception:
            pass

        # Replay body for the downstream MCP app
        sent_body = False

        async def replay_receive():
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        return await self.app(scope, replay_receive, send)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    if args.transport == "stdio":
        mcp.run(transport="stdio")
    else:
        app = ScopeAuthMiddleware(mcp.streamable_http_app())
        print(f"Starting meridian-ops Streamable HTTP server on http://127.0.0.1:{args.port}/mcp")
        uvicorn.run(app, host="127.0.0.1", port=args.port)