import os
import sys
import time
import threading
import sqlite3
import json
import re
import subprocess
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from flask import Flask, request, jsonify, send_from_directory

app = Flask(__name__, static_folder="dist")

# ngrok Auth Token (override via NGROK_AUTH_TOKEN environment variable)
NGROK_AUTH_TOKEN = os.environ.get("NGROK_AUTH_TOKEN", "3KFi44ps2pXYBx4QavTJzyypC7q_rzRMppJXteo4SVz2ob3L")

# Concept search = broad retrieval candidate harvest (phrase / AND / OR / title
# passes). Nemotron reranking is optional and disabled by default: the endpoint
# returns the retrieval results without any LLM filtering or extra latency.
CONCEPT_USE_NEMOTRON = os.environ.get("CONCEPT_USE_NEMOTRON", "0").strip().lower() in (
    "1", "true", "yes", "on")

# NVIDIA Nemotron concept-search reranking (only used when CONCEPT_USE_NEMOTRON
# is enabled). NOTE: treat this key as a secret - prefer setting NVIDIA_API_KEY
# in the environment (e.g. Kaggle Secrets) and rotating it periodically.
NVIDIA_API_KEY = os.environ.get("NVIDIA_API_KEY", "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")
NVIDIA_BASE_URL = os.environ.get("NVIDIA_BASE_URL", "https://integrate.api.nvidia.com/v1")
NEMOTRON_MODEL = os.environ.get("NEMOTRON_MODEL", "nvidia/nemotron-3.5-super-vl-120b-a12b")
CONCEPT_MAX_CANDIDATES = int(os.environ.get("CONCEPT_MAX_CANDIDATES", "90"))
CONCEPT_BATCH_SIZE = int(os.environ.get("CONCEPT_BATCH_SIZE", "15"))
CONCEPT_MAX_WORKERS = int(os.environ.get("CONCEPT_MAX_WORKERS", "4"))
CONCEPT_CACHE_TTL = int(os.environ.get("CONCEPT_CACHE_TTL", "900"))  # seconds

# Path to SQLite database (checks ~/cases.db first, then ./cases.db)
default_db = os.path.expanduser("~/cases.db") if os.path.exists(os.path.expanduser("~/cases.db")) else "cases.db"
DB_PATH = os.environ.get("DB_PATH", default_db)

def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=60)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=60000")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA cache_size=-131072")
        # mmap disabled: on network filesystems (e.g. Lightning's teamspace)
        # file-backed mmap page faults can stall or hang the requesting
        # thread. Plain buffered reads are reliable there.
        conn.execute("PRAGMA mmap_size=0")
    except Exception:
        pass
    conn.row_factory = sqlite3.Row
    return conn

def map_court_type(court_str):
    court_lower = (court_str or "").lower()
    if court_lower == "scotus":
        return "SCOTUS"
    if any(c in court_lower for c in ["ca1", "ca2", "ca3", "ca4", "ca5", "ca6", "ca7", "ca8", "ca9", "ca10", "ca11", "cadc", "cafc", "appeals"]):
        return "F"
    elif "bankr" in court_lower or "bap" in court_lower or (len(court_lower) >= 3 and court_lower.endswith("b")):
        return "FB"
    elif any(c in court_lower for c in ["claim", "trade", "tax", "fs"]):
        return "FS"
    return "FD"

def build_fts_query(words, column=None):
    """Build an FTS5 MATCH expression; filter single-letter connectors,
    stopwords and duplicate words (each repeated term re-decodes its doclist)."""
    stop = {"v", "vs", "versus", "in", "re", "and", "the", "of", "et", "al"}
    meaningful = [w for w in words if w.lower() not in stop and len(w) > 1] or words
    seen = set()
    deduped = []
    for w in meaningful:
        lw = w.lower()
        if lw not in seen:
            seen.add(lw)
            deduped.append(w)
    safe = [w.replace('"', " ").strip() for w in deduped if w.strip()]
    if not safe:
        return None
    if column:
        return " AND ".join(f'{column}:"{w}"' for w in safe)
    return " AND ".join(f'"{w}"' for w in safe)

def format_citations(raw_citations):
    if not raw_citations:
        return []
    if isinstance(raw_citations, list):
        return [c for c in (_cite_str(c) for c in raw_citations) if c]
    try:
        parsed = json.loads(raw_citations)
        if isinstance(parsed, list):
            return [c for c in (_cite_str(c) for c in parsed) if c]
    except Exception:
        pass
    return [c.strip() for c in str(raw_citations).split(",") if c.strip()]

def _cite_str(c):
    """CourtListener stores citations as JSON objects like {"cite": "384 U.S. 436"}."""
    if isinstance(c, dict):
        return str(c.get("cite") or "").strip()
    return str(c).strip()

# Cached DB facts so per-request searches don't repeat metadata scans
_FB_CHECK = {"checked_at": 0.0, "has": True}
_BROWSE_TOTAL = {"ts": 0.0, "value": None}
_warned_no_fts = False

def db_has_bankruptcy(conn, ctype_col):
    """True if bankruptcy (FB) rows exist; long TTL (read-only app - the
    value cannot change while the process runs).

    Prefers the court-type distribution that _load_court_counts already
    computes (warmed at startup and by the maintenance thread), so the usual
    path costs nothing. The fallback probe is a single index seek - never
    the expression-wrapped scan, which reads the whole covering index and
    is seconds-to-minutes cold on multi-million-case databases."""
    now = time.time()
    if now - _FB_CHECK["checked_at"] > 21600:
        if _COURTS_CACHE.get("has_fb") is not None and now - _COURTS_CACHE["ts"] < 21600:
            _FB_CHECK["has"] = _COURTS_CACHE["has_fb"]
        else:
            try:
                row = conn.execute(
                    f"SELECT 1 FROM cases WHERE {ctype_col} = 'FB' LIMIT 1"
                ).fetchone()
                _FB_CHECK["has"] = row is not None
            except Exception:
                _FB_CHECK["has"] = True
        _FB_CHECK["checked_at"] = now
    return _FB_CHECK["has"]

# ---------------- API ENDPOINTS ----------------


@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, ngrok-skip-browser-warning"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return response

@app.route("/api/features")
def features():
    # Concept retrieval is always available. Nemotron reranking is opt-in and
    # only advertised when both the flag and an API key are configured.
    nemotron = CONCEPT_USE_NEMOTRON and bool(NVIDIA_API_KEY)
    return jsonify({
        "semantic": True,
        "mode": "nemotron" if nemotron else "retrieval",
        "model": NEMOTRON_MODEL if nemotron else None,
    })

@app.route("/api/courts")
def get_courts():
    if not os.path.exists(DB_PATH):
        return jsonify([{**d, "count": 0} for d in [
            {"value": "SCOTUS", "label": "Supreme Court"},
            {"value": "F", "label": "Appeals Courts"},
            {"value": "FD", "label": "District Courts"},
            {"value": "FS", "label": "Special Jurisdiction"},
        ]])
    maybe_start_warmup()
    conn = get_db()
    try:
        # Bankruptcy (FB) intentionally excluded
        return jsonify(_load_court_counts(conn))
    finally:
        conn.close()

def warn_no_fts():
    global _warned_no_fts
    if not _warned_no_fts:
        _warned_no_fts = True
        print("[search] WARNING: cases_fts index missing or empty - opinion-text search is "
              "disabled (a LIKE scan over the text column would take minutes). Rebuild the "
              "index with: python ingest_cases.py --build-fts", flush=True)

