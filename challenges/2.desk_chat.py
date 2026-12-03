import argparse
import json
import os
import sys
import time
from pathlib import Path
from dotenv import load_dotenv
from openai import OpenAI, APITimeoutError, RateLimitError, APIConnectionError

load_dotenv()

SYSTEM_PROMPT = (
    "You are Desk, the customer-operations assistant for Meridian Supply Co., "
    "a B2B distributor of industrial supplies. Be concise, professional, and helpful. "
    "If you do not know something—especially company-specific policies, stock, or order "
    "details—explicitly say you don't know instead of guessing."
)

MODEL_PRICING = {
    "gpt-6.2-sol": {"input": 2.00, "output": 8.00},
}

SESSIONS_DIR = Path("sessions")
SESSIONS_DIR.mkdir(exist_ok=True)


def get_client() -> OpenAI:
    base_url = os.getenv("OPENAI_BASE_URL")
    api_key = os.getenv("OPENAI_API_KEY")
    if not base_url or not api_key:
        sys.exit("Error: Set OPENAI_BASE_URL and OPENAI_API_KEY in your .env file.")
    return OpenAI(base_url=base_url, api_key=api_key, timeout=30.0)


def estimate_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    rates = MODEL_PRICING.get(model, {"input": 0.0, "output": 0.0})
    return (input_tokens * rates["input"] + output_tokens * rates["output"]) / 1_000_000


def estimate_tokens(messages: list[dict]) -> int:
    """Rough ~4 chars/token estimate for sliding-window trimming."""
    return sum(len(m["content"]) // 4 + 4 for m in messages)


def trim_history(history: list[dict], max_tokens: int) -> list[dict]:
    """Drop oldest user/assistant turns when history exceeds the token limit."""
    while len(history) > 2 and estimate_tokens(history) > max_tokens:
        history.pop(0)
        if history and history[0]["role"] == "assistant":
            history.pop(0)
    return history


def ask_llm(question: str, model: str, max_retries: int = 3):
    client = get_client()
    for attempt in range(1, max_retries + 1):
        start_time = time.perf_counter()
        try:
            response = client.responses.create(
                model=model,
                instructions=SYSTEM_PROMPT,
                input=question,
            )
            latency = time.perf_counter() - start_time
            in_tok = response.usage.input_tokens
            out_tok = response.usage.output_tokens
            cost = estimate_cost(model, in_tok, out_tok)

            print(response.output_text)
            print(
                f"\n---\nModel: {model} | In: {in_tok} tok | Out: {out_tok} tok | "
                f"Latency: {latency:.2f}s | Est. Cost: ${cost:.6f}"
            )
            return
        except (RateLimitError, APITimeoutError, APIConnectionError) as e:
            if attempt == max_retries:
                sys.exit(f"Failed after {max_retries} attempts: {e}")
            wait_seconds = 2 ** (attempt - 1)
            print(f"Attempt {attempt} failed ({type(e).__name__}). Retrying in {wait_seconds}s...", file=sys.stderr)
            time.sleep(wait_seconds)


def chat_loop(model: str, max_history_tokens: int = 3000):
    client = get_client()
    history: list[dict] = []
    total_in = 0
    total_out = 0

    print(f"Meridian Desk Chat ({model}) | Commands: /reset, /save <name>, /load <name>, /exit\n")

    while True:
        try:
            user_input = input("You> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nExiting chat.")
            break

        if not user_input:
            continue
        if user_input == "/exit":
            break
        if user_input == "/reset":
            history.clear()
            total_in = total_out = 0
            print("[Session reset]\n")
            continue
        if user_input.startswith("/save "):
            name = user_input.split(maxsplit=1)[1].strip()
            path = SESSIONS_DIR / f"{name}.json"
            path.write_text(json.dumps(history, indent=2), encoding="utf-8")
            print(f"[Saved {len(history)} messages to {path}]\n")
            continue
        if user_input.startswith("/load "):
            name = user_input.split(maxsplit=1)[1].strip()
            path = SESSIONS_DIR / f"{name}.json"
            if not path.exists():
                print(f"[Session not found: {path}]\n")
                continue
            history = json.loads(path.read_text(encoding="utf-8"))
            print(f"[Loaded {len(history)} messages from {path}]\n")
            continue

        history.append({"role": "user", "content": user_input})
        history = trim_history(history, max_history_tokens)

        print("Desk> ", end="", flush=True)
        start_time = time.perf_counter()
        full_reply = []
        in_tok = out_tok = 0

        try:
            stream = client.responses.create(
                model=model,
                instructions=SYSTEM_PROMPT,
                input=history,
                stream=True,
            )
            for event in stream:
                if event.type == "response.output_text.delta":
                    print(event.delta, end="", flush=True)
                    full_reply.append(event.delta)
                elif event.type == "response.completed":
                    in_tok = event.response.usage.input_tokens
                    out_tok = event.response.usage.output_tokens
        except Exception as e:
            print(f"\n[Error: {e}]\n")
            history.pop()  # Remove failed user turn
            continue

        latency = time.perf_counter() - start_time
        reply_text = "".join(full_reply)
        history.append({"role": "assistant", "content": reply_text})

        total_in += in_tok
        total_out += out_tok
        total_cost = estimate_cost(model, total_in, total_out)

        print(
            f"\n[Turn: {in_tok} in / {out_tok} out | {latency:.2f}s | "
            f"Running Total: {total_in} in / {total_out} out | ${total_cost:.6f}]\n"
        )


def main():
    parser = argparse.ArgumentParser(prog="desk", description="Meridian Desk CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)

    ask_parser = subparsers.add_parser("ask", help="Send a single question to Desk")
    ask_parser.add_argument("question", type=str, help="The question to ask")
    ask_parser.add_argument("--model", default=os.getenv("DESK_MODEL", "gpt-6.2-sol"))

    chat_parser = subparsers.add_parser("chat", help="Start an interactive chat session")
    chat_parser.add_argument("--model", default=os.getenv("DESK_MODEL", "gpt-6.2-sol"))
    chat_parser.add_argument("--max-tokens", type=int, default=3000, help="Sliding window token limit")

    args = parser.parse_args()
    if args.command == "ask":
        ask_llm(args.question, args.model)
    elif args.command == "chat":
        chat_loop(args.model, args.max_tokens)


if __name__ == "__main__":
    main()