import json
import os
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()

PROD_DB = Path("data/prod_desk.db")
PROD_DB.parent.mkdir(parents=True, exist_ok=True)
PORT = int(os.getenv("PORT", os.getenv("WEBSITES_PORT", "8000")))
PRIMARY_MODEL = os.getenv("DESK_MODEL", "gpt-6.2-sol")
FAST_MODEL = os.getenv("DESK_FAST_MODEL", "gpt-6.2-sol")

CHAOS_PRIMARY_DOWN = False
METRICS_LOCK = threading.Lock()
LATENCIES_MS: list[float] = []
REQ_TOTAL = 0
REQ_ERRORS = 0


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(PROD_DB, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def init_db():
    conn = get_db()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS tenant_memories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tenant_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS jobs (
            job_id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            prompt TEXT NOT NULL,
            status TEXT NOT NULL,
            result_json TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS usage_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tenant_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            provider TEXT NOT NULL,
            model TEXT NOT NULL,
            route TEXT NOT NULL,
            tokens INTEGER NOT NULL,
            cost_usd REAL NOT NULL,
            ts TEXT NOT NULL
        );
        """
    )
    conn.commit()
    conn.close()


TENANT_BUDGET_USD = 5.00


def check_tenant_budget(tenant_id: str):
    conn = get_db()
    spent = conn.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM usage_ledger WHERE tenant_id = ?", (tenant_id,)).fetchone()[0]
    conn.close()
    if spent >= TENANT_BUDGET_USD:
        raise PermissionError(f"Tenant '{tenant_id}' exceeded budget (${spent:.4f} >= ${TENANT_BUDGET_USD:.2f})")


def record_usage(tenant_id: str, user_id: str, provider: str, model: str, route: str, tokens: int, cost_usd: float):
    conn = get_db()
    conn.execute(
        "INSERT INTO usage_ledger (tenant_id, user_id, provider, model, route, tokens, cost_usd, ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (tenant_id, user_id, provider, model, route, tokens, cost_usd, now_iso()),
    )
    conn.commit()
    conn.close()


def gateway_complete(tenant_id: str, user_id: str, prompt: str, task_type: str = "fast", live_llm: bool = False) -> dict:
    check_tenant_budget(tenant_id)
    model = FAST_MODEL if task_type == "fast" else PRIMARY_MODEL
    providers = ["primary_openai", "fallback_local_gateway"]

    last_err = None
    for provider in providers:
        try:
            if provider == "primary_openai":
                if CHAOS_PRIMARY_DOWN:
                    raise RuntimeError("Simulated primary provider outage (503)")
                if live_llm and os.getenv("OPENAI_API_KEY"):
                    client = OpenAI(base_url=os.getenv("OPENAI_BASE_URL"), api_key=os.getenv("OPENAI_API_KEY"), timeout=20.0)
                    resp = client.responses.create(model=model, input=prompt)
                    tokens = (resp.usage.input_tokens + resp.usage.output_tokens) if resp.usage else 120
                    text = resp.output_text.strip()
                else:
                    time.sleep(0.02)
                    tokens = 85 if task_type == "fast" else 240
                    text = f"[{provider}/{model}] Processed ({task_type}) for tenant={tenant_id}: {prompt[:80]}"
            else:
                time.sleep(0.03)
                tokens = 90
                text = f"[{provider}/fallback-model] Failover response for tenant={tenant_id}: {prompt[:80]}"

            cost = round(tokens * (0.000001 if task_type == "fast" else 0.000005), 6)
            record_usage(tenant_id, user_id, provider, model, task_type, tokens, cost)
            return {"text": text, "provider": provider, "model": model, "tokens": tokens, "cost_usd": cost}
        except Exception as exc:
            last_err = exc
            continue

    raise RuntimeError(f"All providers failed: {last_err}")


def worker_loop():
    while True:
        try:
            conn = get_db()
            job = conn.execute(
                "SELECT * FROM jobs WHERE status IN ('PENDING', 'RUNNING') ORDER BY created_at ASC LIMIT 1"
            ).fetchone()
            if job:
                conn.execute("UPDATE jobs SET status = 'RUNNING', updated_at = ? WHERE job_id = ?", (now_iso(), job["job_id"]))
                conn.commit()
                res = gateway_complete(job["tenant_id"], job["user_id"], job["prompt"], task_type="strong", live_llm=False)
                conn.execute(
                    "UPDATE jobs SET status = 'COMPLETED', result_json = ?, updated_at = ? WHERE job_id = ?",
                    (json.dumps(res), now_iso(), job["job_id"]),
                )
                conn.commit()
            conn.close()
        except Exception as exc:
            print(f"[WORKER ERROR] {exc}")
        time.sleep(0.2)


class ProdHandler(BaseHTTPRequestHandler):
    def _json(self, code: int, body: dict):
        raw = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length", "0"))
        return json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}

    def _identity(self) -> tuple[str, str]:
        return self.headers.get("X-Tenant-Id", "default"), self.headers.get("X-User-Id", "anon")

    def do_GET(self):
        tenant_id, _ = self._identity()

        if self.path == "/health":
            self._json(200, {"status": "ok", "primary_down": CHAOS_PRIMARY_DOWN})
            return

        if self.path == "/metrics":
            with METRICS_LOCK:
                s = sorted(LATENCIES_MS)
                p50 = s[len(s) // 2] if s else 0.0
                p95 = s[int(len(s) * 0.95)] if s else 0.0
                err_rate = (REQ_ERRORS / REQ_TOTAL) if REQ_TOTAL else 0.0
            self._json(200, {"requests": REQ_TOTAL, "errors": REQ_ERRORS, "error_rate": round(err_rate, 4), "p50_ms": round(p50, 2), "p95_ms": round(p95, 2)})
            return

        if self.path == "/admin/costs":
            conn = get_db()
            rows = conn.execute(
                "SELECT tenant_id, COUNT(*) AS calls, SUM(tokens) AS total_tokens, ROUND(SUM(cost_usd), 6) AS total_cost_usd "
                "FROM usage_ledger GROUP BY tenant_id ORDER BY total_cost_usd DESC"
            ).fetchall()
            conn.close()
            self._json(200, {"tenants": [dict(r) for r in rows]})
            return

        if self.path.startswith("/v1/jobs/"):
            job_id = self.path.split("/")[-1]
            conn = get_db()
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ? AND tenant_id = ?", (job_id, tenant_id)).fetchone()
            conn.close()
            if not row:
                self._json(404, {"error": "Job not found for this tenant"})
                return
            d = dict(row)
            if d["result_json"]:
                d["result"] = json.loads(d["result_json"])
            self._json(200, d)
            return

        if self.path.startswith("/v1/memory"):
            conn = get_db()
            rows = conn.execute("SELECT id, user_id, content, created_at FROM tenant_memories WHERE tenant_id = ?", (tenant_id,)).fetchall()
            conn.close()
            self._json(200, {"tenant_id": tenant_id, "memories": [dict(r) for r in rows]})
            return

        self._json(404, {"error": "Not found"})

    def do_POST(self):
        global CHAOS_PRIMARY_DOWN, REQ_TOTAL, REQ_ERRORS
        t0 = time.perf_counter()
        tenant_id, user_id = self._identity()
        data = self._body()

        try:
            if self.path == "/v1/chat/stream":
                res = gateway_complete(tenant_id, user_id, data.get("prompt", ""), task_type=data.get("route", "fast"))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                for word in res["text"].split(" "):
                    self.wfile.write(f"data: {json.dumps({'token': word + ' '})}\n\n".encode("utf-8"))
                self.wfile.write(f"data: {json.dumps({'done': True, 'provider': res['provider'], 'cost_usd': res['cost_usd']})}\n\n".encode("utf-8"))
                return

            if self.path == "/v1/jobs":
                job_id = uuid.uuid4().hex[:10]
                conn = get_db()
                conn.execute(
                    "INSERT INTO jobs (job_id, tenant_id, user_id, prompt, status, created_at, updated_at) VALUES (?, ?, ?, ?, 'PENDING', ?, ?)",
                    (job_id, tenant_id, user_id, data.get("prompt", ""), now_iso(), now_iso()),
                )
                conn.commit()
                conn.close()
                self._json(202, {"job_id": job_id, "status": "PENDING"})
                return

            if self.path == "/v1/webhooks/approve":
                job_id = data.get("job_id")
                decision = data.get("decision", "APPROVED").upper()
                conn = get_db()
                conn.execute("UPDATE jobs SET status = ?, updated_at = ? WHERE job_id = ? AND tenant_id = ?", (f"HUMAN_{decision}", now_iso(), job_id, tenant_id))
                conn.commit()
                conn.close()
                self._json(200, {"job_id": job_id, "status": f"HUMAN_{decision}"})
                return

            if self.path == "/v1/memory":
                conn = get_db()
                conn.execute(
                    "INSERT INTO tenant_memories (tenant_id, user_id, content, created_at) VALUES (?, ?, ?, ?)",
                    (tenant_id, user_id, data.get("content", ""), now_iso()),
                )
                conn.commit()
                conn.close()
                self._json(201, {"status": "saved", "tenant_id": tenant_id})
                return

            if self.path == "/admin/chaos/provider":
                CHAOS_PRIMARY_DOWN = bool(data.get("down", False))
                self._json(200, {"primary_down": CHAOS_PRIMARY_DOWN})
                return

            self._json(404, {"error": "Not found"})
        except Exception as exc:
            with METRICS_LOCK:
                REQ_ERRORS += 1
            self._json(500, {"error": str(exc)})
        finally:
            lat = (time.perf_counter() - t0) * 1000
            with METRICS_LOCK:
                REQ_TOTAL += 1
                LATENCIES_MS.append(lat)

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    init_db()
    threading.Thread(target=worker_loop, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), ProdHandler)
    print(f"Meridian Desk Production Server running on http://0.0.0.0:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
