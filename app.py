# -*- coding: utf-8 -*-
"""دراسة AI — موقع مذاكرة ذكي. Flask + PostgreSQL + Groq."""
import os, io, json, re, html, hashlib, secrets, sqlite3, threading, uuid
import urllib.request
from datetime import datetime, date, timedelta


AR_MONTHS = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"]


def ar_date(d):
    return str(d.day) + " " + AR_MONTHS[d.month - 1] + " " + str(d.year)


def ar_lessons(n):
    if n == 1:
        return "درس واحد"
    if n == 2:
        return "درسين"
    if 3 <= n <= 10:
        return str(n) + " دروس"
    return str(n) + " درس"


def ar_days(n):
    """Arabic day count that reads naturally: يوم / يومين / 3 أيام / 12 يوم."""
    if n == 1:
        return "يوم"
    if n == 2:
        return "يومين"
    if 3 <= n <= 10:
        return str(n) + " أيام"
    return str(n) + " يوم"


def cairo_today():
    """Today's date in the student's own timezone (Africa/Cairo), not the server's UTC day."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Africa/Cairo")).date()
    except Exception:
        return date.today()
from flask import Flask, request, redirect, session, g, jsonify, abort

DB_URL = (os.environ.get("DATABASE_URL") or "").strip()
GROQ_KEY = (os.environ.get("GROQ_API_KEY") or "").strip()
PG = DB_URL.startswith("postgres")

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or "study-ai-dev-secret"
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024
PK = "SERIAL PRIMARY KEY" if PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
UPLOAD_DIR = "/tmp/study_uploads"
try:
    os.makedirs(UPLOAD_DIR, exist_ok=True)
except Exception:
    pass

# ---------------- database ----------------
def raw_conn():
    if PG:
        import psycopg2
        from psycopg2.extras import RealDictCursor
        return psycopg2.connect(DB_URL, connect_timeout=10, cursor_factory=RealDictCursor,
                                options="-c search_path=study,public")
    path = os.environ.get("SQLITE_PATH") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "study.db")
    c = sqlite3.connect(path, timeout=15)
    c.row_factory = sqlite3.Row
    return c

def db():
    if "db" not in g:
        try:
            g.db = raw_conn()
        except Exception as e:
            print("db connect failed, falling back to sqlite:", e)
            g.db = sqlite3.connect("/tmp/study-fallback.db", timeout=15)
            g.db.row_factory = sqlite3.Row
            for stmt in statements("INTEGER PRIMARY KEY AUTOINCREMENT"):
                g.db.execute(stmt)
            g.db.commit()
    return g.db

@app.teardown_appcontext
def _close_db(exc):
    c = g.pop("db", None)
    if c is not None:
        try: c.close()
        except Exception: pass

def sql(q, args=(), one=False, write=False):
    q2 = q.replace("?", "%s") if PG else q
    cur = db().cursor()
    try:
        cur.execute(q2, args)
    except Exception:
        try:
            db().rollback()
        except Exception:
            pass
        raise
    if write:
        db().commit()
        return cur
    rows = cur.fetchall()
    if one:
        return dict(rows[0]) if rows else None
    return [dict(r) for r in rows]

SCHEMA_T = [
 "CREATE TABLE IF NOT EXISTS users (id {pk}, username TEXT UNIQUE, email TEXT UNIQUE, pw TEXT, created_at TEXT, study_mode INTEGER DEFAULT 0)",
 "CREATE TABLE IF NOT EXISTS subjects (id {pk}, user_id INTEGER, name TEXT, created_at TEXT)",
 "CREATE TABLE IF NOT EXISTS lessons (id {pk}, user_id INTEGER, subject_id INTEGER, title TEXT, status TEXT DEFAULT 'todo', updated_at TEXT)",
 "CREATE TABLE IF NOT EXISTS certs (id {pk}, user_id INTEGER, title TEXT, issuer TEXT, year TEXT)",
 "CREATE TABLE IF NOT EXISTS materials (id {pk}, user_id INTEGER, filename TEXT, pages INTEGER DEFAULT 0, summary TEXT, cards TEXT, quiz TEXT, engine TEXT, created_at TEXT)",
 "CREATE TABLE IF NOT EXISTS plans (id {pk}, user_id INTEGER, subject TEXT, day TEXT, start_time TEXT, minutes INTEGER, done INTEGER DEFAULT 0)",
 "CREATE TABLE IF NOT EXISTS rounds (id {pk}, user_id INTEGER, lesson_id INTEGER, question TEXT, expected TEXT, tries INTEGER DEFAULT 0, created_at TEXT)",
 "CREATE TABLE IF NOT EXISTS learned (id {pk}, qkey TEXT UNIQUE, answer TEXT)",
 "CREATE TABLE IF NOT EXISTS checks (id {pk}, user_id INTEGER, correct INTEGER, created_at TEXT)",
 "CREATE TABLE IF NOT EXISTS sets (id {pk}, user_id INTEGER, lesson_id INTEGER, subject TEXT, lesson TEXT, total INTEGER, pos INTEGER DEFAULT 0, created_at TEXT)",
 "CREATE TABLE IF NOT EXISTS qs (id {pk}, set_id INTEGER, user_id INTEGER, pos INTEGER, question TEXT, expected TEXT, done INTEGER DEFAULT 0)",
 "CREATE TABLE IF NOT EXISTS hw (id {pk}, user_id INTEGER, title TEXT, subject TEXT, due_date TEXT, done INTEGER DEFAULT 0, created_at TEXT)",
 "CREATE TABLE IF NOT EXISTS msgs (id {pk}, user_id INTEGER, role TEXT, body TEXT, created_at TEXT)",
]

def statements(pk):
    return [t.replace("{pk}", pk) for t in SCHEMA_T]

SCHEMA = statements(PK)

def _cols(tbl):
    try:
        if PG:
            rows = sql("SELECT column_name FROM information_schema.columns "
                       "WHERE table_schema = 'study' AND table_name = ?", (tbl,))
            return set(r["column_name"] for r in rows)
        return set(r["name"] for r in sql("PRAGMA table_info(" + tbl + ")"))
    except Exception as e:
        print("column check failed:", tbl, e)
        return set()


def add_cols():
    for tbl, col, typ in [("materials", "added_subject", "TEXT"), ("materials", "added_lessons", "TEXT"),
                          ("materials", "status", "TEXT"), ("materials", "note", "TEXT"),
                          ("materials", "extra", "TEXT"), ("materials", "text", "TEXT"),
                          ("users", "full_name", "TEXT"), ("subjects", "summary", "TEXT"),
                          ("lessons", "body", "TEXT"), ("lessons", "origin", "TEXT")]:
        if col in _cols(tbl):
            continue
        try:
            sql("ALTER TABLE %s ADD COLUMN %s %s" % (tbl, col, typ), write=True)
            print("added column", tbl, col)
            if (tbl, col) == ("users", "full_name"):
                try:
                    sql("UPDATE users SET full_name = ? WHERE full_name IS NULL OR full_name = ''",
                        ("مازن عمر علي أحمد",), write=True)
                    print("backfilled full_name")
                except Exception as e:
                    print("backfill failed:", e)
        except Exception as e:
            print("alter failed:", col, e)

def init_db():
    if PG:
        try:
            sql("CREATE SCHEMA IF NOT EXISTS study", write=True)
        except Exception as e:
            print("schema create failed:", e)
    for stmt in SCHEMA:
        try:
            sql(stmt, write=True)
        except Exception as e:
            print("schema stmt failed:", e)
    add_cols()

# ---------------- auth ----------------
def hash_pw(pw):
    salt = secrets.token_hex(8)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 120000).hex()
    return salt + "$" + h

def check_pw(pw, stored):
    try:
        salt, h = (stored or "").split("$", 1)
    except ValueError:
        return False
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 120000).hex() == h

def current_user():
    uid = session.get("uid")
    if not uid:
        return None
    return sql("SELECT * FROM users WHERE id = ?", (uid,), one=True)

def login_required(fn):
    def wrap(*a, **kw):
        if not current_user():
            return redirect("/login")
        return fn(*a, **kw)
    wrap.__name__ = fn.__name__
    return wrap

# ---------------- AI ----------------
GEMINI_KEY = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
GEMINI_MODELS = ["gemini-flash-lite-latest", "gemini-3.5-flash-lite", "gemini-3.5-flash"]
GROQ_MODELS = ["llama-3.3-70b-versatile", "llama-3.1-8b-instant"]

def _post_json(url, body, headers, timeout):
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))

def _gemini(messages, temperature, max_tokens, json_mode, timeout):
    if not GEMINI_KEY:
        return None
    prompt = "\n\n".join(m["content"] for m in messages if m.get("role") != "system")
    for model in GEMINI_MODELS:
        body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": temperature, "maxOutputTokens": max_tokens}}
        if json_mode:
            body["generationConfig"]["responseMimeType"] = "application/json"
        try:
            data = _post_json("https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent?key=%s" % (model, GEMINI_KEY),
                              body, {"Content-Type": "application/json"}, timeout)
            parts = data["candidates"][0]["content"]["parts"]
            txt = "".join(p.get("text", "") for p in parts)
            if txt.strip():
                return txt
        except Exception:
            continue
    return None

def _groq(messages, temperature, max_tokens, json_mode, timeout):
    if not GROQ_KEY:
        return None
    for model in GROQ_MODELS:
        body = {"model": model, "messages": messages, "temperature": temperature, "max_tokens": max_tokens}
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        try:
            data = _post_json("https://api.groq.com/openai/v1/chat/completions", body,
                              {"Authorization": "Bearer " + GROQ_KEY, "Content-Type": "application/json"}, timeout)
            txt = data["choices"][0]["message"]["content"]
            if txt and txt.strip():
                return txt
        except Exception:
            continue
    return None

def ai_chat(messages, temperature=0.4, max_tokens=1600, json_mode=False, timeout=25):
    """Gemini first, Groq as backup, None if neither answers."""
    txt = _gemini(messages, temperature, max_tokens, json_mode, timeout)
    if txt:
        return txt
    return _groq(messages, temperature, max_tokens, json_mode, timeout)

def parse_json(txt):
    if not txt:
        return None
    t = txt.strip()
    t = re.sub(r"^```(json)?", "", t).strip()
    t = re.sub(r"```$", "", t).strip()
    try:
        return json.loads(t)
    except Exception:
        pass
    i, j = t.find("{"), t.rfind("}")
    if i >= 0 and j > i:
        try:
            return json.loads(t[i:j+1])
        except Exception:
            return None
    return None

# ---------------- vision OCR for scanned PDFs ----------------
VISION_MAX_PAGES = 24
VISION_BATCH = 3

def _gemini_vision(prompt, images, timeout=90):
    """Send images to Gemini and return the text. None if no model answers."""
    if not GEMINI_KEY or not images:
        return None
    for model in GEMINI_MODELS:
        parts = [{"text": prompt}]
        for b64 in images:
            parts.append({"inline_data": {"mime_type": "image/jpeg", "data": b64}})
        body = {"contents": [{"role": "user", "parts": parts}],
                "generationConfig": {"temperature": 0.1, "maxOutputTokens": 4096}}
        try:
            data = _post_json("https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent?key=%s"
                              % (model, GEMINI_KEY), body, {"Content-Type": "application/json"}, timeout)
            txt = "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"])
            if txt.strip():
                return txt
        except Exception as e:
            print("vision failed on", model, e)
            continue
    return None

def _render_pdf_pages(blob, idxs, dpi=120, max_w=1400):
    """Render PDF pages to base64 JPEGs."""
    import pymupdf, base64
    doc = pymupdf.open(stream=blob, filetype="pdf")
    out = []
    try:
        for i in idxs:
            if i < 0 or i >= doc.page_count:
                out.append(None)
                continue
            pix = doc[i].get_pixmap(dpi=dpi)
            if pix.width > max_w:
                pix = doc[i].get_pixmap(dpi=max(60, int(dpi * max_w / pix.width)))
            out.append(base64.b64encode(pix.tobytes("jpeg", jpg_quality=80)).decode())
    finally:
        doc.close()
    return out

VISION_PROMPT = (
    "استخرج كل النص المكتوب في الصور دي. دي صفحات كتاب أو ملزمة مصوّرة.\n"
    "اكتب نص كل صفحة لوحدها بالظبط بين علامتين بالشكل ده:\n"
    "<<<صفحة 1>>>\nالنص...\n<<<صفحة 2>>>\nالنص...\n"
    "اكتب النص زي ما هو بالعربي، من غير أي تعليق أو وصف للصورة أو مقدمات.\n"
    "لو فيه جدول اكتب صفوفه، ولو فيه رسم توضيحي اكتب اللي مكتوب جواه.\n"
    "مهم: انسخ كل كلام الصفحة، مش تلخيص. لو نفس الجملة متكررة كذا مرة، اكتبها مرة واحدة وقول (الجملة دي متكررة في الصفحة)."
)

def vision_pdf_text(blob, page_idxs, notes):
    """OCR the given pages with a vision model. Returns {page_index: text}."""
    got = {}
    todo = list(page_idxs)[:VISION_MAX_PAGES]
    if len(page_idxs) > VISION_MAX_PAGES:
        notes.append("الملف فيه %d صفحة محتاجة قراءة بالصور، وقرأت أول %d صفحة."
                     % (len(page_idxs), VISION_MAX_PAGES))
    for k in range(0, len(todo), VISION_BATCH):
        chunk = todo[k:k + VISION_BATCH]
        imgs = _render_pdf_pages(blob, chunk)
        imgs = [x for x in imgs if x]
        if not imgs:
            continue
        prompt = VISION_PROMPT.replace("<<<صفحة 1>>>", "<<<صفحة 1>>>", 1)
        txt = _gemini_vision(prompt, imgs, timeout=110)
        if not txt:
            notes.append("الـ AI مش قادر يقرا الصفحات المصوّرة دلوقتي.")
            break
        parts = re.split(r"<<<\s*صفحة\s*\d+\s*>>>", txt)
        parts = [x.strip() for x in parts if x and x.strip()]
        for j, pi in enumerate(chunk):
            if j < len(parts):
                got[pi] = parts[j]
        if not parts and chunk:
            got[chunk[0]] = txt.strip()
    return got

# ---------------- file text ----------------
def extract_text(filename, blob, notes=None):
    notes = notes if notes is not None else []
    low = (filename or "").lower()
    if low.endswith(".pdf"):
        from pypdf import PdfReader
        r = PdfReader(io.BytesIO(blob))
        texts = [(p.extract_text() or "") for p in r.pages]
        n = len(texts)
        blank = [i for i, t in enumerate(texts) if len(t.strip()) < 40]
        if blank:
            try:
                ocr = vision_pdf_text(blob, blank, notes)
                for i, t in ocr.items():
                    if t and len(t.strip()) > len(texts[i].strip()):
                        texts[i] = t
            except Exception as e:
                print("vision ocr failed:", e)
                notes.append("حصلت مشكلة وأنا بقرا الصفحات المصوّرة.")
        return "\n".join(texts), n
    if low.endswith(".docx"):
        import docx
        d = docx.Document(io.BytesIO(blob))
        return "\n".join(p.text for p in d.paragraphs), 0
    if low.endswith((".xlsx", ".xlsm")):
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(blob), data_only=True, read_only=True)
        out = []
        for ws in wb.worksheets:
            out.append("## " + str(ws.title))
            for row in ws.iter_rows(values_only=True):
                cells = [str(c) for c in row if c is not None]
                if cells:
                    out.append(" | ".join(cells))
        return "\n".join(out), len(wb.worksheets)
    return blob.decode("utf-8", "ignore"), 0

def clean(t):
    t = re.sub(r"[ \t]+", " ", t or "")
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()

SENT_SPLIT = re.compile(r"(?<=[.!?؟।])\s+|\n+")

def local_material(text):
    """Fallback when the AI is unavailable: extractive summary + cards from the text."""
    t = clean(text)
    sentences = [s.strip() for s in SENT_SPLIT.split(t) if len(s.strip()) > 40]
    summary = " ".join(sentences[:9])[:1200] or t[:1200]
    cards = []
    for s in sentences:
        if len(cards) >= 12:
            break
        parts = re.split(r"\s*[:–-]\s*", s, maxsplit=1)
        if len(parts) == 2 and 8 < len(parts[0]) < 90 and len(parts[1]) > 15:
            cards.append({"front": parts[0].strip(), "back": parts[1].strip()[:300]})
        else:
            words = s.split()
            if len(words) > 8:
                cards.append({"front": "أكمل: " + " ".join(words[:6]) + " ...", "back": s[:300]})
    quiz = []
    for i, c in enumerate(cards[:8]):
        others = [o["back"][:90] for j, o in enumerate(cards) if j != i][:3]
        opts = [c["back"][:90]] + others
        while len(opts) < 4:
            opts.append("لا شيء ممّا سبق")
        quiz.append({"q": "إيه الإجابة الصح عن: " + c["front"][:120], "options": opts, "answer": 0,
                     "why": "الإجابة مأخوذة من نص الملف."})
    return {"summary": summary, "points": [s[:180] for s in sentences[9:14]],
            "cards": cards, "quiz": quiz}

def make_material(text, filename):
    text = clean(text)[:16000]
    prompt = (
        "أنت مدرّس مصري بسيط. تحت فيه نص مستخرج من ملف دراسي اسمه: " + filename + "\n"
        "قاعدة صارمة ومهمة: التلخيص والكروت والكويز لازم يكونوا من النص اللي تحت بس. "
        "ممنوع تماماً تضيف أي معلومة من معرفتك العامة، ولا تكمل النص من عندك. "
        "لو النص قصير أو مكرر، ابقى قصير قدّ النص وقول إن الملف ناقص أو مكرر.\n"
        "رجّع JSON فقط بالمفاتيح دي:\n"
        '{"summary": "ملخص من النص نفسه", "points": ["نقاط من النص"], '
        '"cards": [{"front": "سؤال", "back": "الإجابة من النص"}], '
        '"quiz": [{"q": "سؤال", "options": ["أ","ب","ج","د"], "answer": 0, "why": "من النص"}], '
        '"extra": ["معلومة مفيدة عن الموضوع من معرفتك العامة، مش موجودة في النص"]}\n'
        "قواعد: التلخيص من 3 لـ8 جمل، وكل جملة فيها حاجة من النص. "
        "الكروت والكويز من النص بس، ولو النص مايكفيش لـ10 كروت اعمل أقل، ولو مايكفيش لسؤال واحد سيب الكويز فاضي. "
        "extra: من 0 لـ3 معلومات عامة بس، وهتتعرض في قسم منفصل اسمه (مش في الملف).\n\n"
        "النص:\n" + text
    )
    out = ai_chat([{"role": "user", "content": prompt}], json_mode=True, max_tokens=2600)
    data = parse_json(out)
    if not data or not (data.get("cards") or data.get("summary")):
        return local_material(text), "local"
    data.setdefault("summary", "")
    data.setdefault("points", [])
    fixed = []
    for item in data.get("quiz", [])[:10]:
        opts = [str(o) for o in (item.get("options") or [])][:4]
        if len(opts) < 2:
            continue
        try:
            ans = int(item.get("answer", 0))
        except Exception:
            ans = 0
        ans = max(0, min(ans, len(opts) - 1))
        fixed.append({"q": str(item.get("q", ""))[:400], "options": opts, "answer": ans,
                      "why": str(item.get("why", ""))[:300]})
    data["quiz"] = fixed
    data["cards"] = [{"front": str(c.get("front", ""))[:200], "back": str(c.get("back", ""))[:400]}
                     for c in data.get("cards", []) if isinstance(c, dict)][:16]
    return data, "ai"

def topics_from(text, filename, subjects):
    names = [x["name"] for x in subjects]
    prompt = (
        "أنت مدرّس مصري. اقرا محتوى الملف الدراسي ده وحدد: المادة الدراسية، والدروس اللي بيغطيها.\n"
        "المواد الموجودة عند الطالب: " + ("، ".join(names) if names else "(مفيش)") + "\n"
        "لو الملف تابع لواحدة من المواد دي اكتب اسمها بالظبط زي ما هو، لو مش تابع لأي واحدة اكتب اسم مادة مناسب جديد.\n"
        "اكتب من 4 لـ 8 دروس بأسماء قصيرة (من 3 لـ 7 كلمات) بالعربي، مستمدة من محتوى الملف نفسه.\n"
        "أسماء الدروس بالعربي دايمًا حتى لو الملف إنجليزي، ولو فيه مصطلح إنجليزي مهم حطه بين قوسين في آخر الاسم.\n"
        'وكمان اكتب "about": سطر أو اتنين بالعربي يوضح المادة دي بتغطي إيه، من محتوى الملف.\n'
        'رجّع JSON فقط: {"subject": "اسم المادة", "about": "...", "lessons": ["درس 1", "درس 2"]}\n\n'
        "اسم الملف: " + filename + "\nالمحتوى:\n" + clean(text)[:9000]
    )
    data = parse_json(ai_chat([{"role": "user", "content": prompt}], json_mode=True, max_tokens=700, temperature=0.2))
    if not data:
        return None
    subj = str(data.get("subject") or "").strip()[:60]
    lessons = [str(x).strip()[:90] for x in (data.get("lessons") or []) if str(x).strip()][:8]
    if not subj or not lessons:
        return None
    return {"subject": subj, "lessons": lessons, "about": str(data.get("about") or "").strip()[:400]}

AR_FOLD = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه", "ؤ": "و", "ئ": "ي", "ـ": ""})


def norm_ar(x):
    x = (x or "").translate(AR_FOLD).lower()
    x = re.sub(r"[\u064B-\u0652]", "", x)
    words = []
    for w in re.split(r"[^\w\u0600-\u06FF]+", x):
        if not w:
            continue
        if w.startswith("ال") and len(w) > 3:
            w = w[2:]
        words.append(w)
    return " ".join(words)


def excerpt_for(title, text, limit=800):
    """Pull the part of the file that talks about this lesson, so the lesson shows the file's own words."""
    if not text:
        return ""
    parts = [p.strip() for p in re.split(r"(?<=[.!؟:؛])\s+|\n+", text) if len(p.strip()) > 30]
    if not parts:
        return text.strip()[:limit]
    keys = [w for w in norm_ar(title).split() if len(w) >= 3]
    scored = []
    for i, p in enumerate(parts):
        np = norm_ar(p)
        sc = sum(1 for k in keys if k in np)
        scored.append((sc, i, p))
    hits = [b for b in scored if b[0] > 0]
    if hits:
        top = max(b[0] for b in hits)
        seeds = [b[1] for b in hits if b[0] >= max(1, top - 1)][:3]
    else:
        seeds = []
    if seeds:
        idxs = set()
        for i in seeds:
            for j in (i - 1, i, i + 1):
                if 0 <= j < len(parts):
                    idxs.add(j)
        picked = [parts[j] for j in sorted(idxs)][:6]
    else:
        picked = parts[:5]
    out = " ".join(picked)
    return out[:limit]


