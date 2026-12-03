import argparse
import csv
import json
import os
import re
import sys
from pathlib import Path
import chromadb
from dotenv import load_dotenv
from openai import OpenAI
from rank_bm25 import BM25Okapi

load_dotenv()

DB_DIR = "data/chroma_adv_db"
COLLECTION_NAME = "meridian_adv_rag"
CHUNKS_CACHE = Path("data/adv_chunks.json")
POLICIES_DIR = Path("data/policies")
CATALOG_PATH = Path("data/catalog.csv")


def get_client() -> OpenAI:
    base_url = os.getenv("OPENAI_BASE_URL")
    api_key = os.getenv("OPENAI_API_KEY")
    if not base_url or not api_key:
        sys.exit("Error: Set OPENAI_BASE_URL and OPENAI_API_KEY in .env")
    return OpenAI(base_url=base_url, api_key=api_key, timeout=30.0)


def get_collection():
    client = chromadb.PersistentClient(path=DB_DIR)
    return client.get_or_create_collection(name=COLLECTION_NAME)


def tokenize(text: str) -> list[str]:
    return re.findall(r"[a-z0-9\-]+", text.lower())


def parse_markdown_chunks(fpath: Path) -> list[dict]:
    """Structure-aware chunking: split on ## headings, keep tables whole, prepend context header."""
    raw = fpath.read_text(encoding="utf-8")
    title_m = re.search(r"^#\s+(.+)$", raw, re.MULTILINE)
    title = title_m.group(1).strip() if title_m else fpath.stem

    date_m = re.search(r"Effective Date:\*?\*?\s*(\d{4}-\d{2}-\d{2})", raw)
    eff_date = date_m.group(1) if date_m else "2000-01-01"

    # Topic key groups contradictory policies (e.g., returns_2024 & returns_2026 -> "returns")
    topic = re.sub(r"_\d{4}$", "", fpath.stem)

    sections = re.split(r"(?=^##\s+)", raw, flags=re.MULTILINE)
    chunks = []
    for idx, sec in enumerate(sections):
        sec = sec.strip()
        if not sec:
            continue
        sec_m = re.search(r"^##\s+(.+)$", sec, re.MULTILINE)
        sec_name = sec_m.group(1).strip() if sec_m else "Overview"
        header = f"[Document: {title} | Section: {sec_name} | Effective Date: {eff_date}]"
        chunks.append({
            "id": f"{fpath.name}#{idx}",
            "source": fpath.name,
            "topic": topic,
            "effective_date": eff_date,
            "doc_type": "policy",
            "text": f"{header}\n{sec}",
        })
    return chunks


def ingest():
    chunks = []
    for fpath in sorted(POLICIES_DIR.glob("*.md")):
        chunks.extend(parse_markdown_chunks(fpath))

    with CATALOG_PATH.open(encoding="utf-8") as f:
        for row in csv.DictReader(f):
            sku = row["sku"]
            text = (
                f"[Catalog Item | SKU: {sku} | Category: {row['category']}]\n"
                f"Product: {row['name']} | Unit Price: ₹{row['unit_price']} | "
                f"Stock: {row['stock']} | Specs: {row['specs']}"
            )
            chunks.append({
                "id": f"catalog:{sku}",
                "source": f"catalog:{sku}",
                "topic": f"sku:{sku}",
                "effective_date": "2026-01-01",
                "doc_type": "catalog",
                "text": text,
            })

    collection = get_collection()
    collection.upsert(
        ids=[c["id"] for c in chunks],
        documents=[c["text"] for c in chunks],
        metadatas=[
            {
                "source": c["source"],
                "topic": c["topic"],
                "effective_date": c["effective_date"],
                "doc_type": c["doc_type"],
            }
            for c in chunks
        ],
    )
    CHUNKS_CACHE.write_text(json.dumps(chunks, indent=2), encoding="utf-8")
    print(f"Ingested {len(chunks)} structure-aware chunks (policies + catalog). DB count: {collection.count()}")


