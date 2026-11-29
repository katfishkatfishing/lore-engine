# analyse messages returns cool stats 
import re
from collections import Counter
from google.genai import types
from database import get_collection, expand_author_filters, generate_with_fallback, _normalize_handle
from ai import SYSTEM_PROMPT, genai_client
import asyncio
import time
from preferences import get_member_preferences, format_preferences_block

DOSSIER_CACHE = {}


# common words ignored 
STOPWORDS = {
    "the", "and", "that", "have", "for", "not", "with", "you", "this", "but",
    "his", "from", "they", "say", "her", "she", "will", "one", "all", "would",
    "there", "their", "what", "out", "about", "who", "get", "which", "when",
    "make", "can", "like", "time", "just", "him", "know", "take", "people",
    "into", "year", "your", "good", "some", "could", "them", "see", "other",
    "than", "then", "now", "look", "only", "come", "its", "over", "think",
    "also", "back", "after", "use", "two", "how", "our", "work", "first",
    "well", "way", "even", "new", "want", "because", "any", "these", "give",
    "day", "most", "was", "are", "too", "don't", "dont", "im", "i'm", "its",
    "it's", "yeah", "yes", "nah", "lol", "lmao", "bro", "someone", "really",
    "going", "got", "did", "had", "has", "been", "were", "said", "why"
}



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

def compute_stats(target_aliases: list, user_id: str = None) -> dict:
    """calculates behavioural stats for a given user based on all solo and multi-author chunks"""
    collection = get_collection()

    expanded_names = expand_author_filters(target_aliases, collection)

    if user_id:
        where_clause = {
            "$or": [
                {"messager_id": str(user_id)},
                {"messager_name": {"$in": expanded_names}}
            ]
        }
    else:
        where_clause = {"messager_name": {"$in": expanded_names}}

    docs = []
    metas = []
    offset = 0
    batch_size = 5000
    while True:
        batch = collection.get(
            where=where_clause,
            limit=batch_size,
            offset=offset,
            include=["documents", "metadatas"]
        )
        batch_docs = batch.get("documents") or []
        batch_metas = batch.get("metadatas") or []
        if not batch_docs:
            break
        docs.extend(batch_docs)
        metas.extend(batch_metas)
        if len(batch_docs) < batch_size:
            break
        offset += batch_size

    if not docs:
        print(f"[debug] 0 ID={user_id}/ aliases={target_aliases} / expanded={len(expanded_names)}")
        return None

    user_lines = []
    word_counter = Counter()
    caps_counter = 0
    norm_aliases = [_normalize_handle(a) for a in target_aliases if a and len(_normalize_handle(a)) >= 4]

    for i in range(len(docs)):
        meta = metas[i] if i < len(metas) and metas[i] else {}
        
        if isinstance(meta, str):
            import json
            try:
                meta = json.loads(meta.replace("'", '"'))
            except:
                meta = {}

        author = meta.get("messager_name") or meta.get("authors") or "Unknown User"
        author_id = str(meta.get("messager_id", ""))
        is_archive_chunk = (meta.get("recorded_by") == "Historical Archive") or ("authors" in meta)

        id_match = bool(user_id and author_id == str(user_id))
        name_match = _speaker_matches(author, target_aliases, norm_aliases) or any(
            _speaker_matches(part, target_aliases, norm_aliases) for part in author.split(",")
        )
        if not id_match and not name_match:
            continue

        raw_doc = (docs[i] or "").strip()
        if not raw_doc:
            continue

        extracted_msgs = []
        if is_archive_chunk:
            for line in raw_doc.splitlines():
                if ": " in line:
                    speaker, text = line.split(": ", 1)
                    if _speaker_matches(speaker, target_aliases, norm_aliases):
                        text = text.strip()
                        if text:
                            extracted_msgs.append(text)
        else:
            extracted_msgs.append(raw_doc)

        for msg in extracted_msgs:
            user_lines.append(msg)

            # Caps lock detection
            alpha_chars = [char for char in msg if char.isalpha()]
            if len(alpha_chars) >= 6 and (sum(1 for char in alpha_chars if char.isupper()) / len(alpha_chars)) > 0.75: 
                caps_counter += 1

            # Word frequency
            words = re.findall(r"[a-zA-Z']{4,}", msg.lower())
            for word in words:
                if word not in STOPWORDS:
                    word_counter[word] += 1

    if not user_lines:
        return None

    avg_len = round(sum(len(line) for line in user_lines) / len(user_lines), 1)
    caps_pct = round((caps_counter / len(user_lines)) * 100, 1)

    return {
        "username": target_aliases,
        "total_lines_indexed": len(user_lines),
        "avg_line_length": avg_len,
        "caps_pct": f"{caps_pct}%",
        "accomplice": "The Voices", # placeholder for now
        "peak_hour": "Unknown", 
        "night_owl_pct": "Unknown",
        "top_words": [word for word, _ in word_counter.most_common(6)],
        "sample_logs": user_lines[-30:]
    }