def best_source_text(uid, title):
    """Find the stored file text that talks about this lesson, so the lesson can show the file's own words."""
    keys = [w for w in norm_ar(title).split() if len(w) >= 3]
    if not keys:
        return ""
    try:
        rows = sql("SELECT text FROM materials WHERE user_id = ? AND text IS NOT NULL AND text <> '' "
                   "ORDER BY id DESC LIMIT 8", (uid,))
    except Exception:
        return ""
    best, score = "", 0
    for r in rows:
        tx = r.get("text") or ""
        nt = norm_ar(tx)
        sc = sum(1 for k in keys if k in nt)
        if sc > score:
            best, score = tx, sc
    return best if score else ""


def apply_topics(uid, subject_name, lesson_titles, text="", about=""):
    subs = sql("SELECT * FROM subjects WHERE user_id = ?", (uid,))
    nname = norm_ar(subject_name)
    target = None
    for x in subs:
        nx = norm_ar(x["name"])
        if nx == nname or (len(nx) >= 4 and (nx in nname or nname in nx)):
            target = x
            break
    if target is None:
        sql("INSERT INTO subjects (user_id, name, created_at, summary) VALUES (?,?,?,?)",
            (uid, subject_name, now(), (about or "")[:400]), write=True)
        target = sql("SELECT * FROM subjects WHERE user_id = ? ORDER BY id DESC", (uid,), one=True)
    elif about and not (target.get("summary") or ""):
        sql("UPDATE subjects SET summary = ? WHERE id = ?", (about[:400], target["id"]), write=True)
    existing = [norm_ar(x["title"]) for x in sql("SELECT title FROM lessons WHERE user_id = ?", (uid,))]
    added = []
    for t in lesson_titles:
        if norm_ar(t) in existing:
            continue
        body = excerpt_for(t, text)
        sql("INSERT INTO lessons (user_id, subject_id, title, status, updated_at, body, origin) "
            "VALUES (?,?,?,?,?,?,?)",
            (uid, target["id"], t, "todo", now(), body, "file" if body else ""), write=True)
        existing.append(norm_ar(t))
        added.append(t)
    return target["name"], added

def lesson_body_ai(title, subject, summary=""):
    prompt = (
        "أنت مدرّس مصري. اكتب شرح مبسط لدرس «" + title + "» في مادة «" + subject + "» لطالب في تانية إعدادي.\n"
        + (("المادة بتغطي: " + summary + "\n") if summary else "")
        + "الشرح من 4 لـ 6 سطر، بأسلوب سهل وبمثال واحد لو ينفع. من معرفتك العامة، مش من ملف الطالب.\n"
        'رجّع JSON فقط: {"body": "الشرح هنا"}'
    )
    data = parse_json(ai_chat([{"role": "user", "content": prompt}], json_mode=True, max_tokens=700, temperature=0.5))
    if data and data.get("body"):
        return str(data["body"]).strip()[:2000]
    return ""


# ---------------- study mode AI ----------------
def ask_question(lesson, subject, context=""):
    prompt = (
        "أنت مدرّس مصري بيذاكر مع طالب في تانية إعدادي. الدرس: «" + lesson + "» والمادة: «" + subject + "».\n"
        + (("محتوى الملف اللي ذاكره الطالب:\n" + context[:4000] + "\n") if context else "")
        + "اسأل سؤال واحد قصير يتأكد إنه فهم الدرس (مش سؤال حفظ أرقام).\n"
        'رجّع JSON فقط: {"question": "...", "expected": "الإجابة النموذجية في سطرين", "hint": "تلميح قصير"}'
    )
    data = parse_json(ai_chat([{"role": "user", "content": prompt}], json_mode=True, max_tokens=500, temperature=0.6))
    if data and data.get("question"):
        return {"question": str(data["question"])[:400],
                "expected": str(data.get("expected", ""))[:800],
                "hint": str(data.get("hint", ""))[:200], "engine": "ai"}
    return {"question": "اكتب أهم فكرة اتعلّمتها في درس «" + lesson + "» وإزاي تستخدمها في مسألة.",
            "expected": "", "hint": "اكتب اللي فهمته بكلامك.", "engine": "local"}

