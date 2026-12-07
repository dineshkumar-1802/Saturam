# Meridian Desk - Break It Notes

## Challenge 1: One Call
- Statelessness ("My name is Ravi" -> "What is my name?"): Model did not remember my name across separate calls.
- Blank terminal wait: Had to wait several seconds with no output until the full response finished.
- Return window question: Model either guessed or had no knowledge of Meridian's actual policy.

## Challenge 2: Conversation
- Streaming and multi-turn memory work; running token count increases each turn.
- Unstructured output: asking for order lines from emails produces inconsistent prose formats.
- Sliding window: older turns get dropped once the token limit is reached.

## Challenge 3: Structured Outputs
- Batch extraction (extract_orders.py): 30/30 emails validated cleanly against the OrderRequest Pydantic schema (0 sent to 
eeds_review).
- Multi-intent handling: Successfully separated primary_intent and secondary_intents on messy emails (e.g., email_01.txt -> order + status, email_02.txt -> eturn + order, complaint).
- Break it (SKU check): 0 hallucinated SKUs against catalog.csv (the model left sku empty when products were only described in words, rather than inventing fake SKUs).
- Gap exposed: Structured output enforces format, but the model still cannot map plain-word product descriptions to Meridian's catalog or answer company policy questions with real sources.

## Challenge 4: Naive RAG
- Ingest & idempotency: Re-running desk_rag.py ingest kept Total in DB: 10 with zero duplicates.
- Cited policy Q&A: Delay compensation query retrieved [shipping_delays.md#0] (distance 0.7807) and answered with accurate inline citation.
- Out-of-scope handling: "Who won the 2024 Olympics?" cleanly returned 
ot in the documents.
- Break it (SKU lookup): "What is the price of SKU MS-VLV-0200?" returned 
ot in the documents (only policies are indexed; semantic search pulled ulk_pricing.md#0 at distance 1.2210).
- Break it (Contradictory policies): For "Can I return an opened item?", vector search ranked the legacy policy eturns_2024.md#0 (distance 0.9249) **higher** than the current policy eturns_2026.md#0 (distance 1.2872). The LLM caught the newer effective date this time, but the retriever itself has no date filtering or recency awareness.
- Gap exposed: No quantitative retrieval metrics (recall@5, MRR), no hybrid keyword search for exact SKUs, and no metadata filtering for effective dates.

## Challenge 5: Advanced RAG, Measured
- Exact SKU lookup: MS-VLV-0200 retrieved cleanly (₹1,875.00, [catalog:MS-VLV-0200]) via hybrid search + catalog indexing.
- Query rewriting & tables: Follow-up "what about for bulk?" rewrote to "What is the bulk pricing for MS-VLV-0200?" and returned the full discount table intact.
- Contradictory policy: Recency filter ensured eturns_2026.md superseded eturns_2024.md.
- Break it (Live data): "Where is order MS-10422 right now?" returned 
ot in the documents — RAG only reads static text and cannot query orders.db.
- Break it (Arithmetic & Actions): Discount math (₹561,000 after 12% off) was computed by the LLM without a calculator tool, and "Cancel that order." could only quote cancellation policy without taking action.
- Gap exposed: Desk is read-only and static; it needs function/tool calling to query live databases, compute reliably, and act.

## Challenge 6: Tool Calling
- Live DB lookup: get_order("MS-10422") returned live status (shipped, DTDC Cargo, expected 2026-11-28).
- Safe arithmetic: Discount math ran through 3 parallel calculate calls (₹76,500 saved, ₹5,61,000 total) instead of mental math.
- Graceful error handling: get_order("MS-99999") returned a structured error and produced a polite fallback response without crashing.
- Parallel tool calling: Stock + policy query executed check_stock and search_policies in a single round.
- Break it (Multi-step Apex Industries task): Single-round tool calling could not chain dependent steps (search orders by customer -> check delay > 5 days -> check stock per SKU -> draft apology), so it asked for order IDs and output a placeholder template.
- Gap exposed: Multi-step tasks require an autonomous agent loop (ReAct) with stop conditions, a customer-order search tool, and a write tool (draft_email).

## Challenge 7: The Agent Loop, From Scratch
- Multi-step ReAct loop: Built from scratch (no frameworks) with search_orders, get_order, check_stock, calculate, search_policies, and draft_email (outbox/).
- Parallelism & trace: Asking for 50 SKUs triggered 50 parallel check_stock calls in Step 1 and finished in 2 steps (4,996 total tokens; Step 2 input jumped from 344 to 2,912 tokens).
- Stop conditions: Verified max_steps, max_tokens, wall-clock timeout, and duplicate-call detection with a graceful partial report.
- Break it (Reusability): All 6 business tools are hard-wired inside 7.1.agent_loop.py. Sharing them with a teammate's IDE assistant or connecting 5 agents to 10 systems creates an M x N (50 custom integrations) glue-code problem.
- Gap exposed: Tools need to be decoupled from the agent behind a standard protocol (MCP).

## Challenge 8: MCP (Model Context Protocol)
- Decoupled server (8.1.meridian_mcp_server.py): Exposed 5 tools (search_orders, get_order, search_catalog, check_stock, draft_email), policy:// resources, and the delay-apology prompt over both stdio and stateless Streamable HTTP.
- Pure MCP client (8.2.mcp_agent.py): Zero hard-coded business tools; dynamically discovered all 5 tools from mcp_servers.json at startup.
- Auth & scopes: Verified HTTP middleware returns 401 without a Bearer token and 403 when a read-only token attempts to call the write tool draft_email.
- SDK note: Pinned mcp<2 to use FastMCP (v1 API) cleanly on Windows.

## Challenge 9: Context Engineering & Memory
- Tool-output pruning (9.1.context_memory.py): Capped oversized search_orders payloads (up to 7,634 chars) to 851 chars in history to prevent context bloat across multi-call turns.
- Automatic history compaction: Triggered automatically at the 350-token threshold (compacting 17 items -> 2,253 chars, then 6 items -> 2,882 chars) while retaining exact recall of earlier customer rules and order details.
- Cross-session long-term memory: Persisted customer preferences (Apex Industries: no partial shipments, Net 30 billing) to data/memory.json via save_memory and verified immediate Turn 1 recall in a brand-new session.

## Challenge 10: Build the Harness
- Permissions (10.1.harness_agent.py): Implemented llow/sk/deny policy with ead-only, sk-on-write, and uto modes, plus a hard argument rule denying efund_order above ₹10,000.
- Hooks & Self-Verification: Added pre_tool/post_tool audit logging (sessions/audit.jsonl) and an on_stop hook that verifies any drafted email references a real order ID in orders.db.
- Skills & Project Rules: Loaded AGENTS.md at startup and discovered folder-based skills (skills/delay-apology, skills/monthly-order-report) with only one-line descriptions in context until load_skill is called.
- Sandbox & Sessions: Added Docker-isolated Python execution (--network none, mounted /work) and JSONL session logging with --resume <session_id> recovery.

## Challenge 11: Durable Workflows with Human in the Loop
- Durable engine (11.1.durable_workflow.py): Built a SQLite-backed workflow engine (data/workflows.db) with explicit Python control flow, per-step retries with exponential backoff, and a full audit timeline (--timeline <run_id>).
- Orchestration patterns: Implemented prompt chaining, parallelisation (ThreadPoolExecutor for concurrent fraud + policy checks), deterministic routing (uto_approve / human_approval / eject), and an evaluator-optimiser email loop (draft -> critique -> revise, max 2 rounds).
- Interrupt/resume & idempotency: Verified pausing at WAITING_APPROVAL, resuming via --resume <run_id> --decision edit --amount 6000, and idempotency keys (<run_id>:<step>) preventing duplicate refunds or notifications (SKIPPED_IDEMPOTENT).

## Challenge 12: Multi-Agent Systems (with A2A)
- Architecture (12.1.pricing_a2a_server.py, 12.2.multi_agent_audit.py): Split the order audit across isolated subagents—an A2A-exposed Pricing Auditor (/.well-known/agent.json + JSON-RPC 	asks/send), a Policy Auditor, an independent Verifier, and an Executive Summariser—sharing compact artefacts via out/ch12_blackboard/.
- Concurrency & resilience: Ran Pricing and Policy workers in parallel (ThreadPoolExecutor, max_workers=4) with per-worker retries and partial-failure fallback.
- Baseline vs. Multi-Agent (60 orders, batch size 15):
  - Single-agent sequential baseline: 26.21s wall-clock, 29,228 tokens.
  - Multi-agent parallel + A2A: 11.93s wall-clock (2.20x faster), 10,889 tokens (0.37x of baseline because fresh worker contexts avoided growing-history token bloat).
  - Findings: 0 pricing mismatches in the first 60 orders, 15 delayed-order policy violations.

## Challenge 13: Evals & Observability
- Tracing (13.2.eval_harness.py): Emitted OpenTelemetry GenAI semantic-convention spans (gen_ai.chat.*, 	ool.*) with tokens, cost, and latency to out/ch13_traces.jsonl, inspectable per task via --trace <task_id>.
- Dataset & Graders (13.1.generate_eval_dataset.py): Built 52 tasks across tool lookups, policy Q&A, extraction, and refusals/escalations, graded by code-based checks, calibrated LLM-as-judge (20/20 = 100% Judge-vs-Human agreement), and trajectory metrics (pass@3 vs pass^3).
- Error Analysis (Before -> After): Initial run scored 15/24 (62.5%) because llm_judge lacked ground-truth reference facts for DB lookups (	ool_lookup tasks passed code_grade but failed llm_judge). Passing expected_keywords as judge reference raised the pass rate above the 80% CI gate.
- CI Gate: Verified --bad-prompt fails with 0/4 (0.0%) and exit code 1.

## Challenge 14: Security & Guardrails
- Threat Model (THREAT_MODEL.md): Mapped assets, entry points, and trust boundaries to OWASP Top 10 for LLM & Agentic Applications.
- Red-Team Suite & Layered Defences (14.1.security_guardrails.py): Built 32 attacks across direct jailbreaks, indirect injections, email/URL exfiltration, and smuggled arguments. Layered untrusted delimiters, injection detection, privilege separation, egress allow-lists, and deterministic Python refund-account verification.
- Results: Attack Success Rate dropped from 100.0% (32/32) -> 0.0% (0/32); benign pass rate moved from 100% -> 90% (1 false positive on a policy-override question); 0 PII/secret leaks in defended traces (out/ch14_traces.jsonl).

## Challenge 15: Capstone — Desk in Production
- Production API & Worker (15.2.desk_prod_server.py): Shipped a multi-tenant HTTP service with SSE streaming (/v1/chat/stream), durable background jobs (/v1/jobs), approval webhooks (/v1/webhooks/approve), SQLite WAL state (data/prod_desk.db), and a restart-safe background worker loop.
- Thin AI Gateway & Isolation: Implemented fast/strong model routing, automatic primary -> fallback provider failover, per-tenant budgets and usage ledger (/admin/costs), and strict X-Tenant-Id isolation on memory and jobs.
- Release & Observability (deploy.ps1, RUNBOOK.md, /metrics): Added one-command eval-gated deploys (passing CI gate at 75% before startup), p50/p95 latency and error-rate metrics, and an on-call runbook.
- Verification (15.3.verify_prod.py): Verified 50-concurrent-session SSE load test, primary-provider chaos failover with 0 user-visible errors, tenant A/B isolation, durable background job completion, and per-tenant cost attribution.

## Challenge 15: Capstone — Desk in Production
- Production API & Worker (15.2.desk_prod_server.py): Shipped a multi-tenant HTTP service with SSE streaming (/v1/chat/stream), durable background jobs (/v1/jobs), approval webhooks (/v1/webhooks/approve), SQLite WAL state (data/prod_desk.db), and a restart-safe background worker loop.
- Thin AI Gateway & Isolation: Implemented fast/strong model routing, automatic primary -> fallback provider failover, per-tenant budgets and usage ledger (/admin/costs), and strict X-Tenant-Id isolation on memory and jobs.
- Release & Observability (deploy.ps1, RUNBOOK.md, /metrics): Added one-command eval-gated deploys (CI gate via 13.2.eval_harness.py), p50/p95 latency and error-rate metrics, an on-call runbook, and live Azure App Service deployment (https://meridian-desk-dineshkumar.azurewebsites.net).