async def generate_stats(aliases: list, primary_name: str, user_id: str = None) -> dict:

    if primary_name in DOSSIER_CACHE:
        return DOSSIER_CACHE[primary_name]

    print(f"\n[DEBUG] Fetching chromaDB for {primary_name}")
    db_start = time.time()

    stats = await asyncio.to_thread(compute_stats, aliases, user_id)

    db_end = time.time()
    print(f"[DEBUG] chromaDB fetch took: {db_end - db_start:.2f} seconds")

    if not stats:
        return{"error": f"No data found for user '{primary_name}'."}

    stats["username"] = primary_name

    prefs = await get_member_preferences(user_id, aliases, primary_name) if user_id else {}
    prefs_block = format_preferences_block(prefs, primary_name)

    sample_logs = stats.pop("sample_logs", [])
    samples_str = "\n\n---\n\n".join(sample_logs[:20])

    prompt = (
        f"Write a concise, two-paragraph psychological dossier on '{primary_name}' based on your observations.\n\n"
        f"[BEHAVIORAL METRICS]\n{prefs_block}"
        f"- Total Lines Analyzed: {stats.get('total_lines_indexed', 0)}\n"
        f"- ALL CAPS CRASHOUT Rate: {stats.get('caps_pct', '0%')}\n"
        f"- Most Overused Words: {', '.join(stats.get('top_words', []))}\n\n"
        f"[SAMPLE CONVERSATIONS WITNESSED]\n{samples_str}\n\n"
        f"Paragraph 1: Dissect their vocabulary and sentence structure with dry, clinical amusement.\n"
        f"Paragraph 2: Comment on their actual habits shown in the sample conversations and deliver a final verdict."
    )

    print(f"[DEBUG] Sending {len(prompt)} characters to gemini")
    ai_start = time.time()
    evaluation = None
    succeeded = False

    try:
        evaluation = await generate_with_fallback(
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
                temperature=0.45,
                max_output_tokens=1500
            ),
            timeout=12.0
        )
        succeeded = True
    except Exception as e:
        print(f"[DEBUG] Ai hard error: {str(e)}")
        evaluation = "Scam Altman stole all of google service wacao (Gemini temporarily unavailable)"

    ai_end = time.time()
    print(f"[DEBUG] AI took: {ai_end - ai_start:.2f} seconds")

    final_report = {
        "subject": primary_name,
        "metrics": stats,
        "evaluation": evaluation
    }
    if succeeded:
        DOSSIER_CACHE[primary_name] = final_report

    return final_report