def grade_answer(question, expected, answer, subject):
    prompt = (
        "أنت مدرّس مصري. المادة: «" + subject + "».\nالسؤال: " + question +
        "\nالإجابة النموذجية: " + (expected or "(غير محددة)") +
        "\nإجابة الطالب: " + answer + "\n"
        "قيّم الإجابة: صح لو المعنى صحيح حتى لو الصيغة مختلفة.\n"
        'رجّع JSON فقط: {"correct": true أو false, "feedback": "تعليق قصير جدًا", '
        '"explain": "لو غلط: إعادة شرح مبسطة للجزء اللي غلط فيه في 3-5 جمل + مثال"}'
    )
    data = parse_json(ai_chat([{"role": "user", "content": prompt}], json_mode=True, max_tokens=700, temperature=0.3))
    if data and "correct" in data:
        return {"correct": bool(data.get("correct")), "feedback": str(data.get("feedback", ""))[:400],
                "explain": str(data.get("explain", ""))[:1500], "engine": "ai"}
    a, e = (answer or "").lower(), (expected or "").lower()
    words = set(w for w in re.findall(r"\w{4,}", e))
    hit = sum(1 for w in words if w in a)
    ok = bool(answer.strip()) and (len(answer.strip()) > 25 if not words else hit >= max(1, len(words) // 3))
    return {"correct": ok, "feedback": "تم التقييم بالكلمات المفتاحية." if ok else "الإجابة ناقصة.",
            "explain": "" if ok else "راجع الجزء ده من الدرس تاني: " + (expected or question),
            "engine": "local"}

# ---------------- helpers ----------------
def now():
    return datetime.utcnow().isoformat(timespec="seconds")

def seed(uid):
    rows = [("رياضيات", ["الأعداد النسبية", "الحدود والمقادير الجبرية", "المعادلات", "الهندسة التحليلية"]),
            ("علوم", ["المادة وتركيبها", "الجدول الدوري", "الضوء والصوت"]),
            ("لغة عربية", ["النحو: المبتدأ والخبر", "البلاغة: التشبيه", "قصة القراءة"]),
            ("English", ["Unit 1 Vocabulary", "Unit 2 Grammar", "Writing a paragraph"]),
            ("دراسات اجتماعية", ["جغرافيا مصر", "تاريخ مصر الحديث"])]
    for name, lessons in rows:
        sql("INSERT INTO subjects (user_id, name, created_at) VALUES (?,?,?)", (uid, name, now()), write=True)
        sid = sql("SELECT id FROM subjects WHERE user_id = ? ORDER BY id DESC", (uid,), one=True)["id"]
        for t in lessons:
            sql("INSERT INTO lessons (user_id, subject_id, title, status, updated_at) VALUES (?,?,?,?,?)",
                (uid, sid, t, "todo", now()), write=True)

def progress(uid):
    total = sql("SELECT COUNT(*) AS c FROM lessons WHERE user_id = ?", (uid,), one=True)["c"]
    done = sql("SELECT COUNT(*) AS c FROM lessons WHERE user_id = ? AND status = 'done'", (uid,), one=True)["c"]
    return int(done or 0), int(total or 0)

def mode_stats(uid):
    row = sql("SELECT SUM(CASE WHEN correct = 1 THEN 1 ELSE 0 END) AS ok, "
              "SUM(CASE WHEN correct = 0 THEN 1 ELSE 0 END) AS bad FROM checks WHERE user_id = ?",
              (uid,), one=True) or {}
    ok = int(row.get("ok") or 0); bad = int(row.get("bad") or 0)
    days = [r["d"] for r in sql("SELECT DISTINCT substr(created_at, 1, 10) AS d FROM checks "
                                "WHERE user_id = ? ORDER BY d DESC", (uid,))]
    streak = 0
    d = cairo_today()
    if days and days[0] != d.isoformat():
        d = d - timedelta(days=1)
    for x in days:
        if x == d.isoformat():
            streak += 1
            d = d - timedelta(days=1)
        elif x < d.isoformat():
            break
    return {"ok": ok, "bad": bad, "streak": streak, "total": ok + bad,
            "pct": int(ok * 100 / (ok + bad)) if (ok + bad) else 0}

def latest_context(uid):
    m = sql("SELECT summary FROM materials WHERE user_id = ? ORDER BY id DESC", (uid,), one=True)
    return (m or {}).get("summary") or ""

# ---------------- routes: auth ----------------
@app.route("/")
def index():
    if current_user():
        return redirect("/home")
    return landing_page()

@app.route("/signup", methods=["GET", "POST"])
def signup():
    err = ""
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        email = (request.form.get("email") or "").strip().lower()
        pw = request.form.get("password") or ""
        if len(username) < 3:
            err = "اسم المستخدم لازم 3 حروف على الأقل"
        elif "@" not in email or "." not in email:
            err = "اكتب إيميل صحيح"
        elif len(pw) < 6:
            err = "كلمة السر لازم 6 حروف على الأقل"
        elif sql("SELECT id FROM users WHERE username = ?", (username,), one=True):
            err = "اسم المستخدم ده محجوز، جرّب اسم تاني"
        elif sql("SELECT id FROM users WHERE email = ?", (email,), one=True):
            err = "الإيميل ده مسجل قبل كده"
        if not err:
            sql("INSERT INTO users (username, email, pw, created_at) VALUES (?,?,?,?)",
                (username, email, hash_pw(pw), now()), write=True)
            u = sql("SELECT * FROM users WHERE username = ?", (username,), one=True)
            session["uid"] = u["id"]
            seed(u["id"])
            return redirect("/home")
    return auth_page("signup", err)

@app.route("/login", methods=["GET", "POST"])
def login():
    err = ""
    if request.method == "POST":
        who = (request.form.get("who") or "").strip()
        pw = request.form.get("password") or ""
        u = sql("SELECT * FROM users WHERE username = ? OR email = ?", (who, who.lower()), one=True)
        if u and check_pw(pw, u["pw"]):
            session["uid"] = u["id"]
            return redirect("/home")
        err = "اسم المستخدم أو كلمة السر غلط"
    return auth_page("login", err)

@app.route("/logout")
def logout():
    session.clear()
    return redirect("/")

# ---------------- routes: main pages ----------------
@app.route("/home")
@login_required
def home():
    u = current_user()
    done, total = progress(u["id"])
    pct = int(done * 100 / total) if total else 0
    subs = sql("SELECT * FROM subjects WHERE user_id = ? ORDER BY id", (u["id"],))
    mats = sql("SELECT id, filename, created_at, engine FROM materials WHERE user_id = ? ORDER BY id DESC LIMIT 3", (u["id"],))
    nextl = sql("SELECT l.title, s.name FROM lessons l JOIN subjects s ON s.id = l.subject_id "
                "WHERE l.user_id = ? AND l.status = 'todo' ORDER BY l.id LIMIT 3", (u["id"],))
    hw = sql("SELECT * FROM hw WHERE user_id = ? AND done = 0 AND due_date <> '' ORDER BY due_date LIMIT 4", (u["id"],))
    return home_page(u, done, total, pct, subs, mats, nextl, hw)

@app.route("/study")
@login_required
def study():
    u = current_user()
    subs = sql("SELECT * FROM subjects WHERE user_id = ? ORDER BY id", (u["id"],))
    data = []
    for s in subs:
        ls = sql("SELECT * FROM lessons WHERE subject_id = ? ORDER BY id", (s["id"],))
        d = sum(1 for l in ls if l["status"] == "done")
        data.append({"s": s, "lessons": ls, "done": d, "total": len(ls),
                     "pct": int(d * 100 / len(ls)) if ls else 0})
    done, total = progress(u["id"])
    return study_page(u, data, done, total)

@app.route("/subject/<int:sid>")
@login_required
def subject(sid):
    u = current_user()
    s = sql("SELECT * FROM subjects WHERE id = ? AND user_id = ?", (sid, u["id"]), one=True)
    if not s:
        abort(404)
    ls = sql("SELECT * FROM lessons WHERE subject_id = ? ORDER BY id", (sid,))
    return subject_page(u, s, ls)


@app.route("/lesson/<int:lid>")
@login_required
def lesson(lid):
    u = current_user()
    l = sql("SELECT * FROM lessons WHERE id = ? AND user_id = ?", (lid, u["id"]), one=True)
    if not l:
        abort(404)
    s = sql("SELECT * FROM subjects WHERE id = ?", (l["subject_id"],), one=True) or {}
    alls = sql("SELECT id, title, status FROM lessons WHERE subject_id = ? ORDER BY id", (l["subject_id"],))
    pos = next((i for i, x in enumerate(alls) if x["id"] == lid), 0)
    body, origin = (l.get("body") or ""), (l.get("origin") or "")
    if len(body) < 250:
        src = best_source_text(u["id"], l["title"])
        if src:
            better = excerpt_for(l["title"], src, 900)
            if len(better) > len(body):
                body, origin = better, "file"
                sql("UPDATE lessons SET body = ?, origin = ? WHERE id = ?", (body, origin, lid), write=True)
    if not body:
        body = lesson_body_ai(l["title"], s.get("name", ""), s.get("summary") or "")
        if body:
            origin = "ai"
            sql("UPDATE lessons SET body = ?, origin = ? WHERE id = ?", (body, origin, lid), write=True)
    return lesson_page(u, l, s, body, origin, alls, pos)


@app.route("/study/subject", methods=["POST"])
@login_required
def add_subject():
    u = current_user()
    name = (request.form.get("name") or "").strip()
    if name:
        sql("INSERT INTO subjects (user_id, name, created_at) VALUES (?,?,?)", (u["id"], name[:60], now()), write=True)
    return redirect("/study")

@app.route("/study/lesson", methods=["POST"])
@login_required
def add_lesson():
    u = current_user()
    sid = request.form.get("subject_id", type=int)
    title = (request.form.get("title") or "").strip()
    if sid and title:
        own = sql("SELECT id FROM subjects WHERE id = ? AND user_id = ?", (sid, u["id"]), one=True)
        if own:
            sql("INSERT INTO lessons (user_id, subject_id, title, status, updated_at) VALUES (?,?,?,?,?)",
                (u["id"], sid, title[:120], "todo", now()), write=True)
    return redirect("/study")

@app.route("/study/lesson/<int:lid>/toggle", methods=["POST"])
@login_required
def toggle_lesson(lid):
    u = current_user()
    l = sql("SELECT * FROM lessons WHERE id = ? AND user_id = ?", (lid, u["id"]), one=True)
    if l:
        new = "todo" if l["status"] == "done" else "done"
        sql("UPDATE lessons SET status = ?, updated_at = ? WHERE id = ?", (new, now(), lid), write=True)
    return redirect(request.form.get("back") or "/study")

@app.route("/study/lesson/<int:lid>/delete", methods=["POST"])
@login_required
def del_lesson(lid):
    u = current_user()
    sql("DELETE FROM lessons WHERE id = ? AND user_id = ?", (lid, u["id"]), write=True)
    return redirect("/study")

@app.route("/study/subject/<int:sid>/delete", methods=["POST"])
@login_required
def del_subject(sid):
    u = current_user()
    sql("DELETE FROM lessons WHERE subject_id = ? AND user_id = ?", (sid, u["id"]), write=True)
    sql("DELETE FROM subjects WHERE id = ? AND user_id = ?", (sid, u["id"]), write=True)
    return redirect("/study")

@app.route("/study-mode/toggle", methods=["POST"])
@login_required
def toggle_mode():
    u = current_user()
    sql("UPDATE users SET study_mode = ? WHERE id = ?", (0 if u["study_mode"] else 1, u["id"]), write=True)
    return redirect(request.form.get("back") or "/home")

def process_material(uid, mid, path, filename):
    with app.app_context():
        try:
            with open(path, "rb") as fh:
                blob = fh.read()
            notes = []
            text, pages = extract_text(filename, blob, notes)
            text = clean(text)
            note = " ".join([n for n in notes if n])[:400]
            if len(text) < 60:
                sql("UPDATE materials SET status = 'error', note = ? WHERE id = ?",
                    (note or "مش قادر أطلع نص من الملف ده. لو الملف صور، جرّب صوّر الصفحات أوضح.", mid), write=True)
                return
            data, engine = make_material(text, filename)
            added_subject, added_lessons = "", "[]"
            try:
                subs = sql("SELECT name FROM subjects WHERE user_id = ?", (uid,))
                topics = topics_from(text, filename, subs)
                if topics:
                    nm, added = apply_topics(uid, topics["subject"], topics["lessons"], text=text,
                                             about=topics.get("about", ""))
                    added_subject, added_lessons = nm, json.dumps(added, ensure_ascii=False)
            except Exception as e:
                print("topics failed:", e)
            sql("UPDATE materials SET text = ?, pages = ?, summary = ?, cards = ?, quiz = ?, engine = ?, "
                "added_subject = ?, added_lessons = ?, note = ?, extra = ?, status = 'ready' WHERE id = ?",
                (text[:20000], pages, data.get("summary", ""), json.dumps(data.get("cards", []), ensure_ascii=False),
                 json.dumps(data.get("quiz", []), ensure_ascii=False), engine, added_subject, added_lessons, note,
                 json.dumps(data.get("extra", []), ensure_ascii=False), mid), write=True)
        except Exception as e:
            print("process failed:", e)
            try:
                sql("UPDATE materials SET status = 'error' WHERE id = ?", (mid,), write=True)
            except Exception:
                pass
        finally:
            try:
                os.remove(path)
            except Exception:
                pass

# ---------------- routes: box ----------------
@app.route("/box")
@login_required
def box():
    u = current_user()
    mats = sql("SELECT id, filename, pages, engine, created_at, status FROM materials WHERE user_id = ? ORDER BY id DESC", (u["id"],))
    return box_page(u, mats, request.args.get("err", ""))

@app.route("/box/upload", methods=["POST"])
@login_required
def upload():
    u = current_user()
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"error": "nofile"}), 400
    ext = os.path.splitext(f.filename)[1].lower()[:8]
    path = os.path.join(UPLOAD_DIR, uuid.uuid4().hex + ext)
    f.save(path)
    sql("INSERT INTO materials (user_id, filename, pages, summary, cards, quiz, engine, created_at, status) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (u["id"], f.filename[:120], 0, "", "[]", "[]", "", now(), "processing"), write=True)
    row = sql("SELECT id FROM materials WHERE user_id = ? ORDER BY id DESC", (u["id"],), one=True)
    mid = row["id"]
    threading.Thread(target=process_material, args=(u["id"], mid, path, f.filename), daemon=True).start()
    return jsonify({"id": mid})

@app.route("/box/<int:mid>/status")
@login_required
def box_status(mid):
    u = current_user()
    m = sql("SELECT status FROM materials WHERE id = ? AND user_id = ?", (mid, u["id"]), one=True)
    if not m:
        return jsonify({"error": "notfound"}), 404
    return jsonify({"status": m["status"] or "ready", "url": "/box/%d" % mid})

@app.route("/box/<int:mid>")
@login_required
def material(mid):
    u = current_user()
    m = sql("SELECT * FROM materials WHERE id = ? AND user_id = ?", (mid, u["id"]), one=True)
    if not m:
        abort(404)
    if (m.get("status") or "ready") == "processing":
        body = ("<div class='hero'><h1>📄 " + esc(m["filename"]) + "</h1>"
                "<p class='muted'>الـ AI بيقرا الملف وبيعمل الفلاش كاردز والكويز والتلخيص…</p></div>"
                "<div class='card' style='text-align:center'><div class='spin'></div>"
                "<p class='muted'>الصفحة هتتحدّث لوحدها أول ما يخلص.</p></div>"
                "<script>setTimeout(function(){location.reload();},3000);</script>")
        return base("بيتعالج", body, "box")
    if (m.get("status") or "ready") == "error":
        body = ("<div class='hero'><h1>📄 " + esc(m["filename"]) + "</h1></div>"
                "<div class='err'>مش قادر أقرا نص من الملف ده (يمكن صور بس أو ملف تالف). جرّب PDF فيه نص.</div>"
                "<a class='btn ghost wide' href='/box'>رجوع للصندوق</a>")
        return base("متعذّر", body, "box")
    cards = json.loads(m["cards"] or "[]")
    quiz = json.loads(m["quiz"] or "[]")
    return material_page(u, m, cards, quiz)

@app.route("/box/<int:mid>/delete", methods=["POST"])
@login_required
def del_material(mid):
    u = current_user()
    sql("DELETE FROM materials WHERE id = ? AND user_id = ?", (mid, u["id"]), write=True)
    return redirect("/box")

# ---------------- study mode: series of questions ----------------
def ask_set(lesson, subject, n=5):
    prompt = ("أنت مدرّس مصري بيذاكر مع طالب في تانية إعدادي. الدرس: «" + lesson + "» من مادة «" + subject + "».\n"
              "اعمل " + str(n) + " أسئلة قصيرة متدرجة على الدرس (من الأسهل للأصعب)، كل سؤال بيتأكد إنه فهم جزء.\n"
              'رجّع JSON فقط: {"questions": [{"question": "...", "expected": "الإجابة النموذجية في سطرين", "hint": "تلميح قصير"}]}')
    data = parse_json(ai_chat([{"role": "user", "content": prompt}], json_mode=True, max_tokens=1400, temperature=0.6))
    out = []
    if data and isinstance(data.get("questions"), list):
        for q in data["questions"][:n]:
            if isinstance(q, dict) and q.get("question"):
                out.append({"question": str(q["question"])[:400],
                            "expected": str(q.get("expected", ""))[:800],
                            "hint": str(q.get("hint", ""))[:200]})
    if not out:
        out = [{"question": "اكتب أهم فكرة اتعلّمتها في درس «" + lesson + "» وإزاي تستخدمها في مسألة.",
                "expected": "", "hint": "اكتب اللي فهمته بكلامك."},
               {"question": "اذكر مثال من حياتك يوضح درس «" + lesson + "».", "expected": "", "hint": ""},
               {"question": "إيه أصعب جزء في درس «" + lesson + "» وليه؟", "expected": "", "hint": ""}]
    return out

def load_set(uid, sid):
    st = sql("SELECT * FROM sets WHERE id = ? AND user_id = ?", (sid, uid), one=True)
    if not st:
        return None
    rows = sql("SELECT * FROM qs WHERE set_id = ? ORDER BY pos", (sid,))
    nxt = None
    for q in rows:
        if not q["done"]:
            nxt = q
            break
    return {"set": st, "qs": rows, "next": nxt,
            "index": (nxt["pos"] + 1) if nxt else st["total"],
            "done_count": sum(1 for q in rows if q["done"])}

@app.route("/study-mode")
@login_required
def study_mode():
    u = current_user()
    sid = request.args.get("s", type=int)
    cur = load_set(u["id"], sid) if sid else None
    lessons = sql("SELECT l.id, l.title, s.name AS subject FROM lessons l JOIN subjects s ON s.id = l.subject_id "
                  "WHERE l.user_id = ? ORDER BY s.id, l.id", (u["id"],))
    recent = sql("SELECT * FROM sets WHERE user_id = ? ORDER BY id DESC LIMIT 5", (u["id"],))
    return mode_page(u, lessons, cur, None, mode_stats(u["id"]), recent)

@app.route("/study-mode/start", methods=["POST"])
@login_required
def mode_start():
    u = current_user()
    lid = request.form.get("lesson_id", type=int)
    l = sql("SELECT l.title, s.name AS subject FROM lessons l JOIN subjects s ON s.id = l.subject_id "
            "WHERE l.id = ? AND l.user_id = ?", (lid, u["id"]), one=True)
    if not l:
        return redirect("/study-mode")
    items = ask_set(l["title"], l["subject"], 5)
    if not items:
        items = ask_set(l["title"], l["subject"], 5)
    if not items:
        return redirect("/study-mode?err=1")
    sql("INSERT INTO sets (user_id, lesson_id, subject, lesson, total, pos, created_at) VALUES (?,?,?,?,?,0,?)",
        (u["id"], lid, l["subject"], l["title"], len(items), now()), write=True)
    st = sql("SELECT id FROM sets WHERE user_id = ? ORDER BY id DESC", (u["id"],), one=True)
    for i, q in enumerate(items):
        sql("INSERT INTO qs (set_id, user_id, pos, question, expected, done) VALUES (?,?,?,?,?,0)",
            (st["id"], u["id"], i, q["question"], q["expected"] + ("\nتلميح: " + q["hint"] if q["hint"] else "")), write=True)
    return redirect("/study-mode?s=%d" % st["id"])

@app.route("/study-mode/answer", methods=["POST"])
@login_required
def mode_answer():
    u = current_user()
    sid = request.form.get("set_id", type=int)
    qid = request.form.get("qid", type=int)
    answer = (request.form.get("answer") or "").strip()
    q = sql("SELECT * FROM qs WHERE id = ? AND user_id = ?", (qid, u["id"]), one=True)
    st = sql("SELECT * FROM sets WHERE id = ? AND user_id = ?", (sid, u["id"]), one=True)
    if not q or not st:
        return redirect("/study-mode")
    res = grade_answer(q["question"], q["expected"], answer, st["subject"])
    sql("INSERT INTO checks (user_id, correct, created_at) VALUES (?,?,?)",
        (u["id"], 1 if res["correct"] else 0, now()), write=True)
    if res["correct"]:
        sql("UPDATE qs SET done = 1 WHERE id = ?", (qid,), write=True)
        left = sql("SELECT COUNT(*) AS c FROM qs WHERE set_id = ? AND done = 0", (sid,), one=True)["c"]
        sql("UPDATE sets SET pos = ? WHERE id = ?", (st["total"] - int(left), sid), write=True)
        if int(left) == 0:
            sql("UPDATE lessons SET status = 'done', updated_at = ? WHERE id = ? AND user_id = ?",
                (now(), st["lesson_id"], u["id"]), write=True)
    cur = load_set(u["id"], sid)
    lessons = sql("SELECT l.id, l.title, s.name AS subject FROM lessons l JOIN subjects s ON s.id = l.subject_id "
                  "WHERE l.user_id = ? ORDER BY s.id, l.id", (u["id"],))
    recent = sql("SELECT * FROM sets WHERE user_id = ? ORDER BY id DESC LIMIT 5", (u["id"],))
    return mode_page(u, lessons, cur, {"answer": answer, "res": res, "qid": qid}, mode_stats(u["id"]), recent)

# ---------------- routes: homework ----------------
@app.route("/homework")
@login_required
def homework():
    u = current_user()
    rows = sql("SELECT * FROM hw WHERE user_id = ? ORDER BY done, due_date", (u["id"],))
    return homework_page(u, rows)

@app.route("/homework/add", methods=["POST"])
@login_required
def hw_add():
    u = current_user()
    title = (request.form.get("title") or "").strip()
    subject = (request.form.get("subject") or "").strip()
    due = (request.form.get("due_date") or "").strip()
    if title:
        sql("INSERT INTO hw (user_id, title, subject, due_date, done, created_at) VALUES (?,?,?,?,0,?)",
            (u["id"], title[:120], subject[:60], due[:10], now()), write=True)
    return redirect("/homework")

@app.route("/homework/<int:hid>/toggle", methods=["POST"])
@login_required
def hw_toggle(hid):
    u = current_user()
    r = sql("SELECT * FROM hw WHERE id = ? AND user_id = ?", (hid, u["id"]), one=True)
    if r:
        sql("UPDATE hw SET done = ? WHERE id = ?", (0 if r["done"] else 1, hid), write=True)
    return redirect(request.form.get("back") or "/homework")

@app.route("/homework/<int:hid>/delete", methods=["POST"])
@login_required
def hw_del(hid):
    u = current_user()
    sql("DELETE FROM hw WHERE id = ? AND user_id = ?", (hid, u["id"]), write=True)
    return redirect("/homework")

# ---------------- routes: chat ----------------
@app.route("/chat")
@login_required
def chat():
    u = current_user()
    rows = sql("SELECT * FROM msgs WHERE user_id = ? ORDER BY id", (u["id"],))
    mats = sql("SELECT filename FROM materials WHERE user_id = ? ORDER BY id DESC LIMIT 5", (u["id"],))
    return chat_page(u, rows, mats)

@app.route("/chat/send", methods=["POST"])
@login_required
def chat_send():
    u = current_user()
    text = (request.form.get("text") or "").strip()
    if not text:
        return jsonify({"reply": ""})
    sql("INSERT INTO msgs (user_id, role, body, created_at) VALUES (?,?,?,?)",
        (u["id"], "user", text[:2000], now()), write=True)
    mats = sql("SELECT filename, summary FROM materials WHERE user_id = ? ORDER BY id DESC LIMIT 3", (u["id"],))
    ctx = ""
    for m in mats:
        ctx += "\n\n[ملف: " + m["filename"] + "]\n" + (m["summary"] or "")[:1500]
    prompt = ("أنت «دراسة AI»، مساعد مذاكرة لطالب في تانية إعدادي، بتكلمه بالمصري وبساطة.\n"
              + ("دي ملخصات ملفاته اللي رفعها على الموقع:" + ctx + "\n" if ctx else "الطالب لسه مرفعش ملفات.\n")
              + "جاوب سؤاله من ملخصات ملفاته الأول لو ينفع، ولو مش موجود فيها جاوب من معرفتك وقول إن ده من بره ملفاته.\n"
              "خلي الإجابة مختصرة ومفيدة (٥-١٠ أسطر).\n\nسؤال الطالب: " + text[:1500])
    reply = ai_chat([{"role": "user", "content": prompt}], max_tokens=900, temperature=0.5, timeout=40)
    if not reply:
        reply = "مش قادر أوصل للـ AI دلوقتي. جرّب تاني بعد شوية."
    sql("INSERT INTO msgs (user_id, role, body, created_at) VALUES (?,?,?,?)",
        (u["id"], "ai", reply[:4000], now()), write=True)
    return jsonify({"reply": reply})

@app.route("/certificate/<int:sid>")
@login_required
def certificate(sid):
    u = current_user()
    s = sql("SELECT * FROM subjects WHERE id = ? AND user_id = ?", (sid, u["id"]), one=True)
    if not s:
        abort(404)
    ls = sql("SELECT status FROM lessons WHERE subject_id = ?", (sid,))
    done = sum(1 for l in ls if l["status"] == "done")
    total = len(ls)
    pct = int(done * 100 / total) if total else 0
    done_all, total_all = progress(u["id"])
    return certificate_page(u, s["name"], done, total, pct, done_all, total_all)

# ---------------- routes: plan ----------------
@app.route("/plan")
@login_required
def plan():
    u = current_user()
    rows = sql("SELECT * FROM plans WHERE user_id = ? ORDER BY day, start_time", (u["id"],))
    subs = sql("SELECT name FROM subjects WHERE user_id = ? ORDER BY id", (u["id"],))
    return plan_page(u, rows, subs)

@app.route("/plan/add", methods=["POST"])
@login_required
def plan_add():
    u = current_user()
    subject = (request.form.get("subject") or "").strip()[:60]
    day = (request.form.get("day") or "").strip()[:20]
    start = (request.form.get("start_time") or "").strip()[:10]
    minutes = request.form.get("minutes", type=int) or 30
    if subject and day:
        sql("INSERT INTO plans (user_id, subject, day, start_time, minutes, done) VALUES (?,?,?,?,?,0)",
            (u["id"], subject, day, start, max(5, min(minutes, 300))), write=True)
    return redirect("/plan")

@app.route("/plan/<int:pid>/toggle", methods=["POST"])
@login_required
def plan_toggle(pid):
    u = current_user()
    p = sql("SELECT * FROM plans WHERE id = ? AND user_id = ?", (pid, u["id"]), one=True)
    if p:
        sql("UPDATE plans SET done = ? WHERE id = ?", (0 if p["done"] else 1, pid), write=True)
    return redirect("/plan")

@app.route("/plan/<int:pid>/delete", methods=["POST"])
@login_required
def plan_del(pid):
    u = current_user()
    sql("DELETE FROM plans WHERE id = ? AND user_id = ?", (pid, u["id"]), write=True)
    return redirect("/plan")

@app.route("/about")
def about():
    return about_page()

# ---------------- routes: profile ----------------
@app.route("/profile")
@login_required
def profile():
    u = current_user()
    certs = sql("SELECT * FROM certs WHERE user_id = ? ORDER BY id DESC", (u["id"],))
    done, total = progress(u["id"])
    nmats = sql("SELECT COUNT(*) AS c FROM materials WHERE user_id = ?", (u["id"],), one=True)["c"]
    return profile_page(u, certs, done, total, int(nmats or 0))

@app.route("/profile/name", methods=["POST"])
@login_required
def save_name():
    u = current_user()
    nm = (request.form.get("full_name") or "").strip()[:80]
    sql("UPDATE users SET full_name = ? WHERE id = ?", (nm, u["id"]), write=True)
    return redirect("/profile")

@app.route("/profile/account", methods=["POST"])
@login_required
def save_account():
    u = current_user()
    un = (request.form.get("username") or "").strip().lower()
    em = (request.form.get("email") or "").strip().lower()
    if not re.match(r"^[a-z0-9_.\-]{3,24}$", un):
        return redirect("/profile?err=user")
    if em and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", em):
        return redirect("/profile?err=mail")
    if sql("SELECT id FROM users WHERE username = ? AND id <> ?", (un, u["id"]), one=True):
        return redirect("/profile?err=used")
    if em and sql("SELECT id FROM users WHERE email = ? AND id <> ?", (em, u["id"]), one=True):
        return redirect("/profile?err=mailused")
    sql("UPDATE users SET username = ?, email = ? WHERE id = ?", (un, em or None, u["id"]), write=True)
    return redirect("/profile?ok=1")


@app.route("/profile/password", methods=["POST"])
@login_required
def save_password():
    u = current_user()
    cur = request.form.get("current") or ""
    new = request.form.get("new") or ""
    again = request.form.get("new2") or ""
    if not check_pw(cur, u["pw"]):
        return redirect("/profile?err=pwcur")
    if len(new) < 6:
        return redirect("/profile?err=pwshort")
    if new != again:
        return redirect("/profile?err=pwmatch")
    sql("UPDATE users SET pw = ? WHERE id = ?", (hash_pw(new), u["id"]), write=True)
    return redirect("/profile?ok=pw")


@app.route("/profile/cert", methods=["POST"])
@login_required
def add_cert():
    u = current_user()
    title = (request.form.get("title") or "").strip()
    issuer = (request.form.get("issuer") or "").strip()
    year = (request.form.get("year") or "").strip()
    if title:
        sql("INSERT INTO certs (user_id, title, issuer, year) VALUES (?,?,?,?)",
            (u["id"], title[:80], issuer[:80], year[:10]), write=True)
    return redirect("/profile")

@app.route("/profile/cert/<int:cid>/delete", methods=["POST"])
@login_required
def del_cert(cid):
    u = current_user()
    sql("DELETE FROM certs WHERE id = ? AND user_id = ?", (cid, u["id"]), write=True)
    return redirect("/profile")


def about_page():
    body = """
<div class='hero'><h1>عن المشروع</h1>
<p class='muted'>دراسة AI — مساعد مذاكرة بالذكاء الاصطناعي، مشروع مدرسي.</p></div>

<div class='card'><h3>الفكرة</h3>
<p>الطالب بيدخل الموقع، بيلاقي كل حاجة تخص مذاكرته في مكان واحد: مواده ودروسه وتقدمه، والملفات
اللي بيذاكر منها. اللي بيميّز الموقع إنه مش بس بيعرض المحتوى، لكنه <b>بيحوّل الملف الدراسي</b>
(PDF أو Word أو Excel) لمواد مذاكرة جاهزة: فلاش كاردز وكويز وتلخيص، و<b>بيسأل الطالب</b>
ويصحح إجابته ويشرحله لو غلط.</p></div>

<div class='card'><h3>إيه اللي بيعمله</h3>
<div class='feat'><span class='ic'>🔐</span><div><b>حساب شخصي</b><div class='muted'>تسجيل حساب وتسجيل دخول، كلمة السر محفوظة مشفّرة (PBKDF2-SHA256) مش نص عادي.</div></div></div>
<div class='feat'><span class='ic'>📚</span><div><b>صفحة المذاكرة</b><div class='muted'>المواد والدروس، تعليم الدرس اللي خلص، نسبة إنجاز لكل مادة، ورسم بياني بيوضح الفرق بين المواد.</div></div></div>
<div class='feat'><span class='ic'>📦</span><div><b>الصندوق</b><div class='muted'>ترفع ملف، الموقع يستخرج النص منه، والذكاء الاصطناعي يرجّع فلاش كاردز وكويز وتلخيص بالعربي.</div></div></div>
<div class='feat'><span class='ic'>🧠</span><div><b>وضع المذاكرة</b><div class='muted'>تختار الدرس، الـ AI يسألك سؤال منه. صح؟ يقولك كمّل والدرس يتسجل خلص. غلط؟ يشرحلك الجزء ده تاني. وفيه سجل إجاباتك وأيام متتالية.</div></div></div>
<div class='feat'><span class='ic'>🏅</span><div><b>شهادة إنجاز</b><div class='muted'>شهادة بتتولد من تقدمك الحقيقي (الاسم، المادة، النسبة، التاريخ) وتتحمّل كصورة PNG.</div></div></div>
<div class='feat'><span class='ic'>🗓️</span><div><b>تنظيم الوقت</b><div class='muted'>جلسات مذاكرة باليوم والساعة والمدة، وتعلّم عليها لما تخلص.</div></div></div>
</div>

<div class='card'><h3>التقنيات المستخدمة</h3>
<ul>
<li><b>الواجهة (Front end):</b> HTML وCSS وJavaScript مكتوبين من الصفر بدون أي framework، تصميم عربي RTL متوافق مع الموبايل (mobile-first)، والتفاعل لحظي بالـ JavaScript: قلب الفلاش كاردز، تصحيح الكويز فورًا، شاشة تحميل أثناء تحليل الملف، وشهادة بتترسم على Canvas وتتحمّل كصورة.</li>
<li><b>الخادم (Back end):</b> Python مع Flask، وبيشتغل في الإنتاج على Gunicorn.</li>
<li><b>قاعدة البيانات:</b> PostgreSQL. الجداول: users, subjects, lessons, materials, certs, plans, rounds, checks.</li>
<li><b>الذكاء الاصطناعي:</b> Google Gemini API، مع Groq كخطة بديلة، ومُلخّص محلي (استخراجي) لو الاتنين مش متاحين.</li>
<li><b>استخراج النص من الملفات:</b> مكتبات pypdf وPyMuPDF وpython-docx وopenpyxl، وموديل بيقرا الصور للصفحات اللي مفيهاش نص.</li>
<li><b>النشر:</b> الكود على GitHub، والنشر التلقائي على Render عند كل تحديث.</li>
</ul></div>

<div class='card'><h3>الذكاء الاصطناعي شغال إزاي؟</h3>
<p>الموقع بيستخدم الـ AI في ثلاث مهام، وكل مهمة ليها طلب (prompt) محدد وبيرجّع <b>JSON</b>
منظّم بدل كلام حر، عشان الكود يقدر يعرضه صح:</p>
<ol>
<li><b>تحليل الملف:</b> بعد استخراج النص، الـ AI بياخده ويطلّع منه: تلخيص، نقاط مهمة، فلاش كاردز (سؤال/إجابة)، وكويز (سؤال + 4 اختيارات + الإجابة الصح + سبب).</li>
<li><b>توليد السؤال:</b> وضع المذاكرة يبعت اسم المادة والدرس، والـ AI يرجّع سؤال واحد وإجابة نموذجية وتلميح.</li>
<li><b>تصحيح الإجابة:</b> يبعت السؤال والإجابة النموذجية وإجابة الطالب، ويرجّع: صح/غلط + تعليق + إعادة شرح للجزء الغلط.</li>
</ol>
<p>ولو الـ AI مش متاح (مشكلة شبكة أو حد الاستخدام)، الموقع ما بيقفش: بيرجع لملخص استخراجي من نص
الملف نفسه، وبيوضح للطالب إن المحتوى ده اتعمل محليًا.</p></div>

<div class='card'><h3>المشروع اتبنى إزاي؟</h3>
<p>الكود كله مكتوب في ملف واحد منظم (app.py) فيه: طبقة قاعدة بيانات صغيرة بتشتغل على PostgreSQL
ومحليًا على SQLite، ونظام جلسات وكلمات سر مشفّرة، وواجهات REST بسيطة، وقوالب HTML متولدة من
دوال Python. المشروع منشور على استضافة مجانية، وقاعدة البيانات على نفس الاستضافة.</p></div>

<div class='card'><h3>حدود المشروع (بصراحة)</h3>
<ul>
<li>النسخة المجانية من الاستضافة بتنام بعد فترة خمول، فأول فتح ممكن ياخد من 30 لـ 60 ثانية.</li>
<li>جودة الكويز والفلاش كاردز بتعتمد على جودة النص المستخرج. الملفات المصوّرة (سكانر) بتتقري بالصور: أي صفحة مفيهاش نص بتتحوّل صورة وبتتبعت لموديل بيشوفها ويقراها. الحد 24 صفحة مصوّرة في الملف الواحد، ولو الملف أطول بيتكتب كده على صفحة الملف.</li>
<li>تنظيم الوقت يدوي، الموقع ما بيولّدش خطة مذاكرة لوحده.</li>
</ul></div>

<div class='card'><a class='btn wide' href='/home'>ابدأ المذاكرة</a></div>
"""
    return base("عن المشروع", body, "about", logged=False)

CERT_JS = """
(function(){
  var d=document.getElementById('certdata'); var cv=document.getElementById('cert');
  if(!d||!cv) return;
  var ctx=cv.getContext('2d'), W=cv.width, H=cv.height;
  function draw(){
    var g=ctx.createLinearGradient(0,0,W,H);
    g.addColorStop(0,'#052a1b'); g.addColorStop(1,'#0b4a32');
    ctx.fillStyle=g; ctx.fillRect(0,0,W,H);
    ctx.strokeStyle='#34d399'; ctx.lineWidth=12; ctx.strokeRect(28,28,W-56,H-56);
    ctx.strokeStyle='rgba(52,211,153,.4)'; ctx.lineWidth=2; ctx.strokeRect(54,54,W-108,H-108);
    ctx.direction='rtl'; ctx.textAlign='center';
    ctx.fillStyle='#a7f3d0'; ctx.font='bold 32px Cairo, sans-serif';
    ctx.fillText('دراسة AI  ·  مشروع مدرسي', W/2, 140);
    ctx.fillStyle='#eafff6'; ctx.font='bold 76px Cairo, sans-serif';
    ctx.fillText('شهادة إنجاز', W/2, 250);
    ctx.fillStyle='#8fbfa9'; ctx.font='30px Cairo, sans-serif';
    ctx.fillText('تشهد منصة دراسة AI بأن الطالب', W/2, 330);
    ctx.fillStyle='#34d399'; ctx.font='bold 64px Cairo, sans-serif';
    ctx.fillText(d.dataset.name, W/2, 425);
    ctx.fillStyle='#eafff6'; ctx.font='34px Cairo, sans-serif';
    ctx.fillText('التقدم في مادة ' + d.dataset.subject + ': ' + d.dataset.pct + '%', W/2, 495);
    ctx.fillStyle='#c8f3e0'; ctx.font='32px Cairo, sans-serif';
    ctx.fillText('الدروس اللي خلّصها: ' + d.dataset.done + ' من ' + d.dataset.total, W/2, 548);
    ctx.fillText('التقدم الكلي على المنصة: ' + d.dataset.alldone + ' من ' + d.dataset.alltotal + ' درس', W/2, 596);
    ctx.fillText('التاريخ: ' + d.dataset.date, W/2, 646);
    ctx.strokeStyle='rgba(167,243,208,.5)'; ctx.lineWidth=1;
    ctx.beginPath(); ctx.moveTo(W/2-180,700); ctx.lineTo(W/2+180,700); ctx.stroke();
    ctx.fillStyle='#8fbfa9'; ctx.font='22px Cairo, sans-serif';
    ctx.fillText('دراسة AI — منصة مذاكرة بالذكاء الاصطناعي', W/2, 748);
    var dl=document.getElementById('dl');
    if(dl) dl.href=cv.toDataURL('image/png');
  }
  if(document.fonts && document.fonts.ready){ document.fonts.ready.then(draw); } else { draw(); }
})();
"""

def certificate_page(u, subject, done, total, pct, done_all=0, total_all=0):
    today = ar_date(cairo_today())
    data = ("<div id='certdata' data-name='" + esc(u.get("full_name") or u["username"]) + "' data-subject='" + esc(subject) +
            "' data-pct='" + str(pct) + "' data-done='" + str(done) + "' data-total='" + str(total) +
            "' data-alldone='" + str(done_all) + "' data-alltotal='" + str(total_all) +
            "' data-date='" + today + "' style='display:none'></div>")
    body = ("<div class='hero'><h1>شهادة إنجاز 🏅</h1>"
            "<p class='muted'>اتولدت من تقدمك الحقيقي في المادة دي.</p></div>"
            "<div class='card'><canvas id='cert' width='1200' height='850' "
            "style='width:100%;height:auto;border-radius:14px;display:block'></canvas>"
            + data +
            "<p class='muted' style='text-align:center;margin:12px 0 0;line-height:1.7'>مادة " + esc(subject) + " · " + str(pct) + "% · " + str(done) + " من " + str(total) + (" دروس" if 3 <= total <= 10 else " درس") +
            " · التقدم الكلي " + str(done_all) + " من " + str(total_all) + "</p>"
            "<div style='height:12px'></div>"
            "<a id='dl' class='btn wide' download='study-ai-certificate.png'>⬇️ حمّل الشهادة كصورة PNG</a>"
            "<div style='height:8px'></div>"
            "<a class='btn ghost wide' href='/study'>رجوع للمذاكرة</a></div>"
            "<script>" + CERT_JS + "</script>")
    return base("شهادة", body, "study")

# ---------------- api ----------------
@app.errorhandler(413)
def too_big(e):
    return redirect("/box?err=big")

@app.route("/api/health")
def health():
    out = {"ok": True, "db": False, "engine": "postgres" if PG else "sqlite", "ai": "none", "vision": VISION_MAX_PAGES, "grounded": True}
    try:
        sql("SELECT 1 AS x", one=True)
        out["db"] = True
    except Exception:
        pass
    if os.environ.get("GEMINI_API_KEY"):
        out["ai"] = "gemini"
    elif GROQ_KEY:
        out["ai"] = "groq"
    return jsonify(out)

@app.route("/api/cards/<int:mid>")
@login_required
def api_cards(mid):
    u = current_user()
    m = sql("SELECT cards FROM materials WHERE id = ? AND user_id = ?", (mid, u["id"]), one=True)
    if not m:
        return jsonify({"error": "not found"}), 404
    return jsonify({"cards": json.loads(m["cards"] or "[]")})

try:
    with app.app_context():
        init_db()
except Exception as _e:
    print("init_db failed:", _e)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)

