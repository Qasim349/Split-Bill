"""SharedFund - a shared-expense portal for a small group with one fund holder.

Run locally:   flask --app app run --debug
On Vercel:     this file is the entrypoint (it exposes `app`).
"""
import csv
import io
import json
import os
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
from functools import wraps

from flask import (Flask, Response, abort, flash, g, redirect, render_template,
                   request, session, url_for)
from jinja2 import ChoiceLoader, DictLoader, FileSystemLoader
from werkzeug.exceptions import HTTPException
from werkzeug.security import check_password_hash, generate_password_hash

import db as dbm
import logic as L

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# On Vercel static files are served from public/ by the CDN; Flask serves the
# same folder when running locally.
app = Flask(__name__, static_folder="public", static_url_path="")
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY") or "dev-only-secret-change-me",
    SQLITE_PATH=os.environ.get("SQLITE_PATH") or os.path.join(BASE_DIR, "data", "sharedfund.db"),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=bool(os.environ.get("VERCEL")),
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
    MAX_CONTENT_LENGTH=1024 * 1024,
)

DEFAULT_CATEGORIES = ["Groceries", "Rent", "Electricity", "Gas", "Water", "Internet",
                      "Mobile / load", "Food & dining", "Transport", "Household items",
                      "Medical", "Maintenance", "Entertainment", "Other"]
KINDS = {"expense": "Expense", "contribution": "Contribution", "payout": "Payout / refund"}
STATUS_LABEL = {"pending": "Pending approval", "approved": "Approved",
                "rejected": "Rejected", "void": "Voided"}
SPLIT_LABEL = {"equal": "Equal", "shares": "By shares", "exact": "Exact amounts"}
MAX_FAILED_LOGINS = 5
LOCK_MINUTES = 10

_schema_ready = set()


# --------------------------------------------------------------------------
# Time helpers
# --------------------------------------------------------------------------
def app_tz():
    name = os.environ.get("APP_TZ", "Asia/Karachi")
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        return timezone.utc


def utcnow_str():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def today_local():
    return datetime.now(app_tz()).date()


def current_month():
    return today_local().strftime("%Y-%m")


# --------------------------------------------------------------------------
# Request lifecycle: db, settings, user, csrf
# --------------------------------------------------------------------------
def config_problems():
    problems = []
    if os.environ.get("VERCEL"):
        if not os.environ.get("SECRET_KEY"):
            problems.append("Environment variable SECRET_KEY is not set.")
        if not dbm.database_url():
            problems.append("No database is connected (DATABASE_URL / POSTGRES_URL is not set). "
                            "Vercel has no permanent disk, so a Postgres database is required.")
    return problems


def open_db():
    url = dbm.database_url()
    path = app.config["SQLITE_PATH"]
    d = dbm.Database(url, path)
    key = url or path
    if key not in _schema_ready:
        dbm.ensure_schema(d)
        _schema_ready.add(key)
    return d


def load_settings():
    rows = g.db.all("SELECT skey, svalue FROM settings")
    s = {r["skey"]: r["svalue"] for r in rows}
    s.setdefault("group_name", "Shared Fund")
    s.setdefault("currency", "PKR")
    s.setdefault("registration_open", "1")
    s.setdefault("invite_code", "")
    return s


def set_setting(key, value):
    g.db.execute("INSERT INTO settings (skey, svalue) VALUES (?, ?) "
                 "ON CONFLICT (skey) DO UPDATE SET svalue = excluded.svalue", (key, value))
    g.settings[key] = value


def csrf_token():
    tok = session.get("_csrf")
    if not tok:
        tok = secrets.token_urlsafe(24)
        session["_csrf"] = tok
    return tok


# Templates: use the templates/ folder, falling back to the copy compiled into
# templates_bundle.py (a .py file is always deployed, data files may not be).
try:
    from templates_bundle import TEMPLATES as _BUNDLED_TEMPLATES
except ImportError:  # pragma: no cover
    _BUNDLED_TEMPLATES = {}
app.jinja_env.loader = ChoiceLoader([FileSystemLoader(os.path.join(BASE_DIR, "templates")),
                                     DictLoader(_BUNDLED_TEMPLATES)])


def render_safe(template, status, **ctx):
    """Render a page; if even that fails, return plain HTML rather than crashing."""
    try:
        return render_template(template, **ctx), status
    except Exception:
        app.logger.exception("Could not render %s", template)
        return ("<h1>%s</h1><p>The app could not display this page. Check the deployment logs.</p>" % status,
                status)


# Globals (not just context-processor values) so imported macros can see them too.
app.jinja_env.globals.update(csrf_token=csrf_token, KINDS=KINDS, STATUS_LABEL=STATUS_LABEL,
                             SPLIT_LABEL=SPLIT_LABEL)


@app.before_request
def before_request():
    g.db = None
    g.user = None
    g.settings = {"group_name": "Shared Fund", "currency": "PKR"}
    g.user_count = 0
    if request.endpoint in ("static", "healthz"):
        return None
    problems = config_problems()
    if problems:
        return render_safe("config_error.html", 503, problems=problems)
    g.db = open_db()
    g.settings = load_settings()
    g.user_count = g.db.one("SELECT COUNT(*) AS n FROM users")["n"]
    uid = session.get("uid")
    if uid:
        user = g.db.one("SELECT * FROM users WHERE id = ?", (uid,))
        if user and user["active"]:
            g.user = user
        else:
            session.clear()
    if request.method == "POST":
        sent = request.form.get("csrf_token", "")
        expected = session.get("_csrf", "")
        if not expected or not secrets.compare_digest(sent, expected):
            abort(400, "Your session expired or the form was invalid. Please go back, refresh and try again.")
    if g.user_count == 0 and request.endpoint != "setup":
        return redirect(url_for("setup"))
    return None


