# Run this in the already-running Kaggle notebook session (add a new cell).
# It disables Nemotron in place, without restarting the Flask server or the
# ngrok tunnel. Concept search then returns retrieval results only.
import os
import time

os.environ["CONCEPT_USE_NEMOTRON"] = "0"

if hasattr(casefind, "_SEM_CACHE"):
    casefind._SEM_CACHE.clear()

if hasattr(casefind, "CONCEPT_USE_NEMOTRON"):
    # app.py already supports the flag.
    casefind.CONCEPT_USE_NEMOTRON = False
else:
    # Older app.py: clear the key so _concept_compute returns unfiltered
    # candidates, then replace the two routes so the feature stays enabled and
    # /api/semantic does not early-return when the key is empty.
    casefind.NVIDIA_API_KEY = ""

    def features_retrieval_only():
        return casefind.jsonify({"semantic": True, "mode": "retrieval", "model": None})

    def semantic_retrieval_only():
        t0 = time.time()
        q = casefind.request.args.get("q", "").strip()
        scope = casefind.request.args.get("scope", "text").strip().lower()
        court_type = casefind.request.args.get("court_type", "").strip()
        year_from = casefind.request.args.get("year_from", "").strip()
        year_to = casefind.request.args.get("year_to", "").strip()
        try:
            page = max(1, int(casefind.request.args.get("page", 1)))
        except ValueError:
            page = 1
        page_size = 20
        base = {"page": page, "page_size": page_size}
        if not q or not os.path.exists(casefind.DB_PATH):
            return casefind.jsonify({**base, "total": 0, "results": [], "ai_filtered": False})
        casefind.maybe_start_warmup()
        cache_key = (q.lower(), court_type, year_from, year_to)
        with casefind._sem_lock_for(cache_key):
            meta = casefind._SEM_CACHE.get(cache_key)
            now = time.time()
            if not meta or now - meta["ts"] >= casefind.CONCEPT_CACHE_TTL:
                conn = casefind.get_db()
                try:
                    kept, _ai_ok, _note = casefind._concept_compute(
                        conn, q, scope, court_type, year_from, year_to)
                except Exception as e:
                    import traceback
                    traceback.print_exc()
                    return casefind.jsonify({**base, "total": 0, "results": [],
                                             "ai_filtered": False,
                                             "note": f"Concept search error: {e}"}), 500
                finally:
                    conn.close()
                meta = {"ts": now, "kept": kept, "ai_ok": False, "note": None}
                casefind._SEM_CACHE[cache_key] = meta
                if len(casefind._SEM_CACHE) > 32:
                    for k in sorted(casefind._SEM_CACHE,
                                    key=lambda k: casefind._SEM_CACHE[k]["ts"])[:-16]:
                        casefind._SEM_CACHE.pop(k, None)
        kept = meta["kept"]
        start = (page - 1) * page_size
        return casefind.jsonify({
            "total": len(kept), "page": page, "page_size": page_size,
            "results": kept[start:start + page_size],
            "ai_filtered": False, "model": None, "mode": "retrieval", "note": None,
            "took_ms": int((time.time() - t0) * 1000),
        })

    casefind.app.view_functions["features"] = features_retrieval_only
    casefind.app.view_functions["semantic_search"] = semantic_retrieval_only

print("Nemotron disabled. Concept search now returns retrieval results only.")
