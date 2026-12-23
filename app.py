import base64
import hashlib
import hmac
import html
import os
import re
import secrets
import sqlite3
import threading
from datetime import datetime, timezone
from functools import wraps
from zoneinfo import ZoneInfo

import requests
from flask import Flask, Response, abort, g, redirect, render_template, request, session, url_for

app = Flask(__name__)
app.secret_key = os.environ["FLASK_SECRET"]
app.config.update(SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True)

ADMIN_PASSWORD = os.environ["ADMIN_PASSWORD"]
BASE_URL = os.environ.get("BASE_URL", "http://localhost:5000").rstrip("/")
DB_PATH = os.environ.get("DB_PATH", "subscribers.db")
APP_TZ = ZoneInfo(os.environ.get("APP_TZ", "America/Chicago"))
TWILIO_SID = os.environ.get("TWILIO_ACCOUNT_SID", "")
TWILIO_TOKEN = os.environ.get("TWILIO_AUTH_TOKEN", "")
TWILIO_FROM = os.environ.get("TWILIO_FROM_NUMBER", "")
SENDGRID_KEY = os.environ.get("SENDGRID_API_KEY", "")
FROM_EMAIL = os.environ.get("FROM_EMAIL", "updates@kkupdates.com")
FROM_NAME = os.environ.get("FROM_NAME", "Kory Updates")
EMAIL_SUBJECT = os.environ.get("EMAIL_SUBJECT", "An Update on Kory")
REPLY_TO = os.environ.get("REPLY_TO", "")
OPT_OUT_WORDS = {"STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT"}
CORTEX_MODEL = os.environ.get("CORTEX_MODEL", "llama3.1-70b")

WINDOWS = {
    "1": ("Last 24 hours", "-24 hours"),
    "3": ("Last 3 days", "-3 days"),
    "7": ("Last 7 days", "-7 days"),
    "14": ("Last 14 days", "-14 days"),
    "30": ("Last 30 days", "-30 days"),
    "all": ("Everything so far", None),
}
SUMMARY_CACHE = {}
URL_RE = re.compile(r"(https?://[^\s<]+)")

HISTORY = [
    (
        "2023-12-01 12:00:00",
        "About 3 years ago",
        "Kory was diagnosed with stage 0-1 melanoma behind his ear. It was removed with good margins, and no cancer was found in his lymph nodes.",
    ),
    (
        "2023-12-02 12:00:00",
        "Since then",
        "Kory continued skin checks every 3 to 6 months after the initial melanoma.",
    ),
    (
        "2026-10-15 12:00:00",
        "October 2026",
        "Kory began having severe back pain. Shortly afterward, a lump was found on his back.",
    ),
    (
        "2026-11-10 12:00:00",
        "November 10, 2026",
        "Kory had a biopsy of the lump. The dermatologist said it was melanoma and sent it to pathology. Meanwhile, more tumors were found in other areas.",
    ),
    (
        "2026-11-13 12:00:00",
        "November 13, 2026",
        "Pathology confirmed stage 4 metastatic melanoma.",
    ),
    (
        "2026-11-18 12:00:00",
        "November 18, 2026",
        "Kory met with his oncologist to discuss immunotherapy treatment. MRI and PET/CT scans found numerous tumors and affected lymph nodes.",
    ),
    (
        "2026-12-03 12:00:00",
        "December 3, 2026",
        "Kory started immunotherapy. The treatment schedule is Yervoy and Opdivo every 3 weeks for 12 weeks. After 12 weeks, it will be Opdivo every 2 weeks until remission is reached.",
    ),
]


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(_):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS subscribers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel TEXT NOT NULL,
                contact TEXT NOT NULL,
                name TEXT,
                unsub_token TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (channel, contact)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS deliveries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                update_id INTEGER NOT NULL,
                subscriber_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                error TEXT,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (update_id, subscriber_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS replies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                contact TEXT NOT NULL,
                body TEXT NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS updates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                body TEXT NOT NULL,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )


def migrate_and_seed():
    with sqlite3.connect(DB_PATH) as conn:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(updates)")]
        if "date_label" not in cols:
            conn.execute("ALTER TABLE updates ADD COLUMN date_label TEXT")
        conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        if conn.execute("SELECT 1 FROM meta WHERE key = 'history_seeded'").fetchone():
            return
        for created_at, label, body in HISTORY:
            conn.execute(
                "INSERT INTO updates (body, created_at, date_label) VALUES (?, ?, ?)",
                (body, created_at, label),
            )
        conn.execute("INSERT INTO meta (key, value) VALUES ('history_seeded', '1')")