@app.after_request
def after_request(resp):
    d = g.get("db")
    if d is not None:
        try:
            if resp.status_code < 400:
                d.commit()
            else:
                d.rollback()
        except Exception:
            app.logger.exception("commit failed")
            d.rollback()
            return render_template("error.html", code=500,
                                   message="Could not save your changes."), 500
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    if request.endpoint not in ("static", "healthz"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


@app.teardown_request
def teardown_request(exc):
    d = g.get("db")
    if d is not None:
        if exc is not None:
            d.rollback()
        d.close()


@app.errorhandler(Exception)
def handle_error(exc):
    if isinstance(exc, HTTPException):
        code, message = exc.code, exc.description
    else:
        if app.testing:
            raise exc
        app.logger.exception("Unhandled error")
        code, message = 500, "Something went wrong on our side."
    if g.get("db") is not None:
        g.db.rollback()
    return render_safe("error.html", code, code=code, message=message)


@app.get("/healthz")
def healthz():
    return "ok"


# --------------------------------------------------------------------------
# Template helpers
# --------------------------------------------------------------------------
@app.context_processor
def inject():
    return {
        "me": g.get("user"),
        "group_name": g.get("settings", {}).get("group_name", "Shared Fund"),
        "currency": g.get("settings", {}).get("currency", "PKR"),
        "KINDS": KINDS,
        "STATUS_LABEL": STATUS_LABEL,
        "SPLIT_LABEL": SPLIT_LABEL,
        "pending_count": pending_count_for_nav(),
    }


def pending_count_for_nav():
    try:
        if g.get("db") is None or not g.get("user"):
            return 0
        if g.user["role"] == "admin":
            return g.db.one("SELECT COUNT(*) AS n FROM entries WHERE status = 'pending'")["n"]
        return 0
    except Exception:
        return 0


@app.template_filter("money")
def money_filter(cents):
    if cents is None:
        return ""
    cur = g.get("settings", {}).get("currency", "PKR")
    text = L.format_cents(int(cents))
    return "-{} {}".format(cur, text[1:]) if text.startswith("-") else "{} {}".format(cur, text)


@app.template_filter("num")
def num_filter(cents):
    return "" if cents is None else L.format_cents(int(cents))


@app.template_filter("balclass")
def balclass_filter(cents):
    cents = int(cents or 0)
    return "neg" if cents < 0 else ("pos" if cents > 0 else "zero")


@app.template_filter("datefmt")
def datefmt_filter(s):
    try:
        return date.fromisoformat(s).strftime("%d %b %Y")
    except (TypeError, ValueError):
        return s or ""


@app.template_filter("monthfmt")
def monthfmt_filter(ym):
    try:
        return datetime.strptime(ym + "-01", "%Y-%m-%d").strftime("%B %Y")
    except (TypeError, ValueError):
        return ym or ""


@app.template_filter("localtime")
def localtime_filter(s):
    try:
        dt = datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        return dt.astimezone(app_tz()).strftime("%d %b %Y, %H:%M")
    except (TypeError, ValueError):
        return s or ""


# --------------------------------------------------------------------------
# Auth helpers
# --------------------------------------------------------------------------
def is_admin():
    return bool(g.get("user")) and g.user["role"] == "admin"


def login_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if not g.user:
            return redirect(url_for("login", next=request.full_path if request.method == "GET" else None))
        return fn(*a, **kw)
    return wrapper


def admin_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if not g.user:
            return redirect(url_for("login"))
        if g.user["role"] != "admin":
            abort(403, "Only the admin can do this.")
        return fn(*a, **kw)
    return wrapper


def safe_next(target):
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return None


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def validate_new_user(name, email, password, confirm=None):
    errors = []
    if not name or len(name) > 60:
        errors.append("Enter a name (up to 60 characters).")
    if not EMAIL_RE.match(email) or len(email) > 120:
        errors.append("Enter a valid email address.")
    if len(password) < 8:
        errors.append("Password must be at least 8 characters.")
    if confirm is not None and password != confirm:
        errors.append("Passwords do not match.")
    return errors


def create_user(name, email, password, role="member"):
    return g.db.insert(
        "INSERT INTO users (name, email, password_hash, role, active, created_at) VALUES (?,?,?,?,1,?)",
        (name, email, generate_password_hash(password), role, utcnow_str()))


def audit(entry_id, action, detail=None):
    g.db.execute(
        "INSERT INTO audit_log (entry_id, user_id, action, detail, created_at) VALUES (?,?,?,?,?)",
        (entry_id, g.user["id"] if g.user else None, action,
         json.dumps(detail, ensure_ascii=False) if detail is not None else None, utcnow_str()))


# --------------------------------------------------------------------------
# Setup / login / registration
# --------------------------------------------------------------------------
@app.route("/setup", methods=["GET", "POST"])
def setup():
    if g.user_count > 0:
        return redirect(url_for("login"))
    errors = []
    f = request.form
    if request.method == "POST":
        group = f.get("group_name", "").strip() or "Shared Fund"
        currency = f.get("currency", "").strip() or "PKR"
        name, email = f.get("name", "").strip(), f.get("email", "").strip().lower()
        errors = validate_new_user(name, email, f.get("password", ""), f.get("confirm", ""))
        if len(group) > 60:
            errors.append("Group name is too long.")
        if not re.match(r"^[^\s<>&\"']{1,6}$", currency):
            errors.append("Currency should be a short code such as PKR, USD or Rs.")
        if not errors:
            uid = create_user(name, email, f["password"], "admin")
            g.user = {"id": uid, "role": "admin", "name": name}
            set_setting("group_name", group)
            set_setting("currency", currency)
            set_setting("invite_code", secrets.token_hex(4))
            set_setting("registration_open", "1")
            audit(None, "setup", {"text": "created the group and the admin account"})
            session.clear()
            session["uid"] = uid
            session.permanent = True
            flash("Welcome! Your group is ready. Share the invite code from the Admin page with your members.", "ok")
            return redirect(url_for("dashboard"))
    return render_template("setup.html", errors=errors, f=f)


@app.route("/login", methods=["GET", "POST"])
def login():
    if g.user:
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = g.db.one("SELECT * FROM users WHERE email = ?", (email,))
        now = utcnow_str()
        if user and user["locked_until"] and user["locked_until"] > now:
            flash("Too many failed attempts. Try again in a few minutes.", "err")
        elif user and user["active"] and check_password_hash(user["password_hash"], password):
            g.db.execute("UPDATE users SET failed_logins = 0, locked_until = NULL WHERE id = ?", (user["id"],))
            session.clear()
            session["uid"] = user["id"]
            session.permanent = True
            return redirect(safe_next(request.args.get("next")) or url_for("dashboard"))
        else:
            if user:
                fails = user["failed_logins"] + 1
                locked = None
                if fails >= MAX_FAILED_LOGINS:
                    locked = (datetime.now(timezone.utc) + timedelta(minutes=LOCK_MINUTES)).strftime("%Y-%m-%d %H:%M:%S")
                    fails = 0
                g.db.execute("UPDATE users SET failed_logins = ?, locked_until = ? WHERE id = ?",
                             (fails, locked, user["id"]))
            flash("Wrong email or password.", "err")
    return render_template("login.html")


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/register", methods=["GET", "POST"])
def register():
    if g.user:
        return redirect(url_for("dashboard"))
    if g.settings.get("registration_open") != "1":
        abort(403, "Registration is closed. Ask the admin to create your account.")
    errors = []
    f = request.form
    if request.method == "POST":
        name, email = f.get("name", "").strip(), f.get("email", "").strip().lower()
        errors = validate_new_user(name, email, f.get("password", ""), f.get("confirm", ""))
        code = f.get("invite_code", "").strip()
        if not g.settings["invite_code"] or not secrets.compare_digest(code, g.settings["invite_code"]):
            errors.append("The invite code is not correct.")
        if not errors and g.db.one("SELECT 1 AS x FROM users WHERE email = ?", (email,)):
            errors.append("An account with this email already exists.")
        if not errors:
            uid = create_user(name, email, f["password"], "member")
            g.user = {"id": uid, "role": "member", "name": name}
            audit(None, "user_registered", {"text": "joined the group with the invite code"})
            session.clear()
            session["uid"] = uid
            session.permanent = True
            flash("Account created. Welcome!", "ok")
            return redirect(url_for("dashboard"))
    return render_template("register.html", errors=errors, f=f)


@app.route("/account", methods=["GET", "POST"])
@login_required
def account():
    errors = []
    if request.method == "POST":
        f = request.form
        if not check_password_hash(g.user["password_hash"], f.get("current", "")):
            errors.append("Your current password is not correct.")
        if len(f.get("new", "")) < 8:
            errors.append("New password must be at least 8 characters.")
        if f.get("new") != f.get("confirm"):
            errors.append("New passwords do not match.")
        if not errors:
            g.db.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                         (generate_password_hash(f["new"]), g.user["id"]))
            audit(None, "password_changed", {"text": "changed their own password"})
            flash("Password updated.", "ok")
            return redirect(url_for("account"))
    return render_template("account.html", errors=errors)


