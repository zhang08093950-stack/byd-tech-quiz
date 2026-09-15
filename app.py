#!/usr/bin/env python3
"""
BYD Tech Quiz — EN/ES bilingual questionnaire.
Uses Turso (hosted SQLite) — shared database for Render and local.
Supports ?lang=en | ?lang=es parameter (default: en).
"""

import random, os, json, logging, time, ipaddress
from datetime import datetime, timezone
from urllib.parse import urlparse
import requests
from flask import Flask, render_template, jsonify, request, g, has_request_context

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ── Return-to-launcher support ──
#
# TQC (byd-tqc.onrender.com) links here with ?return=<its own URL> so the
# inspector can get back to the checklist item after answering. The value is
# attacker-controllable, so it is checked against an allowlist — otherwise this
# endpoint would be an open redirect that lets anyone bounce users off our
# domain via a crafted quiz link.
RETURN_HOST_ALLOWLIST = {"byd-tqc.onrender.com", "localhost", "127.0.0.1"}


def safe_return_url(raw):
    """Return a validated absolute http(s) URL to hand back to, or None.

    Anything not on RETURN_HOST_ALLOWLIST is dropped (the template then simply
    renders no return button).
    """
    if not raw:
        return None
    try:
        parts = urlparse(raw)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    if (parts.hostname or "") not in RETURN_HOST_ALLOWLIST:
        return None
    return raw


# ── Turso config ──
TURSO_URL = os.environ.get("TURSO_URL",
    "https://byd-tech-quiz-xinpeng.aws-us-east-1.turso.io/v2/pipeline")
TURSO_TOKEN = os.environ.get("TURSO_AUTH_TOKEN", "")
if not TURSO_TOKEN:
    # Fallback: read from local token file
    token_file = os.path.expanduser("~/.turso_token")
    if os.path.exists(token_file):
        with open(token_file) as f:
            TURSO_TOKEN = f.read().strip()

_BASE = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__, template_folder=os.path.join(_BASE, "templates"))

LANGS = {"en": "English", "es": "Español"}
ANSWER_LETTERS = ['a', 'b', 'c', 'd', 'e']


# ── Turso HTTP helpers ──
_turso_session = None

def _get_turso_session():
    """Lazy-init a requests.Session for connection reuse."""
    global _turso_session
    if _turso_session is None:
        _turso_session = requests.Session()
        _turso_session.headers.update({
            "Authorization": f"Bearer {TURSO_TOKEN}",
            "Content-Type": "application/json",
        })
    return _turso_session


def _turso_request(sql, params=None):
    """Execute SQL statement(s) via Turso HTTP pipeline API. Returns parsed JSON."""
    stmt = {"sql": sql}
    if params:
        stmt["args"] = []
        for p in params:
            if isinstance(p, str):
                stmt["args"].append({"type": "text", "value": p})
            elif isinstance(p, (int, float)):
                stmt["args"].append({"type": "integer", "value": str(p)})
            elif p is None:
                stmt["args"].append({"type": "null"})
            else:
                stmt["args"].append({"type": "text", "value": str(p)})

    body = {"requests": [{"type": "execute", "stmt": stmt}]}
    session = _get_turso_session()
    resp = session.post(TURSO_URL, json=body, timeout=30)
    resp.raise_for_status()
    return resp.json()


def _turso_execute(sql, params=None):
    """Execute a single SQL statement, return list of dicts."""
    result = _turso_request(sql, params)
    response = result["results"][0]
    if response["type"] != "ok":
        raise RuntimeError(f"Turso error: {response}")
    exec_result = response["response"]["result"]
    cols = [c["name"] for c in exec_result.get("cols", [])]
    rows = []
    for row in exec_result.get("rows", []):
        d = {}
        for i, col in enumerate(cols):
            v = row[i]
            if v["type"] == "null":
                d[col] = None
            elif v["type"] == "integer":
                d[col] = int(v.get("value", "0"))
            else:
                d[col] = v.get("value", "")
        rows.append(d)
    return rows