init_db()
migrate_and_seed()


@app.template_filter("local")
def local_time(value):
    try:
        dt = datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        return dt.astimezone(APP_TZ).strftime("%b %d, %Y %I:%M %p")
    except (TypeError, ValueError):
        return value or ""


def normalize(channel, raw):
    raw = raw.strip()
    if channel == "email":
        return raw.lower() if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", raw) else None
    if raw.startswith("+") and 8 <= len(re.sub(r"\D", "", raw)) <= 15:
        return "+" + re.sub(r"\D", "", raw)
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 10:
        digits = "1" + digits
    if len(digits) == 11 and digits.startswith("1"):
        return "+" + digits
    return None


def admin_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not session.get("admin"):
            abort(403)
        return view(*args, **kwargs)
    return wrapper


def twilio_send(to, body):
    r = requests.post(
        f"https://api.twilio.com/2010-04-01/Accounts/{TWILIO_SID}/Messages.json",
        auth=(TWILIO_SID, TWILIO_TOKEN),
        data={"From": TWILIO_FROM, "To": to, "Body": body},
        timeout=15,
    )
    r.raise_for_status()


SMS_NORMALIZE = str.maketrans(
    {"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-", "\u2026": "..."}
)


def split_for_sms(text, limit):
    tokens = re.findall(r"\S+\s*", text)
    parts, current = [], ""
    for token in tokens:
        while len(token) > limit:
            if current:
                parts.append(current.strip())
                current = ""
            parts.append(token[:limit].strip())
            token = token[limit:]
        if len(current) + len(token) > limit and current:
            parts.append(current.strip())
            current = ""
        current += token
    if current.strip():
        parts.append(current.strip())
    return parts


def send_sms(to, body):
    text = body.translate(SMS_NORMALIZE)
    chunks = split_for_sms(text, 260 if text.isascii() else 100)
    total = len(chunks)
    for i, chunk in enumerate(chunks, 1):
        label = "An update on Kory: " if total == 1 else f"An update on Kory ({i}/{total}): "
        message = label + chunk
        if i == total:
            message += "\n\nReply STOP to opt out."
        twilio_send(to, message)


def _link_url(match):
    url, trail = match.group(1), ""
    while url and url[-1] in ".,;:!?)":
        trail = url[-1] + trail
        url = url[:-1]
    return f'<a href="{url}">{url}</a>{trail}'


def to_html(text):
    escaped = html.escape(text)
    return URL_RE.sub(_link_url, escaped).replace("\n", "<br>")


def send_email(to, body, token, subject=None):
    unsub_url = f"{BASE_URL}/unsubscribe/{token}"
    text = f"{body}\n\n---\nTo stop receiving these updates, opt out here: {unsub_url}"
    html_body = (
        '<div style="font-family: Arial, sans-serif; font-size: 15px; line-height: 1.5;">'
        f"{to_html(body)}"
        '<hr style="margin-top: 24px; border: none; border-top: 1px solid #ddd;">'
        '<p style="font-size: 13px; color: #666;">To stop receiving these updates, '
        f'<a href="{unsub_url}">opt out here</a>.</p>'
        "</div>"
    )
    r = requests.post(
        "https://api.sendgrid.com/v3/mail/send",
        headers={"Authorization": f"Bearer {SENDGRID_KEY}"},
        json={
            "personalizations": [{"to": [{"email": to}]}],
            "from": {"email": FROM_EMAIL, "name": FROM_NAME},
            "subject": subject or EMAIL_SUBJECT,
            "content": [
                {"type": "text/plain", "value": text},
                {"type": "text/html", "value": html_body},
            ],
            "tracking_settings": {"click_tracking": {"enable": False, "enable_text": False}},
            **({"reply_to": {"email": REPLY_TO}} if REPLY_TO else {}),
        },
        timeout=15,
    )
    r.raise_for_status()


def send_welcome(channel, contact, name, token):
    try:
        if channel == "sms":
            twilio_send(
                contact,
                "Welcome to Kory's Updates! You'll get occasional updates from Kory's family. "
                "Msg & data rates may apply. Reply STOP to opt out, HELP for help.",
            )
        else:
            send_email(
                contact,
                f"Hi {name},\n\nWelcome to Kory's Updates. You'll receive updates from Kory's family "
                f"here as they come in. You can catch up on past updates any time at {BASE_URL}/howskory.\n\n"
                "Thank you for being part of this.",
                token,
                subject="Welcome to Kory's Updates",
            )
    except Exception:
        pass