# --------------------------------------------------------------------------
# Data loading
# --------------------------------------------------------------------------
def all_users():
    return g.db.all("SELECT id, name, email, role, active FROM users ORDER BY LOWER(name), id")


def user_names():
    m = g.get("_names")
    if m is None:
        m = {u["id"]: u["name"] for u in all_users()}
        g._names = m
    return m


def load_ledger():
    """Approved entries -> (entries, ledger events)."""
    entries = g.db.all(
        "SELECT id, kind, entry_date, title, category, amount_cents, paid_by, user_id "
        "FROM entries WHERE status = 'approved' ORDER BY entry_date, id")
    share_rows = g.db.all(
        "SELECT s.entry_id, s.user_id, s.amount_cents FROM entry_shares s "
        "JOIN entries e ON e.id = s.entry_id WHERE e.status = 'approved'")
    by_entry = {}
    for r in share_rows:
        by_entry.setdefault(r["entry_id"], {})[r["user_id"]] = int(r["amount_cents"])
    for e in entries:
        e["amount_cents"] = int(e["amount_cents"])
    return entries, L.ledger_events(entries, by_entry)


ENTRY_SELECT = """
SELECT e.*, cu.name AS creator_name, pu.name AS payer_name, mu.name AS member_name,
       au.name AS approver_name, uu.name AS updater_name
FROM entries e
LEFT JOIN users cu ON cu.id = e.created_by
LEFT JOIN users pu ON pu.id = e.paid_by
LEFT JOIN users mu ON mu.id = e.user_id
LEFT JOIN users au ON au.id = e.approved_by
LEFT JOIN users uu ON uu.id = e.updated_by
"""


def get_entry_or_404(eid):
    e = g.db.one(ENTRY_SELECT + " WHERE e.id = ?", (eid,))
    if not e:
        abort(404, "That entry does not exist.")
    e["amount_cents"] = int(e["amount_cents"])
    return e


def get_shares(eid):
    rows = g.db.all(
        "SELECT s.user_id, s.amount_cents, s.weight, u.name FROM entry_shares s "
        "JOIN users u ON u.id = s.user_id WHERE s.entry_id = ? ORDER BY LOWER(u.name)", (eid,))
    for r in rows:
        r["amount_cents"] = int(r["amount_cents"])
    return rows


def get_month():
    m = request.args.get("month", "")
    return m if L.valid_month(m) else current_month()


# --------------------------------------------------------------------------
# Permissions
# --------------------------------------------------------------------------
def can_edit(e):
    if not g.user or e["status"] == "void":
        return False
    if is_admin():
        return True
    return e["created_by"] == g.user["id"] and e["status"] in ("pending", "rejected")


def can_void(e):
    if not g.user or e["status"] == "void":
        return False
    if is_admin():
        return True
    return e["created_by"] == g.user["id"] and e["status"] == "pending"