def python_snippet(text, words, max_words=24):
    """First-match-centered word window over the opinion text. Done in Python
    on the (at most 20) page rows: the FTS5 snippet() JOIN could end up
    iterating a huge MATCH set, which is slow on multi-million-case DBs."""
    if not text or not words:
        return None
    toks = text.split()
    if not toks:
        return None
    stripped = [t.strip('.,;:()[]{}"\'?!*#%&$') for t in toks]
    hit = next((i for i, t in enumerate(stripped) if t.lower() in words), None)
    if hit is None:
        hit = next((i for i, t in enumerate(toks)
                    if any(w in t.lower() for w in words)), None)
    if hit is None:
        s = " ".join(toks[:max_words])
        return s + (" …" if len(toks) > max_words else "")
    start = max(0, hit - 8)
    end = min(len(toks), start + max_words)
    s = " ".join(toks[start:end])
    if start > 0:
        s = "… " + s
    if end < len(toks):
        s += " …"
    return s

_COURTS_CACHE = {"ts": 0.0, "data": None, "has_fb": None}
_BROWSE_FILTERED = {}
_NAMES_FTS = {"ok": False}
_CANONICAL = {"ok": None}
_WARM = {"done": False}
_WARM_LOCK = threading.Lock()

def _load_court_counts(conn, force=False):
    """Per-court-type counts via index-friendly queries. Long TTL: the app is
    read-only, so these values cannot change while it runs - they only change
    across restarts (which re-warm them)."""
    if not force and _COURTS_CACHE["data"] is not None and time.time() - _COURTS_CACHE["ts"] < 21600:
        return _COURTS_CACHE["data"]
    court_defs = [
        {"value": "SCOTUS", "label": "Supreme Court"},
        {"value": "F", "label": "Appeals Courts"},
        {"value": "FD", "label": "District Courts"},
        {"value": "FS", "label": "Special Jurisdiction"},
    ]
    cols = [col[1] for col in conn.execute("PRAGMA table_info(cases)").fetchall()]
    court_col = "court" if "court" in cols else "court_id"

    court_counts = {"SCOTUS": 0, "F": 0, "FD": 0, "FS": 0}
    has_fb = False
    if "court_type" in cols:
        # ingest stores canonical uppercase court_type / lowercase court ids,
        # so plain GROUP BY rides the covering idx_cases_court_type.
        rows = conn.execute(
            "SELECT court_type as ctype, COUNT(*) as cnt FROM cases GROUP BY court_type"
        ).fetchall()
        base = {(r["ctype"] or "").upper(): r["cnt"] for r in rows}
        has_fb = base.get("FB", 0) > 0
        scotus_legacy = 0
        if base.get("F"):
            # Legacy DBs stored SCOTUS under court_type 'F'
            scotus_legacy = conn.execute(
                "SELECT COUNT(*) as c FROM cases WHERE court = 'scotus' AND court_type = 'F'"
            ).fetchone()["c"]
        court_counts["SCOTUS"] = base.get("SCOTUS", 0) + scotus_legacy
        court_counts["F"] = max(0, base.get("F", 0) - scotus_legacy)
        court_counts["FD"] = base.get("FD", 0)
        court_counts["FS"] = base.get("FS", 0)

        # Fallback for databases where district courts were stored under 'F'
        if court_counts["FD"] == 0 and court_counts["F"] > 0:
            appellate_list = "','".join(["ca1", "ca2", "ca3", "ca4", "ca5", "ca6", "ca7", "ca8", "ca9", "ca10", "ca11", "cadc", "cafc"])
            special_list = "'ccpa', 'cusx', 'cit', 'cofc', 'armfor', 'cavc', 'tax'"
            actual_appeals = conn.execute(f"SELECT COUNT(*) as c FROM cases WHERE {court_col} IN ('{appellate_list}')").fetchone()["c"]
            actual_scotus = conn.execute(f"SELECT COUNT(*) as c FROM cases WHERE {court_col} = 'scotus'").fetchone()["c"]
            actual_special = conn.execute(f"SELECT COUNT(*) as c FROM cases WHERE {court_col} IN ({special_list})").fetchone()["c"]
            total_cases = conn.execute("SELECT COUNT(*) as c FROM cases").fetchone()["c"]

            court_counts["SCOTUS"] = actual_scotus
            court_counts["F"] = actual_appeals
            court_counts["FS"] = actual_special
            court_counts["FD"] = max(0, total_cases - (actual_scotus + actual_appeals + actual_special))
    else:
        rows = conn.execute(f"SELECT {court_col} as court, COUNT(*) as cnt FROM cases GROUP BY {court_col}").fetchall()
        for r in rows:
            t = map_court_type(r["court"])
            if t == "FB":
                has_fb = True
            elif t in court_counts:
                court_counts[t] += r["cnt"]

    data = [{**d, "count": court_counts[d["value"]]} for d in court_defs]
    _COURTS_CACHE["data"] = data
    _COURTS_CACHE["has_fb"] = has_fb
    _COURTS_CACHE["ts"] = time.time()
    return data

def _names_fts_ready(conn):
    """True when the small (id, name, citations) FTS index exists and covers
    every case. Called only from the startup/maintenance refresh - never
    inline in requests - and cached in _NAMES_FTS."""
    try:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cases_names_fts'"
        ).fetchone():
            return False
        n_idx = conn.execute("SELECT COUNT(*) FROM cases_names_fts_docsize").fetchone()[0]
        n_cases = _BROWSE_TOTAL["value"] or conn.execute(
            "SELECT COUNT(*) FROM cases").fetchone()[0]
        return n_cases > 0 and n_idx == n_cases
    except Exception:
        return False

def _check_canonical(conn):
    """True when court_type values match the canonical ingest mapping: no
    SCOTUS rows hidden under another type, and the F/SCOTUS slices contain
    exactly the appeals + SCOTUS courts. Court ids may use the canonical
    short form (ca9) or a prefixed docketx form (fed-appellate-ca9); both are
    accepted so filters can use plain court_type equality. When canonical,
    court filters are single-column seeks (instant via the composite
    court_type/date index); otherwise the tolerant OR forms are kept. A false
    negative only keeps the slow-but-correct path, so failure here is safe."""
    try:
        if conn.execute(
            "SELECT 1 FROM cases WHERE court = 'scotus' AND COALESCE(court_type, '') <> 'SCOTUS' LIMIT 1"
        ).fetchone():
            return False
        appellate = "','".join(["scotus", "ca1", "ca2", "ca3", "ca4", "ca5", "ca6", "ca7",
                                "ca8", "ca9", "ca10", "ca11", "cadc", "cafc"])
        appellate_court = (
            f"court IN ('{appellate}') OR court = 'us-scotus' "
            "OR court LIKE 'fed-appellate-%'"
        )
        n_type = conn.execute(
            "SELECT COUNT(*) FROM cases WHERE court_type IN ('F', 'SCOTUS')").fetchone()[0]
        n_court = conn.execute(
            f"SELECT COUNT(*) FROM cases WHERE {appellate_court}").fetchone()[0]
        if n_type != n_court:
            return False
        # Every F/SCOTUS row must point at an appellate/SCOTUS court id, which
        # catches databases that stored district cases under court_type 'F'.
        bad_row = conn.execute(
            "SELECT 1 FROM cases WHERE court_type IN ('F', 'SCOTUS') "
            f"AND NOT ({appellate_court}) LIMIT 1"
        ).fetchone()
        return bad_row is None
    except Exception:
        return False

