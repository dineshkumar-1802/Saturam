import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()

ORDERS_DB = Path("data/orders.db")
MEMORY_FILE = Path("data/memory.json")
MAX_TOOL_CHARS = 800  # Prune oversized tool outputs to prevent context bloat


def get_client() -> OpenAI:
    base_url = os.getenv("OPENAI_BASE_URL")
    api_key = os.getenv("OPENAI_API_KEY")
    if not base_url or not api_key:
        sys.exit("Error: Set OPENAI_BASE_URL and OPENAI_API_KEY in .env")
    return OpenAI(base_url=base_url, api_key=api_key, timeout=30.0)


# ==========================================
# LONG-TERM MEMORY STORE (Cross-Session)
# ==========================================

def load_memories() -> list[dict]:
    if not MEMORY_FILE.exists():
        return []
    return json.loads(MEMORY_FILE.read_text(encoding="utf-8"))


def save_memory(entity: str, fact: str) -> dict:
    """Persist a durable customer preference, account rule, or operational fact."""
    memories = load_memories()
    entry = {
        "entity": entity.strip(),
        "fact": fact.strip(),
        "saved_at": datetime.now().isoformat(timespec="seconds"),
    }
    memories.append(entry)
    MEMORY_FILE.write_text(json.dumps(memories, indent=2), encoding="utf-8")
    return {"status": "saved", "entry": entry}


def search_memory(query: str) -> dict:
    """Search saved long-term memories by keyword or customer name."""
    q = query.lower()
    matches = [
        m for m in load_memories()
        if q in m["entity"].lower() or q in m["fact"].lower()
    ]
    return {"count": len(matches), "memories": matches}


def search_orders(customer: str | None = None, status: str | None = None) -> dict:
    conn = sqlite3.connect(ORDERS_DB)
    conn.row_factory = sqlite3.Row
    query, params = "SELECT * FROM orders WHERE 1=1", []
    if customer:
        query += " AND LOWER(customer) LIKE ?"
        params.append(f"%{customer.lower()}%")
    if status:
        query += " AND LOWER(status) = ?"
        params.append(status.lower())
    rows = conn.execute(query + " LIMIT 20", params).fetchall()
    conn.close()
    orders = []
    for r in rows:
        d = dict(r)
        d["line_items"] = json.loads(d["line_items"])
        orders.append(d)
    return {"count": len(orders), "orders": orders}


TOOL_REGISTRY = {
    "save_memory": save_memory,
    "search_memory": search_memory,
    "search_orders": search_orders,
}