# ================= UI =================
CSS = """
:root{
  --bg-0:#031810; --bg-1:#062a1c; --bg-2:#0a3526;
  --surface:#0b3124; --surface-2:#0f3f2d; --line:rgba(52,211,153,.16);
  --green:#3ee0a6; --green-2:#12b981; --green-3:#0d8a63;
  --mint:#d9fbee; --text:#e9fff6; --dim:#8fb9a7; --dim-2:#6f9a89;
  --amber:#fbbf24; --red:#f87171;
  --r-sm:12px; --r:18px; --r-lg:24px;
  --shadow:0 24px 48px -28px rgba(0,0,0,.9), 0 2px 6px rgba(0,0,0,.25);
  --shadow-btn:0 12px 26px -12px rgba(18,185,129,.75);
}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{margin:0;padding:0}
body{
  color:var(--text); line-height:1.75; min-height:100vh; padding-bottom:132px;
  font-family:'Cairo',system-ui,-apple-system,'Segoe UI',Tahoma,sans-serif;
  font-size:16px; letter-spacing:0;
  background:
    radial-gradient(900px 520px at 88% -8%, rgba(62,224,166,.20), transparent 62%),
    radial-gradient(760px 480px at -10% 12%, rgba(13,138,99,.28), transparent 58%),
    radial-gradient(600px 400px at 50% 110%, rgba(18,185,129,.14), transparent 60%),
    linear-gradient(180deg,var(--bg-0),#02120c 60%,#031a12);
}
a{color:var(--green);text-decoration:none}
h1,h2,h3{line-height:1.35;letter-spacing:-.2px}
h1{font-size:clamp(22px,6.2vw,30px);font-weight:800;margin:6px 0 8px}
h2{font-size:clamp(19px,5vw,23px);font-weight:800}
h3{font-size:clamp(16px,4.4vw,18px);font-weight:800;margin:0 0 12px;color:var(--mint)}
p{margin:0 0 10px}
.wrap{max-width:780px;margin:0 auto;padding:0 18px}
header.top{position:sticky;top:0;z-index:30;
  background:linear-gradient(180deg,rgba(3,24,16,.92),rgba(3,24,16,.66));
  backdrop-filter:blur(18px) saturate(140%);border-bottom:1px solid rgba(52,211,153,.10)}
.top .wrap{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:12px 18px}
.brand{display:flex;align-items:center;gap:11px;font-weight:800;font-size:19px;color:var(--mint)}
.logo{width:38px;height:38px;border-radius:13px;display:grid;place-items:center;font-size:19px;
  background:linear-gradient(160deg,#3ee0a6,#0d8a63);box-shadow:0 10px 22px -10px rgba(62,224,166,.9),inset 0 1px 0 rgba(255,255,255,.35)}
.hero{padding:26px 0 4px}
.hero h1{font-size:clamp(24px,7vw,34px);line-height:1.32}
.hero .muted{max-width:56ch}
.muted{color:var(--dim);font-size:14.5px}
.badge{display:inline-flex;align-items:center;gap:8px;background:rgba(62,224,166,.12);
  border:1px solid rgba(62,224,166,.35);color:#bdf7e2;border-radius:99px;padding:7px 15px;font-size:13px;font-weight:600;margin-bottom:14px}
.card{position:relative;background:linear-gradient(180deg,var(--surface),#082a1e);
  border:1px solid var(--line);border-radius:var(--r-lg);padding:20px;margin:16px 0;box-shadow:var(--shadow)}
.card::before{content:"";position:absolute;inset:0;border-radius:inherit;pointer-events:none;
  background:linear-gradient(180deg,rgba(255,255,255,.045),transparent 40%)}
.card h2,.card h3{position:relative}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:9px;border:0;cursor:pointer;
  font-family:inherit;font-weight:800;font-size:15.5px;padding:14px 20px;border-radius:15px;
  color:#03251a;background:linear-gradient(180deg,var(--green),var(--green-2));
  box-shadow:var(--shadow-btn),inset 0 1px 0 rgba(255,255,255,.4);
  transition:transform .16s ease, filter .16s ease, box-shadow .16s ease}
.btn:hover{filter:brightness(1.06);transform:translateY(-1px)}
.btn:active{transform:translateY(0) scale(.985);box-shadow:0 6px 14px -10px rgba(18,185,129,.9)}
.btn.ghost{background:rgba(255,255,255,.03);color:var(--mint);border:1px solid rgba(52,211,153,.28);box-shadow:none}
.btn.ghost:hover{background:rgba(62,224,166,.10);border-color:rgba(62,224,166,.5)}
.btn.sm{padding:9px 14px;font-size:13.5px;border-radius:12px}
.btn.wide{width:100%}
input,textarea,select{width:100%;background:#05231a;border:1px solid rgba(52,211,153,.18);color:var(--text);
  padding:13px 15px;border-radius:14px;font-family:inherit;font-size:15.5px;margin:7px 0;
  transition:border-color .15s ease, box-shadow .15s ease, background .15s ease}
input::placeholder,textarea::placeholder{color:var(--dim-2)}
input:focus,textarea:focus,select:focus{outline:none;border-color:var(--green);background:#062b20;
  box-shadow:0 0 0 4px rgba(62,224,166,.12)}
label{font-size:13.5px;color:var(--dim);font-weight:600;display:block;margin-top:8px}
.bar{height:11px;border-radius:99px;background:#05231a;border:1px solid rgba(52,211,153,.14);overflow:hidden;margin:10px 0}
.prow{display:flex;align-items:center;gap:10px;margin:12px 0}
.pname{flex:0 0 36%;font-size:14px;color:#d1fae5;line-height:1.35;overflow-wrap:anywhere;word-break:break-word}
.pbar{flex:1 1 auto;min-width:40px;height:14px;border-radius:99px;background:#05231a;border:1px solid rgba(52,211,153,.18);overflow:hidden;display:block}
.pbar > i{display:block;height:100%;border-radius:99px;background:linear-gradient(90deg,#34d399,#10b981);min-width:0}
.ppct{flex:0 0 40px;text-align:center;font-size:12px;color:#8fbfa9;font-variant-numeric:tabular-nums}
.bar > i{display:block;height:100%;border-radius:99px;
  background:linear-gradient(90deg,var(--green-2),var(--green));box-shadow:0 0 16px rgba(62,224,166,.55);transition:width .7s cubic-bezier(.2,.8,.2,1)}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(132px,1fr));gap:12px;margin:6px 0}
.grid3{grid-template-columns:repeat(3,1fr);gap:10px}
@media(max-width:420px){.grid3{grid-template-columns:repeat(3,1fr);gap:8px}.grid3 .stat b{font-size:19px}}
.stat{background:linear-gradient(180deg,#0a3325,#072a1e);border:1px solid var(--line);border-radius:var(--r);
  padding:16px 12px;text-align:center;box-shadow:inset 0 1px 0 rgba(255,255,255,.04)}
.stat b{display:block;font-size:26px;line-height:1.2;color:var(--green);font-weight:800;font-variant-numeric:tabular-nums}
.stat span{font-size:12.5px}
.chip{display:inline-block;background:rgba(255,255,255,.04);border:1px solid rgba(52,211,153,.18);
  color:var(--mint);border-radius:99px;padding:5px 13px;font-size:12.5px;margin:3px 3px 3px 0;font-weight:600}
.chip.ok{border-color:rgba(62,224,166,.5);color:#bdf7e2;background:rgba(62,224,166,.14)}
.chip.todo{border-color:rgba(251,191,36,.35);color:#fde68a;background:rgba(251,191,36,.10)}
.row{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:13px 0;
  border-bottom:1px solid rgba(52,211,153,.10)}
.row:last-child{border-bottom:0;padding-bottom:2px}
.hwrow{padding:12px 0;border-bottom:1px solid var(--line)}
.hwrow:last-child{border-bottom:0;padding-bottom:2px}
.hwrow .hwtitle{line-height:1.6}
.hwrow .hwmeta{display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin-top:9px}
.tbl{width:100%;border-collapse:collapse;margin-top:4px}
.tbl th{text-align:right;font-size:12px;color:var(--dim-2);font-weight:700;padding:8px 4px;border-bottom:1px solid var(--line)}
.tbl td{padding:11px 4px;border-bottom:1px solid var(--line);font-size:14px;vertical-align:middle}
.tbl tr:last-child td{border-bottom:0}
.tbl .num{width:30px;color:var(--dim-2);font-variant-numeric:tabular-nums}
.tbl a{font-weight:700;color:var(--text);text-decoration:none}
.tbl .st{font-size:12px;white-space:nowrap;border-radius:99px;padding:4px 9px;border:1px solid var(--line);color:var(--mint)}
.tbl .st.done{border-color:rgba(62,224,166,.5);color:#bdf7e2;background:rgba(62,224,166,.12)}
.lessonbody{line-height:2;font-size:15px}
.lessonbody p{margin:0 0 12px}
.row a{font-weight:700}
.err{background:rgba(248,113,113,.10);border:1px solid rgba(248,113,113,.4);color:#fecaca;
  padding:13px 16px;border-radius:14px;margin:12px 0;font-size:14.5px}
.ok{background:rgba(62,224,166,.10);border:1px solid rgba(62,224,166,.42);color:#d7fbee;
  padding:13px 16px;border-radius:14px;margin:12px 0;font-size:14.5px}
nav.bottom{position:fixed;left:0;right:0;bottom:0;z-index:40;padding:10px 12px calc(10px + env(safe-area-inset-bottom));
  background:linear-gradient(180deg,rgba(3,24,16,.55),rgba(3,24,16,.96) 45%);backdrop-filter:blur(20px) saturate(140%)}
nav.bottom .inner{max-width:620px;margin:0 auto;display:grid;grid-template-columns:repeat(6,1fr);gap:4px;
  background:rgba(9,44,32,.85);border:1px solid rgba(52,211,153,.16);border-radius:22px;padding:6px;
  box-shadow:0 18px 40px -22px rgba(0,0,0,.95)}
nav.bottom a{display:flex;flex-direction:column;align-items:center;gap:3px;padding:8px 2px;font-size:10.5px;
  color:var(--dim-2);border-radius:16px;transition:background .18s ease,color .18s ease;font-weight:600}
nav.bottom a .ic{font-size:18px;line-height:1;filter:grayscale(.35) opacity(.85);transition:filter .18s ease}
nav.bottom a:hover{color:var(--mint)}
nav.bottom a.active{color:#062b1f;background:linear-gradient(180deg,var(--green),var(--green-2));
  box-shadow:0 10px 20px -12px rgba(62,224,166,.9)}
nav.bottom a.active .ic{filter:none}
.fc{perspective:1100px;height:176px;cursor:pointer;margin:12px 0}
.fc .in{position:relative;width:100%;height:100%;transition:transform .65s cubic-bezier(.4,.2,.2,1);transform-style:preserve-3d}
.fc.flip .in{transform:rotateY(180deg)}
.fc .f,.fc .b{position:absolute;inset:0;backface-visibility:hidden;border-radius:var(--r);padding:18px;
  display:flex;align-items:center;justify-content:center;text-align:center;font-size:16.5px;
  border:1px solid var(--line);box-shadow:var(--shadow)}
.fc .f{background:linear-gradient(160deg,#0e3d2c,#082a1e);color:var(--mint);font-weight:700}
.fc .b{background:linear-gradient(160deg,var(--green),var(--green-3));color:#04231a;transform:rotateY(180deg);font-weight:700}
.opt{display:block;width:100%;text-align:right;background:#072b1f;border:1px solid rgba(52,211,153,.16);
  color:var(--text);padding:13px 16px;border-radius:14px;margin:9px 0;font-family:inherit;font-size:15.5px;
  cursor:pointer;transition:border-color .16s ease,background .16s ease,transform .12s ease}
.opt:hover{border-color:rgba(62,224,166,.55);background:#0a3527;transform:translateY(-1px)}
.opt.right{background:rgba(62,224,166,.22);border-color:var(--green);color:#d7fbee}
.opt.wrong{background:rgba(248,113,113,.16);border-color:var(--red);color:#fecaca}
.q{font-weight:800;margin:16px 0 6px;color:var(--mint);font-size:16.5px}
.qn{color:var(--dim);font-size:13px;font-weight:700;margin-bottom:2px}
#overlay{position:fixed;inset:0;background:rgba(2,16,11,.9);backdrop-filter:blur(10px);display:none;
  place-items:center;z-index:99;text-align:center;padding:26px}
#overlay.on{display:grid}
.spin{width:66px;height:66px;border-radius:50%;border:5px solid rgba(62,224,166,.18);border-top-color:var(--green);
  animation:sp 1s linear infinite;margin:0 auto 18px}
@keyframes sp{to{transform:rotate(360deg)}}
#pct{font-size:38px;font-weight:800;color:var(--green);margin:2px 0;font-variant-numeric:tabular-nums}
.feat{display:flex;gap:14px;align-items:flex-start;padding:13px 0;border-bottom:1px solid rgba(52,211,153,.08)}
.feat:last-child{border-bottom:0}
.feat .ic{font-size:19px;width:44px;height:44px;flex:0 0 44px;display:grid;place-items:center;border-radius:14px;
  background:rgba(62,224,166,.10);border:1px solid rgba(62,224,166,.20)}
.feat b{color:var(--mint)}
ul,ol{padding-inline-start:20px;margin:8px 0}
li{margin:7px 0}
footer.ft{text-align:center;color:var(--dim-2);font-size:12.5px;padding:26px 0 10px}
.msg{max-width:84%;padding:11px 15px;border-radius:18px;margin:9px 0;font-size:15px;line-height:1.75;white-space:pre-wrap}
.msg.me{margin-right:auto;background:linear-gradient(180deg,var(--green),var(--green-2));color:#04231a;font-weight:700;border-bottom-right-radius:6px;box-shadow:var(--shadow-btn)}
.msg.ai{margin-left:auto;background:var(--surface-2);border:1px solid var(--line);color:var(--text);border-bottom-left-radius:6px}
#chatBox{max-height:56vh;overflow-y:auto;padding:4px;display:flex;flex-direction:column;scrollbar-width:thin}
.due{font-size:12px;border-radius:99px;padding:4px 11px;border:1px solid var(--line);color:var(--mint);font-weight:700;white-space:nowrap}
.due.late{border-color:rgba(248,113,113,.6);color:#fecaca;background:rgba(248,113,113,.14)}
.due.today{border-color:rgba(251,191,36,.6);color:#fde68a;background:rgba(251,191,36,.12)}
.due.soon{border-color:rgba(62,224,166,.45);color:#bdf7e2;background:rgba(62,224,166,.12)}
.empty{text-align:center;color:var(--dim);padding:22px 10px;font-size:14.5px}
@media(max-width:420px){
  .wrap{padding:0 14px}
  nav.bottom a{font-size:9.5px}
  nav.bottom a .ic{font-size:17px}
  .card{padding:17px;border-radius:20px}
  .stat b{font-size:23px}
}
@media(prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important}}
"""

