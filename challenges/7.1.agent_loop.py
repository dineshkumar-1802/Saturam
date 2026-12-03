import argparse
import ast
import csv
import importlib.util
import json
import operator
import os
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path
from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()

ORDERS_DB = Path("data/orders.db")
CATALOG_CSV = Path("data/catalog.csv")
CH5_PATH = Path("challenges/5.1.advanced_rag.py")
OUTBOX_DIR = Path("outbox")
OUTBOX_DIR.mkdir(exist_ok=True)

SYSTEM_PROMPT = (
    "You are Desk, an autonomous customer-operations agent for Meridian Supply Co. "
    "Today's date is 2026-11-26. "
    "Break multi-step tasks down, call tools iteratively to gather all required facts "
    "(orders, stock, policies, calculations), and use draft_email to save any requested emails. "
    "Never invent order IDs, stock counts, or policy clauses."
)


def get_client() -> OpenAI:
    base_url = os.getenv("OPENAI_BASE_URL")
    api_key = os.getenv("OPENAI_API_KEY")
    if not base_url or not api_key:
        sys.exit("Error: Set OPENAI_BASE_URL and OPENAI_API_KEY in .env")
    return OpenAI(base_url=base_url, api_key=api_key, timeout=30.0)


def load_ch5_retriever():
    spec = importlib.util.spec_from_file_location("adv_rag", CH5_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.AdvancedRetriever()


# ==========================================
# TOOLS
# ==========================================

def search_orders(customer: str | None = None, status: str | None = None) -> dict:
    conn = sqlite3.connect(ORDERS_DB)
    conn.row_factory = sqlite3.Row
    query = "SELECT * FROM orders WHERE 1=1"
    params = []
    if customer:
        query += " AND LOWER(customer) LIKE ?"
        params.append(f"%{customer.lower()}%")
    if status:
        query += " AND LOWER(status) = ?"
        params.append(status.lower())
    query += " LIMIT 25"
    rows = conn.execute(query, params).fetchall()
    conn.close()
    orders = []
    for r in rows:
        d = dict(r)
        d["line_items"] = json.loads(d["line_items"])
        orders.append(d)
    return {"count": len(orders), "orders": orders}


def get_order(order_id: str) -> dict:
    conn = sqlite3.connect(ORDERS_DB)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id.strip().upper(),)).fetchone()
    conn.close()
    if not row:
        return {"error": f"Order '{order_id}' not found."}
    d = dict(row)
    d["line_items"] = json.loads(d["line_items"])
    return d


def check_stock(sku: str) -> dict:
    target = sku.strip().upper()
    with CATALOG_CSV.open(encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if row["sku"].upper() == target:
                return {
                    "sku": row["sku"],
                    "name": row["name"],
                    "stock": int(row["stock"]),
                    "in_stock": int(row["stock"]) > 0,
                    "unit_price": float(row["unit_price"]),
                }
    return {"error": f"SKU '{sku}' not found."}


_SAFE_OPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.Pow: operator.pow, ast.Mod: operator.mod,
    ast.USub: operator.neg,
}


def _eval_ast(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _SAFE_OPS:
        return _SAFE_OPS[type(node.op)](_eval_ast(node.left), _eval_ast(node.right))
    if isinstance(node, ast.UnaryOp) and type(node.op) in _SAFE_OPS:
        return _SAFE_OPS[type(node.op)](_eval_ast(node.operand))
    raise ValueError("Unsupported expression")


def calculate(expression: str) -> dict:
    try:
        return {"expression": expression, "result": round(_eval_ast(ast.parse(expression, mode="eval").body), 4)}
    except Exception as e:
        return {"error": str(e)}


_RETRIEVER = None


def search_policies(query: str) -> dict:
    global _RETRIEVER
    if _RETRIEVER is None:
        _RETRIEVER = load_ch5_retriever()
    chunks = _RETRIEVER.retrieve(query, mode="full", top_k=4)
    return {"results": [{"id": c["id"], "effective_date": c["effective_date"], "text": c["text"]} for c in chunks]}


def draft_email(to: str, subject: str, body: str) -> dict:
    """Safe write tool: saves email draft to outbox/ without sending."""
    ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:19]
    safe_subj = "".join(c if c.isalnum() else "_" for c in subject)[:30]
    fpath = OUTBOX_DIR / f"{ts}_{safe_subj}.txt"
    content = f"To: {to}\nSubject: {subject}\n\n{body}\n"
    fpath.write_text(content, encoding="utf-8")
    return {"status": "draft_saved", "file": str(fpath)}


TOOL_REGISTRY = {
    "search_orders": search_orders,
    "get_order": get_order,
    "check_stock": check_stock,
    "calculate": calculate,
    "search_policies": search_policies,
    "draft_email": draft_email,
}

