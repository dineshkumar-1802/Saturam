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