def _refresh_totals_and_names(conn):
    """The search-critical cache refresh: browse total, name-index routing
    flag, canonical-court check and bankruptcy flag. Small index counts -
    cheap even on huge databases. Everything else (court counts) is warmed
    in the background."""
    _BROWSE_TOTAL["value"] = conn.execute(
        "SELECT COUNT(*) AS total FROM cases").fetchone()["total"]
    _BROWSE_TOTAL["ts"] = time.time()
    _NAMES_FTS["ok"] = _names_fts_ready(conn)
    _CANONICAL["ok"] = _check_canonical(conn)
    try:
        db_has_bankruptcy(conn, "court_type")
    except Exception:
        pass

def _run_warmup():
    """Background bootstrap for the caches not warmed synchronously at
    startup: court counts (court dropdown), and the name-index flag if
    startup could not verify it. Retries with backoff; once warm, the thread
    exits - the app is read-only, so cached values cannot change while it
    runs, and there is nothing to refresh.

    The app NEVER writes to the database: index builds and ANALYZE are long
    write transactions, and on network filesystems (Lightning's teamspace)
    a long writer wedges every concurrent reader. Indexes belong to:
    python ingest_cases.py --ensure-indexes (run with the app stopped)."""
    tries = names_tries = canon_tries = 0
    while True:
        need_courts = _COURTS_CACHE["data"] is None
        need_names = (not _NAMES_FTS["ok"]) and names_tries < 5
        need_canon = (_CANONICAL["ok"] is None) and canon_tries < 5
        if not need_courts and not need_names and not need_canon:
            if not _NAMES_FTS["ok"]:
                print("[warmup] note: name/citation index not present or incomplete - "
                      "title searches use the main index until it is built "
                      "(python ingest_cases.py --build-fts) and the app restarts.", flush=True)
            print("[warmup] all caches warm.", flush=True)
            return
        try:
            conn = get_db()
            try:
                if need_courts:
                    _load_court_counts(conn)
                if need_names or need_canon:
                    names_tries += 1 if need_names else 0
                    canon_tries += 1 if need_canon else 0
                    _refresh_totals_and_names(conn)
            finally:
                conn.close()
        except Exception as e:
            print(f"[warmup] deferred: {e}", flush=True)
        tries += 1
        time.sleep(min(600, 30 * tries))

def maybe_start_warmup():
    with _WARM_LOCK:
        if _WARM["done"]:
            return
        _WARM["done"] = True
    threading.Thread(target=_run_warmup, daemon=True).start()

