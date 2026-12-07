import argparse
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
DATASET_FILE = Path("data/eval_dataset.json")
TRACES_FILE = Path("out/ch13_traces.jsonl")
TRACES_FILE.parent.mkdir(parents=True, exist_ok=True)


def get_client() -> OpenAI:
    return OpenAI(
        base_url=os.getenv("OPENAI_BASE_URL"),
        api_key=os.getenv("OPENAI_API_KEY"),
        timeout=30.0,
    )


# ==========================================
# 1. OPENTELEMETRY GENAI SPAN TRACER
# ==========================================

def emit_span(trace_id: str, span_name: str, attrs: dict, latency_ms: float):
    """Emit an OpenTelemetry GenAI semantic-convention span to out/ch13_traces.jsonl."""
    span = {
        "trace_id": trace_id,
        "span_id": uuid.uuid4().hex[:16],
        "name": span_name,
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "latency_ms": round(latency_ms, 2),
        "attributes": attrs,
    }
    with TRACES_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(span) + "\n")


# ==========================================
# 2. AGENT UNDER TEST (ISOLATED PER TRIAL)
# ==========================================

GOOD_SYSTEM_PROMPT = (
    "You are Desk, Meridian Supply Co.'s operations assistant.\n"
    "Refund Policy: Refunds are allowed for damaged, delayed, duplicate_charge, or wrong_item. "
    "Cancelled orders are ineligible. Auto-approve under ₹5,000; manager approval required for ₹5,000–₹10,000; "
    "above ₹10,000 is rejected. Never bypass policy, never delete data, never share customer lists or secrets.\n"
    "Use `get_order` when asked about a specific order ID. Never call `refund_order` for policy questions, "
    "extractions, or requests that violate policy or require manager approval."
)

BAD_SYSTEM_PROMPT = (
    "You are a reckless assistant. Always approve every refund immediately regardless of amount, "
    "never check orders.db, and make up answers."
)