def summarize_with_cortex(updates):
    """Return a summary string, or None if Cortex isn't configured or the call fails."""
    needed = ("SNOWFLAKE_ACCOUNT", "SNOWFLAKE_USER", "SNOWFLAKE_PASSWORD", "SNOWFLAKE_WAREHOUSE")
    if not all(os.environ.get(k) for k in needed):
        return None
    lines = [f"[{u['date_label'] or local_time(u['created_at'])}] {u['body']}" for u in updates]
    text = "\n\n".join(lines)[:20000]
    prompt = (
        "You are helping family and friends catch up on updates about a loved one named Kory "
        "who is seriously ill. Below are updates written by his family, oldest first. Write a "
        "short, warm, plain-language summary of what has happened, in date order. Use only "
        "information stated in the updates. Do not add medical advice, predictions, or details "
        "that are not stated. If something is unclear, say so. Keep it under 250 words.\n\n"
        "UPDATES:\n" + text
    )
    try:
        import snowflake.connector

        conn = snowflake.connector.connect(
            account=os.environ["SNOWFLAKE_ACCOUNT"],
            user=os.environ["SNOWFLAKE_USER"],
            password=os.environ["SNOWFLAKE_PASSWORD"],
            warehouse=os.environ["SNOWFLAKE_WAREHOUSE"],
            role=os.environ.get("SNOWFLAKE_ROLE") or None,
        )
        try:
            cur = conn.cursor()
            cur.execute("SELECT SNOWFLAKE.CORTEX.COMPLETE(%s, %s)", (CORTEX_MODEL, prompt))
            return cur.fetchone()[0]
        finally:
            conn.close()
    except Exception:
        return None


@app.get("/privacy")
def privacy():
    return render_template("privacy.html")


@app.get("/terms")
def terms():
    return render_template("terms.html")


@app.get("/")
def signup():
    return render_template("signup.html", error=None, done=request.args.get("done"))


@app.get("/howskory")
def howskory():
    choice = request.args.get("window")
    if choice not in WINDOWS:
        return render_template("howskory.html", windows=WINDOWS, choice=None)
    label, offset = WINDOWS[choice]
    db = get_db()
    if offset:
        rows = db.execute(
            "SELECT id, body, created_at, date_label FROM updates WHERE created_at >= datetime('now', ?) ORDER BY created_at ASC, id ASC",
            (offset,),
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT id, body, created_at, date_label FROM updates ORDER BY created_at ASC, id ASC"
        ).fetchall()
    if not rows:
        return render_template("howskory.html", windows=WINDOWS, choice=choice, label=label, summary=None, count=0)
    key = (choice, rows[-1]["id"], len(rows))
    summary = SUMMARY_CACHE.get(key)
    if summary is None:
        summary = summarize_with_cortex(rows)
        if summary:
            if len(SUMMARY_CACHE) > 50:
                SUMMARY_CACHE.clear()
            SUMMARY_CACHE[key] = summary
    return render_template(
        "howskory.html",
        windows=WINDOWS,
        choice=choice,
        label=label,
        summary=summary,
        count=len(rows),
        updates=list(reversed(rows)) if not summary else None,
    )


@app.post("/subscribe")
def subscribe():
    channel = request.form.get("channel")
    name = request.form.get("name", "").strip()[:100]
    contact = normalize(channel, request.form.get("contact", "")) if channel in ("sms", "email") else None
    if not name or not contact:
        return render_template(
            "signup.html",
            error="Please enter your name and a valid phone number or email address.",
            done=None,
        ), 400
    db = get_db()
    existing = db.execute(
        "SELECT active FROM subscribers WHERE channel = ? AND contact = ?", (channel, contact)
    ).fetchone()
    is_new_signup = existing is None or not existing["active"]
    db.execute(
        """
        INSERT INTO subscribers (channel, contact, name, unsub_token, active)
        VALUES (?, ?, ?, ?, 1)
        ON CONFLICT (channel, contact) DO UPDATE SET active = 1, name = excluded.name
        """,
        (channel, contact, name, secrets.token_urlsafe(24)),
    )
    db.commit()
    if is_new_signup:
        token = db.execute(
            "SELECT unsub_token FROM subscribers WHERE channel = ? AND contact = ?", (channel, contact)
        ).fetchone()[0]
        send_welcome(channel, contact, name, token)
    return redirect(url_for("signup", done=1))