@app.route("/api/search")
def search():
    if not os.path.exists(DB_PATH):
        return jsonify({"total": 0, "page": 1, "page_size": 20, "results": []})

    maybe_start_warmup()

    q = request.args.get("q", "").strip()
    scope = request.args.get("scope", "title").strip().lower()
    if scope not in ("title", "text", "both"):
        scope = "title"
    court_type = request.args.get("court_type", "").strip()
    year_from = request.args.get("year_from", "").strip()
    year_to = request.args.get("year_to", "").strip()
    try:
        page = int(request.args.get("page", 1))
    except ValueError:
        page = 1
    page = max(1, page)
    page_size = 20
    offset = (page - 1) * page_size
    fetch_n = offset + page_size

    conn = get_db()
    try:
        cols = [col[1] for col in conn.execute("PRAGMA table_info(cases)").fetchall()]
        name_col = "name" if "name" in cols else ("case_name" if "case_name" in cols else cols[1])
        full_name_col = "case_name_full" if "case_name_full" in cols else None
        date_col = "date" if "date" in cols else ("date_filed" if "date_filed" in cols else "date")
        text_col = "text" if "text" in cols else ("plain_text" if "plain_text" in cols else "content")
        court_col = "court" if "court" in cols else "court_id"
        cite_col = "citations" if "citations" in cols else None
        cite_cnt_col = "citation_count" if "citation_count" in cols else None
        ctype_col = "court_type" if "court_type" in cols else None

        # Detect FTS5 index and verify it contains rows
        has_fts = False
        fts_cols = []
        try:
            fts_row = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='cases_fts'").fetchone()
            if fts_row:
                fts_cols = [r[1] for r in conn.execute("PRAGMA table_info(cases_fts)").fetchall()]
                # Verify that cases_fts has index data by testing a probe query
                probe = conn.execute("SELECT 1 FROM cases_fts LIMIT 1").fetchone()
                has_fts = bool(fts_cols) and (probe is not None)
        except Exception:
            has_fts = False

        fts_has_name = "name" in fts_cols
        fts_has_text = "text" in fts_cols
        fts_has_cite = "citations" in fts_cols

        # Date index (created by ingest_cases.py). Forcing it for LIMIT-ed page
        # queries makes SQLite walk the index in reverse and stop as soon as
        # the page is filled, instead of probing the main table once per FTS
        # match and sorting the entire match set.
        date_idx = None
        ctype_date_idx = None
        try:
            idx_names = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='cases'").fetchall()}
            for cand in (f"idx_cases_{date_col}", "idx_cases_date", "idx_cases_date_filed"):
                if cand in idx_names:
                    date_idx = cand
                    break
            if "idx_cases_ctype_date" in idx_names:
                ctype_date_idx = "idx_cases_ctype_date"
        except Exception:
            date_idx = None
        idx_hint = f"INDEXED BY {date_idx}" if date_idx else ""

        select_cols = [f"id, {name_col} as case_name, {court_col} as court, {date_col} as date_filed"]
        if ctype_col:
            select_cols.append(f"{ctype_col} as court_type")
        if cite_col:
            select_cols.append(f"{cite_col} as citations")
        if cite_cnt_col:
            select_cols.append(f"{cite_cnt_col} as citation_count")
        select_sql = ", ".join(select_cols)

        def row_filter_conds():
            conds = []
            c_params = []
            pure_court = None   # single canonical court_type value, or None
            court_filter = [c.strip().upper() for c in court_type.split(",") if c.strip()]
            if court_filter:
                or_parts = []
                if ctype_col and _CANONICAL["ok"]:
                    # Canonical court_type values: a plain equality seek rides
                    # the composite (court_type, date_filed) index directly.
                    # The tolerant OR forms below only help legacy/mislabeled
                    # databases - and cost orders of magnitude more.
                    for ct in court_filter:
                        or_parts.append(f"{ctype_col} = ?")
                        c_params.append(ct)
                    if len(court_filter) == 1:
                        pure_court = court_filter[0]
                elif ctype_col:
                    # ingest stores canonical values (uppercase court_type,
                    # lowercase court ids), so plain equality lets SQLite use
                    # idx_cases_court_type / idx_cases_court as covering seeks
                    # instead of scanning every leaf page.
                    appellate_tuple = "','".join(["ca1", "ca2", "ca3", "ca4", "ca5", "ca6", "ca7", "ca8", "ca9", "ca10", "ca11", "cadc", "cafc"])
                    special_tuple = "'ccpa', 'cusx', 'cit', 'cofc', 'armfor', 'cavc', 'tax'"
                    for ct in court_filter:
                        if ct == "SCOTUS":
                            or_parts.append(f"({ctype_col} = 'SCOTUS' OR {court_col} = 'scotus')")
                        elif ct == "F":
                            or_parts.append(f"({ctype_col} = 'F' AND {court_col} IN ('{appellate_tuple}'))")
                        elif ct == "FD":
                            or_parts.append(f"({ctype_col} = 'FD' OR ({ctype_col} = 'F' AND {court_col} NOT IN ('scotus', '{appellate_tuple}', {special_tuple})))")
                        elif ct == "FS":
                            or_parts.append(f"({ctype_col} = 'FS' OR {court_col} IN ({special_tuple}))")
                        else:
                            or_parts.append(f"{ctype_col} = ?")
                            c_params.append(ct)
                else:
                    appellate_ids = ",".join([f"'{c}'" for c in ["ca1", "ca2", "ca3", "ca4", "ca5", "ca6", "ca7", "ca8", "ca9", "ca10", "ca11", "cadc", "cafc"]])
                    for ct in court_filter:
                        if ct == "SCOTUS":
                            or_parts.append(f"{court_col} = 'scotus'")
                        elif ct == "F":
                            or_parts.append(f"{court_col} IN ({appellate_ids})")
                        elif ct == "FB":
                            or_parts.append(f"({court_col} LIKE '%bankr%' OR SUBSTR({court_col}, -1) = 'b')")
                        else:
                            or_parts.append("1=0")
                conds.append("(" + " OR ".join(or_parts) + ")")

            # Bankruptcy rows are excluded at ingestion time; only pay for this
            # filter (and lose the pure-FTS fast count) when such rows exist.
            if ctype_col and db_has_bankruptcy(conn, ctype_col):
                conds.append(f"({ctype_col} IS NULL OR {ctype_col} <> 'FB')")
            if year_from:
                # Range predicates keep idx_cases_date usable (SUBSTR() would not)
                conds.append(f"{date_col} >= ?")
                c_params.append(year_from)
            if year_to:
                conds.append(f"{date_col} <= ?")
                c_params.append(f"{year_to}-12-31")
            return conds, c_params, pure_court

        def shape_rows(rows, snippets):
            results = []
            for r in rows:
                court_str = r["court"]
                stored_type = r["court_type"] if (ctype_col and "court_type" in r.keys()) else None
                if stored_type:
                    stored_type = str(stored_type).upper()
                    if stored_type == "F" and (court_str or "").lower() == "scotus":
                        stored_type = "SCOTUS"
                c_type = stored_type or map_court_type(court_str)
                item = {
                    "id": r["id"],
                    "case_name": r["case_name"] or "Unknown Case",
                    "court": court_str or "Federal Court",
                    "court_type": c_type,
                    "date_filed": str(r["date_filed"] or "")[:10],
                    "citations": format_citations(r["citations"] if cite_col else []),
                    "citation_count": r["citation_count"] if cite_cnt_col else 0
                }
                if r["id"] in snippets:
                    item["snippet"] = snippets[r["id"]]
                results.append(item)
            return results

        snippets = {}

        # ---------- Browse mode (no query) ----------
        if not q:
            conds, c_params, pure_court = row_filter_conds()
            where_sql = ("WHERE " + " AND ".join(conds)) if conds else ""
            now = time.time()
            total = None
            if not conds and _BROWSE_TOTAL["value"] is not None and now - _BROWSE_TOTAL["ts"] < 3600:
                total = _BROWSE_TOTAL["value"]
            elif conds:
                cached = _BROWSE_FILTERED.get((court_type, year_from, year_to))
                if cached and now - cached["ts"] < 3600:
                    total = cached["total"]
                elif (pure_court and not year_from and not year_to
                      and _COURTS_CACHE["data"] is not None):
                    # Same number the court dropdown shows - no scan needed.
                    total = next((d["count"] for d in _COURTS_CACHE["data"]
                                  if d["value"] == pure_court), None)
            if total is None:
                total = conn.execute(f"SELECT COUNT(*) AS total FROM cases {where_sql}", c_params).fetchone()["total"]
                now = time.time()
                if not conds:
                    _BROWSE_TOTAL["value"] = total
                    _BROWSE_TOTAL["ts"] = now
                else:
                    if len(_BROWSE_FILTERED) > 64:
                        _BROWSE_FILTERED.clear()
                    _BROWSE_FILTERED[(court_type, year_from, year_to)] = {"ts": now, "total": total}
            # Unfiltered browse rides the date index; a single canonical
            # court filter rides the composite (court_type, date_filed)
            # index, which is already in newest-first order within the
            # court's slice - no sort, no scan of every matching row.
            hint = idx_hint if not conds else ""
            if pure_court and not _FB_CHECK["has"] and ctype_date_idx:
                hint = f"INDEXED BY {ctype_date_idx}"
            rows = conn.execute(
                f"SELECT {select_sql} FROM cases {hint} {where_sql} ORDER BY {date_col} DESC LIMIT ? OFFSET ?",
                c_params + [page_size, offset]).fetchall()
            return jsonify({"total": total, "page": page, "page_size": page_size,
                            "results": shape_rows(rows, snippets)})

        # ---------- Query search ----------
        clean_q = re.sub(r'[^a-zA-Z0-9\s"]', ' ', q).strip()
        words = [w for w in clean_q.split() if w]

        names_ready = _NAMES_FTS["ok"]
        fts_name_q = build_fts_query(words, "name") if (((has_fts and fts_has_name) or names_ready) and words) else None
        fts_text_q = build_fts_query(words, "text") if (has_fts and fts_has_text and words) else None
        fts_any_q = build_fts_query(words, None) if (has_fts and words) else None
        name_table = "cases_names_fts" if names_ready else "cases_fts"

        conds, c_params, pure_q = row_filter_conds()
        conds_sql = (" AND " + " AND ".join(conds)) if conds else ""

        def fts_pass(match_q, table="cases_fts"):
            """Return (match count, newest fetch_n rows).

            Without row filters the count is a pure FTS count with no probes
            into the main table at all, and the page query rides the date
            index and stops early. With filters the date index would instead
            force a row fetch per index entry until the page fills, so let the
            planner drive from the (covering) filter indexes."""
            if conds:
                t = conn.execute(
                    f"SELECT COUNT(*) AS total FROM cases WHERE rowid IN "
                    f"(SELECT rowid FROM {table} WHERE {table} MATCH ?){conds_sql}",
                    [match_q] + c_params).fetchone()["total"]
                # With a large match set the unhinted plan fetches one row per
                # match to sort by date; the composite index instead walks
                # only the court's slice, which is already date-ordered.
                # Only valid for a single canonical court filter, and not
                # worth it for small match sets.
                hint = ""
                if pure_q and not _FB_CHECK["has"] and ctype_date_idx and t > 5000:
                    hint = f"INDEXED BY {ctype_date_idx}"
                rows = conn.execute(
                    f"SELECT {select_sql} FROM cases {hint} WHERE rowid IN "
                    f"(SELECT rowid FROM {table} WHERE {table} MATCH ?){conds_sql}"
                    f" ORDER BY {date_col} DESC LIMIT ?",
                    [match_q] + c_params + [fetch_n]).fetchall()
            else:
                t = conn.execute(
                    f"SELECT COUNT(*) AS total FROM {table} WHERE {table} MATCH ?",
                    [match_q]).fetchone()["total"]
                rows = conn.execute(
                    f"SELECT {select_sql} FROM cases {idx_hint} WHERE rowid IN "
                    f"(SELECT rowid FROM {table} WHERE {table} MATCH ?)"
                    f" ORDER BY {date_col} DESC LIMIT ?",
                    [match_q] + [fetch_n]).fetchall()
            return t, rows

        # passes: (rows, rank) - rank 0 sorts ahead of rank 1 (title matches first)
        passes = []
        total = 0
        used_fts = False
        primary_q = None
        try:
            if scope == "title" and fts_name_q:
                total, rows = fts_pass(fts_name_q, name_table)
                used_fts, primary_q = True, fts_name_q
                passes.append((rows, 0))
            elif scope == "text" and fts_text_q:
                total, rows = fts_pass(fts_text_q)
                used_fts, primary_q = True, fts_text_q
                passes.append((rows, 0))
            elif scope == "both" and fts_any_q:
                total, rows = fts_pass(fts_any_q)
                used_fts, primary_q = True, fts_any_q
                if fts_name_q:
                    # Title matches rank ahead of text-only matches
                    _, name_rows = fts_pass(fts_name_q, name_table)
                    passes.append((name_rows, 0))
                    passes.append((rows, 1))
                else:
                    passes.append((rows, 0))
        except Exception:
            # Malformed FTS query or execution error - fall back to the
            # name/citation LIKE pass below.
            used_fts, total, passes, primary_q = False, 0, [], None

        # Citation search (query contains digits, e.g. "384 U.S. 436"). When
        # the FTS index has a citations column this is pure index lookups.
        # Otherwise (index built before that column existed) it degrades to
        # one bounded scan over the small citations column.
        is_cite_q = any(ch.isdigit() for ch in q)
        if used_fts and cite_col and is_cite_q and scope in ("title", "both"):
            cite_table = name_table if names_ready else ("cases_fts" if fts_has_cite else None)
            if cite_table:
                cite_q = build_fts_query(words, "citations")
                if cite_q:
                    ct, crows = fts_pass(cite_q, cite_table)
                    total += ct
                    # Exact citation matches rank ahead of same-token matches
                    # (e.g. "384 U.S. 436" before "384 F.3d 436").
                    ql = q.lower()
                    exact, token = [], []
                    for r in crows:
                        (exact if ql in str(r["citations"] or "").lower() else token).append(r)
                    passes.append((exact, 0))
                    passes.append((token, 1))
            else:
                crows = conn.execute(
                    f"SELECT COUNT(*) OVER () AS _total, {select_sql} FROM cases {idx_hint} "
                    f"WHERE {cite_col} LIKE ?{conds_sql} ORDER BY {date_col} DESC LIMIT ?",
                    [f"%{q}%"] + c_params + [fetch_n]).fetchall()
                total += crows[0]["_total"] if crows else 0
                passes.append((crows, 0))

        # Zero results so far: retry over the name/citation columns only.
        # NEVER fall back to LIKE over the opinion text - that is a scan of
        # the whole multi-gigabyte text column, which is what made searches
        # spin for a minute and then time out.
        if total == 0 and scope in ("title", "both") and words:
            significant = [w for w in words if w.lower() not in ("v", "vs", "versus")] or words
            clauses = []
            lparams = []
            for w in significant:
                if full_name_col:
                    clauses.append(f"({name_col} LIKE ? OR {full_name_col} LIKE ?)")
                    lparams.extend([f"%{w}%", f"%{w}%"])
                else:
                    clauses.append(f"{name_col} LIKE ?")
                    lparams.append(f"%{w}%")
            cond = "(" + " AND ".join(clauses) + ")"
            if cite_col:
                cond = f"({cond} OR {cite_col} LIKE ?)"
                lparams.append(f"%{q}%")
            f_hint = idx_hint
            if pure_q and not _FB_CHECK["has"] and ctype_date_idx:
                # Search only the court's slice of the composite index
                # instead of fetching rows across the whole table.
                f_hint = f"INDEXED BY {ctype_date_idx}"
            lrows = conn.execute(
                f"SELECT COUNT(*) OVER () AS _total, {select_sql} FROM cases {f_hint} "
                f"WHERE {cond}{conds_sql} ORDER BY {date_col} DESC LIMIT ?",
                lparams + c_params + [fetch_n]).fetchall()
            lt = lrows[0]["_total"] if lrows else 0
            if lt > 0:
                total = lt
                passes.append((lrows, 0))

        if scope == "text" and not used_fts and not has_fts:
            warn_no_fts()

        # Merge passes: rank first, then newest first, deduped by id.
        merged = [(rank, r) for rows, rank in passes for r in rows]
        merged.sort(key=lambda item: (item[1]["date_filed"] or ""), reverse=True)
        merged.sort(key=lambda item: item[0])
        seen = set()
        page_rows = []
        for _, r in merged:
            rid = r["id"]
            if rid in seen:
                continue
            seen.add(rid)
            page_rows.append(r)
        page_rows = page_rows[offset:offset + page_size]

        if page_rows and q and scope in ("text", "both") and words:
            try:
                ids = [r["id"] for r in page_rows]
                id_placeholders = ",".join(["?"] * len(ids))
                trows = conn.execute(
                    f"SELECT id, {text_col} FROM cases WHERE id IN ({id_placeholders})",
                    ids).fetchall()
                wl = {w.lower() for w in words if len(w) > 1}
                for tr in trows:
                    s = python_snippet(tr[1], wl)
                    if s:
                        snippets[tr[0]] = s
            except Exception:
                snippets = {}

        return jsonify({
            "total": total,
            "page": page,
            "page_size": page_size,
            "results": shape_rows(page_rows, snippets)
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({
            "error": f"Database query error: {str(e)}",
            "total": 0,
            "page": page,
            "page_size": page_size,
            "results": []
        }), 500
    finally:
        conn.close()

# ---------------- CONCEPT SEARCH (retrieval + optional Nemotron filter) ----------------

_SEM_CACHE = {}          # cache_key -> {"ts", "kept", "ai_ok", "note"}
_SEM_LOCKS = {}
_SEM_LOCKS_GUARD = threading.Lock()

_NEMOTRON_SYSTEM_PROMPT = (
    "You are a relevance filter for a US federal case-law search engine. "
    "You will be given a legal CONCEPT QUERY and numbered candidate cases, each with an "
    "excerpt of the opinion text. Decide for each case whether the opinion substantively "
    "addresses the legal concept - including when the idea is expressed in different words "
    "than the query. Score 0-10: 10 = squarely about the concept, 7-9 = a major holding or "
    "repeated discussion, 4-6 = meaningful discussion of part of the concept, 1-3 = passing "
    "mention, 0 = unrelated. Respond with ONLY a JSON array, one object per case in the "
    'same order: [{"id": <id>, "score": <0-10>, "verdict": "highly relevant"|"relevant"|'
    '"tangential"|"not relevant", "quote": "<=25-word excerpt copied verbatim from the case '
    'text supporting your verdict, or empty string"}]. No other text.'
)

def _sem_lock_for(key):
    with _SEM_LOCKS_GUARD:
        if key not in _SEM_LOCKS:
            _SEM_LOCKS[key] = threading.Lock()
        return _SEM_LOCKS[key]

def _nemotron_chat(user_content, timeout=120):
    body = {
        "model": NEMOTRON_MODEL,
        "messages": [
            {"role": "system", "content": _NEMOTRON_SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
        "temperature": 0.1,
        "top_p": 0.9,
        # Reasoning tokens share this budget before the JSON answer is emitted;
        # too small a cap yields finish_reason=length with an empty body.
        "max_tokens": 4500,
        "stream": False,
    }
    req = urllib.request.Request(
        NVIDIA_BASE_URL.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {NVIDIA_API_KEY}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    content = (data.get("choices") or [{}])[0].get("message", {}).get("content", "") or ""
    # Reasoning models may inline <think> blocks; drop them before parsing.
    content = re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()
    return content

def _parse_verdicts(content):
    """Extract [{id, score, verdict, quote}] from a model reply; salvage partial JSON
    (a truncated array can still contain complete per-case objects)."""
    text = (content or "").strip()
    raw = []
    m = re.search(r"\[.*\]", text, flags=re.S)
    if m:
        try:
            parsed = json.loads(m.group(0))
            if isinstance(parsed, list):
                raw = parsed
        except Exception:
            raw = []
    if not raw:
        # Either no array brackets (truncated output) or invalid JSON - salvage
        # the individual objects that are complete.
        probe = m.group(0) if m else text
        for om in re.finditer(r"\{[^{}]*\}", probe, flags=re.S):
            try:
                raw.append(json.loads(om.group(0)))
            except Exception:
                pass
    out = []
    for o in raw:
        if not isinstance(o, dict):
            continue
        try:
            cid = int(o.get("id"))
        except (TypeError, ValueError):
            continue
        try:
            score = float(o.get("score", 0))
        except (TypeError, ValueError):
            score = 0.0
        verdict = str(o.get("verdict") or "").strip().lower()
        if not verdict:
            verdict = "relevant" if score >= 6 else ("tangential" if score >= 4 else "not relevant")
        quote = str(o.get("quote") or "").strip()
        out.append({"id": cid, "score": score, "verdict": verdict, "quote": quote})
    return out

def _concept_filter_conds(conn, ctype_col, court_col, date_col, court_type, year_from, year_to):
    """Mirror /api/search's court/year row filters for the candidate queries."""
    conds, params = [], []
    court_filter = [c.strip().upper() for c in (court_type or "").split(",") if c.strip()]
    if court_filter:
        or_parts = []
        if ctype_col and _CANONICAL["ok"]:
            or_parts.extend(f"{ctype_col} = ?" for _ in court_filter)
            params.extend(court_filter)
        elif ctype_col:
            appellate_tuple = "','".join(["ca1", "ca2", "ca3", "ca4", "ca5", "ca6", "ca7",
                                          "ca8", "ca9", "ca10", "ca11", "cadc", "cafc"])
            special_tuple = "'ccpa', 'cusx', 'cit', 'cofc', 'armfor', 'cavc', 'tax'"
            for ct in court_filter:
                if ct == "SCOTUS":
                    or_parts.append(f"({ctype_col} = 'SCOTUS' OR {court_col} = 'scotus')")
                elif ct == "F":
                    or_parts.append(f"({ctype_col} = 'F' AND {court_col} IN ('{appellate_tuple}'))")
                elif ct == "FD":
                    or_parts.append(f"({ctype_col} = 'FD' OR ({ctype_col} = 'F' AND {court_col} NOT IN ('scotus', '{appellate_tuple}', {special_tuple})))")
                elif ct == "FS":
                    or_parts.append(f"({ctype_col} = 'FS' OR {court_col} IN ({special_tuple}))")
                else:
                    or_parts.append(f"{ctype_col} = ?")
                    params.append(ct)
        else:
            appellate_ids = ",".join(f"'{c}'" for c in ["ca1", "ca2", "ca3", "ca4", "ca5", "ca6",
                                                        "ca7", "ca8", "ca9", "ca10", "ca11", "cadc", "cafc"])
            for ct in court_filter:
                if ct == "SCOTUS":
                    or_parts.append(f"{court_col} = 'scotus'")
                elif ct == "F":
                    or_parts.append(f"{court_col} IN ({appellate_ids})")
                else:
                    or_parts.append("1=0")
        conds.append("(" + " OR ".join(or_parts) + ")")
    if ctype_col and db_has_bankruptcy(conn, ctype_col):
        conds.append(f"({ctype_col} IS NULL OR {ctype_col} <> 'FB')")
    if year_from:
        conds.append(f"{date_col} >= ?")
        params.append(year_from)
    if year_to:
        conds.append(f"{date_col} <= ?")
        params.append(f"{year_to}-12-31")
    return conds, params

def _concept_excerpt(text, keywords, phrase, max_chars=1300):
    """Window of opinion text around the query phrase, else the densest keyword area."""
    t = re.sub(r"\s+", " ", text or "").strip()
    if not t:
        return ""
    low = t.lower()
    start = 0
    if phrase and len(phrase) > 8:
        pos = low.find(phrase)
        if pos >= 0:
            start = max(0, pos - 300)
    else:
        hits = sorted(h for h in (low.find(k.lower()) for k in keywords if len(k) >= 4) if h >= 0)
        if hits:
            start = max(0, hits[0] - 200)
    window = t[start:start + max_chars]
    return ("… " + window) if start > 0 else window

def _shape_concept_row(r, snippet, score, verdict, cite_col, cite_cnt_col, ctype_col):
    court_str = r["court"]
    stored_type = r["court_type"] if (ctype_col and "court_type" in r.keys()) else None
    if stored_type:
        stored_type = str(stored_type).upper()
        if stored_type == "F" and (court_str or "").lower() == "scotus":
            stored_type = "SCOTUS"
    item = {
        "id": r["id"],
        "case_name": r["case_name"] or "Unknown Case",
        "court": court_str or "Federal Court",
        "court_type": stored_type or map_court_type(court_str),
        "date_filed": str(r["date_filed"] or "")[:10],
        "citations": format_citations(r["citations"] if cite_col else []),
        "citation_count": r["citation_count"] if cite_cnt_col else 0,
    }
    if snippet:
        item["snippet"] = snippet
    if score is not None:
        item["ai_score"] = score
        item["ai_verdict"] = verdict
    return item

def _concept_compute(conn, q, scope, court_type, year_from, year_to):
    """Returns (items, ai_ok, note). Broad retrieval passes; optionally reranked
    by Nemotron when CONCEPT_USE_NEMOTRON is enabled."""
    cols = [col[1] for col in conn.execute("PRAGMA table_info(cases)").fetchall()]
    if not cols:
        return [], False, "Database schema unreadable."
    name_col = "name" if "name" in cols else ("case_name" if "case_name" in cols else cols[1])
    date_col = "date" if "date" in cols else ("date_filed" if "date_filed" in cols else "date")
    text_col = "text" if "text" in cols else ("plain_text" if "plain_text" in cols else "content")
    court_col = "court" if "court" in cols else "court_id"
    cite_col = "citations" if "citations" in cols else None
    cite_cnt_col = "citation_count" if "citation_count" in cols else None
    ctype_col = "court_type" if "court_type" in cols else None

    has_fts = False
    fts_has_text = fts_has_name = False
    try:
        if conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='cases_fts'").fetchone():
            fts_cols = [r[1] for r in conn.execute("PRAGMA table_info(cases_fts)").fetchall()]
            fts_has_text = "text" in fts_cols
            fts_has_name = "name" in fts_cols
            has_fts = bool(fts_cols) and conn.execute("SELECT 1 FROM cases_fts LIMIT 1").fetchone() is not None
    except Exception:
        has_fts = False

    clean_q = re.sub(r'[^a-zA-Z0-9\s"]', " ", q).strip()
    words = [w for w in clean_q.split() if w]
    if not words:
        return [], False, "Query has no searchable words."

    select_cols = [f"id, {name_col} as case_name, {court_col} as court, {date_col} as date_filed"]
    if ctype_col:
        select_cols.append(f"{ctype_col} as court_type")
    if cite_col:
        select_cols.append(f"{cite_col} as citations")
    if cite_cnt_col:
        select_cols.append(f"{cite_cnt_col} as citation_count")
    select_sql = ", ".join(select_cols)

    conds, c_params = _concept_filter_conds(conn, ctype_col, court_col, date_col,
                                            court_type, year_from, year_to)
    conds_sql = (" AND " + " AND ".join(conds)) if conds else ""

    # Date-index hint: same rationale as /api/search (walk the court's date-ordered
    # slice instead of fetching one row per FTS match to sort).
    idx_hint = ""
    try:
        idx_names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='cases'").fetchall()}
        for cand in (f"idx_cases_{date_col}", "idx_cases_date", "idx_cases_date_filed"):
            if cand in idx_names:
                idx_hint = f"INDEXED BY {cand}"
                break
    except Exception:
        idx_hint = ""

    def candidate_rows(match_q, table, limit):
        if not match_q:
            return []
        if conds:
            return conn.execute(
                f"SELECT {select_sql} FROM cases WHERE rowid IN "
                f"(SELECT rowid FROM {table} WHERE {table} MATCH ?){conds_sql} "
                f"ORDER BY {date_col} DESC LIMIT ?",
                [match_q] + c_params + [limit]).fetchall()
        return conn.execute(
            f"SELECT {select_sql} FROM cases {idx_hint} WHERE rowid IN "
            f"(SELECT rowid FROM {table} WHERE {table} MATCH ?) "
            f"ORDER BY {date_col} DESC LIMIT ?",
            [match_q] + [limit]).fetchall()

    phrase = " ".join(words).lower()
    stop = {"v", "vs", "versus", "in", "re", "and", "the", "of", "et", "al", "a", "an", "is",
            "no", "not", "to", "for", "with", "without", "absent", "there", "that", "this",
            "it", "its", "on", "by", "as", "at", "be", "are", "was", "were", "any", "if"}
    keywords = []
    for w in words:
        lw = w.lower()
        if lw not in keywords and len(lw) > 1:
            keywords.append(lw)
    or_words = [w for w in keywords if w not in stop and len(w) >= 4][:6]

    passes = []  # (rows, rank)
    per_pass = max(20, CONCEPT_MAX_CANDIDATES // 2)
    if has_fts:
        try:
            if 2 <= len(words) <= 14 and fts_has_text:
                passes.append((candidate_rows(f'text:"{phrase}"', "cases_fts", per_pass), 0))
            and_q = build_fts_query(words, "text") if fts_has_text else None
            if and_q:
                passes.append((candidate_rows(and_q, "cases_fts", per_pass), 1))
            if or_words and fts_has_text:
                or_q = " OR ".join(f'text:"{w}"' for w in or_words)
                passes.append((candidate_rows(or_q, "cases_fts", per_pass), 2))
            if fts_has_name:
                name_q = build_fts_query(words, "name")
                if name_q:
                    passes.append((candidate_rows(name_q, "cases_fts", per_pass), 3))
        except Exception:
            pass  # malformed FTS syntax for this query shape - proceed with what we have

    merged = []
    for rows, rank in passes:
        merged.extend((rank, r) for r in rows)
    merged.sort(key=lambda item: str(item[1]["date_filed"] or ""), reverse=True)
    merged.sort(key=lambda item: item[0])
    candidates = []
    seen = set()
    for _, r in merged:
        if r["id"] in seen:
            continue
        seen.add(r["id"])
        candidates.append(r)
        if len(candidates) >= CONCEPT_MAX_CANDIDATES:
            break

    if not candidates:
        return [], False, None

    # Fetch opinion text for the candidates and build excerpts.
    id_list = [r["id"] for r in candidates]
    placeholders = ",".join(["?"] * len(id_list))
    text_rows = {tr["id"]: tr[0] for tr in conn.execute(
        f"SELECT {text_col}, id FROM cases WHERE id IN ({placeholders})", id_list).fetchall()}
    row_map = {r["id"]: r for r in candidates}
    excerpts = {}
    for cid in id_list:
        excerpts[cid] = _concept_excerpt(text_rows.get(cid), keywords,
                                          phrase if 2 <= len(words) <= 14 else None)

    def shape_unfiltered(r):
        return _shape_concept_row(r, (excerpts[r["id"]] or "")[:200] or None, None, None,
                                  cite_col, cite_cnt_col, ctype_col)

    # Default path: return the retrieval candidates as-is. No LLM call, no
    # reranking, no per-candidate verdicts.
    if not CONCEPT_USE_NEMOTRON:
        return [shape_unfiltered(r) for r in candidates], False, None

    if not NVIDIA_API_KEY:
        return [shape_unfiltered(r) for r in candidates], False, \
            "AI filtering is not configured - showing unfiltered retrieval candidates."

    # Nemotron filtering, in parallel batches.
    batches = [id_list[i:i + CONCEPT_BATCH_SIZE]
               for i in range(0, len(id_list), CONCEPT_BATCH_SIZE)]

    def batch_user_content(batch_ids):
        parts = [f'CONCEPT QUERY: "{q}"',
                 "For each candidate case below, score how well the opinion substantively "
                 "addresses the concept (different wording still counts).",
                 "CASES:"]
        for cid in batch_ids:
            r = row_map[cid]
            parts.append(f"### id={cid} | {r['case_name']} | {r['court']} | "
                         f"{str(r['date_filed'] or '')[:10]}\nEXCERPT: {excerpts[cid]}")
        return "\n\n".join(parts)

    verdicts = {}
    failed = 0

    def run_batch(batch_ids):
        for attempt in (0, 1):
            try:
                return _parse_verdicts(_nemotron_chat(batch_user_content(batch_ids)))
            except Exception as e:
                if attempt == 1:
                    print(f"[concept] batch failed ({len(batch_ids)} cases): {e}", flush=True)
                    time.sleep(1.0)
        return None

    with ThreadPoolExecutor(max_workers=CONCEPT_MAX_WORKERS) as pool:
        for result in pool.map(run_batch, batches):
            if result is None:
                failed += 1
            else:
                for v in result:
                    verdicts[v["id"]] = v

    if not verdicts:
        return [shape_unfiltered(r) for r in candidates], False, \
            "AI reranking is unavailable right now - showing unfiltered retrieval candidates."

    note = None
    if failed:
        note = (f"{failed} of {len(batches)} AI batches failed; some candidates "
                "were left unfiltered and dropped.")

    kept = []
    for r in candidates:
        v = verdicts.get(r["id"])
        if not v:
            continue
        relevant = v["verdict"] in ("highly relevant", "relevant") or v["score"] >= 6
        if not relevant:
            continue
        quote = v["quote"]
        if quote and quote.lower() not in (excerpts[r["id"]] or "").lower():
            quote = quote[:200]  # model paraphrase - keep it short, still useful
        snippet = quote or (excerpts[r["id"]] or "")[:200] or None
        kept.append(_shape_concept_row(r, snippet, round(v["score"], 1), v["verdict"],
                                       cite_col, cite_cnt_col, ctype_col))

    # score desc, then citation count desc, then newest first
    kept.sort(key=lambda item: (-(item.get("ai_score") or 0),
                                -(item.get("citation_count") or 0),
                                str(item.get("date_filed") or "")))
    kept = kept[:200]
    return kept, True, note

@app.route("/api/semantic")
def semantic_search():
    """Concept search: broad retrieval candidate harvest. Nemotron reranking is
    applied only when CONCEPT_USE_NEMOTRON is enabled; by default the retrieval
    results are returned unchanged."""
    t0 = time.time()
    q = request.args.get("q", "").strip()
    scope = request.args.get("scope", "text").strip().lower()  # accepted; candidates cover text+name
    court_type = request.args.get("court_type", "").strip()
    year_from = request.args.get("year_from", "").strip()
    year_to = request.args.get("year_to", "").strip()
    try:
        page = max(1, int(request.args.get("page", 1)))
    except ValueError:
        page = 1
    page_size = 20

    base = {"page": page, "page_size": page_size}
    if CONCEPT_USE_NEMOTRON and not NVIDIA_API_KEY:
        return jsonify({**base, "total": 0, "results": [], "ai_filtered": False,
                        "note": "AI reranking is not configured (missing NVIDIA_API_KEY)."})
    if not q or not os.path.exists(DB_PATH):
        return jsonify({**base, "total": 0, "results": [], "ai_filtered": False})

    maybe_start_warmup()
    cache_key = (q.lower(), court_type, year_from, year_to)
    with _sem_lock_for(cache_key):
        meta = _SEM_CACHE.get(cache_key)
        now = time.time()
        if not meta or now - meta["ts"] >= CONCEPT_CACHE_TTL:
            conn = get_db()
            try:
                kept, ai_ok, note = _concept_compute(conn, q, scope, court_type, year_from, year_to)
            except Exception as e:
                import traceback
                traceback.print_exc()
                return jsonify({**base, "total": 0, "results": [], "ai_filtered": False,
                                "note": f"Concept search error: {e}"}), 500
            finally:
                conn.close()
            meta = {"ts": now, "kept": kept, "ai_ok": ai_ok, "note": note}
            _SEM_CACHE[cache_key] = meta
            if len(_SEM_CACHE) > 32:
                for k in sorted(_SEM_CACHE, key=lambda k: _SEM_CACHE[k]["ts"])[:-16]:
                    _SEM_CACHE.pop(k, None)

    kept = meta["kept"]
    total = len(kept)
    start = (page - 1) * page_size
    return jsonify({
        "total": total,
        "page": page,
        "page_size": page_size,
        "results": kept[start:start + page_size],
        "ai_filtered": meta["ai_ok"],
        "model": NEMOTRON_MODEL if meta["ai_ok"] else None,
        "mode": "nemotron" if meta["ai_ok"] else "retrieval",
        "note": meta.get("note"),
        "took_ms": int((time.time() - t0) * 1000),
    })

@app.route("/api/case/<path:case_id>")
def get_case(case_id):
    if not os.path.exists(DB_PATH):
        return jsonify({"error": "Database not found"}), 404

    conn = get_db()
    cols = [col[1] for col in conn.execute("PRAGMA table_info(cases)").fetchall()]

    name_col = "name" if "name" in cols else "case_name"
    full_name_col = "case_name_full" if "case_name_full" in cols else name_col
    date_col = "date" if "date" in cols else "date_filed"
    text_col = "text" if "text" in cols else "plain_text"
    court_col = "court" if "court" in cols else "court_id"
    cite_col = "citations" if "citations" in cols else None
    cite_cnt_col = "citation_count" if "citation_count" in cols else None
    jurisdiction_col = "jurisdiction" if "jurisdiction" in cols else None

    row = conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
    conn.close()

    if not row:
        return jsonify({"error": "Case not found"}), 404

    cites = format_citations(row[cite_col]) if cite_col else []

    stored_type = str(row["court_type"] or "").upper() if ("court_type" in row.keys() and row["court_type"]) else ""
    if stored_type == "F" and (row[court_col] or "").lower() == "scotus":
        stored_type = "SCOTUS"
    c_type = stored_type or map_court_type(row[court_col])
    status = str(row["status"]) if ("status" in row.keys() and row["status"]) else "Precedential"

    return jsonify({
        "id": row["id"],
        "case_name": row[name_col] or "Unknown Case",
        "case_name_full": row[full_name_col] or row[name_col],
        "court": row[court_col] or "Federal Court",
        "court_type": c_type,
        "jurisdiction": row[jurisdiction_col] if jurisdiction_col else "US Federal",
        "date_filed": str(row[date_col] or "")[:10],
        "citations": cites,
        "citation_count": row[cite_cnt_col] if cite_cnt_col else 0,
        "status": status,
        "text": row[text_col] or "No text available."
    })

# ---------------- STATIC FRONTEND ----------------

@app.route("/", defaults={"path": ""})
@app.route("/<path:path>")
def serve_frontend(path):
    dist_dir = os.path.join(os.path.dirname(__file__), "dist")
    if path != "" and os.path.exists(os.path.join(dist_dir, path)):
        return send_from_directory(dist_dir, path)
    if os.path.exists(os.path.join(dist_dir, "index.html")):
        return send_from_directory(dist_dir, "index.html")
    return "CaseFind frontend dist/ not found. Run 'npm run build' first.", 404

# ---------------- START NGROK & SERVER ----------------

def start_ngrok(port=8001):
    try:
        from pyngrok import ngrok, conf
    except ImportError:
        print("[ngrok] Installing pyngrok package...")
        subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "pyngrok"])
        from pyngrok import ngrok, conf

    try:
        ngrok.set_auth_token(NGROK_AUTH_TOKEN)
        tunnel = ngrok.connect(port)
        print("\n" + "=" * 64)
        print(f"  CaseFind is live on the web at:")
        print(f"  >>> {tunnel.public_url} <<<")
        print("=" * 64 + "\n")
        return tunnel.public_url
    except Exception as e:
        print(f"[ngrok] Warning: Could not start tunnel automatically: {e}")
        return None

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8001))
    # Block only on what search speed depends on: the browse total and the
    # name-index routing flag (two small index counts). Court counts warm in
    # the background - they only feed the court dropdown labels.
    print("[startup] Quick warm: verifying search indexes (a few moments)...", flush=True)
    try:
        if os.path.exists(DB_PATH):
            conn = get_db()
            try:
                _refresh_totals_and_names(conn)
            finally:
                conn.close()
        print("[startup] Ready - search is fast from the first request.", flush=True)
    except Exception as e:
        print(f"[startup] Quick warm skipped: {e} - the background task will retry.", flush=True)
    maybe_start_warmup()
    start_ngrok(port)
    print(f"Local server listening on http://0.0.0.0:{port} (DB: {DB_PATH})")
    app.run(host="0.0.0.0", port=port)