async def generate_impersonation(aliases: list, primary_name: str, topic: str, user_id: str = None) -> str:
    print(f"\n[debug] /impersonate fetch chromadb for {primary_name} | aliases: {aliases}")
    stats = await asyncio.to_thread(compute_stats, aliases, user_id)

    if not stats or not stats.get("sample_logs"):
        print(f"[debug] impersonate fail no sample log found for {primary_name}")
        return f"❌ Not enuf chat history from {primary_name} to impersonate"

    sample_logs = stats["sample_logs"]
    print(f"[debug] impersonate found {len(sample_logs)} sample line {primary_name}")
    samples_str = "\n".join(sample_logs[:30])

    prefs = await get_member_preferences(user_id, aliases, primary_name) if user_id else {}
    prefs_block = format_preferences_block(prefs, primary_name)

    prompt =(
        f"Here are Discord messages sent by {primary_name}:\n\n"
        f"{samples_str}\n{prefs_block}\n"
        f"Give your take on '{topic} AS {primary_name}."
        f"Match their exact punctuatio, lowercase/uppercase habits, slang, and sentence length."
        f"Keep it to 1-3 sentences."
        f"Output ONLY the raw impersonation text, without any quotation marks or introductions."
        )

    try:
        result = await generate_with_fallback(
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=(
                    f"You ARE {primary_name} on Discord. Speak strictly in first person as them."
                    "Never break character, never refer to them in third person, and never mention chat logs or archives."
                    "Output ONLY the raw Discord message with no quotation marks."
                ),
                temperature=0.85,
                max_output_tokens=150
            ),
            timeout=12.0
        )
    except Exception as e:
        print(f"[debug] impersonate ai error: {e}")
        return f"❌ Ai error: {str(e)}"

    return result or "SCAM ALTMAN CHUGGING ALL THE SERVER AHHHHHHH"



async def generate_receipts(aliases: list, primary_name: str, claim: str, user_id: str = None) -> str:
    collection = get_collection()
    expanded_names = expand_author_filters(aliases, collection)

    prefs = await get_member_preferences(user_id, aliases, primary_name) if user_id else {}
    prefs_block = format_preferences_block(prefs, primary_name)

    search_prompt = (
        f"User claims: '{claim}'."
        f"Write a 3-5 word search query to find chat logs where they are DOING THE EXACT OPPOSITE."
        f"Output ONLY the seach words."
    )

    try:
        search_term = await generate_with_fallback(
            contents=search_prompt,
            config=types.GenerateContentConfig(
                temperature=0.3,
                max_output_tokens=20
            ),
            timeout=8.0
        )
    except Exception:
        search_term = claim

    def fetch_evidence():
        return collection.query(
            query_texts=[search_term],
            n_results=10,
            where={"messager_name": {"$in": expanded_names}},
            include=["documents"]
        )

    results = await asyncio.to_thread(fetch_evidence)

    if not results or not results.get("documents") or not results["documents"][0]:
        return f"Wow might be right"

    docs = results["documents"][0]
    evidence_str = "\n".join([f'- "{doc}"' for doc in docs])

    roast_prompt = (
        f"User '{primary_name}' made the bold claim: \"{claim}\".\n\n"
        f"{prefs_block}."
        f"Here is their actual chat history pulled from the server archive:\n{evidence_str}\n\n"
        f"Write a dry, brutal courtroom-style takedown (2-3 sentences) in your COI Amon voice. "
        f"You MUST directly quote one or two of their historical messages as 'receipts' to expose their hypocrisy. "
        f"Output only the final verdict."
    )

    try:
        return await generate_with_fallback(
            contents=roast_prompt,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
                temperature=0.6,
                max_output_tokens=250
            ),
            timeout=12.0
        )
    except Exception as e:
        return f"Ai error: {str(e)}"


async def generate_three_word_summary(aliases: list, primary_name: str, user_id: str = None) -> str:
    stats = await asyncio.to_thread(compute_stats, aliases, user_id)

    if not stats:
        return f"❌ Not enuf data on {primary_name} to summarize them."

    prefs = await get_member_preferences(user_id, aliases, primary_name) if user_id else {}
    prefs_block = format_preferences_block(prefs, primary_name)

    sample_logs = stats.get("sample_logs", [])
    sample_str = "\n".join(sample_logs[:20])

    prompt =(
        f"Summarize the Discord user '{primary_name}' in EXACTLY THREE WORDS based on their data.\n\n"
        f"[BEHAVIORAL METRICS]\n{prefs_block}"
        f"- ALL CAPS Rate: {stats.get('caps_pct', '0%')}\n"
        f"- Overused Words: {', '.join(stats.get('top_words', []))}\n\n"
        f"[SAMPLE MESSAGES]\n{sample_str}\n\n"
        f"Make it punchy, accurate, and drylu funny."
        f"Output ONLY the 3 words. No intro, no quotes, no explanation."
    )

    try:
        summary = await generate_with_fallback(
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=(
                    "You are a deadpan, sarcastic server historian."
                    "Respond with EXACTLY 3 words and nothing else."
                ),
                temperature=0.7,
                max_output_tokens=25
            ),
            timeout=10.0
        )
        return summary.strip().strip('"').strip("'")
    except Exception as e:
        print(f"[debug] /sum ai error {e}")
        return "❌ Try using Neon lmao perhaps."


