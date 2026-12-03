import csv
import json
from pathlib import Path

POLICY_QUESTIONS = [
    ("What is the return window for unopened items?", ["returns_2026.md"]),
    ("Can I return an opened item?", ["returns_2026.md"]),
    ("What is the inspection fee for opened returns?", ["returns_2026.md"]),
    ("What is the restocking fee for unopened returns?", ["returns_2026.md"]),
    ("Who approves a refund of 4000 INR?", ["returns_2026.md"]),
    ("Who approves a refund of 7500 INR?", ["returns_2026.md"]),
    ("What is the SLA for a refund above 10000 INR?", ["returns_2026.md"]),
    ("Who approves refunds above 10000 INR?", ["returns_2026.md"]),
    ("What discount applies to 50 units?", ["bulk_pricing.md"]),
    ("What bulk discount do I get for 150 units?", ["bulk_pricing.md"]),
    ("What is the discount for 300 units?", ["bulk_pricing.md"]),
    ("Who is eligible for the 18% volume discount?", ["bulk_pricing.md"]),
    ("How many units are needed for a 12% discount?", ["bulk_pricing.md"]),
    ("What is the delay compensation policy?", ["shipping_delays.md"]),
    ("How many business days late before freight credit applies?", ["shipping_delays.md"]),
    ("What percentage freight credit is offered for delayed orders?", ["shipping_delays.md"]),
    ("Do delayed orders get priority re-shipment?", ["shipping_delays.md"]),
    ("How long is the warranty on valves and pumps?", ["warranty.md"]),
    ("What is the warranty period for fasteners and safety gear?", ["warranty.md"]),
    ("Are electrical components covered for 12 months?", ["warranty.md"]),
    ("Can lithium-powered tools ship via standard air freight?", ["hazardous_goods.md"]),
    ("How must pressurized cylinders be shipped?", ["hazardous_goods.md"]),
    ("What are the B2B credit payment terms?", ["credit_terms.md"]),
    ("What is the monthly late fee for overdue invoices?", ["credit_terms.md"]),
    ("When does an overdue invoice trigger a temporary order hold?", ["credit_terms.md"]),
    ("Can I cancel an order that is still processing?", ["cancellations.md"]),
    ("Can I cancel an order after it has shipped?", ["cancellations.md"]),
    ("What ISO standard are valves batch-tested to?", ["quality_inspection.md"]),
    ("Are Material Test Certificates free?", ["quality_inspection.md"]),
    ("Can customer order histories be logged in plain text?", ["privacy_data.md"]),
]

# Add 10 exact SKU lookup questions from catalog.csv
with open("data/catalog.csv", encoding="utf-8") as f:
    rows = list(csv.DictReader(f))

sku_questions = []
for row in rows[:10]:
    sku_questions.append((
        f"What is the unit price and stock for SKU {row['sku']}?",
        [f"catalog:{row['sku']}"],
    ))

golden = [
    {"id": idx + 1, "question": q, "expected_sources": srcs}
    for idx, (q, srcs) in enumerate(POLICY_QUESTIONS + sku_questions)
]

Path("data/golden_40.json").write_text(json.dumps(golden, indent=2), encoding="utf-8")
print(f"Created data/golden_40.json with {len(golden)} questions.")