# --------------------------------------------------------------------------
# Dashboard
# --------------------------------------------------------------------------
@app.get("/")
@login_required
def dashboard():
    month = get_month()
    start, end = L.month_bounds(month)
    users = all_users()
    entries, events = load_ledger()
    bal = L.balances(events, [u["id"] for u in users])
    cash = L.fund_cash(entries)

    in_month = [e for e in entries if start <= e["entry_date"] <= end]
    spent = sum(e["amount_cents"] for e in in_month if e["kind"] == "expense")
    cats = {}
    for e in in_month:
        if e["kind"] == "expense":
            key = e["category"] or "Uncategorised"
            cats[key] = cats.get(key, 0) + e["amount_cents"]
    cat_rows = sorted(cats.items(), key=lambda kv: -kv[1])
    month_rows = {r["user_id"]: r for r in L.month_report(events, start, end, [u["id"] for u in users])}

    members = []
    for u in users:
        if not u["active"] and bal.get(u["id"], 0) == 0:
            continue
        r = month_rows.get(u["id"], {})
        members.append(dict(u, balance=bal.get(u["id"], 0), month_share=-r.get("share", 0),
                            month_contrib=r.get("contribution", 0)))

    if is_admin():
        pending = g.db.all(ENTRY_SELECT + " WHERE e.status = 'pending' ORDER BY e.created_at DESC LIMIT 20")
    else:
        pending = g.db.all(ENTRY_SELECT + " WHERE e.status IN ('pending','rejected') AND e.created_by = ? "
                           "ORDER BY e.created_at DESC LIMIT 20", (g.user["id"],))

    recent = recent_activity(8)
    return render_template(
        "dashboard.html", month=month, prev_month=L.shift_month(month, -1),
        next_month=L.shift_month(month, 1), members=members, my_balance=bal.get(g.user["id"], 0),
        fund_cash=cash, spent=spent, cat_rows=cat_rows, pending=pending, recent=recent,
        balances_total=sum(bal.values()))


def recent_activity(limit):
    rows = g.db.all(
        "SELECT a.*, u.name AS user_name, e.title AS entry_title FROM audit_log a "
        "LEFT JOIN users u ON u.id = a.user_id LEFT JOIN entries e ON e.id = a.entry_id "
        "ORDER BY a.id DESC LIMIT ?", (limit,))
    for r in rows:
        r["detail"] = json.loads(r["detail"]) if r["detail"] else {}
    return rows


# --------------------------------------------------------------------------
# Entry form parsing / snapshots
# --------------------------------------------------------------------------
def parse_entry_form(form, kind, allowed_participants, all_user_ids, forced_user_id=None):
    """Validate the entry form. Returns (data, errors)."""
    errors = []
    d = {"kind": kind, "paid_by": None, "user_id": None, "split_type": None, "shares": {}}

    try:
        d["entry_date"] = date.fromisoformat(form.get("entry_date", "").strip()).isoformat()
    except ValueError:
        d["entry_date"] = today_local().isoformat()
        errors.append("Enter a valid date.")

    try:
        amount = L.to_cents(form.get("amount", ""))
        if amount <= 0 or amount > L.MAX_CENTS:
            raise ValueError
    except ValueError:
        amount = 0
        errors.append("Enter an amount greater than zero (numbers only, e.g. 2500 or 2500.50).")
    d["amount_cents"] = amount

    d["title"] = form.get("title", "").strip()[:120]
    d["description"] = form.get("description", "").strip()[:1000]
    d["category"] = form.get("category", "").strip()[:40]
    receipt = form.get("receipt_url", "").strip()[:500]
    if receipt and not re.match(r"^https?://", receipt, re.I):
        errors.append("The receipt link must start with http:// or https://")
        receipt = ""
    d["receipt_url"] = receipt

    if kind == "expense":
        if not d["title"]:
            errors.append("Give the expense a short title (what was bought / paid).")
        if not d["description"]:
            errors.append("Say why this money was spent, so everyone can see the reason.")

        paid = form.get("paid_by", "fund")
        if paid == "fund":
            d["paid_by"] = None
        elif paid.isdigit() and int(paid) in all_user_ids:
            d["paid_by"] = int(paid)
        else:
            errors.append("Choose who paid.")

        parts = []
        for x in form.getlist("participants"):
            if x.isdigit() and int(x) in allowed_participants and int(x) not in parts:
                parts.append(int(x))
        parts.sort()
        if not parts:
            errors.append("Pick at least one person who shared this expense.")

        split = form.get("split_type", "equal")
        if split not in SPLIT_LABEL:
            split = "equal"
        d["split_type"] = split

        if parts and amount > 0:
            try:
                if split == "equal":
                    cents = L.split_equal(amount, parts)
                    d["shares"] = {u: (cents[u], "1") for u in parts}
                elif split == "shares":
                    weights = {}
                    for u in parts:
                        try:
                            weights[u] = L.parse_weight(form.get("weight_%d" % u, ""))
                        except ValueError:
                            raise ValueError("Enter a share weight above zero for %s." % user_names().get(u, "everyone selected"))
                    cents = L.split_by_weights(amount, weights)
                    d["shares"] = {u: (cents[u], form.get("weight_%d" % u, "1").strip()) for u in parts}
                else:
                    exact = {}
                    for u in parts:
                        try:
                            exact[u] = L.to_cents(form.get("exact_%d" % u, "") or "0")
                        except ValueError:
                            raise ValueError("Enter a valid amount for %s." % user_names().get(u, "everyone selected"))
                    cents = L.split_exact(amount, exact)
                    d["shares"] = {u: (cents[u], "") for u in parts}
            except ValueError as ex:
                msg = str(ex)
                errors.append(msg[0].upper() + msg[1:] + ("." if not msg.endswith(".") else ""))
    else:
        member = forced_user_id
        if member is None:
            raw = form.get("user_id", "")
            member = int(raw) if raw.isdigit() else None
        if member is None or member not in all_user_ids:
            errors.append("Choose the member this is for.")
            member = None
        d["user_id"] = member
        if not d["title"]:
            d["title"] = "Monthly contribution" if kind == "contribution" else "Payout / refund"
    return d, errors