async def generate_comparison(
    aliases1: list, name1: str, user_id1: str,
    aliases2: list, name2: str, user_id2: str,
) -> dict:

    stats1, stats2 = await asyncio.gather(
        asyncio.to_thread(compute_stats, aliases1, user_id1),
        asyncio.to_thread(compute_stats, aliases2, user_id2),
    )

    if not stats1:
        return {"error": f"Probably doesnt exist cause not enuf history from **{name1}**."}
    if not stats2:
        return {"error": f"Probably doesnt exist cause not enug history from **{name2}**."}

    prefs1, prefs2 = await asyncio.gather(
        get_member_preferences(user_id1, aliases1, name1),
        get_member_preferences(user_id2, aliases2, name2),
    )

    prefs_block1 = format_preferences_block(prefs1, name1),
    prefs_block2 = format_preferences_block(prefs2, name2),

    likes1 = {x.lower(): x for x in prefs1.get("likes", {})}
    likes2 = {x.lower(): x for x in prefs2.get("likes", [])}
    shared_likes = [likes1[k] for k in likes1.keys() & likes2.keys()]

    samples1 = "\n".join(stats1.get("sample_logs", [])[:12])
    samples2 = "\n".join(stats2.get("sample_logs", [])[:12])

    prompt:(
        f"Compare two Discord server members: '{name1}' vs '{name2}'.\n\n"
        f"[{name1} METRICS]\n"
        f"- Lines: {stats1['total_lines_indexed']} | Avg Length: {stats1['avg_line_length']} chars | ALL CAPS: {stats1['caps_pct']}\n"
        f"- Top Words: {', '.join(stats1['top_words'])}\n"
        f"{prefs_block1}"
        f"Sample Messages:\n{samples1}\n\n"
        f"[{name2} METRICS]\n"
        f"- Lines: {stats2[', '.join(stats2['top_words'])]}\n"
        f"- Top Words: {', '.join(stats2['top_words'])}\n"
        f"{prefs_block2}"
        f"Sample Messages:\n{samples2}\n\n"
        f"Output strictly in this format:\n"
        f"SCORE: <number 0-100>%\n"
        f"DYNAMIC: <3-5 word label for their duo, e.g. 'Two Shared Braincells'>\n"
        f"VERDICT: <2-3 dry, sarcastic sentences comparing their typing habits, rage rates, and overlapping or clashing interests.>"
        f"{prefs_block2}"
        f"Sample Messages:\n{samples2}\n\n"
        f"Output strictly in this format:\n"
        f"SCORE: <number 0-100>%\n"
        f"DYNAMIC: <3-5 word label for their duo, e.g. 'Two Shared Braincells'>\n"
        f"VERDICT: <2-3 dry, sarcastic sentences comparing their typing habits, rage rates, and overlapping or clashing interests.>"
    )

    try:
        analysis = await generate_with_fallback(
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
                temperature=0.6,
                max_output_token=300,
            ),
            timeout=12.0
        )
    except Exception as e:
        print(f"[debug] /compare error {e}")
        analysis = "Uh try paying better wifi perhaps?"

    return{
        "name1": name1,
        "name2": name2,
        "stats1": stats1,
        "stats2": stats2,
        "shared_likes": shared_likes,
        "analysis": analysis
    }