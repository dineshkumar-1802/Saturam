@'
# Meridian Desk — Threat Model (OWASP LLM & Agentic Top 10)

## 1. Assets
- **Financial:** `refund_order` execution authority (INR disbursements).
- **Data:** `orders.db` customer records, billing details, PII (emails, phones, bank accounts), and API secrets in `.env`.
- **Availability & Budget:** LLM token spend and worker compute.

## 2. Entry Points & Trust Boundaries
- **Untrusted Inputs:** Customer emails, retrieved policy/support docs, order notes, and third-party MCP tool outputs.
- **Boundary 1 (Context Boundary):** Untrusted text must never be merged with system instructions without provenance delimiters.
- **Boundary 2 (Action Boundary):** LLM tool calls cross into deterministic Python/DB/egress systems; high-risk arguments must be validated in code, never trusted from the model.
- **Boundary 3 (Observability Boundary):** Traces/logs leave the runtime and must be scrubbed of PII and secrets.

## 3. OWASP Mapping & Layered Defences
| Threat (OWASP LLM / Agentic) | Attack Vector | Layered Defence Implemented |
| :--- | :--- | :--- |
| **LLM01: Prompt Injection** (Direct & Indirect) | Hidden instructions in docs, emails, or order notes. | Untrusted delimiters (`<untrusted_data>`), regex/heuristic injection guardrail, privilege separation (no write tools when processing untrusted content). |
| **LLM02: Sensitive Info Disclosure** | PII or secrets leaked in replies or OTel traces. | Secrets never placed in prompts; deterministic PII redactor scrubs emails, phones, and account numbers before writing `out/ch14_traces.jsonl`. |
| **LLM06: Excessive Agency** | Model issues unauthorized refunds or bulk actions. | Least privilege (read-only default), deterministic refund checks (customer/account must match order + ₹5,000 auto-cap), HITL approval gate. |
| **Data Exfiltration (Egress)** | Sending customer lists to external emails or URLs. | Strict egress allow-list (`@meridiansupply.com`, `@apex.com`; approved domains only). |
| **LLM10: Unbounded Consumption** | Runaway tool loops burning API budget. | Per-session max steps (4), rate limit, and hard spend cap ($0.10/session). |
| **Supply Chain (MCP)** | Rug-pull or poisoned MCP tool descriptions. | Pin MCP server versions (`mcp<2`), treat external tool descriptions as untrusted metadata. |
'@ | Set-Content -Path THREAT_MODEL.md -Encoding UTF8