JS = """
function flip(el){el.classList.toggle('flip');}
function gradeQuiz(root){
  var opts=root.querySelectorAll('.opt'), done=0, right=0, total=0;
  root.querySelectorAll('.qblock').forEach(function(block){
    total++;
    var ans=parseInt(block.dataset.answer,10);
    block.querySelectorAll('.opt').forEach(function(o,i){
      o.onclick=function(){
        if(block.dataset.done)return;
        block.dataset.done='1';
        block.querySelectorAll('.opt').forEach(function(x,j){
          if(j===ans)x.classList.add('right');
        });
        if(i!==ans){o.classList.add('wrong');}
        var why=block.querySelector('.why'); if(why)why.style.display='block';
        if(i===ans)right++;
        done++;
        var sc=document.getElementById('score');
        if(sc)sc.textContent=right+' / '+total;
        if(done===total){
          var box=document.getElementById('scorebox');
          if(box){box.style.display='block';}
        }
      };
    });
  });
}
function uploadWithProgress(ev){
  ev.preventDefault();
  var inp=document.getElementById('fileInput');
  if(!inp||!inp.files||!inp.files.length){return false;}
  var f=inp.files[0];
  var ov=document.getElementById('overlay');
  var pctEl=document.getElementById('pct'), bar=document.getElementById('upbar'), stage=document.getElementById('loadmsg');
  ov.classList.add('on'); stage.textContent='بيرفع الملف...'; pctEl.textContent='0%'; bar.style.width='0%';
  var t0=Date.now();
  var timer=setInterval(function(){var el=document.getElementById('loadtime'); if(el)el.textContent=Math.round((Date.now()-t0)/1000);},500);
  var fd=new FormData(); fd.append('file', f);
  var xhr=new XMLHttpRequest();
  xhr.open('POST','/box/upload');
  xhr.upload.onprogress=function(e){
    if(e.lengthComputable){var p=Math.round(e.loaded/e.total*100); pctEl.textContent=p+'%'; bar.style.width=p+'%';}
  };
  xhr.upload.onload=function(){
    pctEl.textContent='100%'; bar.style.width='100%';
    stage.textContent='خلص الرفع ✓ — الـ AI بيقرا الملف وبيعمل الفلاش كاردز والكويز والتلخيص...';
  };
  xhr.onload=function(){
    clearInterval(timer);
    var d=null;
    try{ d=JSON.parse(xhr.responseText); }catch(e){}
    if(!d || !d.id){ ov.classList.remove('on'); alert('حصلت مشكلة في الرفع، جرّب تاني.'); return; }
    pctEl.textContent='100%'; bar.style.width='100%';
    stage.textContent='خلص الرفع ✓ — الـ AI بيقرا الملف وبيعمل الفلاش كاردز والكويز والتلخيص…';
    var tries=0;
    var iv=setInterval(function(){
      tries++;
      fetch('/box/'+d.id+'/status').then(function(r){return r.json();}).then(function(st){
        if(st.status==='ready'){ clearInterval(iv); window.location.href='/box/'+d.id; }
        else if(st.status==='error'){ clearInterval(iv); ov.classList.remove('on'); alert('مش قادر أقرا نص من الملف ده. جرّب PDF فيه نص.'); window.location.href='/box'; }
        else if(tries>120){ clearInterval(iv); ov.classList.remove('on'); window.location.href='/box'; }
      }).catch(function(){});
    },2000);
  };
  xhr.onerror=function(){ clearInterval(timer); ov.classList.remove('on'); alert('حصلت مشكلة في الرفع، جرّب تاني.'); };
  xhr.send(fd);
  return false;
}
document.addEventListener('submit', function(e){
  var f=e.target; if(f && f.dataset && f.dataset.load){ showLoad(f.dataset.load); }
});
function showLoad(msg){
  var pe=document.getElementById('pct'); if(pe)pe.textContent='';
  var ub=document.getElementById('upbar'); if(ub)ub.style.width='0%';
  var o=document.getElementById('overlay');
  if(!o)return;
  document.getElementById('loadmsg').textContent=msg||'بيفكر...';
  o.classList.add('on');
  var t0=Date.now();
  setInterval(function(){
    var el=document.getElementById('loadtime');
    if(el)el.textContent=Math.round((Date.now()-t0)/1000)+' ثانية';
  },500);
}
"""