def data_from_entry(e, share_rows):
    return {
        "kind": e["kind"], "entry_date": e["entry_date"], "title": e["title"],
        "description": e["description"], "category": e["category"],
        "amount_cents": int(e["amount_cents"]), "paid_by": e["paid_by"], "user_id": e["user_id"],
        "split_type": e["split_type"], "receipt_url": e["receipt_url"],
        "shares": {s["user_id"]: (int(s["amount_cents"]), s["weight"]) for s in share_rows},
    }


def snapshot(d):
    """Human readable view of an entry, used for the edit history."""
    names = user_names()
    s = {"Date": d["entry_date"], "Title": d["title"], "Amount": L.format_cents(d["amount_cents"])}
    if d["kind"] == "expense":
        s["Reason"] = d["description"]
        s["Category"] = d["category"] or "-"
        s["Paid by"] = names.get(d["paid_by"], "?") if d["paid_by"] else "Common fund"
        s["Split"] = SPLIT_LABEL.get(d["split_type"], "")
        s["Shared by"] = ", ".join("%s %s" % (names.get(u, "?"), L.format_cents(c))
                                   for u, (c, _w) in sorted(d["shares"].items(), key=lambda kv: names.get(kv[0], "")))
    else:
        s["Member"] = names.get(d["user_id"], "?")
        if d["description"]:
            s["Note"] = d["description"]
    s["Receipt"] = d["receipt_url"] or "-"
    return s


def diff_snapshots(before, after):
    return {k: [before.get(k), after.get(k)] for k in list(before) + [k for k in after if k not in before]
            if before.get(k) != after.get(k)}


def write_shares(eid, shares):
    g.db.execute("DELETE FROM entry_shares WHERE entry_id = ?", (eid,))
    for uid, (cents, weight) in shares.items():
        g.db.execute("INSERT INTO entry_shares (entry_id, user_id, amount_cents, weight) VALUES (?,?,?,?)",
                     (eid, uid, cents, weight))


def form_values_blank(kind, users):
    return {
        "kind": kind, "entry_date": today_local().isoformat(), "title": "", "description": "",
        "category": "", "amount": "", "receipt_url": "",
        "paid_by": "fund" if is_admin() else str(g.user["id"]),
        "user_id": "" if is_admin() else str(g.user["id"]),
        "split_type": "equal", "participants": [str(u["id"]) for u in users if u["active"]],
        "weights": {}, "exacts": {},
    }


def form_values_from_request(kind):
    f = request.form
    return {
        "kind": kind, "entry_date": f.get("entry_date", ""), "title": f.get("title", ""),
        "description": f.get("description", ""), "category": f.get("category", ""),
        "amount": f.get("amount", ""), "receipt_url": f.get("receipt_url", ""),
        "paid_by": f.get("paid_by", "fund"), "user_id": f.get("user_id", ""),
        "split_type": f.get("split_type", "equal"), "participants": f.getlist("participants"),
        "weights": {k[7:]: v for k, v in f.items() if k.startswith("weight_")},
        "exacts": {k[6:]: v for k, v in f.items() if k.startswith("exact_")},
    }


def form_values_from_data(d):
    return {
        "kind": d["kind"], "entry_date": d["entry_date"], "title": d["title"],
        "description": d["description"], "category": d["category"],
        "amount": L.cents_to_input(d["amount_cents"]), "receipt_url": d["receipt_url"],
        "paid_by": str(d["paid_by"]) if d["paid_by"] else "fund",
        "user_id": str(d["user_id"]) if d["user_id"] else "",
        "split_type": d["split_type"] or "equal",
        "participants": [str(u) for u in d["shares"]],
        "weights": {str(u): w for u, (_c, w) in d["shares"].items() if w},
        "exacts": {str(u): L.cents_to_input(c) for u, (c, _w) in d["shares"].items()},
    }


def category_choices():
    rows = g.db.all("SELECT DISTINCT category FROM entries WHERE category <> ''")
    return sorted(set(DEFAULT_CATEGORIES) | {r["category"] for r in rows}, key=str.lower)


# --------------------------------------------------------------------------
# Entries: list, create, view, edit, review
# --------------------------------------------------------------------------
@app.get("/entries")
@login_required
def entries_list():
    rows, filters = query_entries()
    users = all_users()
    shown_total = sum(int(r["amount_cents"]) for r in rows if r["status"] == "approved" and r["kind"] == "expense")
    return render_template("entries.html", rows=rows, f=filters, users=users,
                           csv_args={k: v for k, v in filters.items() if v},
                           categories=category_choices(), shown_total=shown_total,
                           truncated=len(rows) >= 300)


