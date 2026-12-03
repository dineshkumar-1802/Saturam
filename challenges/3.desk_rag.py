import argparse
import os
import sys
from pathlib import Path
import chromadb
from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()

DB_DIR = "data/chroma_db"
COLLECTION_NAME = "meridian_policies"
POLICIES_DIR = Path("data/policies")

SYSTEM_PROMPT = (
    "You are Desk, the customer-operations assistant for Meridian Supply Co. "
    "Answer the user's question ONLY using the provided context chunks. "
    "Every factual claim MUST carry a citation matching the chunk ID, e.g. [returns_2026.md#0]. "
    "If the context does not contain the answer, reply with exactly: not in the documents"
)


def get_client() -> OpenAI:
    base_url = os.getenv("OPENAI_BASE_URL")
    api_key = os.getenv("OPENAI_API_KEY")
    if not base_url or not api_key:
        sys.exit("Error: Set OPENAI_BASE_URL and OPENAI_API_KEY in .env")
    return OpenAI(base_url=base_url, api_key=api_key, timeout=30.0)


def get_collection():
    client = chromadb.PersistentClient(path=DB_DIR)
    # Uses Chroma's built-in local embedding model (all-MiniLM-L6-v2)
    return client.get_or_create_collection(name=COLLECTION_NAME)


def chunk_text(text: str, chunk_size: int = 500, overlap: int = 50) -> list[str]:
    """Fixed-size word/token-approx chunking with overlap."""
    words = text.split()
    if not words:
        return []
    chunks = []
    step = max(1, chunk_size - overlap)
    for start in range(0, len(words), step):
        chunk = " ".join(words[start : start + chunk_size])
        chunks.append(chunk)
        if start + chunk_size >= len(words):
            break
    return chunks


def ingest(chunk_size: int, overlap: int):
    files = sorted(POLICIES_DIR.glob("*.md"))
    if not files:
        sys.exit(f"No markdown files found in {POLICIES_DIR}")

    collection = get_collection()
    ids, documents, metadatas = [], [], []

    for fpath in files:
        text = fpath.read_text(encoding="utf-8")
        chunks = chunk_text(text, chunk_size=chunk_size, overlap=overlap)
        for idx, chunk in enumerate(chunks):
            chunk_id = f"{fpath.name}#{idx}"
            ids.append(chunk_id)
            documents.append(chunk)
            metadatas.append({"source": fpath.name, "chunk_index": idx})

    # upsert guarantees re-running ingest never creates duplicates
    collection.upsert(ids=ids, documents=documents, metadatas=metadatas)
    print(f"Ingested {len(ids)} chunks from {len(files)} files. Total in DB: {collection.count()}")


def ask(question: str, model: str, top_k: int = 4, debug: bool = False):
    collection = get_collection()
    if collection.count() == 0:
        sys.exit("Vector DB is empty. Run 'python challenges/desk_rag.py ingest' first.")

    results = collection.query(query_texts=[question], n_results=top_k)
    ids = results["ids"][0]
    docs = results["documents"][0]
    distances = results["distances"][0]

    if debug:
        print("\n=== DEBUG: RETRIEVED CHUNKS ===")
        for cid, doc, dist in zip(ids, docs, distances):
            print(f"\n[{cid}] (distance: {dist:.4f})\n{doc}")
        print("===============================\n")

    context_blocks = [f"[{cid}]\n{doc}" for cid, doc in zip(ids, docs)]
    context_str = "\n\n---\n\n".join(context_blocks)

    prompt = f"Context:\n{context_str}\n\nQuestion: {question}"

    client = get_client()
    response = client.responses.create(
        model=model,
        instructions=SYSTEM_PROMPT,
        input=prompt,
    )
    print(response.output_text)


def main():
    parser = argparse.ArgumentParser(prog="desk-rag", description="Meridian Desk Naive RAG")
    subparsers = parser.add_subparsers(dest="command", required=True)

    ingest_p = subparsers.add_parser("ingest", help="Chunk and embed policies into ChromaDB")
    ingest_p.add_argument("--chunk-size", type=int, default=500, help="Approx tokens/words per chunk")
    ingest_p.add_argument("--overlap", type=int, default=50, help="Overlap between chunks")

    ask_p = subparsers.add_parser("ask", help="Ask a policy question with citations")
    ask_p.add_argument("question", type=str, help="Question to ask")
    ask_p.add_argument("--model", default=os.getenv("DESK_MODEL", "gpt-6.2-sol"))
    ask_p.add_argument("--top-k", type=int, default=4)
    ask_p.add_argument("--debug", action="store_true", help="Print retrieved chunks and distances")

    args = parser.parse_args()
    if args.command == "ingest":
        ingest(args.chunk_size, args.overlap)
    elif args.command == "ask":
        ask(args.question, args.model, args.top_k, args.debug)


if __name__ == "__main__":
    main()