class AdvancedRetriever:
    def __init__(self):
        if not CHUNKS_CACHE.exists():
            sys.exit("Run 'python challenges/advanced_rag.py ingest' first.")
        self.chunks = json.loads(CHUNKS_CACHE.read_text(encoding="utf-8"))
        self.by_id = {c["id"]: c for c in self.chunks}
        self.collection = get_collection()
        self.bm25 = BM25Okapi([tokenize(c["text"]) for c in self.chunks])

        # Track latest effective date per policy topic
        self.latest_date_by_topic: dict[str, str] = {}
        for c in self.chunks:
            t = c["topic"]
            if t not in self.latest_date_by_topic or c["effective_date"] > self.latest_date_by_topic[t]:
                self.latest_date_by_topic[t] = c["effective_date"]

    def dense_search(self, query: str, k: int = 20) -> list[str]:
        res = self.collection.query(query_texts=[query], n_results=k)
        return res["ids"][0]

    def bm25_search(self, query: str, k: int = 20) -> list[str]:
        scores = self.bm25.get_scores(tokenize(query))
        ranked = sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)
        return [self.chunks[i]["id"] for i in ranked[:k] if scores[i] > 0]

    def rrf_merge(self, list_a: list[str], list_b: list[str], k: int = 20, c: int = 60) -> list[str]:
        scores: dict[str, float] = {}
        for rank, cid in enumerate(list_a, 1):
            scores[cid] = scores.get(cid, 0.0) + 1.0 / (c + rank)
        for rank, cid in enumerate(list_b, 1):
            scores[cid] = scores.get(cid, 0.0) + 1.0 / (c + rank)
        return [cid for cid, _ in sorted(scores.items(), key=lambda x: x[1], reverse=True)[:k]]

    def filter_latest_policy(self, ids: list[str]) -> list[str]:
        """Drop superseded policy documents when a newer effective_date exists for the same topic."""
        kept = []
        for cid in ids:
            c = self.by_id[cid]
            if c["doc_type"] == "policy" and c["effective_date"] < self.latest_date_by_topic[c["topic"]]:
                continue
            kept.append(cid)
        return kept

    def rerank(self, query: str, candidate_ids: list[str], top_k: int = 5) -> list[str]:
        """Lightweight lexical + exact-SKU reranker over top 20 candidates."""
        q_tokens = set(tokenize(query))
        sku_match = re.search(r"ms-[a-z]{3}-\d{4}", query.lower())
        scored = []
        for rank, cid in enumerate(candidate_ids):
            c = self.by_id[cid]
            c_tokens = set(tokenize(c["text"]))
            overlap = len(q_tokens & c_tokens) / max(1, len(q_tokens))
            exact_sku_bonus = 2.0 if (sku_match and sku_match.group(0) in c["id"].lower()) else 0.0
            rrf_prior = 1.0 / (rank + 1)
            scored.append((overlap + exact_sku_bonus + 0.5 * rrf_prior, cid))
        scored.sort(reverse=True)
        return [cid for _, cid in scored[:top_k]]

    def retrieve(self, query: str, mode: str = "full", top_k: int = 5) -> list[dict]:
        if mode == "dense":
            ids = self.dense_search(query, k=top_k)
        elif mode == "hybrid":
            ids = self.rrf_merge(self.dense_search(query, 20), self.bm25_search(query, 20), k=top_k)
        elif mode == "hybrid_recency":
            merged = self.rrf_merge(self.dense_search(query, 20), self.bm25_search(query, 20), k=20)
            ids = self.filter_latest_policy(merged)[:top_k]
        else:  # full: hybrid + recency + rerank(20 -> 5)
            merged = self.rrf_merge(self.dense_search(query, 20), self.bm25_search(query, 20), k=20)
            filtered = self.filter_latest_policy(merged)
            ids = self.rerank(query, filtered, top_k=top_k)
        return [self.by_id[cid] for cid in ids]


def rewrite_query(client: OpenAI, model: str, history: str, followup: str) -> str:
    resp = client.responses.create(
        model=model,
        instructions="Rewrite the follow-up question into a standalone search query using the chat history. Output ONLY the rewritten query.",
        input=f"Chat history:\n{history}\n\nFollow-up: {followup}",
    )
    return resp.output_text.strip()


