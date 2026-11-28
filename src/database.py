import os
import re
import json
import time
import asyncio
import threading
import chromadb
from pathlib import Path
from chromadb.utils import embedding_functions
from google import genai
from dotenv import load_dotenv

os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent
CHUNKS_FILE = BASE_DIR / "data" / "cleaned" / "organisedGoesHere.json"
CHROMA_DIR = BASE_DIR / "data" / "chromadb"
COLLECTION_NAME = "buku_teks_sejarah"
BATCH_SIZE = 85

# initialise 
api_key = os.getenv("GEMINI_API_KEY")
if not api_key:
    raise ValueError("GEMINI_API_KEY not found in environment variables. Please set it in .env file.")

genai_client = genai.Client(api_key=api_key)

FALLBACK_MODELS = ["gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-3.5-flash"]

async def generate_with_fallback(contents, config=None, timeout: float = 12.0) -> str:
    """Calls Gemini with automatic model fallback on 503/timeout errors."""
    last_err = None
    for model_name in FALLBACK_MODELS:
        try:
            response = await asyncio.wait_for(
                genai_client.aio.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=config
                ),
                timeout=timeout
            )
            if response and response.text:
                return response.text.strip()
        except asyncio.TimeoutError as e:
            print(f"[DEBUG] Model {model_name} timed out after {timeout}s")
            last_err = e
        except Exception as e:
            print(f"[DEBUG] Model {model_name} failed: {e}")
            last_err = e
    raise RuntimeError(f"All Gemini models failed: {last_err}")

_lock = threading.Lock()
_chroma_client = None
_embedding_fn = None
_collection = None
_all_messager_combos = set()
_known_names_cache = set()
_known_names_updated_at = 0.0

def get_collection():
    """Connects to the shared ChromaDB archive (singleton per process)."""
    global _chroma_client, _embedding_fn, _collection
    if _collection is not None:
        return _collection

    with _lock:
        if _collection is not None:
            return _collection

        _embedding_fn = embedding_functions.SentenceTransformerEmbeddingFunction(
            model_name="all-MiniLM-L6-v2"
        )

        chroma_host = os.getenv("CHROMA_HOST")
        chroma_port = int(os.getenv("CHROMA_PORT", "8001"))

        if chroma_host:
            last_err = None
            for attempt in range(15):
                try:
                    _chroma_client = chromadb.HttpClient(host=chroma_host, port=chroma_port)
                    _chroma_client.heartbeat()
                    break
                except Exception as e:
                    last_err = e
                    time.sleep(1)
            else:
                raise RuntimeError(f"Could not connect to Chroma server at {chroma_host}:{chroma_port}: {last_err}")
        else:
            db_path = str(BASE_DIR / "library_db")
            _chroma_client = chromadb.PersistentClient(path=db_path)

        _collection = _chroma_client.get_or_create_collection(
            name="server_quotes",
            embedding_function=_embedding_fn
        )
        return _collection

def _refresh_name_caches(collection) -> tuple[set[str], set[str]]:
    global _all_messager_combos, _known_names_cache, _known_names_updated_at
    now = time.time()
    if _all_messager_combos and (now - _known_names_updated_at) < 3600:
        return _all_messager_combos, _known_names_cache

    total = collection.count()
    combos = set()
    speakers = set()
    for off in range(0, total, 5000):
        meta_sample = collection.get(limit=5000, offset=off, include=["metadatas"])
        for m in (meta_sample.get("metadatas") or []):
            if isinstance(m, dict):
                val = m.get("messager_name") or m.get("authors")
                if val:
                    combos.add(val)
                    for part in val.split(","):
                        s = part.strip()
                        if s:
                            speakers.add(s)

    _all_messager_combos = combos
    _known_names_cache = speakers
    _known_names_updated_at = now
    return combos, speakers

def _normalize_handle(name: str) -> str:
    table = str.maketrans("30145", "eoias")
    return re.sub(r"[^a-z0-9]", "", name.lower().translate(table))

def expand_author_filters(aliases: list[str], collection=None) -> list[str]:
    """Expands user aliases to every exact messager_name string (including multi-author chunks)."""
    if collection is None:
        collection = get_collection()
    combos, _ = _refresh_name_caches(collection)

    clean_aliases = [a.strip() for a in aliases if a and a.strip()]
    matched = set(clean_aliases)

    norm_aliases = [_normalize_handle(a) for a in clean_aliases if len(_normalize_handle(a)) >= 4]

    for combo in combos:
        combo_lower = combo.lower()
        parts = [p.strip() for p in combo.split(",") if p.strip()]
        hit = False
        for alias in clean_aliases:
            al = alias.lower()
            if al == combo_lower or any(al == p.lower() for p in parts):
                hit = True
                break
            if len(al) >= 3 and any(al in p.lower() for p in parts):
                hit = True
                break
        if not hit and norm_aliases:
            for p in parts:
                np = _normalize_handle(p)
                if len(np) >= 4 and any(na == np or (len(na) >= 4 and na in np) for na in norm_aliases):
                    hit = True
                    break
        if hit:
            matched.add(combo)

    return list(matched)

def search(query: str, top_k: int = 20) -> list[dict]:
    """Searches the bot's live quote archive."""
    collection = get_collection()
    total_count = collection.count()
    
    if total_count == 0:
        return []

    query_lower = query.lower()

    _, speakers = _refresh_name_caches(collection)
    mentioned_speakers = [name for name in speakers if len(name) >= 3 and name.lower() in query_lower]
    matched_authors = expand_author_filters(mentioned_speakers, collection) if mentioned_speakers else []

    seen_ids = set()
    candidates = []


    def add_results(results):
        if not results or not results.get("documents") or not results["documents"][0]:
            return
        for i in range(len(results["documents"][0])):
            doc_id = results["ids"][0][i]
            if doc_id in seen_ids:
                continue
            seen_ids.add(doc_id)
            meta = results["metadatas"][0][i] or {}
            candidates.append({
                "id": results["ids"][0][i],
                "channel": meta.get("channel", "unknown"),
                "time": meta.get("start_time") or "Recent",
                "authors": meta.get("messager_name") or meta.get("authors", "Unknown User"), 
                "text": results["documents"][0][i],
            })
    limit = min(top_k, total_count)

    if matched_authors:
        author_results = collection.query(
            query_texts=[query],
            n_results=limit,
            where={"messager_name": {"$in": matched_authors}}
        )
        add_results(author_results)

    general_results = collection.query(
        query_texts=[query],
        n_results=limit,
    )
    add_results(general_results)
    
    return candidates[:top_k]

def load_chunks() -> list[dict]:
    """Loads the cleaned lore chunks from the JSON file."""
    if not CHUNKS_FILE.exists():
        print(f"Error: {CHUNKS_FILE} not found. Run cleanData.py first.")
        return []

    with open(CHUNKS_FILE, "r", encoding="utf-8") as f:
        chunks = json.load(f)

    return chunks

if __name__ == "__main__":

    from ai import ask
    
    collection = get_collection()
    print(f"Connected to library_db! Found {collection.count()} saved quotes.")
    
    print("\n--- Sample Search ---")
    while True:
        q = input("\n Ask a question (or type 'q' to quit): ").strip()
        if not q or q.lower() == 'q':
            break
        print("\nSearching for relevant chat logs...")
        answer = ask(q)
        print("\n" + "=" * 60)
        print(answer['answer'])
        print("=" * 60)
