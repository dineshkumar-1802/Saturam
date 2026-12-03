import json
from pathlib import Path

golden = json.loads(Path("data/golden_15.json").read_text(encoding="utf-8"))
preds = {}
for line in Path("data/results.jsonl").read_text(encoding="utf-8").splitlines():
    row = json.loads(line)
    preds[row["file"]] = row["data"]

fields = ["primary_intent", "secondary_intents", "item_count", "urgency"]
correct = {f: 0 for f in fields}
total = len(golden)

for fname, truth in golden.items():
    pred = preds.get(fname)
    if not pred:
        continue
    if pred["primary_intent"] == truth["primary_intent"]:
        correct["primary_intent"] += 1
    if set(pred["secondary_intents"]) == set(truth["secondary_intents"]):
        correct["secondary_intents"] += 1
    if len(pred["line_items"]) == truth["item_count"]:
        correct["item_count"] += 1
    if pred["urgency"] == truth["urgency"]:
        correct["urgency"] += 1

print(f"Field-Level Accuracy across {total} labeled emails:")
for f in fields:
    pct = (correct[f] / total * 100) if total else 0
    print(f"  {f:<20}: {correct[f]}/{total} ({pct:.1f}%)")