def ask(question: str, model: str, history: str | None = None):
    client = get_client()
    retriever = AdvancedRetriever()

    search_query = question
    if history:
        search_query = rewrite_query(client, model, history, question)
        print(f"[Rewritten Query]: {search_query}\n")

    chunks = retriever.retrieve(search_query, mode="full", top_k=5)
    context = "\n\n---\n\n".join(f"[{c['id']}]\n{c['text']}" for c in chunks)

    resp = client.responses.create(
        model=model,
        instructions=(
            "You are Desk, Meridian Supply Co.'s assistant. Answer ONLY from the provided context. "
            "Cite chunk IDs like [returns_2026.md#0] or [catalog:MS-VLV-0200]. "
            "When citing a policy, mention its effective date if relevant. "
            "If the answer is not in the context, reply: not in the documents"
        ),
        input=f"Context:\n{context}\n\nQuestion: {question}",
    )
    print(resp.output_text)


def evaluate(model: str, run_faithfulness: bool = True):
    golden = json.loads(Path("data/golden_40.json").read_text(encoding="utf-8"))
    retriever = AdvancedRetriever()

    modes = [
        ("1. Dense Only", "dense"),
        ("2. Hybrid (Dense + BM25 RRF)", "hybrid"),
        ("3. Hybrid + Recency Filter", "hybrid_recency"),
        ("4. Full (+ Rerank 20->5)", "full"),
    ]

    print("\n=== RETRIEVAL ABLATION TABLE (40-Question Golden Set) ===")
    print(f"{'Configuration':<32} | {'Recall@5':>9} | {'MRR':>9}")
    print("-" * 58)

    for label, mode in modes:
        hits = 0
        mrr_sum = 0.0
        for item in golden:
            expected = set(item["expected_sources"])
            retrieved = retriever.retrieve(item["question"], mode=mode, top_k=5)
            sources = [c["source"] for c in retrieved]

            if any(s in expected for s in sources):
                hits += 1
            for rank, s in enumerate(sources, 1):
                if s in expected:
                    mrr_sum += 1.0 / rank
                    break

        recall = hits / len(golden)
        mrr = mrr_sum / len(golden)
        print(f"{label:<32} | {recall:>9.3f} | {mrr:>9.3f}")

    if run_faithfulness:
        client = get_client()
        sample = golden[:5]
        faithful_count = 0
        print("\n=== LLM-JUDGED FAITHFULNESS (5-Question Sample) ===")
        for item in sample:
            chunks = retriever.retrieve(item["question"], mode="full", top_k=5)
            context = "\n\n".join(f"[{c['id']}]\n{c['text']}" for c in chunks)
            ans = client.responses.create(
                model=model,
                instructions="Answer ONLY from the context and cite chunk IDs.",
                input=f"Context:\n{context}\n\nQuestion: {item['question']}",
            ).output_text.strip()
            verdict = client.responses.create(
                model=model,
                instructions="Reply ONLY 'YES' if every claim in the answer is supported by the context, else 'NO'.",
                input=f"Context:\n{context}\n\nAnswer:\n{ans}",
            ).output_text.strip().upper()
            is_ok = verdict.startswith("YES")
            faithful_count += int(is_ok)
            print(f"  Q{item['id']}: {'PASS' if is_ok else 'FAIL'} | {item['question']}")
        print(f"Faithfulness: {faithful_count}/{len(sample)} ({faithful_count/len(sample)*100:.0f}%)")


def main():
    parser = argparse.ArgumentParser(prog="desk-adv-rag")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("ingest", help="Structure-aware ingest of policies + catalog")

    ask_p = sub.add_parser("ask", help="Query with full advanced RAG")
    ask_p.add_argument("question", type=str)
    ask_p.add_argument("--history", type=str, default=None, help="Prior chat turn for query rewriting")
    ask_p.add_argument("--model", default=os.getenv("DESK_MODEL", "gpt-6.2-sol"))

    eval_p = sub.add_parser("eval", help="Run 40-question ablation table + faithfulness")
    eval_p.add_argument("--model", default=os.getenv("DESK_MODEL", "gpt-6.2-sol"))
    eval_p.add_argument("--skip-faithfulness", action="store_true")

    args = parser.parse_args()
    if args.cmd == "ingest":
        ingest()
    elif args.cmd == "ask":
        ask(args.question, args.model, args.history)
    elif args.cmd == "eval":
        evaluate(args.model, run_faithfulness=not args.skip_faithfulness)


if __name__ == "__main__":
    main()