TOOLS = [
    {
        "type": "function",
        "name": "save_memory",
        "description": "Save a durable fact or customer preference to long-term memory so it persists across future sessions.",
        "parameters": {
            "type": "object",
            "properties": {
                "entity": {"type": "string", "description": "Customer name or topic (e.g., 'Apex Industries')"},
                "fact": {"type": "string", "description": "Concise fact or preference to remember"},
            },
            "required": ["entity", "fact"],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "search_memory",
        "description": "Search long-term memory for previously saved customer preferences or facts.",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "search_orders",
        "description": "Search orders in orders.db by customer name and/or status.",
        "parameters": {
            "type": "object",
            "properties": {
                "customer": {"type": ["string", "null"]},
                "status": {"type": ["string", "null"]},
            },
            "required": [],
            "additionalProperties": False,
        },
    },
]


# ==========================================
# CONTEXT ENGINEERING: PRUNING & COMPACTION
# ==========================================

def build_system_prompt() -> str:
    memories = load_memories()
    mem_block = (
        "\n".join(f"- [{m['entity']}] {m['fact']}" for m in memories[-15:])
        if memories
        else "None yet."
    )
    return (
        "You are Desk, the customer-operations assistant for Meridian Supply Co. "
        "Whenever a user shares a durable customer preference, account rule, or contact detail, "
        "call `save_memory` so you remember it in future sessions.\n\n"
        f"## Known Long-Term Memories\n{mem_block}"
    )


def estimate_tokens(history: list[dict]) -> int:
    """Fast character-based token estimate (~4 chars per token)."""
    total_chars = sum(len(json.dumps(msg, default=str)) for msg in history)
    return total_chars // 4


def prune_tool_output(raw_output: str) -> str:
    """Prevent giant tool payloads from bloating the context window."""
    if len(raw_output) <= MAX_TOOL_CHARS:
        return raw_output
    return (
        raw_output[:MAX_TOOL_CHARS]
        + f"... [TRUNCATED: {len(raw_output) - MAX_TOOL_CHARS} chars omitted to save context]"
    )


def compact_history(client: OpenAI, model: str, history: list[dict], keep_recent: int = 4) -> list[dict]:
    """Summarize older turns into a single compact memory block, keeping recent turns verbatim."""
    if len(history) <= keep_recent:
        return history

    old_turns = history[:-keep_recent]
    recent_turns = history[-keep_recent:]

    transcript = "\n".join(
        f"{m.get('role', m.get('type', 'item'))}: {m.get('content', m.get('output', ''))}"
        for m in old_turns
        if isinstance(m, dict)
    )

    resp = client.responses.create(
        model=model,
        instructions=(
            "Summarize the earlier conversation turns concisely. Preserve all specific facts, "
            "order IDs, customer names, SKUs, numbers, and decisions. Do not omit key details."
        ),
        input=transcript,
    )
    summary_text = resp.output_text.strip()
    print(f"\n  [COMPACTED] {len(old_turns)} older items -> {len(summary_text)} chars summary\n")

    return [
        {"role": "user", "content": f"[SUMMARY OF EARLIER CONVERSATION]\n{summary_text}"},
        {"role": "assistant", "content": "Understood, I have the earlier context."},
        *recent_turns,
    ]


# ==========================================
# INTERACTIVE LOOP
# ==========================================

def chat(model: str, compact_at: int):
    client = get_client()
    history: list[dict] = []
    compactions = 0

    print(f"Meridian Desk Memory Chat ({model}) | compact_at={compact_at} est. tokens")
    print("Commands: /memory, /compact, /stats, /exit\n")

    while True:
        try:
            user_input = input("You> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nExiting.")
            break

        if not user_input:
            continue
        if user_input == "/exit":
            break
        if user_input == "/memory":
            mems = load_memories()
            print(json.dumps(mems, indent=2) if mems else "No memories saved yet.")
            continue
        if user_input == "/stats":
            print(f"History items: {len(history)} | Est. tokens: {estimate_tokens(history)} | Compactions: {compactions} | Saved memories: {len(load_memories())}")
            continue
        if user_input == "/compact":
            history = compact_history(client, model, history)
            compactions += 1
            continue

        history.append({"role": "user", "content": user_input})

        # Auto-compact if history crosses token threshold
        if estimate_tokens(history) >= compact_at:
            history = compact_history(client, model, history)
            compactions += 1

        # Agent tool loop for this turn
        while True:
            resp = client.responses.create(
                model=model,
                instructions=build_system_prompt(),
                input=history,
                tools=TOOLS,
            )
            calls = [item for item in resp.output if item.type == "function_call"]

            if not calls:
                reply = resp.output_text
                print(f"Desk> {reply}\n")
                history.append({"role": "assistant", "content": reply})
                break

            # Append tool calls + pruned outputs
            for call in calls:
                args = json.loads(call.arguments) if call.arguments else {}
                result = TOOL_REGISTRY[call.name](**args)
                raw_out = json.dumps(result)
                pruned_out = prune_tool_output(raw_out)
                print(f"  [TOOL] {call.name}({call.arguments}) -> {len(raw_out)} chars (stored: {len(pruned_out)})")

                history.append({
                    "type": "function_call",
                    "call_id": call.call_id,
                    "name": call.name,
                    "arguments": call.arguments,
                })
                history.append({
                    "type": "function_call_output",
                    "call_id": call.call_id,
                    "output": pruned_out,
                })


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default=os.getenv("DESK_MODEL", "gpt-6.2-sol"))
    parser.add_argument("--compact-at", type=int, default=600, help="Auto-compact threshold in estimated tokens")
    args = parser.parse_args()
    chat(args.model, args.compact_at)


if __name__ == "__main__":
    main()