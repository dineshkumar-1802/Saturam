import argparse
import ast
import csv
import importlib.util
import json
import operator
import os
import sqlite3
import sys
from pathlib import Path
from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()

ORDERS_DB = Path("data/orders.db")
CATALOG_CSV = Path("data/catalog.csv")
CH5_PATH = Path("challenges/5.1.advanced_rag.py")

SYSTEM_PROMPT = (
    "You are Desk, the customer-operations assistant for Meridian Supply Co. "
    "Use the provided tools whenever you need live order data, product catalog info, "
    "stock levels, exact arithmetic, or company policies. Never guess math or order statuses."
)


def get_client() -> OpenAI:
    base_url = os.getenv("OPENAI_BASE_URL")
    api_key = os.getenv("OPENAI_API_KEY")
    if not base_url or not api_key:
        sys.exit("Error: Set OPENAI_BASE_URL and OPENAI_API_KEY in .env")
    return OpenAI(base_url=base_url, api_key=api_key, timeout=30.0)


def load_ch5_retriever():
    """Dynamically load AdvancedRetriever from challenges/5.1.advanced_rag.py."""
    if not CH5_PATH.exists():
        raise FileNotFoundError(f"Missing {CH5_PATH}")
    spec = importlib.util.spec_from_file_location("adv_rag", CH5_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.AdvancedRetriever()


# ==========================================
# TOOL IMPLEMENTATIONS
# ==========================================

def get_order(order_id: str) -> dict:
    if not order_id or not isinstance(order_id, str):
        return {"error": "order_id must be a non-empty string."}
    conn = sqlite3.connect(ORDERS_DB)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id.strip().upper(),)).fetchone()
    conn.close()
    if not row:
        return {"error": f"Order '{order_id}' not found in orders.db."}
    data = dict(row)
    data["line_items"] = json.loads(data["line_items"])
    return data


def search_catalog(query: str, category: str | None = None, max_price: float | None = None) -> dict:
    q = (query or "").lower()
    matches = []
    with CATALOG_CSV.open(encoding="utf-8") as f:
        for row in csv.DictReader(f):
            price = float(row["unit_price"])
            if category and row["category"].lower() != category.lower():
                continue
            if max_price is not None and price > max_price:
                continue
            haystack = f"{row['sku']} {row['name']} {row['category']} {row['specs']}".lower()
            if q in haystack:
                matches.append({
                    "sku": row["sku"],
                    "name": row["name"],
                    "category": row["category"],
                    "unit_price": price,
                    "stock": int(row["stock"]),
                })
    return {"count": len(matches), "results": matches[:10]}


def check_stock(sku: str) -> dict:
    target = (sku or "").strip().upper()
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
    return {"error": f"SKU '{sku}' not found in catalog."}


_SAFE_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Pow: operator.pow,
    ast.Mod: operator.mod,
    ast.USub: operator.neg,
}


