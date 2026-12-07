import argparse
import concurrent.futures
import json
import os
import sqlite3
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from dotenv import load_dotenv
from openai import OpenAI
from pydantic import BaseModel

load_dotenv()

ORDERS_DB = Path("data/orders.db")
WORKFLOW_DB = Path("data/workflows.db")
AUTO_APPROVE_LIMIT = 5000.0
HARD_REJECT_LIMIT = 10000.0


def get_client() -> OpenAI:
    base_url = os.getenv("OPENAI_BASE_URL")
    api_key = os.getenv("OPENAI_API_KEY")
    if not base_url or not api_key:
        sys.exit("Error: Set OPENAI_BASE_URL and OPENAI_API_KEY in .env")
    return OpenAI(base_url=base_url, api_key=api_key, timeout=30.0)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ==========================================
# DURABLE STATE & IDEMPOTENCY STORE
# ==========================================

def get_wf_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(WORKFLOW_DB)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS runs (
            run_id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL,
            request_text TEXT NOT NULL,
            status TEXT NOT NULL,
            state_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS timeline (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            step TEXT NOT NULL,
            status TEXT NOT NULL,
            detail TEXT NOT NULL,
            ts TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS idempotency (
            idem_key TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            step TEXT NOT NULL,
            result_json TEXT NOT NULL,
            executed_at TEXT NOT NULL
        );
        """
    )
    return conn


def log_step(conn: sqlite3.Connection, run_id: str, step: str, status: str, detail: dict | str):
    conn.execute(
        "INSERT INTO timeline (run_id, step, status, detail, ts) VALUES (?, ?, ?, ?, ?)",
        (run_id, step, status, json.dumps(detail) if isinstance(detail, dict) else str(detail), now_iso()),
    )
    conn.commit()


def save_run(conn: sqlite3.Connection, run_id: str, status: str, state: dict):
    conn.execute(
        "UPDATE runs SET status = ?, state_json = ?, updated_at = ? WHERE run_id = ?",
        (status, json.dumps(state), now_iso(), run_id),
    )
    conn.commit()


def run_with_retry(fn, max_retries: int = 3, base_delay: float = 0.5):
    for attempt in range(1, max_retries + 1):
        try:
            return fn()
        except Exception as exc:
            if attempt == max_retries:
                raise
            time.sleep(base_delay * (2 ** (attempt - 1)))


def run_idempotent(conn: sqlite3.Connection, run_id: str, step: str, fn) -> dict:
    """Guarantees side-effect steps execute at most once per run_id."""
    idem_key = f"{run_id}:{step}"
    row = conn.execute("SELECT result_json FROM idempotency WHERE idem_key = ?", (idem_key,)).fetchone()
    if row:
        log_step(conn, run_id, step, "SKIPPED_IDEMPOTENT", f"Already executed ({idem_key})")
        return json.loads(row["result_json"])

    result = run_with_retry(fn)
    conn.execute(
        "INSERT INTO idempotency (idem_key, run_id, step, result_json, executed_at) VALUES (?, ?, ?, ?, ?)",
        (idem_key, run_id, step, json.dumps(result), now_iso()),
    )
    conn.commit()
    log_step(conn, run_id, step, "COMPLETED", result)
    return result


# ==========================================
# STRUCTURED LLM MODELS
# ==========================================

class Classification(BaseModel):
    category: str          # damaged | delayed | duplicate_charge | wrong_item | other
    requested_amount_inr: float
    summary: str


class CheckResult(BaseModel):
    passed: bool
    risk_level: str        # low | medium | high
    reason: str


class EmailCritique(BaseModel):
    approved: bool
    feedback: str


# ==========================================
# WORKFLOW STEPS
# ==========================================

def step_classify(client: OpenAI, model: str, request_text: str) -> dict:
    resp = client.responses.parse(
        model=model,
        instructions="Classify this customer refund request and extract the requested refund amount in INR.",
        input=request_text,
        text_format=Classification,
    )
    return resp.output_parsed.model_dump()


def step_fetch_order(order_id: str) -> dict:
    conn = sqlite3.connect(ORDERS_DB)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    conn.close()
    if not row:
        raise ValueError(f"Order {order_id} not found in orders.db")
    d = dict(row)
    d["line_items"] = json.loads(d["line_items"])
    return d


def _fraud_check(client: OpenAI, model: str, order: dict, cls: dict) -> dict:
    resp = client.responses.parse(
        model=model,
        instructions=(
            "Perform a quick fraud check on this refund request. Flag high risk if the request "
            "looks suspicious or inconsistent with the order status; otherwise low/medium."
        ),
        input=json.dumps({"order": order, "classification": cls}),
        text_format=CheckResult,
    )
    return resp.output_parsed.model_dump()


def _policy_check(client: OpenAI, model: str, order: dict, cls: dict) -> dict:
    policy_doc = (
        "Meridian Refund Policy: Refunds are allowed for damaged, delayed, duplicate_charge, or wrong_item. "
        "Orders already cancelled are ineligible. Auto-approve under ₹5,000; manager approval ₹5,000–₹10,000; "
        "above ₹10,000 is rejected."
    )
    resp = client.responses.parse(
        model=model,
        instructions=f"Check this refund request against policy:\n{policy_doc}",
        input=json.dumps({"order_status": order["status"], "classification": cls}),
        text_format=CheckResult,
    )
    return resp.output_parsed.model_dump()


def step_parallel_checks(client: OpenAI, model: str, order: dict, cls: dict) -> dict:
    """Pattern: Parallelisation — fraud check and policy check execute concurrently."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f_fraud = pool.submit(run_with_retry, lambda: _fraud_check(client, model, order, cls))
        f_policy = pool.submit(run_with_retry, lambda: _policy_check(client, model, order, cls))
        return {"fraud": f_fraud.result(), "policy": f_policy.result()}


def step_route(order: dict, cls: dict, checks: dict) -> dict:
    """Pattern: Routing — deterministic control flow decides auto_approve | human_approval | reject."""
    amount = float(cls["requested_amount_inr"])
    if order["status"].lower() == "cancelled" or not checks["policy"]["passed"] or amount > HARD_REJECT_LIMIT:
        return {"route": "reject", "amount_inr": 0.0, "reason": "Policy ineligible or exceeds ₹10,000 hard limit."}
    if checks["fraud"]["risk_level"] == "high":
        return {"route": "reject", "amount_inr": 0.0, "reason": f"High fraud risk: {checks['fraud']['reason']}"}
    if amount >= AUTO_APPROVE_LIMIT or checks["fraud"]["risk_level"] == "medium":
        return {"route": "human_approval", "amount_inr": amount, "reason": f"Amount ₹{amount:.2f} requires manager approval."}
    return {"route": "auto_approve", "amount_inr": amount, "reason": f"Amount ₹{amount:.2f} is below ₹{AUTO_APPROVE_LIMIT:.0f} auto-approve threshold."}


def step_evaluator_optimiser_email(client: OpenAI, model: str, order: dict, outcome: str, amount_inr: float) -> dict:
    """Pattern: Evaluator-Optimiser — draft, critique, revise (max 2 rounds)."""
    draft = ""
    rounds = []
    for r in range(1, 3):
        prompt = (
            f"Draft a concise, polite customer email for Order {order['order_id']} ({order['customer']}). "
            f"Outcome: {outcome}. Refund amount: ₹{amount_inr:.2f}. "
            + (f"Previous feedback to address: {rounds[-1]['feedback']}" if rounds else "")
        )
        draft = client.responses.create(model=model, input=prompt).output_text.strip()
        crit = client.responses.parse(
            model=model,
            instructions=(
                "Critique this email draft. Approve ONLY if it mentions the exact order ID, "
                "states the exact outcome and INR amount clearly, and is concise and polite."
            ),
            input=f"Order: {order['order_id']} | Outcome: {outcome} | Amount: ₹{amount_inr:.2f}\n\nDraft:\n{draft}",
            text_format=EmailCritique,
        ).output_parsed
        rounds.append({"round": r, "approved": crit.approved, "feedback": crit.feedback})
        if crit.approved:
            break
    return {"email_body": draft, "rounds": rounds}


# ==========================================
# ORCHESTRATOR (START / RESUME / TIMELINE)
# ==========================================

def advance_workflow(conn: sqlite3.Connection, client: OpenAI, model: str, run_id: str):
    row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    if not row:
        sys.exit(f"Run {run_id} not found.")
    state = json.loads(row["state_json"])
    status = row["status"]

    # Step 1: Classify
    if "classification" not in state:
        state["classification"] = run_with_retry(lambda: step_classify(client, model, row["request_text"]))
        log_step(conn, run_id, "classify_request", "COMPLETED", state["classification"])
        save_run(conn, run_id, "RUNNING", state)

    # Step 2: Fetch Order
    if "order" not in state:
        state["order"] = run_with_retry(lambda: step_fetch_order(row["order_id"]))
        log_step(conn, run_id, "fetch_order", "COMPLETED", {"order_id": row["order_id"], "status": state["order"]["status"]})
        save_run(conn, run_id, "RUNNING", state)

    # Step 3: Parallel Fraud + Policy Checks
    if "checks" not in state:
        state["checks"] = step_parallel_checks(client, model, state["order"], state["classification"])
        log_step(conn, run_id, "parallel_fraud_and_policy", "COMPLETED", state["checks"])
        save_run(conn, run_id, "RUNNING", state)

    # Step 4: Route
    if "routing" not in state:
        state["routing"] = step_route(state["order"], state["classification"], state["checks"])
        log_step(conn, run_id, "compute_and_route", "COMPLETED", state["routing"])
        if state["routing"]["route"] == "human_approval":
            save_run(conn, run_id, "WAITING_APPROVAL", state)
            log_step(conn, run_id, "human_approval_gate", "PAUSED", state["routing"]["reason"])
            print(f"\n[PAUSED] Run {run_id} is WAITING_APPROVAL for ₹{state['routing']['amount_inr']:.2f}.")
            print(f"Resume later with:\n  python challenges/11.1.durable_workflow.py --resume {run_id} --decision approve|reject|edit --by \"Manager\" [--amount 4500]\n")
            return
        save_run(conn, run_id, "RUNNING", state)

    # Check if still waiting for human approval
    if status == "WAITING_APPROVAL" and "human_decision" not in state:
        print(f"[WAITING] Run {run_id} still needs --decision approve|reject|edit.")
        return

    # Determine final outcome & amount
    if "human_decision" in state:
        h = state["human_decision"]
        final_outcome = "APPROVED" if h["decision"] in ("approve", "edit") else "REJECTED"
        final_amount = float(h["amount_inr"]) if final_outcome == "APPROVED" else 0.0
    else:
        final_outcome = "APPROVED" if state["routing"]["route"] == "auto_approve" else "REJECTED"
        final_amount = float(state["routing"]["amount_inr"])

    # Step 5: Execute Refund (Idempotent side effect)
    if final_outcome == "APPROVED":
        state["refund_tx"] = run_idempotent(
            conn,
            run_id,
            "execute_refund",
            lambda: {"tx_id": f"RFND-{run_id[:6].upper()}", "order_id": row["order_id"], "amount_inr": final_amount, "status": "SETTLED"},
        )

    # Step 6: Evaluator-Optimiser Email + Notify (Idempotent side effect)
    state["notification"] = run_idempotent(
        conn,
        run_id,
        "notify_customer",
        lambda: step_evaluator_optimiser_email(client, model, state["order"], final_outcome, final_amount),
    )

    save_run(conn, run_id, f"COMPLETED_{final_outcome}", state)
    log_step(conn, run_id, "workflow_complete", final_outcome, {"final_amount_inr": final_amount})
    print(f"\n[DONE] Run {run_id} -> COMPLETED_{final_outcome} (₹{final_amount:.2f})")
    print(f"Email ({len(state['notification']['rounds'])} eval round(s)):\n{state['notification']['email_body']}\n")


def print_timeline(conn: sqlite3.Connection, run_id: str):
    run = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    if not run:
        sys.exit(f"Run {run_id} not found.")
    print(f"=== TIMELINE FOR RUN {run_id} (Order {run['order_id']} | Status: {run['status']}) ===")
    rows = conn.execute("SELECT ts, step, status, detail FROM timeline WHERE run_id = ? ORDER BY id ASC", (run_id,)).fetchall()
    for r in rows:
        print(f"  [{r['ts']}] {r['step']:26s} | {r['status']:18s} | {r['detail'][:120]}")


def main():
    parser = argparse.ArgumentParser(description="Challenge 11: Durable HITL Refund Workflow")
    parser.add_argument("--order", help="Order ID (e.g. MS-10422)")
    parser.add_argument("--request", help="Customer refund request text")
    parser.add_argument("--resume", dest="resume_id", help="Resume a paused run_id")
    parser.add_argument("--decision", choices=["approve", "reject", "edit"], help="Human decision")
    parser.add_argument("--amount", type=float, help="Edited refund amount in INR (for --decision edit)")
    parser.add_argument("--by", default="Ops Manager", help="Approver name")
    parser.add_argument("--timeline", dest="timeline_id", help="Print timeline for a run_id")
    parser.add_argument("--model", default=os.getenv("DESK_MODEL", "gpt-6.2-sol"))
    args = parser.parse_args()

    conn = get_wf_conn()

    if args.timeline_id:
        print_timeline(conn, args.timeline_id)
        return

    client = get_client()

    if args.resume_id:
        row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (args.resume_id,)).fetchone()
        if not row:
            sys.exit(f"Run {args.resume_id} not found.")
        state = json.loads(row["state_json"])
        if args.decision:
            amt = args.amount if args.decision == "edit" else float(state["routing"]["amount_inr"])
            if args.decision == "edit" and args.amount is None:
                sys.exit("--amount is required when --decision edit is used.")
            state["human_decision"] = {"decision": args.decision, "amount_inr": amt, "by": args.by, "at": now_iso()}
            log_step(conn, args.resume_id, "human_decision", args.decision.upper(), state["human_decision"])
            save_run(conn, args.resume_id, "RESUMED", state)
        advance_workflow(conn, client, args.model, args.resume_id)
        return

    if not args.order or not args.request:
        sys.exit("Provide --order and --request to start a new run, or --resume / --timeline.")

    run_id = uuid.uuid4().hex[:8]
    conn.execute(
        "INSERT INTO runs (run_id, order_id, request_text, status, state_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (run_id, args.order, args.request, "STARTED", "{}", now_iso(), now_iso()),
    )
    conn.commit()
    log_step(conn, run_id, "workflow_start", "STARTED", {"order_id": args.order})
    advance_workflow(conn, client, args.model, run_id)


if __name__ == "__main__":
    main()