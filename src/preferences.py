import asyncio
import json
import sqlite3
from pathlib import Path
from google.genai import types
from database import (get_collection, genai_client, expand_author_filters, generate_with_fallback, _normalize_handle)

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR / "vote.db"
REFRESH_THRESHOLD = 50

def _get_conn():
    conn= sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS member_preferences (
            user_id TEXT PRIMARY KEY,
            username TEXT,
            likes_json TEXT DEFAULT '[]',
            dislikes_json TEXT DEFAULT '[]',
            msg_count INTEGER DEFAULT 0
        )
    """)
    conn.commit()
    return conn

def _speaker_matches(speaker: str, target_aliases: list[str], norm_aliases: list[str]) -> bool:
    sl = speaker.lower().strip()
    if not sl:
        return False
    for alias in target_aliases:
        al = alias.lower().strip()
        if not al:
            continue
        if al == sl or (len(al) >= 3 and al in sl):
            return True
    if norm_aliases:
        ns = _normalize_handle(speaker)
        if len(ns) >= 4 and any(na == ns or (len(na) >= 4 and na in ns) for na in norm_aliases):
            return True
    return False

def _extract_member_lines(docs: list, metas: list, target_aliases: list[str], user_id: str = None) -> list[str]:
    norm_aliases = [_normalize_handle(a) for a in target_aliases if a and len(_normalize_handle(a)) >= 4]
    lines = []

    for i, raw_doc in enumerate(docs):
        if not raw_doc or not raw_doc.strip():
            continue
        meta = metas[i] if i < len(metas) and metas[i] else {}
        if isinstance(meta, str):
            try:
                meta = json.loads(meta.replace("'", '"'))
            except Exception:
                meta = {}

        author = meta.get("messager_name") or meta.get("authors") or ""
        author_id = str(meta.get("messager_id", ""))
        is_archive_chunk = (meta.get("recorded_by") == "Historical Archive") or ("authors" in meta)

        id_match = bool(user_id and author_id == str(user_id))
        name_match = _speaker_matches(author, target_aliases, norm_aliases) or any(
            _speaker_matches(part, target_aliases, norm_aliases) for part in author.split(",")
        )
        if not id_match and not name_match:
            continue

        if is_archive_chunk:
            for line in raw_doc.splitlines():
                if ":" in line:
                    speaker, text = line.split(":", 1)
                    if _speaker_matches(speaker, target_aliases, norm_aliases):
                        clean = text.strip()
                        if clean:
                            lines.append(clean)
        else:
            lines.append(raw_doc.strip())

    return lines        

def _fetch_user_messages(aliases: list[str], user_id: str = None) -> tuple[int, list[str]]:
    collection = get_collection()
    expanded_names = expand_author_filters(aliases, collection)

    if user_id:
        where_clause = {
            "$or":[
                {"messager_id": str(user_id)},
                {"messager_name": {"$in": expanded_names}}
            ]
        } 
    else:
        where_clause = {"messager_name": {"$in": expanded_names}}

    all_docs, all_metas = [], []
    offset, batch_size = 0, 5000
    while True:
        batch = collection.get(
            where = where_clause,
            limit = batch_size,
            offset = offset,
            include = ["documents", "metadatas"],
        )
        b_docs = batch.get("documents") or []
        b_metas = batch.get("metadatas") or []
        if not b_docs:
            break
        all_docs.extend(b_docs)
        all_metas.extend(b_metas)
        if len(b_docs) < batch_size:
            break
        offset += batch_size

    member_lines = _extract_member_lines(all_docs, all_metas, aliases, user_id)
    total = len(member_lines)
    if total == 0:
        return 0, []

    #pull heavy first
    sample = []
    seen = set()
    try:
        sem = collection.query(
            query_texts=["I love like enjoy favorite game food hobby anime music hate dislike"],
            n_results= min(40, len(all_docs)),
            where = where_clause,
            include= ["documents", "metadatas"],
        )
        sem_docs = (sem.get("documents") or [[]])[0]
        sem_metas = (sem.get("metadatas") or [[]])[0]
        for line in _extract_member_lines(sem_docs, sem_metas, aliases, user_id):
            if line not in seen:
                seen.add(line)
                sample.append(line)
    except Exception as e:
        print(f"[debug] preference semantic query fk: {e}")

    for line in reversed(member_lines):
        if len(sample) >= 80:
            break
        if line not in seen:
            seen.add(line)
            sample.append(line)

    return total, sample

async def get_member_preferences(user_id: str, aliases: list[str], display_name: str, force_refresh: bool = False,) -> dict:
    #return cached
    with _get_conn() as conn:
        row = conn.execute(
            "SELECT likes_json, dislikes_json, msg_count FROM member_preferences WHERE user_id = ?",
            (str(user_id),),
        ).fetchone()

    total_msgs, messages = await asyncio.to_thread(_fetch_user_messages, aliases, user_id)

    if total_msgs < 5:
        return {"likes": [], "dislikes": []}

    if row and not force_refresh and (total_msgs - row[2]) < REFRESH_THRESHOLD:
        return {
            "likes": json.loads(row[0]),
            "dislikes": json.loads(row[1]),
        }

    messages_block = "\n".join(f"- {m}" for m in messages)
    prompt = (
        f"Analyze these Discord messages sent by {display_name}:\n\n"
        f"{messages_block}\n\n"
        "Extract concrete things they clearly LIKE (games, food, hobbies, shows, topics, habits) "
        "and things they clearly DISLIKE, based ONLY on these messages. "
        "Keep each item short (1-4 words, max 8 items per list). "
        'Return ONLY raw JSON with keys "likes" and "dislikes" as arrays of strings.'
    )

    try:
        raw = await generate_with_fallback(
            contents=prompt,
            config=types.GenerateContentConfig(
                temperature=0.2,
                max_output_tokens=250,
            ),
            timeout=10.0,
        )
        if raw.startswith("```"):
            raw = raw.strip("`").replace("json", "", 1).strip()
        data = json.loads(raw)
        likes = [str(x).strip() for x in data.get("likes", []) if str(x).strip()][:8]
        dislikes = [str(x).strip() for x in data.get("dislikes", []) if str(x).strip()][:8]
    except Exception as e:
        print(f"[debug] preference extraction fail for {display_name}: {e}")
        if row:
            return {"likes": json.loads(row[0]), "dislikes": json.loads(row[1])}
        return {"likes": [], "dislikes": []}

    with _get_conn() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO member_preferences (user_id, username, likes_json, dislikes_json, msg_count)
            VALUES (?, ?, ?, ?, ?)
            """,
            (str(user_id), display_name, json.dumps(likes), json.dumps(dislikes), total_msgs),
        )

    return {"likes": likes, "dislikes": dislikes}