def _eval_ast(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _SAFE_OPS:
        return _SAFE_OPS[type(node.op)](_eval_ast(node.left), _eval_ast(node.right))
    if isinstance(node, ast.UnaryOp) and type(node.op) in _SAFE_OPS:
        return _SAFE_OPS[type(node.op)](_eval_ast(node.operand))
    raise ValueError(f"Unsupported expression element: {type(node).__name__}")


def calculate(expression: str) -> dict:
    try:
        tree = ast.parse(expression, mode="eval")
        result = _eval_ast(tree.body)
        return {"expression": expression, "result": round(result, 4)}
    except Exception as e:
        return {"error": f"Invalid math expression '{expression}': {e}"}


_RETRIEVER = None


def search_policies(query: str) -> dict:
    global _RETRIEVER
    if _RETRIEVER is None:
        _RETRIEVER = load_ch5_retriever()
    chunks = _RETRIEVER.retrieve(query, mode="full", top_k=4)
    return {
        "results": [
            {"id": c["id"], "effective_date": c["effective_date"], "text": c["text"]}
            for c in chunks
        ]
    }


TOOL_REGISTRY = {
    "get_order": get_order,
    "search_catalog": search_catalog,
    "check_stock": check_stock,
    "calculate": calculate,
    "search_policies": search_policies,
}

# ==========================================
# TOOL SCHEMAS (Responses API format)
# ==========================================

TOOLS = [
    {
        "type": "function",
        "name": "get_order",
        "description": "Look up a single customer order by its exact order ID (e.g., MS-10422) from the live SQLite database. Returns customer, line items, status, dates, carrier, and total.",
        "parameters": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string", "description": "Exact order ID, e.g. MS-10422"},
            },
            "required": ["order_id"],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "search_catalog",
        "description": "Search Meridian's product catalog by keyword, optional category, or max unit price. Returns up to 10 matching SKUs.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keyword to match against SKU, name, or specs"},
                "category": {"type": ["string", "null"], "description": "Optional category filter (e.g., Valves, Pumps)"},
                "max_price": {"type": ["number", "null"], "description": "Optional maximum unit price in INR"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "check_stock",
        "description": "Check current inventory quantity and unit price for one exact product SKU (e.g., MS-VLV-0200).",
        "parameters": {
            "type": "object",
            "properties": {
                "sku": {"type": "string", "description": "Exact product SKU, e.g. MS-VLV-0200"},
            },
            "required": ["sku"],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "calculate",
        "description": "Safely evaluate an arithmetic expression (+, -, *, /, **, %) for exact pricing, discounts, or totals. Always use this instead of mental math.",
        "parameters": {
            "type": "object",
            "properties": {
                "expression": {"type": "string", "description": "Math expression, e.g. '340 * 1875 * 0.88'"},
            },
            "required": ["expression"],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "search_policies",
        "description": "Search Meridian Supply Co.'s company policies (returns, bulk discounts, shipping delays, warranties, cancellations) using hybrid RAG.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Natural-language policy question"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
]


def execute_tool(name: str, raw_args: str) -> str:
    """Validate, execute, log, and return structured JSON (never crash)."""
    if name not in TOOL_REGISTRY:
        result = {"error": f"Unknown tool: {name}"}
    else:
        try:
            args = json.loads(raw_args) if raw_args else {}
            print(f"  [TOOL CALL] {name}({json.dumps(args)})")
            result = TOOL_REGISTRY[name](**args)
        except Exception as e:
            result = {"error": f"Tool '{name}' failed: {e}"}
    output_str = json.dumps(result)
    print(f"  [TOOL RESULT] {name} -> {output_str[:180]}{'...' if len(output_str) > 180 else ''}")
    return output_str


def ask_with_tools(question: str, model: str):
    client = get_client()
    input_items = [{"role": "user", "content": question}]

    # Round 1: Send question + tool definitions
    resp = client.responses.create(
        model=model,
        instructions=SYSTEM_PROMPT,
        input=input_items,
        tools=TOOLS,
    )

    tool_calls = [item for item in resp.output if item.type == "function_call"]

    if not tool_calls:
        print(resp.output_text)
        return

    # Execute all requested tool calls (handles parallel tool calls in one round)
    input_items.extend(resp.output)
    for call in tool_calls:
        tool_output = execute_tool(call.name, call.arguments)
        input_items.append({
            "type": "function_call_output",
            "call_id": call.call_id,
            "output": tool_output,
        })

    # Round 2: Send tool results back for the final answer
    final_resp = client.responses.create(
        model=model,
        instructions=SYSTEM_PROMPT,
        input=input_items,
        tools=TOOLS,
    )
    print("\n" + final_resp.output_text)


def main():
    parser = argparse.ArgumentParser(prog="desk-tools")
    parser.add_argument("question", type=str)
    parser.add_argument("--model", default=os.getenv("DESK_MODEL", "gpt-6.2-sol"))
    args = parser.parse_args()
    ask_with_tools(args.question, args.model)


if __name__ == "__main__":
    main()