def query_entries():
    a = request.args
    where, params = [], []
    filters = {"month": a.get("month", ""), "kind": a.get("kind", ""), "status": a.get("status", ""),
               "person": a.get("person", ""), "category": a.get("category", ""), "q": a.get("q", "").strip()}
    if L.valid_month(filters["month"]):
        s, e = L.month_bounds(filters["month"])
        where.append("e.entry_date BETWEEN ? AND ?")
        params += [s, e]
    else:
        filters["month"] = ""
    if filters["kind"] in KINDS:
        where.append("e.kind = ?")
        params.append(filters["kind"])
    else:
        filters["kind"] = ""
    if filters["status"] in STATUS_LABEL:
        where.append("e.status = ?")
        params.append(filters["status"])
    else:
        filters["status"] = ""
    if filters["person"].isdigit():
        p = int(filters["person"])
        where.append("(e.created_by = ? OR e.paid_by = ? OR e.user_id = ? OR EXISTS "
                     "(SELECT 1 FROM entry_shares s WHERE s.entry_id = e.id AND s.user_id = ?))")
        params += [p, p, p, p]
    if filters["category"]:
        where.append("e.category = ?")
        params.append(filters["category"])
    if filters["q"]:
        like = "%" + filters["q"].lower() + "%"
        where.append("(LOWER(e.title) LIKE ? OR LOWER(e.description) LIKE ?)")
        params += [like, like]
    sql = ("SELECT e.*, cu.name AS creator_name, pu.name AS payer_name, mu.name AS member_name, "
           "ms.amount_cents AS my_share FROM entries e "
           "LEFT JOIN users cu ON cu.id = e.created_by LEFT JOIN users pu ON pu.id = e.paid_by "
           "LEFT JOIN users mu ON mu.id = e.user_id "
           "LEFT JOIN entry_shares ms ON ms.entry_id = e.id AND ms.user_id = ? ")
    full_params = [g.user["id"]] + params
    if where:
        sql += "WHERE " + " AND ".join(where) + " "
    sql += "ORDER BY e.entry_date DESC, e.id DESC LIMIT 300"
    return g.db.all(sql, full_params), filters


@app.route("/entries/new", methods=["GET", "POST"])
@login_required
def entry_new():
    kind = request.values.get("kind", "expense")
    if kind not in KINDS:
        abort(404)
    if kind == "payout" and not is_admin():
        abort(403, "Only the admin can record payouts.")
    users = all_users()
    active_ids = {u["id"] for u in users if u["active"]}
    all_ids = {u["id"] for u in users}
    errors = []
    if request.method == "POST":
        forced = g.user["id"] if (kind == "contribution" and not is_admin()) else None
        data, errors = parse_entry_form(request.form, kind, active_ids, all_ids, forced)
        if not errors:
            eid = create_entry(data)
            flash("Entry saved and approved." if is_admin() else
                  "Entry submitted. The admin will review it before balances change.", "ok")
            return redirect(url_for("entry_view", eid=eid))
        form = form_values_from_request(kind)
    elif request.args.get("copy", "").isdigit():
        src = get_entry_or_404(int(request.args["copy"]))
        d = data_from_entry(src, get_shares(src["id"]))
        if d["kind"] != kind:
            abort(400)
        form = form_values_from_data(d)
        form["entry_date"] = today_local().isoformat()
        form["receipt_url"] = ""
        if not is_admin() and kind == "contribution":
            form["user_id"] = str(g.user["id"])
        form["participants"] = [p for p in form["participants"] if int(p) in active_ids]
    else:
        form = form_values_blank(kind, users)
    return render_template("entry_form.html", kind=kind, f=form, errors=errors, users=users,
                           choices=[u for u in users if u["active"]],
                           categories=category_choices(), editing=None)


def create_entry(data):
    status = "approved" if is_admin() else "pending"
    now = utcnow_str()
    eid = g.db.insert(
        "INSERT INTO entries (kind, entry_date, title, description, category, amount_cents, paid_by, "
        "user_id, split_type, receipt_url, status, created_by, created_at, updated_by, updated_at, "
        "approved_by, approved_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (data["kind"], data["entry_date"], data["title"], data["description"], data["category"],
         data["amount_cents"], data["paid_by"], data["user_id"], data["split_type"], data["receipt_url"],
         status, g.user["id"], now, g.user["id"], now,
         g.user["id"] if status == "approved" else None, now if status == "approved" else None))
    write_shares(eid, data["shares"])
    audit(eid, "created", {"status": status, "snapshot": snapshot(data)})
    return eid


@app.get("/entries/<int:eid>")
@login_required
def entry_view(eid):
    e = get_entry_or_404(eid)
    shares = get_shares(eid)
    effects = {}
    if e["kind"] == "expense":
        for s in shares:
            effects[s["user_id"]] = effects.get(s["user_id"], 0) - s["amount_cents"]
        if e["paid_by"]:
            effects[e["paid_by"]] = effects.get(e["paid_by"], 0) + e["amount_cents"]
    elif e["kind"] == "contribution":
        effects[e["user_id"]] = e["amount_cents"]
    else:
        effects[e["user_id"]] = -e["amount_cents"]
    names = user_names()
    effect_rows = sorted(({"name": names.get(u, "?"), "user_id": u, "delta": v} for u, v in effects.items()),
                         key=lambda r: r["name"].lower())
    history = g.db.all(
        "SELECT a.*, u.name AS user_name FROM audit_log a LEFT JOIN users u ON u.id = a.user_id "
        "WHERE a.entry_id = ? ORDER BY a.id DESC", (eid,))
    for h in history:
        h["detail"] = json.loads(h["detail"]) if h["detail"] else {}
    return render_template("entry_view.html", e=e, shares=shares, effect_rows=effect_rows, history=history,
                           can_edit=can_edit(e), can_void=can_void(e), admin=is_admin())