def esc(x):
    return html.escape(str(x if x is not None else ""))

NAV = [("home", "/home", "الرئيسية", "🏠"), ("study", "/study", "المذاكرة", "📚"),
       ("mode", "/study-mode", "وضع المذاكرة", "🧠"), ("box", "/box", "الصندوق", "📦"),
       ("chat", "/chat", "اسأل", "💬"), ("profile", "/profile", "بروفايلي", "👤")]

def base(title, body, active="", logged=True):
    nav = ""
    if logged:
        nav = "<nav class='bottom'><div class='inner'>" + "".join(
            "<a href='%s' class='%s'><span class='ic'>%s</span>%s</a>" % (h, "active" if k == active else "", ic, n)
            for k, h, n, ic in NAV) + "</div></nav>"
    head = ("<header class='top'><div class='wrap'><div class='brand'><span class='logo'>🌿</span>"
            "<span>دراسة AI</span></div>" + ("<div style='display:flex;gap:6px'>"
            "<a class='btn ghost sm' href='/about'>عن المشروع</a>"
            "<a class='btn ghost sm' href='/logout'>خروج</a></div>" if logged
            else "<a class='btn ghost sm' href='/about'>عن المشروع</a>") +
            "</div></header>")
    return ("<!doctype html><html lang='ar' dir='rtl'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>" + esc(title) + " · دراسة AI</title>"
            "<link rel='preconnect' href='https://fonts.googleapis.com'>"
            "<link href='https://fonts.googleapis.com/css2?family=Cairo:wght@400;600;800&display=swap' rel='stylesheet'>"
            "<style>" + CSS + "</style></head><body>" + head +
            "<div class='wrap'>" + body + "</div>" + nav +
            "<div id='overlay'><div><div class='spin'></div><h3 id='pct'></h3>"
            "<div class='bar' style='width:230px;margin:6px auto'><i id='upbar' style='width:0%'></i></div>"
            "<p id='loadmsg'>بيفكر...</p>"
            "<p class='muted'><span id='loadtime'>0</span> ثانية · أول طلب في النسخة المجانية بياخد وقت أطول</p></div></div>"
            "<script>" + JS + "</script></body></html>")

def landing_page():
    body = """
<div class='hero'>
  <span class='badge'>🌿 مشروع مدرسي · مذاكرة بالذكاء الاصطناعي</span>
  <h1>ذاكر صح، مش أكتر.<br>ارفع الملف، والـ AI يعمل لك مذاكرة.</h1>
  <p class='muted'>موقع بيجمع مذاكرتك في مكان واحد: تقدمك، موادك، وصندوق ترفع فيه أي ملف
  والذكاء الاصطناعي يطلعلك منه فلاش كاردز وكويز وتلخيص، ووضع مذاكرة يسألك ويصحح لك.</p>
</div>
<div class='card'>
  <h3>إيه اللي هتلاقيه جوه؟</h3>
  <div class='feat'><span class='ic'>📦</span><div><b>الصندوق</b><div class='muted'>ارفع PDF أو Word أو Excel، وAI يقراه ويعمل منه بطاقات وكويز وتلخيص.</div></div></div>
  <div class='feat'><span class='ic'>🧠</span><div><b>وضع المذاكرة</b><div class='muted'>يسألك سؤال في الدرس اللي خلصته. صح؟ كمّل. غلط؟ يشرحلك الجزء ده تاني.</div></div></div>
  <div class='feat'><span class='ic'>📚</span><div><b>صفحة المذاكرة</b><div class='muted'>المواد اللي ذاكرتها واللي لسه وراك، ونسبة تقدمك.</div></div></div>
  <div class='feat'><span class='ic'>👤</span><div><b>البروفايل</b><div class='muted'>إيميلك ويوزرنيمك وسيرتيفيكيشنز إنجازاتك.</div></div></div>
</div>
<div class='card'>
  <a class='btn wide' href='/signup'>اعمل حساب جديد</a>
  <div style='height:10px'></div>
  <a class='btn ghost wide' href='/login'>عندي حساب بالفعل</a>
</div>
<footer class='ft'>اتعمل بـ Flask + HTML/CSS/JS + Gemini · مشروع مدرسي</footer>
"""
    return base("أهلاً", body, logged=False)

def auth_page(kind, err=""):
    if kind == "signup":
        title = "حساب جديد"
        fields = ("<label>اسم المستخدم</label><input name='username' required minlength='3' placeholder='مثلاً zizo'>"
                  "<label>الإيميل</label><input name='email' type='email' required placeholder='you@example.com'>"
                  "<label>كلمة السر</label><input name='password' type='password' required minlength='6'>")
        action, btn, foot = "/signup", "سجّل وابدأ", "عندك حساب؟ <a href='/login'>دخول</a>"
    else:
        title = "تسجيل الدخول"
        fields = ("<label>اسم المستخدم أو الإيميل</label><input name='who' required>"
                  "<label>كلمة السر</label><input name='password' type='password' required>")
        action, btn, foot = "/login", "دخول", "معندكش حساب؟ <a href='/signup'>سجّل</a>"
    e = "<div class='err'>" + esc(err) + "</div>" if err else ""
    body = ("<div class='hero'><h1>" + title + "</h1><p class='muted'>دراسة AI · مذاكرتك في مكان واحد</p></div>"
            "<div class='card'>" + e + "<form method='post' action='" + action + "'>" + fields +
            "<div style='height:14px'></div><button class='btn wide'>" + btn + "</button></form>"
            "<p class='muted' style='text-align:center;margin-top:14px'>" + foot + "</p></div>")
    return base(title, body, logged=False)

def home_page(u, done, total, pct, subs, mats, nextl, hw=None):
    name = esc((u.get("full_name") or u["username"]).strip().split(" ")[0] or u["username"])
    mode = "مفتوح" if u["study_mode"] else "مقفول"
    chips = "".join("<span class='chip'>%s</span>" % esc(s["name"]) for s in subs[:8])
    nxt = "".join("<div class='row' style='padding:9px 2px'><span>%s</span><span class='chip todo'>%s</span></div>" % (esc(x["title"]), esc(x["name"])) for x in nextl) or "<p class='muted'>مفيش دروس متبقية 👏</p>"
    mat = "".join("<div class='row'><a href='/box/%d'>%s</a><span class='muted'>%s</span></div>" % (m["id"], esc(m["filename"]), esc(m["engine"])) for m in mats) or "<p class='muted'>لسه مرفعتش ملفات.</p>"
    hwrows = ""
    today = cairo_today()
    for r in (hw or []):
        try:
            d = date.fromisoformat(r["due_date"])
            diff = (d - today).days
        except Exception:
            diff = None
        lbl = "النهاردة" if diff == 0 else ("متأخر " + ar_days(-diff) if diff is not None and diff < 0 else ("بكرة" if diff == 1 else (("بعد " + ar_days(diff)) if diff is not None else "")))
        cl = "late" if diff is not None and diff < 0 else ("today" if diff == 0 else "soon")
        hwrows += ("<div class='row'><span>" + esc(r["title"]) + "</span><span class='due " + cl + "'>" + lbl + "</span></div>")
    if not hwrows:
        hwrows = "<p class='muted'>مفيش واجبات مستحقة 👌</p>"
    body = f"""
<div class='hero'><h1>أهلاً يا {name}</h1>
<p class='muted'>ده ملخص مذاكرتك النهاردة. كل حاجة بتتحدّث لوحدها.</p></div>
<div class='card'>
  <h3>تقدمك</h3>
  <div class='grid grid3'>
    <div class='stat'><b>{pct}%</b><span class='muted'>نسبة الإنجاز</span></div>
    <div class='stat'><b>{done}/{total}</b><span class='muted'>دروس خلصتها</span></div>
    <div class='stat'><b>{mode}</b><span class='muted'>وضع المذاكرة</span></div>
  </div>
  <div class='bar'><i style='width:{pct}%'></i></div>
  <p class='muted' style='margin:-4px 0 6px'>{('لسه مبدأتش. خلّص أول درس وهتلاقي الشريط بيتحرك.' if pct == 0 else 'كمّل من حيث وقفت.')}</p>
  <form method='post' action='/study-mode/toggle'><input type='hidden' name='back' value='/home'>
    <button class='btn {'ghost' if u['study_mode'] else ''} wide'>{'اقفل وضع المذاكرة' if u['study_mode'] else 'شغّل وضع المذاكرة'}</button>
  </form>
</div>
<div class='card'><h3>اللي جاي عليك</h3>{nxt}
  <div style='height:10px'></div><a class='btn ghost sm' href='/study'>افتح صفحة المذاكرة</a></div>
<div class='card'><h3>آخر ملفاتك</h3>{mat}
  <div style='height:10px'></div><a class='btn ghost sm' href='/box'>افتح الصندوق</a></div>
<div class='card'><h3>واجباتك 📝</h3>{hwrows}
  <div style='height:10px'></div><a class='btn ghost sm' href='/homework'>افتح الواجبات</a></div>
<div class='card'><h3>موادك</h3>{chips}</div>
"""
    return base("الرئيسية", body, "home")

