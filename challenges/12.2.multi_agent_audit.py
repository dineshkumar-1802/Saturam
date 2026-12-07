import argparse
import concurrent.futures
import json
import os
import sqlite3
import sys
import time
import urllib.request
import uuid
from pathlib import Path
from dotenv import load_dotenv
from openai import OpenAI
from pydantic import BaseModel

load_dotenv()

ORDERS_DB = Path("data/orders.db")
BLACKBOARD = Path("out/ch12_blackboard")
BLACKBOARD.mkdir(parents=True, exist_ok=True)
A2A_BASE = os.getenv("A2A_BASE", "http://127.0.0.1:8765")
SUBAGENT_TOKEN_BUDGET = 12_000


def get_client() -> OpenAI:
    return OpenAI(
        base_url=os.getenv("OPENAI_BASE_URL"),
        api_key=os.getenv("OPENAI_API_KEY"),
        timeout=45.0,
    )


# ==========================================
# DATA & CATALOG LOADER
# ==========================================

def load_orders_and_catalog(limit: int) -> tuple[list[dict], dict[str, float]]:
    conn = sqlite3.connect(ORDERS_DB)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM orders ORDER BY order_id ASC LIMIT ?", (limit,)).fetchall()
    orders = []
    sku_prices: dict[str, list[float]] = {}
    for r in rows:
        d = dict(r)
        d["line_items"] = json.loads(d["line_items"])
        orders.append(d)
        for li in d["line_items"]:
            sku = li.get("sku")
            price = li.get("unit_price", li.get("price"))
            if sku and price is not None:
                sku_prices.setdefault(sku, []).append(float(price))

    # Try loading explicit catalog table or JSON; otherwise infer modal price per SKU
    catalog: dict[str, float] = {}
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "products" in tables:
        for r in conn.execute("SELECT sku, unit_price FROM products"):
            catalog[r["sku"]] = float(r["unit_price"])
    elif Path("data/catalog.json").exists():
        raw = json.loads(Path("data/catalog.json").read_text(encoding="utf-8"))
        if isinstance(raw, list):
            for item in raw:
                catalog[item["sku"]] = float(item.get("unit_price", item.get("price", 0)))
        elif isinstance(raw, dict):
            catalog = {k: float(v) for k, v in raw.items()}
    else:
        for sku, vals in sku_prices.items():
            catalog[sku] = max(set(vals), key=vals.count)
    conn.close()
    return orders, catalog


# ==========================================
# STRUCTURED REPORTS
# ==========================================

class PolicyViolation(BaseModel):
    order_id: str
    customer: str
    issue: str


class PolicyBatchReport(BaseModel):
    batch_id: int
    violations: list[PolicyViolation]


class VerificationItem(BaseModel):
    order_id: str
    sku: str
    confirmed: bool
    note: str


class VerificationReport(BaseModel):
    sampled: int
    confirmed_count: int
    items: list[VerificationItem]


# ==========================================
# SUBAGENTS
# ==========================================

def call_a2a_pricing_auditor(batch_id: int, orders: list[dict], catalog: dict[str, float], retries: int = 2) -> dict:
    """Call the remote Pricing Auditor over Agent2Agent (JSON-RPC tasks/send)."""
    body = {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "method": "tasks/send",
        "params": {
            "id": f"pricing-batch-{batch_id}",
            "message": {
                "role": "user",
                "parts": [{"type": "data", "data": {"batch_id": batch_id, "orders": orders, "catalog": catalog}}],
            },
        },
    }
    raw = json.dumps(body).encode("utf-8")
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(f"{A2A_BASE}/a2a", data=raw, headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=45) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            out = data["result"]["artifacts"][0]["parts"][0]["data"]
            (BLACKBOARD / f"pricing_batch_{batch_id}.json").write_text(json.dumps(out["report"], indent=2), encoding="utf-8")
            return out
        except Exception as exc:
            if attempt == retries:
                return {"report": {"batch_id": batch_id, "orders_checked": 0, "findings": [], "error": str(exc)}, "tokens": 0}
            time.sleep(0.5 * attempt)