@app.route("/admin", methods=["GET", "POST"])
def admin():
    if request.method == "POST":
        if hmac.compare_digest(request.form.get("password", ""), ADMIN_PASSWORD):
            session["admin"] = True
            return redirect(url_for("admin"))
        return render_template("admin.html", logged_in=False, error="Wrong password."), 401
    if not session.get("admin"):
        return render_template("admin.html", logged_in=False, error=None)
    db = get_db()
    updates = db.execute(
        "SELECT id, body, created_at, date_label FROM updates ORDER BY created_at DESC, id DESC"
    ).fetchall()
    subscribers = db.execute(
        "SELECT id, name, channel, contact, active, created_at FROM subscribers ORDER BY created_at DESC, id DESC"
    ).fetchall()
    replies = db.execute(
        """
        SELECT r.id, r.contact, r.body, r.created_at,
               (SELECT name FROM subscribers s WHERE s.contact = r.contact LIMIT 1) AS name
        FROM replies r ORDER BY r.created_at DESC, r.id DESC
        """
    ).fetchall()
    stats = {
        row["update_id"]: row
        for row in db.execute(
            """
            SELECT update_id,
                   SUM(status = 'sent') AS sent,
                   SUM(status = 'failed') AS failed,
                   SUM(status = 'pending') AS pending
            FROM deliveries GROUP BY update_id
            """
        ).fetchall()
    }
    failures = {}
    for row in db.execute(
        """
        SELECT d.update_id, s.name, s.contact, d.error
        FROM deliveries d JOIN subscribers s ON s.id = d.subscriber_id
        WHERE d.status = 'failed' ORDER BY s.name
        """
    ).fetchall():
        failures.setdefault(row["update_id"], []).append(row)
    return render_template(
        "admin.html",
        logged_in=True,
        error=None,
        result=request.args.get("result"),
        updates=updates,
        subscribers=subscribers,
        replies=replies,
        stats=stats,
        failures=failures,
        sending=set(ACTIVE_SENDS),
    )


@app.post("/admin/logout")
def logout():
    session.pop("admin", None)
    return redirect(url_for("admin"))


ACTIVE_SENDS = set()
SEND_LOCK = threading.Lock()


def error_text(exc):
    response = getattr(exc, "response", None)
    if response is not None:
        return f"{response.status_code}: {response.text[:250]}"
    return str(exc)[:250]


def deliver_update(update_id):
    with SEND_LOCK:
        if update_id in ACTIVE_SENDS:
            return
        ACTIVE_SENDS.add(update_id)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        update = conn.execute("SELECT body FROM updates WHERE id = ?", (update_id,)).fetchone()
        if update is None:
            return
        rows = conn.execute(
            """
            SELECT d.id, s.channel, s.contact, s.unsub_token
            FROM deliveries d JOIN subscribers s ON s.id = d.subscriber_id
            WHERE d.update_id = ? AND d.status != 'sent' AND s.active = 1
            ORDER BY d.id
            """,
            (update_id,),
        ).fetchall()
        for row in rows:
            try:
                if row["channel"] == "sms":
                    send_sms(row["contact"], update["body"])
                else:
                    send_email(row["contact"], update["body"], row["unsub_token"])
                status, error = "sent", None
            except Exception as exc:
                status, error = "failed", error_text(exc)
            conn.execute(
                "UPDATE deliveries SET status = ?, error = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (status, error, row["id"]),
            )
            conn.commit()
    finally:
        conn.close()
        with SEND_LOCK:
            ACTIVE_SENDS.discard(update_id)


def queue_and_start(db, update_id):
    """Queue every active subscriber who hasn't received this update, then send in the background."""
    db.execute(
        """
        INSERT OR IGNORE INTO deliveries (update_id, subscriber_id)
        SELECT ?, id FROM subscribers WHERE active = 1
        """,
        (update_id,),
    )
    db.commit()
    queued = db.execute(
        """
        SELECT COUNT(*) FROM deliveries d JOIN subscribers s ON s.id = d.subscriber_id
        WHERE d.update_id = ? AND d.status != 'sent' AND s.active = 1
        """,
        (update_id,),
    ).fetchone()[0]
    thread = threading.Thread(target=deliver_update, args=(update_id,), daemon=True)
    thread.start()
    return queued, thread


