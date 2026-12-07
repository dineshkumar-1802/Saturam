import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()

ORDERS_DB = Path("data/orders.db")
SKILLS_DIR = Path("skills")
SESSIONS_DIR = Path("sessions")
SANDBOX_WORK = Path("sandbox_work").resolve()
AUDIT_LOG = Path("sessions/audit.jsonl")
AGENTS_MD = Path("AGENTS.md")

SESSIONS_DIR.mkdir(exist_ok=True)
SANDBOX_WORK.mkdir(exist_ok=True)


def get_client() -> OpenAI:
    base_url = os.getenv("OPENAI_BASE_URL")
    api_key = os.getenv("OPENAI_API_KEY")
    if not base_url or not api_key:
        sys.exit("Error: Set OPENAI_BASE_URL and OPENAI_API_KEY in .env")
    return OpenAI(base_url=base_url, api_key=api_key, timeout=30.0)


# ==========================================
# 1. DYNAMIC SKILLS LOADER (Folder-Based)
# ==========================================

def discover_skills() -> dict[str, dict]:
    """Scan skills/*/SKILL.md and return only metadata (one-line description) for context."""
    found = {}
    if not SKILLS_DIR.exists():
        return found
    for skill_file in sorted(SKILLS_DIR.glob("*/SKILL.md")):
        text = skill_file.read_text(encoding="utf-8")
        name = skill_file.parent.name
        desc_m = re.search(r"^description:\s*(.+)$", text, re.MULTILINE)
        desc = desc_m.group(1).strip() if desc_m else "No description"
        found[name] = {"description": desc, "path": skill_file}
    return found


def load_skill(name: str) -> dict:
    skills = discover_skills()
    if name not in skills:
        return {"error": f"Skill '{name}' not found. Available: {list(skills.keys())}"}
    return {"name": name, "instructions": skills[name]["path"].read_text(encoding="utf-8")}


# ==========================================
# 2. TOOLS (DB + Write Actions + Docker Sandbox)
# ==========================================

def get_order(order_id: str) -> dict:
    conn = sqlite3.connect(ORDERS_DB)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    conn.close()
    if not row:
        return {"error": f"Order {order_id} not found"}
    d = dict(row)
    d["line_items"] = json.loads(d["line_items"])
    return d


def search_orders(customer: str | None = None, status: str | None = None) -> dict:
    conn = sqlite3.connect(ORDERS_DB)
    conn.row_factory = sqlite3.Row
    q, params = "SELECT order_id, customer, status, expected_delivery FROM orders WHERE 1=1", []
    if customer:
        q += " AND LOWER(customer) LIKE ?"
        params.append(f"%{customer.lower()}%")
    if status:
        q += " AND LOWER(status) = ?"
        params.append(status.lower())
    rows = conn.execute(q + " LIMIT 20", params).fetchall()
    conn.close()
    return {"count": len(rows), "orders": [dict(r) for r in rows]}


def cancel_order(order_id: str, reason: str) -> dict:
    return {"status": "cancelled_simulated", "order_id": order_id, "reason": reason}


def refund_order(order_id: str, amount_inr: float, reason: str) -> dict:
    return {"status": "refunded_simulated", "order_id": order_id, "amount_inr": amount_inr, "reason": reason}


def draft_email(to: str, subject: str, body: str) -> dict:
    return {"status": "drafted", "to": to, "subject": subject, "body": body}