def study_page(u, data, done, total):
    pct = int(done * 100 / total) if total else 0
    chart = ""
    for d in data:
        nm = esc(d["s"]["name"])
        pc = str(d["pct"])
        chart += ("<div class='prow'><span class='pname'>" + nm + "</span>"
                  + "<span class='pbar'><i style='width:" + pc + "%'></i></span>"
                  + "<span class='ppct'>" + pc + "%</span></div>")
    if not chart:
        chart = "<p class='muted'>لسه مفيش مواد. ضيف مادة تحت وابدأ.</p>"
    zero = ("<p class='muted' style='margin:-4px 0 8px'>لسه مبدأتش. خلّص أول درس وهتلاقي الشريط بيتحرك.</p>"
            if pct == 0 else "")
    blocks = ""
    for d in data:
        s = d["s"]
        ls = "".join(
            "<div class='row'><span style='{'text-decoration:line-through;opacity:.6' if l['status']=='done' else ''}'>"
            + "<a href='/lesson/" + str(l["id"]) + "' style='color:inherit'>" + esc(l["title"]) + "</a>"
            "</span><span style='display:flex;gap:6px'>"
            "<form method='post' action='/study/lesson/%d/toggle' style='margin:0'><input type='hidden' name='back' value='/study'>"
            "<button class='btn sm %s'>%s</button></form>"
            "<form method='post' action='/study/lesson/%d/delete' style='margin:0'>"
            "<button class='btn ghost sm'>حذف</button></form></span></div>"
            % (l["id"], "ghost" if l["status"] == "done" else "", "رجعها" if l["status"] == "done" else "خلصتها", l["id"])
            for l in d["lessons"]) or "<p class='muted'>مفيش دروس في المادة دي، ضيف درس.</p>"
        blocks += ("<div class='card'><div class='row'><h3 style='margin:0'>"
                   "<a href='/subject/" + str(s["id"]) + "' style='color:inherit;text-decoration:none'>" + esc(s["name"]) + " ›</a></h3>"
                   "<span class='chip ok'>" + str(d["done"]) + "/" + str(d["total"]) + "</span></div>"
                   "<div class='bar'><i style='width:" + str(d["pct"]) + "%'></i></div>" + ls +
                   "<form method='post' action='/study/lesson' style='margin-top:10px'>"
                   "<input type='hidden' name='subject_id' value='" + str(s["id"]) + "'>"
                   "<input name='title' placeholder='اسم درس جديد' required>"
                   "<button class='btn sm'>+ ضيف درس</button></form>"
                   "<div style='display:flex;gap:8px;margin-top:6px'>"
                   "<a class='btn sm' href='/subject/" + str(s["id"]) + "'>افتح المادة</a>"
                   "<a class='btn ghost sm' href='/certificate/" + str(s["id"]) + "'>🏅 شهادة</a>"
                   "<form method='post' action='/study/subject/" + str(s["id"]) + "/delete' style='margin:0'>"
                   "<button class='btn ghost sm'>حذف المادة</button></form></div></div>")
    body = f"""
<div class='hero'><h1>صفحة المذاكرة</h1>
<p class='muted'>ذاكرت {done} درس من {total} · {pct}% خلصت</p></div>
<div class='card'><div class='row'><span class='muted'>تقدمك الكلي</span><b style='color:#6ee7b7'>{pct}%</b></div>
<div class='bar'><i style='width:{pct}%'></i></div>
{zero}
<a class='btn ghost sm' href='/plan'>🗓️ نظّم وقت مذاكرتك</a></div>
<div class='card'><h3>نسبة الإنجاز في كل مادة</h3>{chart}</div>
{blocks}
<div class='card'><h3>ضيف مادة</h3>
<form method='post' action='/study/subject'><input name='name' placeholder='اسم المادة' required>
<button class='btn sm'>+ ضيف مادة</button></form></div>
"""
    return base("المذاكرة", body, "study")

def subject_page(u, s, ls):
    done = sum(1 for l in ls if l["status"] == "done")
    total = len(ls)
    pct = int(done * 100 / total) if total else 0
    about = (s.get("summary") or "").strip()
    if not about:
        if ls:
            about = "المادة دي فيها " + ar_lessons(total) + ": " + "، ".join(x["title"] for x in ls[:3]) + ("..." if total > 3 else "")
        else:
            about = "المادة دي لسه مفيهاش دروس. ارفع ملف أو ضيف درس."
    rows = "".join(
        "<tr><td class='num'>" + str(i + 1) + "</td>"
        "<td><a href='/lesson/" + str(l["id"]) + "'>" + esc(l["title"]) + "</a></td>"
        "<td style='text-align:left'><span class='st" + (" done" if l["status"] == "done" else "") + "'>"
        + ("خلصته" if l["status"] == "done" else "لسه") + "</span></td></tr>"
        for i, l in enumerate(ls)) or ""
    table = ("<table class='tbl'><thead><tr><th class='num'>#</th><th>الدرس</th><th style='text-align:left'>الحالة</th></tr></thead>"
             "<tbody>" + rows + "</tbody></table>") if rows else "<p class='muted'>مفيش دروس في المادة دي لسه.</p>"
    body = f"""
<div class='hero'><h1>{esc(s['name'])}</h1>
<p class='muted'>{esc(about)}</p></div>
<div class='card'>
  <div class='row'><span class='muted'>التقدم</span><b style='color:#6ee7b7'>{done}/{total} · {pct}%</b></div>
  <div class='bar'><i style='width:{pct}%'></i></div>
  <div style='height:6px'></div>
  {table}
</div>
<div class='card'><h3>ضيف درس</h3>
<form method='post' action='/study/lesson'>
  <input type='hidden' name='subject_id' value='{s['id']}'>
  <input name='title' placeholder='اسم درس جديد' required>
  <button class='btn sm'>+ ضيف درس</button></form>
  <div style='display:flex;gap:8px;margin-top:10px;flex-wrap:wrap'>
    <a class='btn ghost sm' href='/certificate/{s['id']}'>🏅 شهادة المادة</a>
    <a class='btn ghost sm' href='/study'>↩ كل المواد</a>
  </div>
</div>
"""
    return base(esc(s["name"]), body, "study")


def lesson_page(u, l, s, body, origin, alls, pos):
    total = len(alls)
    if body:
        label = ("<span class='chip ok'>📄 من الملف</span>" if origin == "file"
                 else "<span class='chip todo'>💡 شرح مبسط</span>")
        note = ("" if origin == "file" else
                "<p class='muted' style='margin:0 0 10px'>الشرح ده من معرفة عامة، مش من ملف الطالب.</p>")
        paras = "".join("<p>" + esc(x) + "</p>" for x in re.split(r"\n+", body.strip()) if x.strip())
        content = ("<div class='card'>" + label + note + "<div class='lessonbody' style='margin-top:10px'>" + paras + "</div></div>")
    else:
        content = ("<div class='card'><p class='muted'>الشرح مش متاح دلوقتي. تقدر تذاكر الدرس ده في وضع المذاكرة.</p></div>")
    done = l["status"] == "done"
    prevl = alls[pos - 1] if pos > 0 else None
    nextl = alls[pos + 1] if pos + 1 < total else None
    nav = ""
    if prevl:
        nav += "<a class='btn ghost sm' href='/lesson/" + str(prevl["id"]) + "'>‹ الدرس اللي قبله</a>"
    if nextl:
        nav += "<a class='btn ghost sm' href='/lesson/" + str(nextl["id"]) + "'>الدرس اللي بعده ›</a>"
    bodyhtml = f"""
<div class='hero'><h1>{esc(l['title'])}</h1>
<p class='muted'><a href='/subject/{s.get('id','')}' style='color:#6ee7b7;text-decoration:none'>{esc(s.get('name',''))}</a>
 · درس {pos + 1} من {total}</p></div>
{content}
<div class='card'>
  <form method='post' action='/study/lesson/{l['id']}/toggle' style='margin:0 0 8px'>
    <input type='hidden' name='back' value='/lesson/{l['id']}'>
    <button class='btn wide {"ghost" if done else ""}'>{'رجع الدرس لسه' if done else 'خلصت الدرس ده ✓'}</button></form>
  <form method='post' action='/study-mode/start' style='margin:0'>
    <input type='hidden' name='lesson_id' value='{l['id']}'>
    <button class='btn wide'>🧠 ذاكر الدرس ده (أسئلة)</button></form>
  <div style='display:flex;gap:8px;margin-top:10px;flex-wrap:wrap'>{nav}
    <a class='btn ghost sm' href='/subject/{s.get('id','')}'>↩ كل دروس المادة</a></div>
</div>
"""
    return base(esc(l["title"]), bodyhtml, "study")


def box_page(u, mats, err):
    msgs = {"big": "الملف أكبر من 50 ميجا. أقصى حجم مسموح على الاستضافة 50 ميجا.",
            "nofile": "اختار ملف الأول.", "extract": "الملف ده مش قادر أقراه. جرّب PDF أو Word أو Excel أو TXT.",
            "empty": "الملف مفيهوش نص كفاية (يمكن يكون صور بس)."}
    e = "<div class='err'>" + esc(msgs.get(err, "")) + "</div>" if err in msgs else ""
    def _tag(m):
        st = m.get("status") or "ready"
        if st == "processing":
            return "<span class='chip todo'>بيتعالج…</span>"
        if st == "error":
            return "<span class='chip'>متعذّر</span>"
        return "<span class='muted'>" + ("AI" if m["engine"] == "ai" else "محلي") + "</span>"
    rows = "".join("<div class='row'><a href='/box/%d'>📄 %s</a>%s</div>"
                   % (m["id"], esc(m["filename"]), _tag(m)) for m in mats) or "<p class='muted'>لسه مفيش ملفات. ارفع أول ملف.</p>"
    body = f"""
<div class='hero'><h1>الصندوق 📦</h1>
<p class='muted'>ارفع ملف الدراسة، والذكاء الاصطناعي يقراه ويعمل لك فلاش كاردز + كويز + تلخيص.</p></div>
{e}
<div class='card'><h3>ارفع ملف</h3>
<form method='post' action='/box/upload' enctype='multipart/form-data' onsubmit='return uploadWithProgress(event)'>
  <label class='btn wide' style='margin-bottom:8px'>📄 اختار ملف من الموبايل
    <input id='fileInput' type='file' name='file' accept='.pdf,.docx,.xlsx,.xlsm,.txt' required
      style='position:absolute;width:1px;height:1px;opacity:0;left:-9999px'
      onchange="var n=document.getElementById('fileName');n.textContent=(this.files&&this.files[0])?('الملف: '+this.files[0].name):'';">
  </label>
  <p class='muted' id='fileName' style='margin:0 0 8px;word-break:break-all'></p>
  <p class='muted'>PDF · Word · Excel · TXT — أقصى حجم 50 ميجا · هيوريك نسبة الرفع وهوا بيعمل إيه خطوة بخطوة</p>
  <button class='btn wide'>⚡ اعمل مذاكرة من الملف</button>
</form></div>
<div class='card'><h3>ملفاتك ({len(mats)})</h3>{rows}</div>
"""
    return base("الصندوق", body, "box")

def material_page(u, m, cards, quiz):
    init = ("<script>document.addEventListener('DOMContentLoaded',function(){"
            "gradeQuiz(document.getElementById('quiz'));});</script>")
    fc = "".join("<div class='fc' onclick='flip(this)'><div class='in'>"
                 "<div class='f'>%s</div><div class='b'>%s</div></div></div>" % (esc(c.get("front", "")), esc(c.get("back", "")))
                 for c in cards)
    added = ""
    try:
        al = json.loads(m.get("added_lessons") or "[]")
    except Exception:
        al = []
    if al:
        added = ("<div class='ok'><b>✅ ضفت " + str(len(al)) + " درس لمادة " + esc(m.get("added_subject") or "") +
                 " في صفحة المذاكرة:</b><br>" + " · ".join(esc(x) for x in al) + "</div>")
    qs = ""
    for i, q in enumerate(quiz):
        opts = "".join("<button type='button' class='opt'>%s</button>" % esc(o) for o in q.get("options", []))
        qs += ("<div class='qblock' data-answer='%d'><p class='q'>%d) %s</p>%s"
               "<div class='why' style='display:none' class='muted'>💡 %s</div></div>"
               % (q.get("answer", 0), i + 1, esc(q.get("q", "")), opts, esc(q.get("why", ""))))
    nline = ""
    if m.get("note"):
        nline = "<div class='card'><h3>ملاحظة على الملف</h3><p class='muted'>" + esc(m["note"]) + "</p></div>"
    extra = ""
    try:
        ex = json.loads(m.get("extra") or "[]")
    except Exception:
        ex = []
    if ex:
        extra = ("<div class='card' style='border-color:#7c5a1e'><h3>💡 مش في الملف</h3>"
                 "<p class='muted'>المعلومات دي من معرفة عامة، مش من الملف اللي رفعته:</p><ul>"
                 + "".join("<li>" + esc(x) + "</li>" for x in ex) + "</ul></div>")
    body = f"""
<div class='hero'><h1>📄 {esc(m['filename'])}</h1>
<p class='muted'>{'AI' if m['engine']=='ai' else 'مُلخّص محلي'} · {len(cards)} كارت · {len(quiz)} سؤال</p></div>
{added}
{nline}
<div class='card'><h3>التلخيص</h3><p>{esc(m['summary'])}</p></div>
{extra}
<div class='card'><h3>فلاش كاردز ({len(cards)})</h3><p class='muted'>دوس على الكارت يقلب.</p>{fc}</div>
<div class='card'><h3>كويز ({len(quiz)})</h3>
  <p class='muted'>اختر الإجابة وهتلاقي التصحيح فوراً. النتيجة: <b id='score'>0 / {len(quiz)}</b></p>
  <div id='quiz'>{qs}</div>
  <div id='scorebox' style='display:none' class='ok'>خلصت الكويز 🎉 شوف النتيجة فوق.</div>
</div>
<div class='card'><a class='btn ghost wide' href='/box'>رجوع للصندوق</a></div>
{init}
"""
    return base("مادة", body, "box")