def _turso_batch(statements):
    """Execute multiple SQL statements in one pipeline request."""
    body = {"requests": []}
    for sql, params in statements:
        stmt = {"sql": sql}
        if params:
            stmt["args"] = []
            for p in params:
                if p is None:
                    stmt["args"].append({"type": "null"})
                elif isinstance(p, bool):
                    stmt["args"].append({"type": "integer", "value": "1" if p else "0"})
                elif isinstance(p, str):
                    stmt["args"].append({"type": "text", "value": p})
                elif isinstance(p, (int, float)):
                    stmt["args"].append({"type": "integer", "value": str(p)})
                else:
                    stmt["args"].append({"type": "text", "value": str(p)})
        body["requests"].append({"type": "execute", "stmt": stmt})

    session = _get_turso_session()
    resp = session.post(TURSO_URL, json=body, timeout=30)
    resp.raise_for_status()
    return resp.json()


# ── Client IP + region lookup ──
#
# Every submission records where it came from so the history can be broken
# down by region. The IP is read from the proxy headers (Cloudflare in front
# of Render), never from the request body, and is resolved to a human-readable
# country/region/city with a free geolocation lookup. Both steps are strictly
# best-effort: if anything fails the quiz still saves the answers.

_GEO_CACHE = {}                 # ip -> (epoch_seconds, {"country","region","city"})
_GEO_TTL = 24 * 3600            # cache a resolved IP for a day
_GEO_TIMEOUT = 3                # seconds; keep the submit path snappy
_GEO_URL = "https://ipwho.is/{ip}"   # free, HTTPS, no API key

_LOCATION_COLUMNS = ("ip_address", "ip_country", "ip_region", "ip_city")


def _client_ip():
    """Return the best-effort client IP for the current request.

    Cloudflare sets CF-Connecting-IP; Render terminates TLS and appends the
    client to X-Forwarded-For. Headers are only trusted for these known proxy
    hops (the origin is not reachable directly).
    """
    for header in ("CF-Connecting-IP", "True-Client-IP", "X-Real-IP"):
        value = request.headers.get(header)
        if value:
            return value.split(",")[0].strip()
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return (request.remote_addr or "").strip()


