import os
import sys
from pathlib import Path
import chromadb
from chromadb.utils import embedding_functions

def merge_databases():
    base_dir = Path(__file__).resolve().parent.parent
    source_path = str(base_dir / "data" / "chromadb")
    dest_path = str(base_dir / "library_db")

    print(f"Source DB path: {source_path}")
    print(f"Destination DB path: {dest_path}")

    ef = embedding_functions.SentenceTransformerEmbeddingFunction(model_name="all-MiniLM-L6-v2")

    source_client = chromadb.PersistentClient(path=source_path)
    dest_client = chromadb.PersistentClient(path=dest_path)

    source_col = source_client.get_collection(name="buku_teks_sejarah", embedding_function=ef)
    dest_col = dest_client.get_or_create_collection(name="server_quotes", embedding_function=ef)

    total_source = source_col.count()
    initial_dest = dest_col.count()
    print(f"Source collection ('buku_teks_sejarah') count: {total_source}")
    print(f"Destination collection ('server_quotes') initial count: {initial_dest}")

    batch_size = 500
    migrated = 0

    for offset in range(0, total_source, batch_size):
        data = source_col.get(
            limit=batch_size,
            offset=offset,
            include=["documents", "metadatas", "embeddings"]
        )

        ids = data["ids"]
        docs = data["documents"]
        metas = data["metadatas"]
        embeddings = data.get("embeddings")

        if not ids:
            break

        cleaned_metas = []
        for orig_meta in metas:
            meta = dict(orig_meta or {})
            authors = meta.get("authors", "")
            if not meta.get("messager_name"):
                meta["messager_name"] = authors if authors else "Unknown"
            if not meta.get("recorded_by"):
                meta["recorded_by"] = "Historical Archive"
            if not meta.get("is_special"):
                meta["is_special"] = "False"
            if not meta.get("messager_id"):
                meta["messager_id"] = ""

            clean_item = {}
            for k, v in meta.items():
                if isinstance(v, (str, int, float, bool)):
                    clean_item[k] = v
                elif v is None:
                    clean_item[k] = ""
                else:
                    clean_item[k] = str(v)
            cleaned_metas.append(clean_item)

        dest_col.upsert(
            ids=ids,
            documents=docs,
            metadatas=cleaned_metas,
            embeddings=embeddings if embeddings is not None and len(embeddings) > 0 else None
        )

        migrated += len(ids)
        print(f"Progress: {migrated}/{total_source} chunks transferred ({migrated * 100 // total_source}%)...")

    final_dest = dest_col.count()
    print("=" * 50)
    print("Migration finished!")
    print(f"Final count in 'server_quotes' in {dest_path}: {final_dest}")
    print(f"Net new chunks added: {final_dest - initial_dest}")
    print("=" * 50)

if __name__ == "__main__":
    merge_databases()