TOOLS = [
    {
        "type": "function",
        "name": "search_orders",
        "description": "Search orders in orders.db by customer name and/or status (e.g., 'delayed', 'shipped', 'processing').",
        "parameters": {
            "type": "object",
            "properties": {
                "customer": {"type": ["string", "null"], "description": "Customer name substring, e.g. 'Apex Industries'"},
                "status": {"type": ["string", "null"], "description": "Order status filter, e.g. 'delayed'"},
            },
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "get_order",
        "description": "Look up a single order by exact order_id (e.g., MS-10422).",
        "parameters": {
            "type": "object",
            "properties": {"order_id": {"type": "string"}},
            "required": ["order_id"],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "check_stock",
        "description": "Check current stock and unit price for an exact product SKU.",
        "parameters": {
            "type": "object",
            "properties": {"sku": {"type": "string"}},
            "required": ["sku"],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "calculate",
        "description": "Evaluate an arithmetic expression safely.",
        "parameters": {
            "type": "object",
            "properties": {"expression": {"type": "string"}},
            "required": ["expression"],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "search_policies",
        "description": "Search Meridian Supply Co. policy documents (returns, delays, discounts, cancellations).",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "draft_email",
        "description": "Save an email draft to the outbox/ folder. Does not send the email.",
        "parameters": {
            "type": "object",
            "properties": {
                "to": {"type": "string"},
                "subject": {"type": "string"},
                "body": {"type": "string"},
            },
            "required": ["to", "subject", "body"],
            "additionalProperties": False,
        },
    },
]


# ==========================================
# THE AGENT LOOP
# ==========================================

def run_agent(
    task: str,
    model: str,
    max_steps: int = 10,
    max_tokens: int = 25000,
    timeout_sec: float = 90.0,
):
    client = get_client()
    history = [{"role": "user", "content": task}]
    seen_calls: set[tuple[str, str]] = set()

    total_in = 0
    total_out = 0
    start_time = time.perf_counter()

    print(f"=== AGENT START | max_steps={max_steps} | max_tokens={max_tokens} | timeout={timeout_sec}s ===\n")

    for step in range(1, max_steps + 1):
        elapsed = time.perf_counter() - start_time
        if elapsed > timeout_sec:
            print(f"\n[STOP: Wall-clock timeout ({elapsed:.1f}s > {timeout_sec}s)]")
            break
        if (total_in + total_out) >= max_tokens:
            print(f"\n[STOP: Token budget exceeded ({total_in + total_out} >= {max_tokens})]")
            break

        resp = client.responses.create(
            model=model,
            instructions=SYSTEM_PROMPT,
            input=history,
            tools=TOOLS,
        )

        step_in = resp.usage.input_tokens
        step_out = resp.usage.output_tokens
        total_in += step_in
        total_out += step_out

        tool_calls = [item for item in resp.output if item.type == "function_call"]
        print(f"--- Step {step} | tokens: +{step_in} in / +{step_out} out (cum: {total_in + total_out}) ---")

        if not tool_calls:
            print("\n=== FINAL ANSWER ===")
            print(resp.output_text)
            print(f"\n=== DONE in {step} steps | {time.perf_counter() - start_time:.2f}s | {total_in + total_out} total tokens ===")
            return

        history.extend(resp.output)
        loop_detected = False

        for call in tool_calls:
            sig = (call.name, call.arguments)
            if sig in seen_calls:
                print(f"  [LOOP DETECTED] Repeated call: {call.name}({call.arguments})")
                loop_detected = True
                output_str = json.dumps({"error": "Duplicate tool call blocked. Try a different approach or finish."})
            else:
                seen_calls.add(sig)
                try:
                    args = json.loads(call.arguments) if call.arguments else {}
                    result = TOOL_REGISTRY[call.name](**args)
                except Exception as e:
                    result = {"error": f"Tool '{call.name}' failed: {e}"}
                output_str = json.dumps(result)
                print(f"  [TOOL] {call.name}({call.arguments}) -> {len(output_str)} chars")

            history.append({
                "type": "function_call_output",
                "call_id": call.call_id,
                "output": output_str,
            })

        if loop_detected:
            print("\n[STOP: Repeated tool call loop detected]")
            break
    else:
        print(f"\n[STOP: Reached max_steps ({max_steps})]")

    # Graceful partial summary if stopped by a budget/limit
    history.append({
        "role": "user",
        "content": "You hit an execution limit. Briefly summarize what you completed and what remains unfinished.",
    })
    summary = client.responses.create(model=model, instructions=SYSTEM_PROMPT, input=history)
    print("\n=== PARTIAL REPORT (STOPPED ON BUDGET) ===")
    print(summary.output_text)


def main():
    parser = argparse.ArgumentParser(prog="desk-agent")
    parser.add_argument("task", type=str)
    parser.add_argument("--model", default=os.getenv("DESK_MODEL", "gpt-6.2-sol"))
    parser.add_argument("--max-steps", type=int, default=10)
    parser.add_argument("--max-tokens", type=int, default=25000)
    parser.add_argument("--timeout", type=float, default=90.0)
    args = parser.parse_args()
    run_agent(args.task, args.model, args.max_steps, args.max_tokens, args.timeout)


if __name__ == "__main__":
    main()