def _is_public_ip(ip):
    """True only for routable addresses (skips dev/local/private ranges)."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return not (addr.is_private or addr.is_loopback or addr.is_reserved
                or addr.is_link_local or addr.is_multicast or addr.is_unspecified)


def _geo_for_ip(ip):
    """Resolve an IP to {"country", "region", "city"}. Never raises."""
    blank = {"country": "", "region": "", "city": ""}
    if not ip or not _is_public_ip(ip):
        return blank

    cached = _GEO_CACHE.get(ip)
    if cached and (time.time() - cached[0]) < _GEO_TTL:
        return cached[1]

    info = dict(blank)
    try:
        # Plain requests.get on purpose: the Turso session carries an
        # Authorization header that must never be sent to a third party.
        resp = requests.get(_GEO_URL.format(ip=ip), timeout=_GEO_TIMEOUT)
        data = resp.json()
        if data.get("success") is not False:
            info = {
                "country": data.get("country") or "",
                "region": data.get("region") or "",
                "city": data.get("city") or "",
            }
    except Exception as exc:  # network hiccup, rate limit, malformed JSON...
        logger.warning(f"Geo lookup failed for {ip}: {exc}")
        # Cloudflare may already know the country even if the API is down.
        if has_request_context():
            cc = (request.headers.get("CF-IPCountry") or "").strip()
            if cc and cc != "XX":
                info["country"] = cc

    _GEO_CACHE[ip] = (time.time(), info)
    return info


def _ensure_schema():
    """Add the IP/location columns to an existing history table.

    Idempotent: a database that already has the columns reports a
    'duplicate column' error, which is expected and ignored. Failure is
    non-fatal — the quiz keeps working, it just will not record locations
    until the migration succeeds.
    """
    for column in _LOCATION_COLUMNS:
        try:
            _turso_execute(
                f"ALTER TABLE tech__quiz_history ADD COLUMN {column} TEXT"
            )
        except Exception as exc:
            message = str(exc).lower()
            if "duplicate column" not in message and "already exists" not in message:
                logger.warning(f"Schema migration for {column} failed: {exc}")


# ── Question building ──

def _build_question(row):
    """Convert a tech__quiz_bank row dict into a quiz question."""
    options_en = []
    options_es = []
    for letter in ANSWER_LETTERS:
        en_val = (row.get(f"option_{letter}") or "").strip()
        es_val = (row.get(f"option_{letter}_es") or "").strip()
        if en_val or es_val:
            options_en.append(en_val)
            options_es.append(es_val)

    answer_raw = (row.get("answer") or "").strip().lower()
    is_multi = ',' in answer_raw

    if is_multi:
        correct_indexes = []
        for ch in answer_raw.split(','):
            ch = ch.strip()
            if ch in ANSWER_LETTERS:
                idx = ANSWER_LETTERS.index(ch)
                if idx < len(options_en):
                    correct_indexes.append(idx)
        correct_index = correct_indexes[0] if correct_indexes else 0
    else:
        try:
            correct_index = ANSWER_LETTERS.index(answer_raw)
        except ValueError:
            correct_index = 0
        if correct_index >= len(options_en):
            correct_index = len(options_en) - 1
        correct_indexes = [correct_index]

    correct_en_texts = [options_en[i] for i in correct_indexes]
    correct_es_texts = [options_es[i] for i in correct_indexes]

    return {
        "question_en": row.get("question", ""),
        "question_es": row.get("question_es", "") or row.get("question", ""),
        "options_en": options_en,
        "options_es": options_es,
        "correct_index": correct_index,
        "correct_indexes": correct_indexes,
        "multi": is_multi,
        "explanation_en": "Correct: " + "; ".join(correct_en_texts),
        "explanation_es": "Correcto: " + "; ".join(correct_es_texts),
        "category": row.get("category", "technician"),
    }


# ── Routes ──

@app.before_request
def set_lang():
    lang = request.args.get("lang", "en")
    if lang not in LANGS:
        lang = "en"
    g.lang = lang


@app.context_processor
def inject_lang():
    return {"lang": g.lang, "langs": LANGS}


# ── Auto-cleanup Turso history ──
MAX_HISTORY_ROWS = 500  # keep at most this many rows in Turso history


def _cleanup_turso_history():
    """Delete oldest history rows if Turso exceeds MAX_HISTORY_ROWS."""
    try:
        rows = _turso_execute("SELECT COUNT(*) as cnt FROM tech__quiz_history")
        count = rows[0]["cnt"]
        if count <= MAX_HISTORY_ROWS:
            return

        # Delete oldest sessions beyond the limit
        to_delete = count - MAX_HISTORY_ROWS
        _turso_execute(
            """DELETE FROM tech__quiz_history WHERE id IN (
                   SELECT id FROM tech__quiz_history ORDER BY id ASC LIMIT ?)""",
            [to_delete],
        )
        logger.info(f"Turso cleanup: deleted {to_delete} old history rows")
    except Exception as e:
        logger.warning(f"Turso cleanup failed (non-fatal): {e}")


@app.route("/")
def index():
    resp = app.make_response(render_template(
        "quiz.html", return_url=safe_return_url(request.args.get("return"))))
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/api/health")
def api_health():
    try:
        rows = _turso_execute("SELECT COUNT(*) as cnt FROM tech__quiz_bank")
        resp = app.make_response(jsonify({"db": "turso", "questions": rows[0]["cnt"]}))
        resp.headers["Cache-Control"] = "public, max-age=60"
        return resp
    except Exception as e:
        resp = app.make_response(jsonify({"db": "turso", "error": str(e)}))
        resp.status_code = 500
        resp.headers["Cache-Control"] = "no-cache"
        return resp


@app.route("/api/questions")
def api_questions():
    """Return 5 random questions from tech__quiz_bank."""
    try:
        # Get all rowids to sample from (avoids gap issues with deleted rows)
        all_rows = _turso_execute("SELECT id FROM tech__quiz_bank")
        if not all_rows:
            resp = app.make_response(jsonify({"questions": []}))
            resp.headers["Cache-Control"] = "no-cache"
            return resp

        rowids = [r["id"] for r in all_rows]
        count = len(rowids)
        sample_size = min(5, count)
        selected = random.sample(rowids, sample_size)

        # Fetch exactly the selected rows
        placeholders = ",".join(["?" for _ in selected])
        rows = _turso_execute(
            f"SELECT * FROM tech__quiz_bank WHERE id IN ({placeholders})",
            selected,
        )
        questions = [_build_question(r) for r in rows]
        random.shuffle(questions)
        resp = app.make_response(jsonify({"questions": questions}))
        resp.headers["Cache-Control"] = "no-cache"
        return resp
    except Exception as e:
        logger.error(f"Questions error: {e}")
        resp = app.make_response(jsonify({"error": "Failed to load questions"}))
        resp.status_code = 500
        resp.headers["Cache-Control"] = "no-cache"
        return resp


@app.route("/api/submit", methods=["POST"])
def api_submit():
    """Save a quiz session's answers."""
    data = request.get_json()
    session_id = data.get("session_id", "")
    answers = data.get("answers", [])

    if not session_id or not answers:
        return jsonify({"ok": False, "error": "Missing session_id or answers"}), 400

    try:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        ip = _client_ip()
        geo = _geo_for_ip(ip)
        batch = []
        for a in answers:
            batch.append((
                """INSERT INTO tech__quiz_history
                   (session_id, question_type, question_en, question_es, options,
                    correct_index, chosen_index, is_correct, created_at,
                    ip_address, ip_country, ip_region, ip_city)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    session_id,
                    a.get("category", ""),
                    a.get("question_en", ""),
                    a.get("question_es", ""),
                    json.dumps(a.get("options", []), ensure_ascii=False),
                    a.get("correct_index"),
                    a.get("chosen_index"),
                    1 if a.get("is_correct") else 0,
                    now,
                    ip,
                    geo["country"],
                    geo["region"],
                    geo["city"],
                ],
            ))
        _turso_batch(batch)
        # Auto-clean old history to keep Turso lean
        _cleanup_turso_history()
        return jsonify({"ok": True, "saved": len(answers)})
    except Exception as e:
        logger.error(f"Submit error: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/history")
def api_history():
    """Return recent quiz sessions with stats."""
    limit = request.args.get("limit", 10, type=int)
    try:
        # Single query: join session summary with all details.
        # ip_country/ip_region/ip_city are surfaced here; the raw ip_address is
        # deliberately NOT returned because this endpoint is unauthenticated.
        rows = _turso_execute(
            """SELECT h.id, h.session_id, h.question_type, h.question_en,
                      h.question_es, h.options, h.correct_index,
                      h.chosen_index, h.is_correct, h.created_at,
                      h.ip_country, h.ip_region, h.ip_city
               FROM tech__quiz_history h
               JOIN (
                   SELECT session_id, MAX(created_at) as max_time
                   FROM tech__quiz_history
                   GROUP BY session_id
                   ORDER BY max_time DESC
                   LIMIT ?
               ) s ON h.session_id = s.session_id
               ORDER BY s.max_time DESC, h.session_id, h.id""",
            [limit],
        )

        # Group by session_id in Python
        sessions_map = {}
        for row in rows:
            sid = row["session_id"]
            if sid not in sessions_map:
                sessions_map[sid] = {
                    "session_id": sid,
                    "time": row["created_at"],
                    "ip_country": row.get("ip_country") or "",
                    "ip_region": row.get("ip_region") or "",
                    "ip_city": row.get("ip_city") or "",
                    "questions": [],
                }
            sessions_map[sid]["questions"].append({
                "question_type": row["question_type"],
                "question_en": row["question_en"],
                "question_es": row["question_es"],
                "options": json.loads(row["options"]) if row["options"] else [],
                "correct_index": row["correct_index"],
                "chosen_index": row["chosen_index"],
                "is_correct": row["is_correct"] == 1,
            })

        for s in sessions_map.values():
            s["total"] = len(s["questions"])
            s["correct"] = sum(1 for q in s["questions"] if q["is_correct"])

        result = list(sessions_map.values())
        # Re-sort by time descending
        result.sort(key=lambda x: x["time"] or "", reverse=True)
        return jsonify({"history": result})
    except Exception as e:
        logger.error(f"History error: {e}")
        return jsonify({"history": []})


# Apply the IP/location migration once per process at startup. Turso is a
# remote database, so this also covers deployments where the table was
# created before the columns existed.
try:
    _ensure_schema()
except Exception as _exc:  # never block boot on a migration problem
    logger.warning(f"Startup schema check skipped: {_exc}")


if __name__ == "__main__":
    print("BYD Tech Quiz — http://localhost:8790", flush=True)
    app.run(host="0.0.0.0", port=8790, debug=True)
