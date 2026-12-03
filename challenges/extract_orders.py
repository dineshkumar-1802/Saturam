import json
import os
import sys
from pathlib import Path
from typing import Literal, Optional
from dotenv import load_dotenv
from openai import OpenAI
from pydantic import BaseModel, Field, ValidationError

load_dotenv()

IntentType = Literal["order", "status", "complaint", "return", "other"]


class LineItem(BaseModel):
    sku: Optional[str] = Field(None, description="Product SKU if mentioned (e.g., MS-VLV-0200)")
    description: str = Field(..., description="Product name or description from the email")
    quantity: int = Field(..., ge=1, description="Numeric quantity requested")
    unit: str = Field("units", description="Unit of measure (e.g., units, pairs, boxes)")


class OrderRequest(BaseModel):
    customer: str = Field(..., description="Customer company name or sender email")
    primary_intent: IntentType = Field(..., description="Main intent of the email")
    secondary_intents: list[IntentType] = Field(
        default_factory=list,
        description="Any additional intents in multi-intent emails",
    )
    line_items: list[LineItem] = Field(
        default_factory=list,
        description="Products mentioned with quantities",
    )
    requested_date: Optional[str] = Field(None, description="Requested delivery date if mentioned")
    urgency: Literal["low", "medium", "high"] = Field("medium")
    confidence: float = Field(..., ge=0.0, le=1.0, description="Extraction confidence 0.0 to 1.0")


SYSTEM_PROMPT = (
    "You are a data extraction engine for Meridian Supply Co. "
    "Extract structured order/inquiry data from the customer email. "
    "If an email has multiple intents (e.g., placing an order AND asking for status), "
    "put the main one in primary_intent and the rest in secondary_intents. "
    "Convert written numbers (like 'three hundred') into integers."
)


def get_client() -> OpenAI:
    base_url = os.getenv("OPENAI_BASE_URL")
    api_key = os.getenv("OPENAI_API_KEY")
    if not base_url or not api_key:
        sys.exit("Error: Set OPENAI_BASE_URL and OPENAI_API_KEY in .env")
    return OpenAI(base_url=base_url, api_key=api_key, timeout=30.0)


def extract_email(client: OpenAI, model: str, email_text: str, max_repairs: int = 2) -> tuple[Optional[dict], Optional[str]]:
    prompt = f"Extract structured data from this email:\n\n{email_text}"

    for attempt in range(max_repairs + 1):
        try:
            response = client.responses.parse(
                model=model,
                instructions=SYSTEM_PROMPT,
                input=prompt,
                text_format=OrderRequest,
            )
            parsed = response.output_parsed
            if parsed is None:
                raise ValueError("Model returned empty parsed output")
            # Re-validate explicitly with Pydantic
            validated = OrderRequest.model_validate(parsed.model_dump())
            return validated.model_dump(), None
        except (ValidationError, ValueError, Exception) as e:
            if attempt == max_repairs:
                return None, str(e)
            prompt = (
                f"Your previous extraction failed validation with this error:\n{e}\n\n"
                f"Fix the error and re-extract from the original email:\n\n{email_text}"
            )
    return None, "Unknown extraction failure"


def main():
    client = get_client()
    model = os.getenv("DESK_MODEL", "gpt-6.2-sol")
    email_files = sorted(Path("data/emails").glob("*.txt"))

    if not email_files:
        sys.exit("No emails found in data/emails/. Run generate_seed_data.py first.")

    results_path = Path("data/results.jsonl")
    review_path = Path("data/needs_review.jsonl")

    ok_count = 0
    review_count = 0

    with results_path.open("w", encoding="utf-8") as res_f, review_path.open("w", encoding="utf-8") as rev_f:
        for fpath in email_files:
            text = fpath.read_text(encoding="utf-8")
            data, error = extract_email(client, model, text)
            if data is not None:
                record = {"file": fpath.name, "data": data}
                res_f.write(json.dumps(record) + "\n")
                ok_count += 1
                print(f"[OK] {fpath.name} -> {data['primary_intent']} (secondary: {data['secondary_intents']})")
            else:
                record = {"file": fpath.name, "error": error, "raw_email": text}
                rev_f.write(json.dumps(record) + "\n")
                review_count += 1
                print(f"[NEEDS REVIEW] {fpath.name} -> {error}")

    print(f"\nDone! Validated: {ok_count}/{len(email_files)} | Needs review: {review_count}")


if __name__ == "__main__":
    main()