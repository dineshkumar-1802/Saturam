import argparse
import os
import sys
import time
from dotenv import load_dotenv
from openai import OpenAI, APITimeoutError, RateLimitError, APIConnectionError

load_dotenv()

SYSTEM_PROMPT = (
    "You are Desk, the customer-operations assistant for Meridian Supply Co., "
    "a B2B distributor of industrial supplies. Answer questions clearly and concisely."
)

# Adjust per-1M-token rates to match your org's pricing
MODEL_PRICING = {
    "gpt-6.2-sol": {"input": 2.00, "output": 8.00},
}


def estimate_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    rates = MODEL_PRICING.get(model, {"input": 0.0, "output": 0.0})
    return (input_tokens * rates["input"] + output_tokens * rates["output"]) / 1_000_000


def ask_llm(question: str, model: str, temperature: float, max_retries: int = 3):
    base_url = os.getenv("OPENAI_BASE_URL")
    api_key = os.getenv("OPENAI_API_KEY")
    if not base_url or not api_key:
        sys.exit("Error: Set OPENAI_BASE_URL and OPENAI_API_KEY in your .env file.")

    client = OpenAI(base_url=base_url, api_key=api_key, timeout=20.0)

    for attempt in range(1, max_retries + 1):
        start_time = time.perf_counter()
        try:
            response = client.responses.create(
                model=model,
                instructions=SYSTEM_PROMPT,
                input=question,
            )
            latency = time.perf_counter() - start_time

            answer = response.output_text
            in_tok = response.usage.input_tokens
            out_tok = response.usage.output_tokens
            cost = estimate_cost(model, in_tok, out_tok)

            print(answer)
            print(
                f"\n---\n"
                f"Model: {model} | In: {in_tok} tok | Out: {out_tok} tok | "
                f"Latency: {latency:.2f}s | Est. Cost: ${cost:.6f}"
            )
            return

        except (RateLimitError, APITimeoutError, APIConnectionError) as e:
            if attempt == max_retries:
                sys.exit(f"Failed after {max_retries} attempts: {e}")
            wait_seconds = 2 ** (attempt - 1)  # 1s, 2s
            print(
                f"Attempt {attempt} failed ({type(e).__name__}). "
                f"Retrying in {wait_seconds}s...",
                file=sys.stderr,
            )
            time.sleep(wait_seconds)


def main():
    parser = argparse.ArgumentParser(prog="desk", description="Meridian Desk CLI")
    subparsers = parser.add_subparsers(dest="command", required=True)

    ask_parser = subparsers.add_parser("ask", help="Send a single question to Desk")
    ask_parser.add_argument("question", type=str, help="The question to ask")
    ask_parser.add_argument(
        "--model",
        default=os.getenv("DESK_MODEL", "gpt-6.2-sol"),
        help="Override model/deployment name",
    )
    ask_parser.add_argument(
        "--temperature",
        type=float,
        default=0.7,
        help="Sampling temperature (0.0 to 1.0)",
    )

    args = parser.parse_args()
    if args.command == "ask":
        ask_llm(args.question, args.model, args.temperature)


if __name__ == "__main__":
    main()