def format_preferences_block(prefs: dict, display_name: str) -> str:
    likes = prefs.get("likes") or []
    dislikes = prefs.get("dislikes") or []
    if not likes and not dislikes:
        return ""

    parts = []
    if likes:
        parts.append(f"Likes: {', '.join(likes)}")
    if dislikes:
        parts.append(f"Dislikes: {', '.join(dislikes)}")
    return f"\n[INFERED PREFERENCES OF {display_name} FROM CHAT HISTORY]\n" + " | ".join(parts) + "\n"


def  get_all_cached_preferences_block() -> str:
    with _get_conn() as conn:
        rows = conn.execute(
            "SELECT username, likes_json, dislikes_json FROM member_preferences ORDER BY username"
        ).fetchall()

    lines = []
    for username, likes_json, dislikes_json in rows:
        likes = json.loads(likes_json or "[]")
        dislikes = json.loads(dislikes_json or "[]")
        if not likes and not dislikes:
            continue
        entry = f"- {username}:"
        if likes:
            entry += f" likes {', '.join(likes)}"
        if dislikes:
            entry += f" | dislikes {', '.join(dislikes)}"
        lines.append(entry)

    if not lines:
        return ""
    return "\n[KNOWN SERVER MEMBER PREFERENCES]\n" + "\n".join(lines) + "\n"