def run_policy_auditor(model: str, batch_id: int, orders: list[dict], retries: int = 2) -> dict:
    """Isolated Policy Auditor subagent: checks delayed/high-value/status anomalies."""
    client = get_client()
    compact = [
        {"order_id": o["order_id"], "customer": o["customer"], "status": o["status"], "expected_delivery": o.get("expected_delivery")}
        for o in orders
    ]
    for attempt in range(1, retries + 1):
        try:
            resp = client.responses.parse(
                model=model,
                instructions=(
                    "You are the Policy Auditor subagent. Flag orders with status='delayed' or missing expected_delivery. "
                    "Return a compact structured report of policy/SLA violations."
                ),
                input=json.dumps({"batch_id": batch_id, "orders": compact}),
                text_format=PolicyBatchReport,
            )
            report = resp.output_parsed.model_dump()
            tokens = (resp.usage.input_tokens + resp.usage.output_tokens) if resp.usage else 0
            (BLACKBOARD / f"policy_batch_{batch_id}.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
            return {"report": report, "tokens": tokens}
        except Exception as exc:
            if attempt == retries:
                return {"report": {"batch_id": batch_id, "violations": [], "error": str(exc)}, "tokens": 0}
            time.sleep(0.5 * attempt)


def run_verifier_agent(model: str, findings: list[dict], orders_by_id: dict[str, dict], catalog: dict[str, float]) -> dict:
    """Independent Verifier agent: samples up to 5 pricing findings and re-checks them against raw DB rows."""
    sample = findings[:5]
    if not sample:
        return {"report": {"sampled": 0, "confirmed_count": 0, "items": []}, "tokens": 0}

    evidence = [
        {"finding": f, "raw_order": orders_by_id.get(f["order_id"]), "catalog_price": catalog.get(f["sku"])}
        for f in sample
    ]
    client = get_client()
    resp = client.responses.parse(
        model=model,
        instructions="You are an independent Verifier. Re-check each pricing finding against raw_order and catalog_price. Mark confirmed=True only if the mismatch is real.",
        input=json.dumps(evidence),
        text_format=VerificationReport,
    )
    report = resp.output_parsed.model_dump()
    tokens = (resp.usage.input_tokens + resp.usage.output_tokens) if resp.usage else 0
    (BLACKBOARD / "verification.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return {"report": report, "tokens": tokens}


def run_summariser_agent(model: str, pricing_findings: list[dict], policy_violations: list[dict], verification: dict) -> dict:
    client = get_client()
    resp = client.responses.create(
        model=model,
        instructions="You are the Executive Summariser. Write a concise audit summary grouped by customer from the blackboard artefacts.",
        input=json.dumps({"pricing_findings": pricing_findings, "policy_violations_count": len(policy_violations), "verification": verification}),
    )
    tokens = (resp.usage.input_tokens + resp.usage.output_tokens) if resp.usage else 0
    (BLACKBOARD / "summary.md").write_text(resp.output_text, encoding="utf-8")
    return {"summary": resp.output_text, "tokens": tokens}


# ==========================================
# MODES: MULTI-AGENT VS SINGLE-AGENT BASELINE
# ==========================================

def run_multi_agent(model: str, orders: list[dict], catalog: dict[str, float], batch_size: int, max_workers: int):
    # Verify A2A Agent Card first
    with urllib.request.urlopen(f"{A2A_BASE}/.well-known/agent.json", timeout=5) as r:
        card = json.loads(r.read().decode("utf-8"))
    print(f"[A2A] Connected to: {card['name']} ({card['url']})")

    start = time.perf_counter()
    batches = [orders[i : i + batch_size] for i in range(0, len(orders), batch_size)]
    total_tokens = 0
    all_pricing: list[dict] = []
    all_policy: list[dict] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        p_futs = [pool.submit(call_a2a_pricing_auditor, idx, b, catalog) for idx, b in enumerate(batches, 1)]
        pol_futs = [pool.submit(run_policy_auditor, model, idx, b) for idx, b in enumerate(batches, 1)]

        for f in concurrent.futures.as_completed(p_futs):
            res = f.result()
            total_tokens += res["tokens"]
            all_pricing.extend(res["report"].get("findings", []))

        for f in concurrent.futures.as_completed(pol_futs):
            res = f.result()
            total_tokens += res["tokens"]
            all_policy.extend(res["report"].get("violations", []))

    orders_by_id = {o["order_id"]: o for o in orders}
    ver = run_verifier_agent(model, all_pricing, orders_by_id, catalog)
    total_tokens += ver["tokens"]

    summ = run_summariser_agent(model, all_pricing, all_policy, ver["report"])
    total_tokens += summ["tokens"]
    elapsed = time.perf_counter() - start

    print(f"\n=== MULTI-AGENT AUDIT COMPLETE ===")
    print(f"Orders audited:     {len(orders)} ({len(batches)} batches, concurrency={max_workers})")
    print(f"Pricing mismatches: {len(all_pricing)} (Verifier confirmed {ver['report']['confirmed_count']}/{ver['report']['sampled']} sampled)")
    print(f"Policy violations:  {len(all_policy)}")
    print(f"Wall-clock time:    {elapsed:.2f}s")
    print(f"Total tokens:       {total_tokens:,}")
    print(f"Blackboard saved:   {BLACKBOARD}/")
    print(f"\n--- Summary ---\n{summ['summary'][:800]}\n")


def run_single_agent(model: str, orders: list[dict], catalog: dict[str, float], batch_size: int):
    """Single-agent sequential baseline (one growing context window)."""
    client = get_client()
    start = time.perf_counter()
    batches = [orders[i : i + batch_size] for i in range(0, len(orders), batch_size)]
    total_tokens = 0
    history = [
        {
            "role": "user",
            "content": (
                f"You are auditing {len(orders)} orders sequentially. Catalog prices: {json.dumps(catalog)}. "
                "For each batch I send, find pricing mismatches and delayed-order policy violations."
            ),
        }
    ]
    for idx, b in enumerate(batches, 1):
        history.append({"role": "user", "content": f"Batch {idx}: {json.dumps(b)}"})
        resp = client.responses.create(model=model, input=history)
        total_tokens += (resp.usage.input_tokens + resp.usage.output_tokens) if resp.usage else 0
        history.append({"role": "assistant", "content": resp.output_text})

    elapsed = time.perf_counter() - start
    print(f"\n=== SINGLE-AGENT BASELINE COMPLETE ===")
    print(f"Orders audited:  {len(orders)} ({len(batches)} sequential batches)")
    print(f"Wall-clock time: {elapsed:.2f}s")
    print(f"Total tokens:    {total_tokens:,}")


def main():
    parser = argparse.ArgumentParser(description="Challenge 12: Multi-Agent Audit vs Single-Agent Baseline")
    parser.add_argument("--mode", choices=["single", "multi"], required=True)
    parser.add_argument("--limit", type=int, default=60, help="Number of orders to audit")
    parser.add_argument("--batch-size", type=int, default=15)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--model", default=os.getenv("DESK_MODEL", "gpt-6.2-sol"))
    args = parser.parse_args()

    orders, catalog = load_orders_and_catalog(args.limit)
    if args.mode == "single":
        run_single_agent(args.model, orders, catalog, args.batch_size)
    else:
        run_multi_agent(args.model, orders, catalog, args.batch_size, args.workers)


if __name__ == "__main__":
    main()