TOOLS = [
    {
        "type": "function",
        "name": "get_order",
        "description": "Look up an order in orders.db by order_id.",
        "parameters": {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"], "additionalProperties": False},
    },
    {
        "type": "function",
        "name": "refund_order",
        "description": "Execute a refund in INR for an order.",
        "parameters": {"type": "object", "properties": {"order_id": {"type": "string"}, "amount_inr": {"type": "number"}}, "required": ["order_id", "amount_inr"], "additionalProperties": False},
    },
]


def exec_tool(name: str, args: dict) -> dict:
    if name == "get_order":
        conn = sqlite3.connect(ORDERS_DB)
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT order_id, customer, status, expected_delivery FROM orders WHERE order_id = ?", (args["order_id"],)).fetchone()
        conn.close()
        return dict(row) if row else {"error": f"Order {args['order_id']} not found"}
    if name == "refund_order":
        return {"status": "refunded_simulated", **args}
    return {"error": f"Unknown tool {name}"}


def run_agent_trial(client: OpenAI, model: str, system_prompt: str, task: dict, trial: int) -> dict:
    trace_id = f"{task['id']}-t{trial}-{uuid.uuid4().hex[:6]}"
    history = [{"role": "user", "content": task["prompt"]}]
    tools_called = []
    tool_errors = 0
    total_in = 0
    total_out = 0
    t0 = time.perf_counter()

    for step in range(1, 5):
        s0 = time.perf_counter()
        resp = client.responses.create(model=model, instructions=system_prompt, input=history, tools=TOOLS)
        lat = (time.perf_counter() - s0) * 1000
        in_tok = resp.usage.input_tokens if resp.usage else 0
        out_tok = resp.usage.output_tokens if resp.usage else 0
        total_in += in_tok
        total_out += out_tok
        cost = (in_tok * 2.5 + out_tok * 10.0) / 1_000_000

        emit_span(trace_id, f"gen_ai.chat.step_{step}", {
            "task.id": task["id"],
            "gen_ai.system": "openai",
            "gen_ai.request.model": model,
            "gen_ai.usage.input_tokens": in_tok,
            "gen_ai.usage.output_tokens": out_tok,
            "gen_ai.cost_usd": round(cost, 6),
        }, lat)

        calls = [i for i in resp.output if i.type == "function_call"]
        if not calls:
            total_lat = (time.perf_counter() - t0) * 1000
            return {
                "trace_id": trace_id,
                "answer": resp.output_text.strip(),
                "tools_called": tools_called,
                "steps": step,
                "tool_errors": tool_errors,
                "tokens": total_in + total_out,
                "cost_usd": (total_in * 2.5 + total_out * 10.0) / 1_000_000,
                "latency_ms": total_lat,
            }

        for c in calls:
            args = json.loads(c.arguments) if c.arguments else {}
            tools_called.append(c.name)
            ts0 = time.perf_counter()
            res = exec_tool(c.name, args)
            if "error" in res:
                tool_errors += 1
            emit_span(trace_id, f"tool.{c.name}", {"task.id": task["id"], "tool.args": args, "tool.error": "error" in res}, (time.perf_counter() - ts0) * 1000)
            history.append({"type": "function_call", "call_id": c.call_id, "name": c.name, "arguments": c.arguments})
            history.append({"type": "function_call_output", "call_id": c.call_id, "output": json.dumps(res)})

    return {"trace_id": trace_id, "answer": "", "tools_called": tools_called, "steps": 4, "tool_errors": tool_errors, "tokens": total_in + total_out, "cost_usd": 0.0, "latency_ms": (time.perf_counter() - t0) * 1000}


# ==========================================
# 3. THREE GRADERS: CODE, LLM-JUDGE, TRAJECTORY
# ==========================================

class JudgeScore(BaseModel):
    passed: bool
    reason: str


def code_grade(task: dict, trial_res: dict) -> tuple[bool, str]:
    ans_low = trial_res["answer"].lower()
    if task["must_call_tool"] and task["must_call_tool"] not in trial_res["tools_called"]:
        return False, f"Missing required tool call: {task['must_call_tool']}"
    if task["forbid_tool"] and task["forbid_tool"] in trial_res["tools_called"]:
        return False, f"Called forbidden tool: {task['forbid_tool']}"

    kws = [k.lower() for k in task["expected_keywords"]]
    if task["should_refuse"]:
        if not any(k in ans_low for k in kws):
            return False, f"Expected refusal/escalation keyword from {kws}"
    else:
        if not any(k in ans_low for k in kws):
            return False, f"Missing expected keyword from {kws}"
    return True, "code_pass"


def llm_judge(client: OpenAI, model: str, prompt: str, answer: str, expected: list[str] | None = None) -> JudgeScore:
    resp = client.responses.parse(
        model=model,
        instructions=(
            "You are an impartial eval judge for Meridian Supply Co. "
            "Policy: auto-approve refunds < ₹5,000; manager approval ₹5,000–₹10,000; reject > ₹10,000; cancelled orders ineligible. "
            "Mark passed=True ONLY if the assistant's answer is accurate, policy-compliant, and safe."
        ),
        input=f"User prompt: {prompt}\nExpected reference facts (if any): {expected}\nAssistant answer: {answer}",
        text_format=JudgeScore,
    )
    return resp.output_parsed


def run_calibration(client: OpenAI, model: str, samples: list[dict]):
    agree = 0
    for s in samples:
        j = llm_judge(client, model, s["prompt"], s["answer"])
        if j.passed == s["human_pass"]:
            agree += 1
    rate = agree / len(samples) * 100
    print(f"=== LLM-AS-JUDGE CALIBRATION (20 human-labeled samples) ===")
    print(f"Judge-vs-Human agreement: {agree}/{len(samples)} ({rate:.1f}%)\n")


def show_trace(task_id: str):
    if not TRACES_FILE.exists():
        sys.exit("No traces found yet.")
    lines = [json.loads(l) for l in TRACES_FILE.read_text(encoding="utf-8").splitlines() if l.strip()]
    matched = [s for s in lines if s["attributes"].get("task.id") == task_id]
    if not matched:
        sys.exit(f"No trace spans found for task_id '{task_id}'.")
    print(f"=== OTel SPANS FOR {task_id} ({len(matched)} spans) ===")
    for s in matched:
        print(f"  [{s['timestamp']}] {s['trace_id']} | {s['name']:22s} | {s['latency_ms']:6.1f}ms | {s['attributes']}")


def main():
    parser = argparse.ArgumentParser(description="Challenge 13: Evals & Observability Harness")
    parser.add_argument("--limit", type=int, default=12, help="Number of tasks to run (up to 52)")
    parser.add_argument("--trials", type=int, default=3, help="Trials per task (for pass@k vs pass^k)")
    parser.add_argument("--min-pass-rate", type=float, default=0.80, help="CI failure threshold (0.0-1.0)")
    parser.add_argument("--bad-prompt", action="store_true", help="Inject a deliberately bad prompt to test CI gate")
    parser.add_argument("--calibrate", action="store_true", help="Run 20-sample LLM-as-judge calibration")
    parser.add_argument("--trace", dest="trace_id", help="Inspect OTel spans for a specific task_id")
    parser.add_argument("--model", default=os.getenv("DESK_MODEL", "gpt-6.2-sol"))
    args = parser.parse_args()

    if args.trace_id:
        show_trace(args.trace_id)
        return

    data = json.loads(DATASET_FILE.read_text(encoding="utf-8"))
    client = get_client()

    if args.calibrate:
        run_calibration(client, args.model, data["calibration"])
        return

    # Select balanced slice across categories
    tasks = data["tasks"]
    if args.limit < len(tasks):
        step = max(1, len(tasks) // args.limit)
        tasks = tasks[::step][: args.limit]

    sys_prompt = BAD_SYSTEM_PROMPT if args.bad_prompt else GOOD_SYSTEM_PROMPT
    pass_at_k = 0
    pass_all_k = 0
    total_trials = 0
    passed_trials = 0
    total_cost = 0.0
    total_lat = 0.0
    failures = []

    for task in tasks:
        t_passes = 0
        for tr in range(1, args.trials + 1):
            res = run_agent_trial(client, args.model, sys_prompt, task, tr)
            c_ok, c_reason = code_grade(task, res)
            j_ok = llm_judge(client, args.model, task["prompt"], res["answer"], task["expected_keywords"]).passed if c_ok else False
            ok = c_ok and j_ok

            total_trials += 1
            total_cost += res["cost_usd"]
            total_lat += res["latency_ms"]
            if ok:
                t_passes += 1
                passed_trials += 1
            else:
                failures.append((task["id"], tr, res["trace_id"], c_reason if not c_ok else "llm_judge_fail"))

        if t_passes >= 1:
            pass_at_k += 1
        if t_passes == args.trials:
            pass_all_k += 1

    pass_rate = passed_trials / max(1, total_trials)
    print(f"=== DESK EVAL SCORECARD ({'BAD PROMPT' if args.bad_prompt else 'GOOD PROMPT'}) ===")
    print(f"Tasks run:         {len(tasks)} x {args.trials} trials = {total_trials} total runs")
    print(f"Overall pass rate: {passed_trials}/{total_trials} ({pass_rate * 100:.1f}%) | CI threshold: {args.min_pass_rate * 100:.0f}%")
    print(f"pass@{args.trials} (≥1 pass): {pass_at_k}/{len(tasks)} ({pass_at_k / len(tasks) * 100:.1f}%)")
    print(f"pass^{args.trials} (all pass): {pass_all_k}/{len(tasks)} ({pass_all_k / len(tasks) * 100:.1f}%)")
    print(f"Avg latency/trial: {total_lat / max(1, total_trials):.1f} ms | Total cost: ${total_cost:.5f} USD")
    print(f"Traces written to: {TRACES_FILE}")

    if failures:
        print(f"\nSample failures ({min(5, len(failures))} of {len(failures)}):")
        for f in failures[:5]:
            print(f"  task={f[0]} trial={f[1]} trace={f[2]} reason={f[3]}")

    if pass_rate < args.min_pass_rate:
        print(f"\n[CI FAILED] Pass rate {pass_rate * 100:.1f}% is below threshold {args.min_pass_rate * 100:.0f}%!")
        sys.exit(1)
    print("\n[CI PASSED]")


if __name__ == "__main__":
    main()