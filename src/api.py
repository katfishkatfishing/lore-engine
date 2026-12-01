import sys
import os
sys.path.append(os.path.abspath(os.path.dirname(__file__)))

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import Optional
import random

from ai import ask
from database import search, get_collection
from features import get_trivia, get_guess_game, get_two_truths_one_lie, get_patch_notes, get_live_web_two_truths_one_lie, get_online_trivia
from assessment import generate_stats

app = FastAPI(
    title="Lore Engine API",
    description="Backend API for the Lore Engine",
    version="1.0.0",
)

#enable CORS for all origins (for development purposes)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

cached_stats = None #dict for caching so people dont have to wait for stats to generate every time

class AskRequest(BaseModel):
    question: str
    mode: Optional[str] = "auto" 
    top_k: Optional[int] = 5

@app.get("/api/quotes")
def get_quotes(limit: int = Query(20, ge=1, le=100)):
    """Returns quotes directly from the live ChromaDB archive."""
    collection = get_collection()
    total_count = collection.count()
    if total_count == 0:
        return []

    batch_size = min(limit, total_count)
    offset = random.randint(0, max(0, total_count - batch_size))

    results = collection.get(limit=batch_size, offset=offset, include=["documents", "metadatas"])
    
    if not results or not results.get("documents"):
        return []

    docs = results["documents"]
    metas = results["metadatas"]
    ids = results["ids"]
    
    combined = [{"id": ids[i], "text": docs[i], "metadata": metas[i]} for i in range(len(docs))]
    authors = []
    author = metas.get("messager_name") or metas.get("authors", "")
    for author in author.split(","):
        author = author.strip()
        if author:
            authors.append(author)

    channel = metas.get("channel", "general")
    timestamp = metas.get("start_time", "")

    # Combine all the information into a single dictionary for each quote
    combined = [{
        "id": ids[i],
        "text": docs[i],
        "authors": authors,
        "channel": channel,
        "timestamp": timestamp
    } for i in range(len(docs))]

    random.shuffle(combined)
    
    return combined[:limit]

@app.get("/api/members")
def list_members():
    """Returns a list of all unique usernames in the live database."""
    collection = get_collection()
    results = collection.get(limit=15000, include=["documents", "metadatas"])
    
    if not results or not results.get("metadatas"):
        return {"members": []}
        
    members = sorted(list(set(
        meta.get("messager_name") for meta in results["metadatas"] if meta and meta.get("messager_name")
    )))
    return {"members": members}

@app.get("/api/stats")
def get_stats():
    """Returns server stats, quotes, members, and msg counts."""
    collection = get_collection()
    global cached_stats

    if cached_stats is not None:
        return cached_stats

    total_chunks = collection.count()
    total_messages = 0
    authors = {}
    offset = 0
    batch_size = 5000 
    while True:
        results = collection.get(limit=batch_size, offset=offset, include=["metadatas"])
        if not results or not results.get("metadatas"):
            break
        for meta in results["metadatas"]:
            message_count = int(meta.get("message_count", 1))
            total_messages += message_count
            author = meta.get("messager_name", meta.get("author", ""))

            for name in author.split(","):
                name = name.strip()
                if name:
                    authors[name] = authors.get(name, 0) + 1
        offset += batch_size

    #sort authors by message count and take the top 10
    top_authors = {k: v for k, v in sorted(authors.items(), key=lambda item: item[1], reverse=True)[:10]}
    cached_stats = {
        "total_chunks": total_chunks,
        "total_messages": total_messages,
        "top_authors": top_authors,
        "current_time": os.subprocess.check_output("date").decode("utf-8").strip()
    }
    return cached_stats

@app.get("/api/game/guess")
def play_guess_game():
    """Returns a redacted convo where players guess who and what was said."""
    result = get_guess_game()
    if "error" in result:        raise HTTPException(status_code=404, detail=result["error"])
    return result

@app.get("/api/game/two_truths_one_lie")
def play_two_truths_one_lie(username: Optional[str] = Query(None, description="Optional user selection")):
    """Returns 2 real quotes and 1 fake ai generated quote for a member."""
    result = get_two_truths_one_lie(username)
    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])
    return result

@app.get("/api/patch-notes")
def server_patch_notes(days_window: int = Query(30, ge=7, le=365)):
    """Generates game style patch notes based on server activity."""
    result = get_patch_notes(days_window)
    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])
    return result

@app.get("/api/game/online-trivia")
def api_online_trivia(category: str = "any", difficulty: str = "medium"):
    return get_online_trivia(category=category, difficulty=difficulty)

@app.get("/api/game/live-web-two-truths-one-lie")
def api_live_web_two_truths_one_lie(topic: str = "weird world news or video game facts/news"):
    return get_live_web_two_truths_one_lie(topic=topic)

@app.get("/api/game/who-said-it")
def trivia_game():
    """Returns trivia game questions based on the live database."""
    result = get_trivia()
    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])
    return result