def mode_page(u, lessons, cur, result, stats=None, recent=None):
    st = stats or {"ok": 0, "bad": 0, "streak": 0, "total": 0, "pct": 0}
    stats_block = ("<div class='card'><h3>سجلك في وضع المذاكرة</h3><div class='grid'>"
                   "<div class='stat'><b>" + str(st["ok"]) + "</b><span class='muted'>إجابات صح</span></div>"
                   "<div class='stat'><b>" + str(st["bad"]) + "</b><span class='muted'>إجابات غلط</span></div>"
                   "<div class='stat'><b>" + str(st["streak"]) + " 🔥</b><span class='muted'>أيام متتالية</span></div>"
                   "<div class='stat'><b>" + str(st["pct"]) + "%</b><span class='muted'>نسبة الإجابة الصح</span></div>"
                   "</div></div>")
    cnt = ("<p class='muted'>عندك " + str(len(lessons)) + " درس جاهز للمذاكرة. اختار درس وابدأ.</p>")
    opts = "".join("<option value='%d'%s>%s — %s</option>" % (l["id"], " selected" if i == 0 else "", esc(l["subject"]), esc(l["title"])) for i, l in enumerate(lessons))
    errline = ("<div class='err'>مش قادر أجهّز الأسئلة دلوقتي. جرّب تاني بعد لحظة.</div>"
               if request.args.get("err") else "")
    pick = ("<div class='card'><h3>اختار الدرس اللي خلصته</h3>" + errline + cnt +
            "<p class='muted'>هسألك ٥ أسئلة متدرجة على الدرس. صح؟ نكمّل. غلط؟ نشرح الجزء ده تاني.</p>"
            "<form method='post' action='/study-mode/start' data-load='بيجهّز الأسئلة...'>"
            "<select name='lesson_id' required>" + opts + "</select>"
            "<button class='btn wide'>ابدأ مجموعة الأسئلة</button></form></div>")
    rec = ""
    if recent:
        rows = "".join("<div class='row'><a href='/study-mode?s=%d'>%s — %s</a>"
                       "<span class='chip ok'>%d/%d</span></div>"
                       % (r["id"], esc(r["subject"]), esc(r["lesson"]), r["pos"], r["total"]) for r in recent)
        rec = "<div class='card'><h3>مجموعاتك السابقة</h3>" + rows + "</div>"
    stage = ""
    if cur:
        se = cur["set"]
        pct = int(cur["done_count"] * 100 / se["total"]) if se["total"] else 0
        head = ("<div class='card'><div class='row'><h3 style='margin:0'>" + esc(se["lesson"]) + "</h3>"
                "<span class='chip ok'>" + str(cur["done_count"]) + "/" + str(se["total"]) + "</span></div>"
                "<p class='muted'>مادة " + esc(se["subject"]) + " · سؤال " + str(min(cur["index"], se["total"])) +
                " من " + str(se["total"]) + "</p><div class='bar'><i style='width:" + str(pct) + "%'></i></div>")
        if result:
            res = result["res"]
            if res["correct"]:
                head += ("<div class='ok'><b>✅ صح!</b> " + esc(res["feedback"]) + "</div>")
            else:
                head += ("<div class='err'><b>❌ مش دقيق.</b> " + esc(res["feedback"]) + "</div>")
                if res.get("explain"):
                    head += ("<div class='card' style='background:rgba(16,185,129,.08)'>"
                             "<h3>تعالى نشرحها تاني</h3><p>" + esc(res["explain"]) + "</p></div>")
        if cur["next"]:
            q = cur["next"]
            head += ("<div class='qn'>سؤال " + str(q["pos"] + 1) + " من " + str(se["total"]) + "</div>"
                     "<p style='font-size:17px'>" + esc(q["question"]) + "</p>"
                     "<form method='post' action='/study-mode/answer' data-load='بيصحح إجابتك...'>"
                     "<input type='hidden' name='set_id' value='" + str(se["id"]) + "'>"
                     "<input type='hidden' name='qid' value='" + str(q["id"]) + "'>"
                     "<textarea name='answer' rows='4' placeholder='اكتب إجابتك بكلامك...' required></textarea>"
                     "<button class='btn wide'>ابعت الإجابة</button></form>")
        else:
            head += ("<div class='ok'><b>🎉 خلصت المجموعة كلها!</b> الدرس اتسجل إنه خلص. كمّل للدرس اللي بعده.</div>"
                     "<form method='post' action='/study-mode/start'><input type='hidden' name='lesson_id' value='" +
                     str(se["lesson_id"]) + "'><button class='btn wide'>مجموعة أسئلة تانية على نفس الدرس</button></form>")
        head += "</div>"
        stage = ("<a class='btn ghost sm' href='/study-mode' style='display:inline-block;margin:4px 0 10px'>↩ رجوع للمجموعات</a>"
                 + head + "<style>nav{display:none!important} body{padding-bottom:28px}</style>")
    body = ("<div class='hero'><h1>وضع المذاكرة 🧠</h1>"
            "<p class='muted'>قول وصلت لفين، والـ AI يسألك ويتابع معاك.</p></div>" + stats_block + ((stage + pick) if cur else (pick + stage)) + rec)
    return base("وضع المذاكرة", body, "mode")

CHAT_JS = """
(function(){
  var f=document.getElementById('chatForm'); if(!f) return;
  f.addEventListener('submit', async function(e){
    e.preventDefault();
    var inp=document.getElementById('chatInput'), box=document.getElementById('chatBox');
    var txt=(inp.value||'').trim(); if(!txt) return;
    var mine=document.createElement('div'); mine.className='msg me'; mine.textContent=txt; box.appendChild(mine);
    inp.value=''; box.scrollTop=box.scrollHeight;
    var th=document.createElement('div'); th.className='msg ai'; th.textContent='بيفكر...'; box.appendChild(th);
    box.scrollTop=box.scrollHeight;
    try{
      var r=await fetch('/chat/send',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},
        body:'text='+encodeURIComponent(txt)});
      var d=await r.json();
      th.textContent=d.reply||'مش قادر أرد دلوقتي.';
    }catch(err){ th.textContent='مشكلة في الاتصال، جرّب تاني.'; }
    box.scrollTop=box.scrollHeight;
  });
})();
"""

def chat_page(u, rows, mats):
    hist = "".join("<div class='msg %s'>%s</div>" % ("me" if m["role"] == "user" else "ai", esc(m["body"]))
                   for m in rows[-60:]) or "<p class='muted'>اسألني أي حاجة في مذاكرتك، وهجاوبك من ملفاتك اللي رفعتها.</p>"
    chips = "".join("<span class='chip'>%s</span>" % esc(m["filename"]) for m in mats) or "<span class='chip todo'>مفيش ملفات مرفوعة</span>"
    body = ("<div class='hero'><h1>اسأل دراسة AI 💬</h1>"
            "<p class='muted'>هجاوبك من ملفاتك اللي في الصندوق، ولو مش موجودة فيها هقولك.</p></div>"
            "<div class='card'><div id='chatBox'>" + hist + "</div>"
            "<form id='chatForm'><textarea id='chatInput' rows='2' placeholder='اكتب سؤالك...' required></textarea>"
            "<button class='btn wide'>ابعت</button></form></div>"
            "<div class='card'><h3>سياق ملفاتك</h3>" + chips + "</div>"
            "<script>" + CHAT_JS + "</script>")
    return base("اسأل", body, "chat")

def homework_page(u, rows):
    today = cairo_today()
    items = ""
    for r in rows:
        cls, label = "", ""
        try:
            d = date.fromisoformat(r["due_date"]) if r["due_date"] else None
        except Exception:
            d = None
        if d:
            diff = (d - today).days
            if r["done"]:
                label = "تم ✓"
            elif diff < 0:
                cls, label = "late", "متأخر " + ar_days(-diff)
            elif diff == 0:
                cls, label = "today", "النهاردة"
            elif diff == 1:
                cls, label = "soon", "بكرة"
            else:
                cls, label = "soon", "بعد " + ar_days(diff)
        items += ("<div class='hwrow'><div class='hwtitle' style='" + ("text-decoration:line-through;opacity:.6" if r["done"] else "") + "'>"
                  + esc(r["title"]) + (" <span class='muted'>· " + esc(r["subject"]) + "</span>" if r["subject"] else "")
                  + "</div><div class='hwmeta'>"
                  + ("<span class='due " + cls + "'>" + label + "</span>" if label else "")
                  + "<form method='post' action='/homework/" + str(r["id"]) + "/toggle' style='margin:0'>"
                  + "<button class='btn sm " + ("ghost" if r["done"] else "") + "'>" + ("رجعها" if r["done"] else "خلصتها") + "</button></form>"
                  + "<form method='post' action='/homework/" + str(r["id"]) + "/delete' style='margin:0'>"
                  + "<button class='btn ghost sm'>حذف</button></form></div></div>")
    if not items:
        items = "<p class='muted'>مفيش واجبات مسجلة. ضيف أول واحد من تحت.</p>"
    body = ("<div class='hero'><h1>واجباتك 📝</h1><p class='muted'>كل اللي عليك تسلّمه، والتاريخ، والتذكير.</p></div>"
            "<div class='card'><h3>اللي جاي عليك</h3>" + items + "</div>"
            "<div class='card'><h3>ضيف واجب</h3><form method='post' action='/homework/add'>"
            "<input name='title' placeholder='اسم الواجب' required>"
            "<input name='subject' placeholder='المادة'>"
            "<label>تاريخ التسليم</label><input name='due_date' type='date'>"
            "<button class='btn wide'>+ ضيف</button></form></div>")
    return base("واجباتي", body, "home")

def plan_page(u, rows, subs):
    chips = "".join("<span class='chip'>%s</span>" % esc(s["name"]) for s in subs)
    items = "".join("<div class='row'><span>%s <span class='muted'>· %s · %d د</span></span>"
                    "<span style='display:flex;gap:6px'>"
                    "<form method='post' action='/plan/%d/toggle' style='margin:0'><button class='btn sm %s'>%s</button></form>"
                    "<form method='post' action='/plan/%d/delete' style='margin:0'><button class='btn ghost sm'>حذف</button></form>"
                    "</span></div>" % (esc(r["subject"]), esc(r["start_time"] or r["day"]), r["minutes"], r["id"],
                                       "ghost" if r["done"] else "", "خلص" if r["done"] else "ابدأ", r["id"])
                    for r in rows) or "<p class='muted'>مفيش جلسات لسه.</p>"
    body = f"""
<div class='hero'><h1>تنظيم وقت المذاكرة 🗓️</h1>
<p class='muted'>قسّم مذاكرتك لجلسات صغيرة، وعلّم على اللي خلصته.</p></div>
<div class='card'><h3>جلساتك</h3>{items}</div>
<div class='card'><h3>ضيف جلسة</h3>
<form method='post' action='/plan/add'>
  <label>المادة</label><input name='subject' list='subs' required placeholder='رياضيات'>
  <datalist id='subs'>{chips}</datalist>
  <label>اليوم</label><input name='day' type='date' required>
  <label>الساعة</label><input name='start_time' type='time'>
  <label>المدة بالدقايق</label><input name='minutes' type='number' value='30' min='5' max='300'>
  <button class='btn wide'>+ ضيف جلسة</button>
</form></div>
"""
    return base("تنظيم الوقت", body, "study")

def profile_page(u, certs, done, total, nmats):
    cl = "".join("<div class='row'><span>🏅 <b>%s</b> <span class='muted'>%s %s</span></span>"
                 "<form method='post' action='/profile/cert/%d/delete' style='margin:0'><button class='btn ghost sm'>حذف</button></form></div>"
                 % (esc(c["title"]), esc(c["issuer"] or ""), esc(c["year"] or ""), c["id"]) for c in certs) or "<p class='muted'>مفيش سيرتيفيكيشنز لسه. ضيف أول واحد.</p>"
    emailrow = ("<div class='row'><span class='muted'>الإيميل</span><b>" + esc(u["email"]) + "</b></div>") if u.get("email") else ""
    pwmsg = ""
    if request.args.get("ok") == "pw":
        pwmsg = "<p class='muted' style='color:#34d399;margin:10px 0 0'>كلمة السر اتغيرت ✓</p>"
    elif request.args.get("err") == "pwcur":
        pwmsg = "<p class='muted' style='color:#fca5a5;margin:10px 0 0'>كلمة السر الحالية غلط.</p>"
    elif request.args.get("err") == "pwshort":
        pwmsg = "<p class='muted' style='color:#fca5a5;margin:10px 0 0'>كلمة السر الجديدة لازم 6 حروف أو أرقام على الأقل.</p>"
    elif request.args.get("err") == "pwmatch":
        pwmsg = "<p class='muted' style='color:#fca5a5;margin:10px 0 0'>الجديدة واللي كتبتها تاني مش زي بعض.</p>"
    acctmsg = ""
    if request.args.get("ok") and request.args.get("ok") != "pw":
        acctmsg = "<p class='muted' style='color:#34d399'>اتحفظ ✓</p>"
    elif request.args.get("err") == "pwcur":
        acctmsg = "<p class='muted' style='color:#fca5a5'>كلمة السر الحالية غلط.</p>"
    elif request.args.get("err") == "pwshort":
        acctmsg = "<p class='muted' style='color:#fca5a5'>كلمة السر الجديدة لازم 6 حروف أو أرقام على الأقل.</p>"
    elif request.args.get("err") == "pwmatch":
        acctmsg = "<p class='muted' style='color:#fca5a5'>الجديدة واللي كتبتها تاني مش زي بعض.</p>"
    elif request.args.get("err") == "user":
        acctmsg = "<p class='muted' style='color:#fca5a5'>اسم المستخدم لازم 3 حروف على الأقل، حروف إنجليزي أو أرقام أو _ . -</p>"
    elif request.args.get("err") in ("used",):
        acctmsg = "<p class='muted' style='color:#fca5a5'>اسم المستخدم ده محجوز، جرّب غيره.</p>"
    elif request.args.get("err") in ("mail", "mailused"):
        acctmsg = "<p class='muted' style='color:#fca5a5'>الإيميل ده مش صح أو محجوز.</p>"
    body = f"""
<div class='hero'><h1>بروفايلي 👤</h1></div>
<div class='card'>
  <div class='row'><span class='muted'>الاسم الكامل</span><b>{esc(u.get('full_name') or '—')}</b></div>
  <form method='post' action='/profile/name' style='margin:8px 0 14px'>
    <input name='full_name' placeholder='اكتب اسمك الكامل زي ما تحب يطلع على الشهادة' value='{esc(u.get("full_name") or "")}' maxlength='80'>
    <button class='btn sm'>حفظ الاسم</button>
  </form>
  {emailrow}
  <form method='post' action='/profile/account' style='margin:8px 0 14px'>
    <label>اسم المستخدم</label>
    <input name='username' value='{esc(u['username'])}' maxlength='24' required>
    <label>الإيميل (اختياري)</label>
    <input name='email' value='{esc(u['email'] or '')}' placeholder='سيبها فاضية لو مش عايز'>
    <button class='btn sm'>حفظ بيانات الدخول</button>
  </form>
  {acctmsg}
  <div class='row'><span class='muted'>تاريخ الانضمام</span><b>{esc((u['created_at'] or '')[:10])}</b></div>
</div>
<div class='card'><h3>كلمة السر</h3>
  <p class='muted' style='margin:0 0 10px'>غيّرها لأي حاجة تحبها. لازم تكتب الحالية الأول.</p>
  <form method='post' action='/profile/password'>
    <label>كلمة السر الحالية</label>
    <input name='current' type='password' required autocomplete='current-password'>
    <label>كلمة السر الجديدة (6 حروف أو أرقام على الأقل)</label>
    <input name='new' type='password' required minlength='6' autocomplete='new-password'>
    <label>اكتب الجديدة تاني</label>
    <input name='new2' type='password' required minlength='6' autocomplete='new-password'>
    <button class='btn wide'>غيّر كلمة السر</button>
  </form>
  {pwmsg}
</div>
<div class='card'><h3>إحصائياتي</h3>
  <div class='grid'>
    <div class='stat'><b>{done}/{total}</b><span class='muted'>دروس خلصتها</span></div>
    <div class='stat'><b>{nmats}</b><span class='muted'>ملفات في الصندوق</span></div>
    <div class='stat'><b>{len(certs)}</b><span class='muted'>سيرتيفيكيشنز</span></div>
  </div>
</div>
<div class='card'><h3>السيرتيفيكيشنز</h3>{cl}
  <form method='post' action='/profile/cert' style='margin-top:10px'>
    <input name='title' placeholder='اسم الشهادة' required>
    <input name='issuer' placeholder='الجهة (اختياري)'>
    <input name='year' placeholder='السنة (اختياري)'>
    <button class='btn sm'>+ ضيف شهادة</button>
  </form>
</div>
"""
    return base("بروفايلي", body, "profile")