@app.route("/entries/<int:eid>/edit", methods=["GET", "POST"])
@login_required
def entry_edit(eid):
    e = get_entry_or_404(eid)
    if not can_edit(e):
        abort(403, "You cannot edit this entry." if e["status"] != "approved" else
              "Approved entries can only be changed by the admin. Ask them to edit it or void it.")
    kind = e["kind"]
    users = all_users()
    old_shares = get_shares(eid)
    before = data_from_entry(e, old_shares)
    allowed = {u["id"] for u in users if u["active"]} | set(before["shares"])
    all_ids = {u["id"] for u in users}
    errors = []
    if request.method == "POST":
        forced = e["user_id"] if (kind != "expense" and not is_admin()) else None
        data, errors = parse_entry_form(request.form, kind, allowed, all_ids, forced)
        if not errors:
            changes = diff_snapshots(snapshot(before), snapshot(data))
            if not changes:
                flash("Nothing was changed.", "ok")
                return redirect(url_for("entry_view", eid=eid))
            admin = is_admin()
            new_status = e["status"] if admin else "pending"
            now = utcnow_str()
            fields = [data["entry_date"], data["title"], data["description"], data["category"],
                      data["amount_cents"], data["paid_by"], data["user_id"], data["split_type"],
                      data["receipt_url"], new_status, g.user["id"], now]
            sql = ("UPDATE entries SET entry_date=?, title=?, description=?, category=?, amount_cents=?, "
                   "paid_by=?, user_id=?, split_type=?, receipt_url=?, status=?, updated_by=?, updated_at=?")
            if not admin:
                sql += ", approved_by=NULL, approved_at=NULL, review_note=''"
            g.db.execute(sql + " WHERE id=?", fields + [eid])
            write_shares(eid, data["shares"])
            detail = {"changes": changes}
            if new_status != e["status"]:
                detail["status"] = [e["status"], new_status]
            audit(eid, "edited", detail)
            flash("Changes saved." if admin or new_status == e["status"] else
                  "Changes saved and sent back to the admin for approval.", "ok")
            return redirect(url_for("entry_view", eid=eid))
        form = form_values_from_request(kind)
    else:
        form = form_values_from_data(before)
    if kind != "expense":
        form["description"] = before["description"]
    return render_template("entry_form.html", kind=kind, f=form, errors=errors, users=users,
                           choices=[u for u in users if u["id"] in allowed],
                           categories=category_choices(), editing=e)


@app.post("/entries/<int:eid>/review")
@admin_required
def entry_review(eid):
    e = get_entry_or_404(eid)
    decision = request.form.get("decision")
    note = request.form.get("note", "").strip()[:300]
    if e["status"] != "pending":
        flash("This entry is not waiting for approval.", "err")
        return redirect(url_for("entry_view", eid=eid))
    if decision == "approve":
        g.db.execute("UPDATE entries SET status='approved', approved_by=?, approved_at=?, review_note=? WHERE id=?",
                     (g.user["id"], utcnow_str(), note, eid))
        audit(eid, "approved", {"note": note})
        flash("Approved. Balances are updated.", "ok")
    elif decision == "reject":
        if not note:
            flash("Please write a short reason when rejecting, so the member knows what to fix.", "err")
            return redirect(url_for("entry_view", eid=eid))
        g.db.execute("UPDATE entries SET status='rejected', approved_by=?, approved_at=?, review_note=? WHERE id=?",
                     (g.user["id"], utcnow_str(), note, eid))
        audit(eid, "rejected", {"note": note})
        flash("Rejected. The member can fix and resubmit it.", "ok")
    else:
        abort(400)
    return redirect(request.form.get("back") if safe_next(request.form.get("back")) else url_for("entry_view", eid=eid))


@app.post("/entries/<int:eid>/void")
@login_required
def entry_void(eid):
    e = get_entry_or_404(eid)
    if not can_void(e):
        abort(403, "You cannot void this entry.")
    note = request.form.get("note", "").strip()[:300]
    g.db.execute("UPDATE entries SET status='void', updated_by=?, updated_at=?, review_note=? WHERE id=?",
                 (g.user["id"], utcnow_str(), note, eid))
    audit(eid, "voided", {"note": note, "was": e["status"]})
    flash("Entry voided. It no longer counts towards any balance, but stays in the history.", "ok")
    return redirect(url_for("entry_view", eid=eid))


# --------------------------------------------------------------------------
# Statements and monthly report
# --------------------------------------------------------------------------
@app.get("/statement/<int:uid>")
@login_required
def statement(uid):
    user = g.db.one("SELECT id, name, active FROM users WHERE id = ?", (uid,))
    if not user:
        abort(404)
    _entries, events = load_ledger()
    mine = [ev for ev in events if ev["user_id"] == uid]
    running = 0
    rows = []
    for ev in mine:
        running += ev["delta"]
        rows.append(dict(ev, running=running))
    pending_n = g.db.one(
        "SELECT COUNT(*) AS n FROM entries e WHERE e.status = 'pending' AND (e.paid_by = ? OR e.user_id = ? "
        "OR EXISTS (SELECT 1 FROM entry_shares s WHERE s.entry_id = e.id AND s.user_id = ?))",
        (uid, uid, uid))["n"]
    return render_template("statement.html", u=user, rows=list(reversed(rows)), balance=running,
                           pending_n=pending_n)


def report_data(month):
    start, end = L.month_bounds(month)
    users = all_users()
    entries, events = load_ledger()
    ids = [u["id"] for u in users]
    names = {u["id"]: u["name"] for u in users}
    rows = [r for r in L.month_report(events, start, end, ids)
            if any(r[k] for k in ("opening", "contribution", "credit", "share", "payout", "closing"))
            or names.get(r["user_id"]) and users[ids.index(r["user_id"])]["active"]]
    for r in rows:
        r["name"] = names.get(r["user_id"], "?")
    rows.sort(key=lambda r: r["name"].lower())
    totals = {k: sum(r[k] for r in rows) for k in ("opening", "contribution", "credit", "share", "payout", "closing")}
    expenses = [e for e in entries if e["kind"] == "expense" and start <= e["entry_date"] <= end]
    cats = {}
    for e in expenses:
        cats[e["category"] or "Uncategorised"] = cats.get(e["category"] or "Uncategorised", 0) + e["amount_cents"]
    detail = g.db.all(ENTRY_SELECT + " WHERE e.status = 'approved' AND e.entry_date BETWEEN ? AND ? "
                      "ORDER BY e.entry_date, e.id", (start, end))
    return {"rows": rows, "totals": totals, "cats": sorted(cats.items(), key=lambda kv: -kv[1]),
            "spent": sum(e["amount_cents"] for e in expenses), "detail": detail}


@app.get("/report")
@login_required
def report():
    month = get_month()
    data = report_data(month)
    return render_template("report.html", month=month, prev_month=L.shift_month(month, -1),
                           next_month=L.shift_month(month, 1), **data)


def csv_text(value):
    """Neutralise spreadsheet formula injection in free-text cells."""
    s = "" if value is None else str(value)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