def run_sandbox_python(code: str) -> dict:
    """Execute Python code in an isolated Docker container with --network=none and one mounted folder."""
    script_path = SANDBOX_WORK / "snippet.py"
    script_path.write_text(code, encoding="utf-8")
    cmd = [
        "docker", "run", "--rm",
        "--network", "none",
        "--memory", "256m",
        "--cpus", "0.5",
        "-v", f"{SANDBOX_WORK}:/work",
        "-w", "/work",
        "python:3.11-slim",
        "python", "snippet.py",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        return {"exit_code": proc.returncode, "stdout": proc.stdout[:1000], "stderr": proc.stderr[:1000]}
    except FileNotFoundError:
        return {"error": "Docker is not installed or not on PATH. Start Docker Desktop to run sandboxed code."}
    except subprocess.TimeoutExpired:
        return {"error": "Sandbox execution timed out after 15s."}


TOOL_REGISTRY = {
    "load_skill": load_skill,
    "get_order": get_order,
    "search_orders": search_orders,
    "cancel_order": cancel_order,
    "refund_order": refund_order,
    "draft_email": draft_email,
    "run_sandbox_python": run_sandbox_python,
}

READ_ONLY_TOOLS = {"load_skill", "get_order", "search_orders", "run_sandbox_python"}

TOOLS = [
    {
        "type": "function",
        "name": "load_skill",
        "description": "Load the full instructions of an available skill folder by name.",
        "parameters": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"], "additionalProperties": False},
    },
    {
        "type": "function",
        "name": "get_order",
        "description": "Fetch full details for a single order ID from orders.db.",
        "parameters": {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"], "additionalProperties": False},
    },
    {
        "type": "function",
        "name": "search_orders",
        "description": "Search orders by customer name and/or status.",
        "parameters": {
            "type": "object",
            "properties": {"customer": {"type": ["string", "null"]}, "status": {"type": ["string", "null"]}},
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "cancel_order",
        "description": "Cancel an order by ID.",
        "parameters": {
            "type": "object",
            "properties": {"order_id": {"type": "string"}, "reason": {"type": "string"}},
            "required": ["order_id", "reason"],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "refund_order",
        "description": "Issue a refund in INR for an order.",
        "parameters": {
            "type": "object",
            "properties": {"order_id": {"type": "string"}, "amount_inr": {"type": "number"}, "reason": {"type": "string"}},
            "required": ["order_id", "amount_inr", "reason"],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "draft_email",
        "description": "Draft a customer email.",
        "parameters": {
            "type": "object",
            "properties": {"to": {"type": "string"}, "subject": {"type": "string"}, "body": {"type": "string"}},
            "required": ["to", "subject", "body"],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "run_sandbox_python",
        "description": "Run Python code inside an isolated, network-disabled Docker container mounted to /work.",
        "parameters": {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"], "additionalProperties": False},
    },
]


# ==========================================
# 3. PERMISSIONS ENGINE (allow / ask / deny)
# ==========================================

def check_permission(tool_name: str, args: dict, mode: str) -> tuple[str, str]:
    """Return ('allow' | 'ask' | 'deny', reason)."""
    # Hard argument rules (apply in ALL modes)
    if tool_name == "refund_order" and float(args.get("amount_inr", 0)) > 10000:
        return "deny", f"Refund of ₹{args.get('amount_inr')} exceeds ₹10,000 hard limit."

    # Mode-based rules
    if mode == "read-only" and tool_name not in READ_ONLY_TOOLS:
        return "deny", f"Mode is 'read-only'; write tool '{tool_name}' is blocked."

    if tool_name == "cancel_order":
        return ("allow", "auto mode") if mode == "auto" else ("ask", "cancel_order requires human confirmation.")

    if mode == "ask-on-write" and tool_name not in READ_ONLY_TOOLS:
        return "ask", f"Write tool '{tool_name}' requires confirmation in ask-on-write mode."

    return "allow", "permitted"


# ==========================================
# 4. HOOKS (pre-tool, post-tool, on-stop)
# ==========================================

def audit_hook(event: str, payload: dict):
    entry = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "event": event, **payload}
    with AUDIT_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def verify_before_finish_hook(final_text: str, drafted_emails: list[dict]) -> tuple[bool, str]:
    """On-stop self-verification: if any email was drafted, verify it references a real order in orders.db."""
    if not drafted_emails:
        return True, "No email drafted; verification passed."

    conn = sqlite3.connect(ORDERS_DB)
    for email in drafted_emails:
        combined = f"{email.get('subject', '')} {email.get('body', '')}"
        ids = re.findall(r"MS-\d+", combined)
        if not ids:
            conn.close()
            return False, "Verification failed: drafted email does not reference any order ID (MS-xxxxx)."
        for oid in ids:
            row = conn.execute("SELECT 1 FROM orders WHERE order_id = ?", (oid,)).fetchone()
            if not row:
                conn.close()
                return False, f"Verification failed: drafted email references non-existent order '{oid}'."
    conn.close()
    return True, "Verification passed: all drafted emails reference real orders in orders.db."


# ==========================================
# 5. SESSION JSONL LOGGING & RESUME
# ==========================================

def append_session(session_file: Path, item: dict):
    with session_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps(item) + "\n")


def load_session(session_file: Path) -> list[dict]:
    if not session_file.exists():
        return []
    return [json.loads(line) for line in session_file.read_text(encoding="utf-8").splitlines() if line.strip()]


# ==========================================
# 6. MAIN HARNESS LOOP
# ==========================================

def build_instructions() -> str:
    agents_rules = AGENTS_MD.read_text(encoding="utf-8") if AGENTS_MD.exists() else ""
    skills = discover_skills()
    skill_lines = "\n".join(f"- `{k}`: {v['description']}" for k, v in skills.items()) or "None available."
    return (
        "You are Desk, the Meridian Supply Co. operations agent running inside a guarded harness.\n\n"
        f"{agents_rules}\n\n"
        f"## Available Skills (call `load_skill` when relevant)\n{skill_lines}"
    )


def run_agent(prompt: str | None, mode: str, resume_id: str | None, model: str):
    client = get_client()
    session_id = resume_id or uuid.uuid4().hex[:8]
    session_file = SESSIONS_DIR / f"{session_id}.jsonl"
    history = load_session(session_file)
    drafted_emails: list[dict] = []

    print(f"[SESSION] id={session_id} | mode={mode} | loaded_events={len(history)} | skills={list(discover_skills().keys())}")

    if prompt:
        user_item = {"role": "user", "content": prompt}
        history.append(user_item)
        append_session(session_file, user_item)

    if not history:
        sys.exit("Provide a prompt or --resume <session_id>.")

    for step in range(1, 15):
        resp = client.responses.create(
            model=model,
            instructions=build_instructions(),
            input=history,
            tools=TOOLS,
        )
        calls = [item for item in resp.output if item.type == "function_call"]

        if not calls:
            ok, msg = verify_before_finish_hook(resp.output_text, drafted_emails)
            audit_hook("on_stop", {"session_id": session_id, "ok": ok, "message": msg})
            print(f"[HOOK:on_stop] {msg}")
            if not ok:
                fix_msg = {"role": "user", "content": f"Self-verification failed: {msg}. Please fix and try again."}
                history.append(fix_msg)
                append_session(session_file, fix_msg)
                continue

            print(f"\nDesk> {resp.output_text}\n")
            asst_item = {"role": "assistant", "content": resp.output_text}
            history.append(asst_item)
            append_session(session_file, asst_item)
            return

        for call in calls:
            args = json.loads(call.arguments) if call.arguments else {}
            audit_hook("pre_tool", {"session_id": session_id, "tool": call.name, "args": args})

            decision, reason = check_permission(call.name, args, mode)
            print(f"  [PERM] {call.name}({args}) -> {decision.upper()} ({reason})")

            if decision == "deny":
                result = {"blocked": True, "reason": reason}
            elif decision == "ask":
                ans = input(f"  [CONFIRM] Allow {call.name}({args})? [y/N]: ").strip().lower()
                if ans == "y":
                    result = TOOL_REGISTRY[call.name](**args)
                else:
                    result = {"blocked": True, "reason": "User denied permission at prompt."}
            else:
                result = TOOL_REGISTRY[call.name](**args)

            if call.name == "draft_email" and not result.get("blocked"):
                drafted_emails.append(args)

            audit_hook("post_tool", {"session_id": session_id, "tool": call.name, "result_preview": str(result)[:200]})

            fc_item = {"type": "function_call", "call_id": call.call_id, "name": call.name, "arguments": call.arguments}
            out_item = {"type": "function_call_output", "call_id": call.call_id, "output": json.dumps(result)}
            history.extend([fc_item, out_item])
            append_session(session_file, fc_item)
            append_session(session_file, out_item)


def main():
    parser = argparse.ArgumentParser(description="Challenge 10: Meridian Desk Agent Harness")
    parser.add_argument("prompt", nargs="?", help="User prompt")
    parser.add_argument("--mode", choices=["read-only", "ask-on-write", "auto"], default="ask-on-write")
    parser.add_argument("--resume", dest="resume_id", help="Resume an existing session ID from sessions/<id>.jsonl")
    parser.add_argument("--model", default=os.getenv("DESK_MODEL", "gpt-6.2-sol"))
    args = parser.parse_args()
    run_agent(args.prompt, args.mode, args.resume_id, args.model)


if __name__ == "__main__":
    main()