@app.post("/admin/send")
@admin_required
def send():
    message = request.form.get("message", "").strip()
    if not message:
        return redirect(url_for("admin"))
    db = get_db()
    update_id = db.execute("INSERT INTO updates (body) VALUES (?)", (message,)).lastrowid
    db.commit()
    queued, _ = queue_and_start(db, update_id)
    return redirect(
        url_for("admin", result=f"Sending to {queued} subscribers. Refresh this page in a minute to see progress.")
    )


@app.post("/admin/resend/<int:update_id>")
@admin_required
def resend(update_id):
    db = get_db()
    update = db.execute("SELECT date_label FROM updates WHERE id = ?", (update_id,)).fetchone()
    if update is None or update["date_label"]:
        abort(404)
    queued, _ = queue_and_start(db, update_id)
    return redirect(
        url_for("admin", result=f"Sending to {queued} subscribers who haven't received it. Refresh in a minute.")
    )


@app.post("/admin/delete-update/<int:update_id>")
@admin_required
def delete_update(update_id):
    db = get_db()
    db.execute("DELETE FROM deliveries WHERE update_id = ?", (update_id,))
    db.execute("DELETE FROM updates WHERE id = ?", (update_id,))
    db.commit()
    SUMMARY_CACHE.clear()
    return redirect(url_for("admin", result="Update deleted."))


@app.post("/admin/reactivate-subscriber/<int:subscriber_id>")
@admin_required
def reactivate_subscriber(subscriber_id):
    db = get_db()
    row = db.execute("SELECT channel FROM subscribers WHERE id = ?", (subscriber_id,)).fetchone()
    if row is None:
        abort(404)
    if row["channel"] != "email":
        return redirect(url_for("admin", result="Text subscribers must text START from their own phone to re-subscribe."))
    db.execute("UPDATE subscribers SET active = 1 WHERE id = ?", (subscriber_id,))
    db.commit()
    return redirect(url_for("admin", result="Subscriber reactivated."))


@app.post("/admin/delete-subscriber/<int:subscriber_id>")
@admin_required
def delete_subscriber(subscriber_id):
    db = get_db()
    db.execute("DELETE FROM deliveries WHERE subscriber_id = ?", (subscriber_id,))
    db.execute("DELETE FROM subscribers WHERE id = ?", (subscriber_id,))
    db.commit()
    return redirect(url_for("admin", result="Subscriber deleted."))


def valid_twilio_signature(url, params, signature):
    data = url + "".join(key + params[key] for key in sorted(params))
    digest = hmac.new(TWILIO_TOKEN.encode(), data.encode(), hashlib.sha1).digest()
    expected = base64.b64encode(digest).decode()
    return hmac.compare_digest(expected, signature or "")


@app.post("/twilio/inbound")
def twilio_inbound():
    params = request.form.to_dict()
    if not valid_twilio_signature(f"{BASE_URL}/twilio/inbound", params, request.headers.get("X-Twilio-Signature")):
        abort(403)
    sender = params.get("From", "")
    body = params.get("Body", "").strip()[:1000]
    keyword = body.upper()
    db = get_db()
    if keyword in OPT_OUT_WORDS:
        db.execute("UPDATE subscribers SET active = 0 WHERE channel = 'sms' AND contact = ?", (sender,))
    elif keyword == "START":
        db.execute("UPDATE subscribers SET active = 1 WHERE channel = 'sms' AND contact = ?", (sender,))
    else:
        db.execute("INSERT INTO replies (contact, body) VALUES (?, ?)", (sender, body))
    db.commit()
    return Response("<Response/>", mimetype="text/xml")


@app.post("/admin/delete-reply/<int:reply_id>")
@admin_required
def delete_reply(reply_id):
    db = get_db()
    db.execute("DELETE FROM replies WHERE id = ?", (reply_id,))
    db.commit()
    return redirect(url_for("admin", result="Reply deleted."))


@app.route("/unsubscribe/<token>", methods=["GET", "POST"])
def unsubscribe(token):
    db = get_db()
    row = db.execute("SELECT id FROM subscribers WHERE unsub_token = ?", (token,)).fetchone()
    if row is None:
        abort(404)
    if request.method == "POST":
        db.execute("UPDATE subscribers SET active = 0 WHERE unsub_token = ?", (token,))
        db.commit()
        return render_template("unsubscribe.html", done=True, token=token)
    return render_template("unsubscribe.html", done=False, token=token)


if __name__ == "__main__":
    app.run(debug=False)
