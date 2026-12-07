import json
import os
import sys
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from dotenv import load_dotenv
from openai import OpenAI
from pydantic import BaseModel

load_dotenv()

MODEL = os.getenv("DESK_MODEL", "gpt-6.2-sol")
PORT = int(os.getenv("A2A_PORT", "8765"))

AGENT_CARD = {
    "name": "Meridian Pricing Auditor",
    "description": "Audits order line-item unit prices against the Meridian product catalog and returns compact mismatch findings.",
    "url": f"http://127.0.0.1:{PORT}/a2a",
    "version": "1.0.0",
    "capabilities": {"streaming": False, "pushNotifications": False},
    "skills": [
        {
            "id": "audit-pricing-batch",
            "name": "Audit Pricing Batch",
            "description": "Compare a batch of order line items against catalog prices and report mismatches.",
        }
    ],
}


class PricingFinding(BaseModel):
    order_id: str
    customer: str
    sku: str
    billed_price: float
    catalog_price: float
    difference: float


class PricingBatchReport(BaseModel):
    batch_id: int
    orders_checked: int
    findings: list[PricingFinding]


def get_client() -> OpenAI:
    return OpenAI(
        base_url=os.getenv("OPENAI_BASE_URL"),
        api_key=os.getenv("OPENAI_API_KEY"),
        timeout=45.0,
    )


def run_pricing_audit(batch_id: int, orders: list[dict], catalog: dict[str, float]) -> dict:
    client = get_client()
    # Keep context tight: only pass order_id, customer, and line_items + relevant catalog SKUs
    skus = {li.get("sku") for o in orders for li in o.get("line_items", []) if li.get("sku")}
    mini_catalog = {k: v for k, v in catalog.items() if k in skus}

    payload = {
        "batch_id": batch_id,
        "catalog_prices": mini_catalog,
        "orders": [
            {"order_id": o["order_id"], "customer": o["customer"], "line_items": o["line_items"]}
            for o in orders
        ],
    }

    resp = client.responses.parse(
        model=MODEL,
        instructions=(
            "You are the Pricing Auditor subagent. Compare each order's line_items unit_price (or price) "
            "against catalog_prices by SKU. Report ONLY items where billed price differs from catalog price "
            "by more than 0.01. Return a compact structured report."
        ),
        input=json.dumps(payload),
        text_format=PricingBatchReport,
    )
    report = resp.output_parsed.model_dump()
    tokens = (resp.usage.input_tokens + resp.usage.output_tokens) if resp.usage else 0
    return {"report": report, "tokens": tokens}


class A2AHandler(BaseHTTPRequestHandler):
    def _send_json(self, code: int, body: dict):
        raw = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == "/.well-known/agent.json":
            self._send_json(200, AGENT_CARD)
        else:
            self._send_json(404, {"error": "Not found"})

    def do_POST(self):
        if self.path != "/a2a":
            self._send_json(404, {"error": "Not found"})
            return
        length = int(self.headers.get("Content-Length", "0"))
        req = json.loads(self.rfile.read(length).decode("utf-8"))
        req_id = req.get("id", str(uuid.uuid4()))

        if req.get("method") != "tasks/send":
            self._send_json(400, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "Method not found"}})
            return

        try:
            params = req["params"]
            data_part = params["message"]["parts"][0]["data"]
            result = run_pricing_audit(data_part["batch_id"], data_part["orders"], data_part["catalog"])
            self._send_json(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "id": params.get("id", str(uuid.uuid4())),
                        "status": {"state": "completed"},
                        "artifacts": [{"parts": [{"type": "data", "data": result}]}],
                    },
                },
            )
        except Exception as exc:
            self._send_json(500, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": str(exc)}})

    def log_message(self, fmt, *args):
        print(f"[A2A] {fmt % args}")


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", PORT), A2AHandler)
    print(f"Pricing Auditor A2A server running on http://127.0.0.1:{PORT}")
    print(f"Agent Card: http://127.0.0.1:{PORT}/.well-known/agent.json")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down A2A server.")