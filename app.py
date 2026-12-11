import hmac
import os
import re
import secrets
import sqlite3
from functools import wraps

import requests
from flask import Flask, abort, g, redirect, render_template, request, session, url_for

app = Flask(__name__)
app.secret_key = os.environ["FLASK_SECRET"]
app.config.update(SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True)

ADMIN_PASSWORD = os.environ["ADMIN_PASSWORD"]
BASE_URL = os.environ.get("BASE_URL", "http://localhost:5000").rstrip("/")
DB_PATH = os.environ.get("DB_PATH", "subscribers.db")
TWILIO_SID = os.environ.get("TWILIO_ACCOUNT_SID", "")
TWILIO_TOKEN = os.environ.get("TWILIO_AUTH_TOKEN", "")
TWILIO_FROM = os.environ.get("TWILIO_FROM_NUMBER", "")
SENDGRID_KEY = os.environ.get("SENDGRID_API_KEY", "")
FROM_EMAIL = os.environ.get("FROM_EMAIL", "updates@kkupdates.com")
FROM_NAME = os.environ.get("FROM_NAME", "Kory Updates")
EMAIL_SUBJECT = os.environ.get("EMAIL_SUBJECT", "An Update on Kory")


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


init_db()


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


def send_sms(to, body):
    r = requests.post(
        f"https://api.twilio.com/2010-04-01/Accounts/{TWILIO_SID}/Messages.json",
        auth=(TWILIO_SID, TWILIO_TOKEN),
        data={"From": TWILIO_FROM, "To": to, "Body": f"{body}\n\nReply STOP to opt out."},
        timeout=15,
    )
    r.raise_for_status()


def send_email(to, body, token):
    text = f"{body}\n\n---\nTo stop receiving these updates: {BASE_URL}/unsubscribe/{token}"
    r = requests.post(
        "https://api.sendgrid.com/v3/mail/send",
        headers={"Authorization": f"Bearer {SENDGRID_KEY}"},
        json={
            "personalizations": [{"to": [{"email": to}]}],
            "from": {"email": FROM_EMAIL, "name": FROM_NAME},
            "subject": EMAIL_SUBJECT,
            "content": [{"type": "text/plain", "value": text}],
        },
        timeout=15,
    )
    r.raise_for_status()


@app.get("/privacy")
def privacy():
    return render_template("privacy.html")


@app.get("/terms")
def terms():
    return render_template("terms.html")


@app.get("/")
def signup():
    return render_template("signup.html", error=None, done=request.args.get("done"))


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
    db.execute(
        """
        INSERT INTO subscribers (channel, contact, name, unsub_token, active)
        VALUES (?, ?, ?, ?, 1)
        ON CONFLICT (channel, contact) DO UPDATE SET active = 1, name = excluded.name
        """,
        (channel, contact, name, secrets.token_urlsafe(24)),
    )
    db.commit()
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
    subscribers = get_db().execute(
        "SELECT name, channel, contact, active, created_at FROM subscribers ORDER BY created_at DESC"
    ).fetchall()
    return render_template(
        "admin.html",
        logged_in=True,
        error=None,
        result=request.args.get("result"),
        subscribers=subscribers,
    )


@app.post("/admin/logout")
def logout():
    session.pop("admin", None)
    return redirect(url_for("admin"))


@app.post("/admin/send")
@admin_required
def send():
    message = request.form.get("message", "").strip()
    if not message:
        return redirect(url_for("admin"))
    rows = get_db().execute(
        "SELECT channel, contact, unsub_token FROM subscribers WHERE active = 1"
    ).fetchall()
    sent = failed = 0
    for row in rows:
        try:
            if row["channel"] == "sms":
                send_sms(row["contact"], message)
            else:
                send_email(row["contact"], message, row["unsub_token"])
            sent += 1
        except Exception:
            failed += 1
    return redirect(url_for("admin", result=f"Sent {sent}, failed {failed}."))


@app.get("/unsubscribe/<token>")
def unsubscribe(token):
    db = get_db()
    db.execute("UPDATE subscribers SET active = 0 WHERE unsub_token = ?", (token,))
    db.commit()
    return "You have been unsubscribed and will no longer receive updates."


if __name__ == "__main__":
    app.run(debug=False)