def csv_response(filename, header, rows):
    buf = io.StringIO()
    buf.write("﻿")
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    return Response(buf.getvalue(), mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="%s"' % filename})


@app.get("/report.csv")
@login_required
def report_csv():
    month = get_month()
    data = report_data(month)
    rows = [[csv_text(r["name"]), L.cents_to_input(r["opening"]), L.cents_to_input(r["contribution"]),
             L.cents_to_input(r["credit"]), L.cents_to_input(-r["share"]), L.cents_to_input(-r["payout"]),
             L.cents_to_input(r["closing"])] for r in data["rows"]]
    return csv_response("report-%s.csv" % month,
                        ["Member", "Opening balance", "Contributions", "Paid personally (credit)",
                         "Share of expenses", "Payouts", "Closing balance"], rows)


@app.get("/entries.csv")
@login_required
def entries_csv():
    rows, _f = query_entries()
    out = []
    for r in rows:
        shares = get_shares(r["id"]) if r["kind"] == "expense" else []
        out.append([r["id"], r["entry_date"], r["kind"], r["status"], csv_text(r["title"]),
                    csv_text(r["description"]), csv_text(r["category"]), L.cents_to_input(int(r["amount_cents"])),
                    csv_text(r["payer_name"] or ("Common fund" if r["kind"] == "expense" else "")),
                    csv_text(r["member_name"] or ""),
                    csv_text("; ".join("%s=%s" % (s["name"], L.cents_to_input(s["amount_cents"])) for s in shares)),
                    csv_text(r["creator_name"]), r["created_at"]])
    return csv_response("entries.csv",
                        ["ID", "Date", "Type", "Status", "Title", "Reason", "Category", "Amount", "Paid by",
                         "Member", "Split", "Entered by", "Entered at (UTC)"], out)


@app.get("/activity")
@login_required
def activity():
    return render_template("activity.html", rows=recent_activity(200))


# --------------------------------------------------------------------------
# Admin
# --------------------------------------------------------------------------
def active_admin_count():
    return g.db.one("SELECT COUNT(*) AS n FROM users WHERE role = 'admin' AND active = 1")["n"]


@app.get("/admin")
@admin_required
def admin():
    return render_template("admin.html", users=all_users())


@app.post("/admin/users/add")
@admin_required
def admin_add_user():
    f = request.form
    name, email = f.get("name", "").strip(), f.get("email", "").strip().lower()
    role = "admin" if f.get("role") == "admin" else "member"
    errors = validate_new_user(name, email, f.get("password", ""))
    if not errors and g.db.one("SELECT 1 AS x FROM users WHERE email = ?", (email,)):
        errors.append("An account with this email already exists.")
    if errors:
        for er in errors:
            flash(er, "err")
    else:
        uid = create_user(name, email, f["password"], role)
        audit(None, "user_created", {"text": "added %s (%s)" % (name, role)})
        flash("Added %s. Share the password with them privately; they can change it under Account." % name, "ok")
    return redirect(url_for("admin"))


@app.post("/admin/users/<int:uid>")
@admin_required
def admin_user_action(uid):
    user = g.db.one("SELECT * FROM users WHERE id = ?", (uid,))
    if not user:
        abort(404)
    action = request.form.get("action")
    if action == "toggle_active":
        if user["active"] and user["role"] == "admin" and active_admin_count() <= 1:
            flash("You need at least one active admin.", "err")
        elif user["id"] == g.user["id"]:
            flash("You cannot deactivate your own account.", "err")
        else:
            new = 0 if user["active"] else 1
            g.db.execute("UPDATE users SET active = ? WHERE id = ?", (new, uid))
            audit(None, "user_updated", {"text": "%s %s" % ("reactivated" if new else "deactivated", user["name"])})
            flash("%s %s." % (user["name"], "can log in again" if new else "is deactivated (history and balance are kept)"), "ok")
    elif action == "set_role":
        role = "admin" if request.form.get("role") == "admin" else "member"
        if user["role"] == "admin" and role == "member" and active_admin_count() <= 1:
            flash("You need at least one admin.", "err")
        else:
            g.db.execute("UPDATE users SET role = ? WHERE id = ?", (role, uid))
            audit(None, "user_updated", {"text": "made %s a %s" % (user["name"], role)})
            flash("%s is now %s." % (user["name"], "an admin" if role == "admin" else "a member"), "ok")
    elif action == "reset_password":
        temp = secrets.token_urlsafe(9)
        g.db.execute("UPDATE users SET password_hash = ?, failed_logins = 0, locked_until = NULL WHERE id = ?",
                     (generate_password_hash(temp), uid))
        audit(None, "user_updated", {"text": "reset the password of %s" % user["name"]})
        flash("New temporary password for %s: %s  (shown once, share it privately)" % (user["name"], temp), "ok")
    else:
        abort(400)
    return redirect(url_for("admin"))


@app.post("/admin/settings")
@admin_required
def admin_settings():
    f = request.form
    group = f.get("group_name", "").strip()
    currency = f.get("currency", "").strip()
    if not group or len(group) > 60:
        flash("Enter a group name (up to 60 characters).", "err")
    elif not re.match(r"^[^\s<>&\"']{1,6}$", currency):
        flash("Currency should be a short code such as PKR, USD or Rs.", "err")
    else:
        set_setting("group_name", group)
        set_setting("currency", currency)
        set_setting("registration_open", "1" if f.get("registration_open") else "0")
        audit(None, "settings_changed", {"text": "updated the group settings"})
        flash("Settings saved.", "ok")
    return redirect(url_for("admin"))


@app.post("/admin/invite")
@admin_required
def admin_invite():
    set_setting("invite_code", secrets.token_hex(4))
    audit(None, "settings_changed", {"text": "generated a new invite code"})
    flash("New invite code created. The old one no longer works.", "ok")
    return redirect(url_for("admin"))


if __name__ == "__main__":
    app.run(debug=True)
