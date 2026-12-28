"""The Cozy Crumb order backend.

POST /api/orders  checks an order against the website's menu and calendar, saves it, answers, and
                  then emails it to Ashley and the customer in the background.
GET  /api/healthz 200 only when the database works and, while ordering is on, the mail login works.

Settings (environment variables, kept in /srv/thecozycrumb/.env on the server, never in this repo):
  DATABASE_URL     postgresql://...
  ORDERS_ENABLED   1 (default) accepts orders, 0 refuses them with a 503 and saves nothing
  SMTP_TOKEN       Proton SMTP token for SMTP_USERNAME. Required while ordering is on.
  SMTP_HOST        default smtp.protonmail.ch
  SMTP_PORT        default 587 (STARTTLS)
  SMTP_USERNAME    default orders@ashleylates.com. Also the From address and where orders go.
  CUSTOMER_EMAILS_PER_DAY                default 40: customer copies in 24 hours, in all
  CUSTOMER_EMAILS_PER_RECIPIENT_PER_DAY  default 2: customer copies in 24 hours to one address
  EMAIL_RETRY_DAYS  default 7: how long a failed email keeps being retried
  EMAIL_DRY_RUN    1 only in CI: logs emails instead of sending them. Never on the server, or orders
                   would be saved without Ashley hearing about them.
  SITE_URL         where to read the menu and calendar (default http://web:8080, the website container)
"""

import asyncio
import json
import smtplib
import socket
import ssl
import logging
import os
import re
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import psycopg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError

from . import emails
from .menu import (day_problem, money, parse_blocked_days, parse_calendar_rules, parse_menu,
                   parse_radio_options)

log = logging.getLogger("cozy")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

DATABASE_URL = os.environ.get("DATABASE_URL", "")
ORDERS_ENABLED = os.environ.get("ORDERS_ENABLED", "1") == "1"
EMAIL_DRY_RUN = os.environ.get("EMAIL_DRY_RUN") == "1"
SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.protonmail.ch")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USERNAME = os.environ.get("SMTP_USERNAME", "orders@ashleylates.com")
SMTP_TOKEN = os.environ.get("SMTP_TOKEN", "")
SMTP_TOKEN_PLACEHOLDER = "replace-with-proton-smtp-token"
PER_DAY = int(os.environ.get("CUSTOMER_EMAILS_PER_DAY", "40"))
PER_RECIPIENT = int(os.environ.get("CUSTOMER_EMAILS_PER_RECIPIENT_PER_DAY", "2"))
RETRY_DAYS = float(os.environ.get("EMAIL_RETRY_DAYS", "7"))
SITE_URL = os.environ.get("SITE_URL", "http://web:8080").rstrip("/")
TZ = ZoneInfo("America/New_York")

# Each runs at every start, so each must be safe to repeat and work with the previous app version.
MIGRATIONS = [
    """CREATE TABLE IF NOT EXISTS orders (
        id serial PRIMARY KEY,
        created_at timestamptz NOT NULL DEFAULT now(),
        order_key text NOT NULL UNIQUE,
        status text NOT NULL DEFAULT 'new',
        name text NOT NULL,
        email text NOT NULL,
        phone text NOT NULL DEFAULT '',
        method text NOT NULL,
        address text NOT NULL DEFAULT '',
        day date NOT NULL,
        pay text NOT NULL,
        notes text NOT NULL DEFAULT '',
        items jsonb NOT NULL,
        total_cents integer NOT NULL
    )""",
    # Order emails. email_wanted is false for orders saved before emails existed.
    """ALTER TABLE orders
        ADD COLUMN IF NOT EXISTS email_wanted boolean NOT NULL DEFAULT false,
        ADD COLUMN IF NOT EXISTS owner_emailed_at timestamptz,
        ADD COLUMN IF NOT EXISTS customer_emailed_at timestamptz,
        ADD COLUMN IF NOT EXISTS customer_skipped text,
        ADD COLUMN IF NOT EXISTS email_attempts integer NOT NULL DEFAULT 0,
        ADD COLUMN IF NOT EXISTS next_email_at timestamptz,
        ADD COLUMN IF NOT EXISTS last_email_error text,
        ADD COLUMN IF NOT EXISTS email_gave_up_at timestamptz""",
    """CREATE INDEX IF NOT EXISTS orders_email_due ON orders (next_email_at)
        WHERE email_wanted AND email_gave_up_at IS NULL""",
    # When a customer copy took its place in the daily limits (see reserve_customer_copy).
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS customer_reserved_at timestamptz",
]

# Must match the order form's radio values in index.html (checked by app/tests/test_rules.py).
METHODS = ("Porch pickup in Herndon", "Local delivery")
PAYS = ("Venmo", "Cash at pickup/delivery")
# One plain address. Quotes, commas, <>, % and ! are left out on purpose: mail software can read them
# as a different or second recipient.
_LOCAL, _LABEL = r"[A-Za-z0-9_+'&=~-]+", r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
EMAIL_RE = re.compile(rf"(?=[^@]{{1,64}}@){_LOCAL}(?:\.{_LOCAL})*@(?:{_LABEL}\.)+(?=[A-Za-z]){_LABEL}")

CLOSED = "Ordering on the website is paused. Please email your order to orders@ashleylates.com."
PRICES_CHANGED = ("Prices have changed since you added these to your cart. Please refresh the page "
                  "and check your new total before ordering.")


def db():
    return psycopg.connect(DATABASE_URL, autocommit=True, connect_timeout=5)


# ---- Menu, ordering options and calendar, read from the website (cached for a minute) ----
_site_cache: dict = {}


async def site_rules():
    # "at" starts missing rather than 0: the monotonic clock counts from boot, so a server that
    # started less than a minute ago would otherwise never load the menu.
    if "at" not in _site_cache or time.monotonic() - _site_cache["at"] > 60:
        async with httpx.AsyncClient(timeout=5) as c:
            html = (await c.get(f"{SITE_URL}/index.html")).raise_for_status().text
            blocked_js = (await c.get(f"{SITE_URL}/blocked-days.js")).raise_for_status().text
            script_js = (await c.get(f"{SITE_URL}/script.js")).raise_for_status().text
        menu = parse_menu(html)
        if not menu:
            raise RuntimeError("no menu items found on the website")
        _site_cache.update(at=time.monotonic(), menu=menu, blocked=parse_blocked_days(blocked_js),
                           rules=parse_calendar_rules(script_js))
    return _site_cache["menu"], _site_cache["blocked"], _site_cache["rules"]


# ---- Email login: checked in the background, so reading the result never contacts the mail server ----
EMAIL_CHECK_TIMEOUT = 10  # seconds
EMAIL_CHECK_EVERY = {"ok": 900, "rejected": 300}  # seconds. Anything else is tried again after 30.
EMAIL_GRACE = 1800  # seconds a good login still counts while the mail server can't be reached
OVERDUE_MINUTES = 30  # an email to Ashley that's unsent this long after the order is overdue
clock = time.monotonic


@dataclass
class MailState:
    login: str = "checking"  # then ok, rejected or unreachable
    checked_at: float | None = None
    ok_at: float | None = None
    overdue: int = 0


_mail = MailState()


def describe(e: Exception) -> str:
    """An error for logs and the database: only its type and code, because the text can hold
    addresses or server details."""
    code = getattr(e, "smtp_code", None)
    if isinstance(e, smtplib.SMTPRecipientsRefused):
        code = next((c for c, _ in e.recipients.values()), None)
    return type(e).__name__ + (f" ({code})" if code else "")


def email_status() -> str:
    if EMAIL_DRY_RUN:
        return "dry run"
    if SMTP_TOKEN in ("", SMTP_TOKEN_PLACEHOLDER):
        return "not set up"
    return _mail.login


def email_ready() -> bool:
    """Whether new orders can be taken, going by the last login. A short outage is fine, because
    emails are retried, but a rejected token isn't."""
    status = email_status()
    return status in ("ok", "dry run") or (
        status == "unreachable" and _mail.ok_at is not None and clock() - _mail.ok_at < EMAIL_GRACE)


def email_health() -> dict:
    """For the public health check, so no error text, addresses or counts."""
    return {"email": email_status(), "owner_emails_overdue": _mail.overdue > 0}


def record_login(error: Exception | None = None):
    before, _mail.checked_at = _mail.login, clock()
    if error is None:
        _mail.login, _mail.ok_at = "ok", _mail.checked_at
    elif isinstance(error, smtplib.SMTPAuthenticationError) and error.smtp_code >= 500:
        _mail.login, _mail.ok_at = "rejected", None
    else:
        _mail.login = "unreachable"
    if _mail.login != before:
        if error is None:
            log.info("email login: ok")
        else:
            log.error("email login: %s, %s", _mail.login, describe(error))


def email_check_due() -> bool:
    return _mail.checked_at is None or (
        clock() - _mail.checked_at >= EMAIL_CHECK_EVERY.get(_mail.login, 30))


async def check_email():
    """Logs in to the mail server without sending anything."""
    if email_status() in ("dry run", "not set up"):
        return
    try:
        await asyncio.wait_for(asyncio.to_thread(smtp_check), EMAIL_CHECK_TIMEOUT)
    except Exception as e:
        record_login(e)
    else:
        record_login()


def check_overdue():
    """Counts orders Ashley should have been emailed about by now, including ones given up on."""
    with db() as conn:
        n = conn.execute(
            "SELECT count(*) FROM orders WHERE email_wanted AND owner_emailed_at IS NULL "
            "AND created_at < now() - make_interval(mins => %s)", (OVERDUE_MINUTES,)).fetchone()[0]
    if n != _mail.overdue:
        log.log(logging.ERROR if n else logging.INFO, "overdue emails to Ashley: %s", n)
    _mail.overdue = n


async def watch_email():
    while True:
        try:
            if email_check_due():
                await check_email()
            await asyncio.to_thread(check_overdue)
        except Exception as e:
            log.error("email check: %s", describe(e))
        await asyncio.sleep(30)


# ---- Email ----
def smtp_session(timeout: float, msg=None):
    """Logs in and sends msg, if there is one. Blocking, so it runs in a thread. STARTTLS with
    certificate checks."""
    done = False
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=timeout) as s:
            s.starttls(context=ssl.create_default_context())
            s.login(SMTP_USERNAME, SMTP_TOKEN)
            if msg is not None:
                s.send_message(msg)
            done = True
    except (smtplib.SMTPException, OSError):
        if not done:  # an error while saying goodbye doesn't undo the send
            raise


def smtp_send(msg):
    smtp_session(30, msg)


def smtp_check():
    smtp_session(5)


async def send(msg):
    if EMAIL_DRY_RUN:
        log.info("dry run email to=%s subject=%s", msg["To"], msg["Subject"])
        return
    try:
        await asyncio.to_thread(smtp_send, msg)
    except smtplib.SMTPAuthenticationError as e:
        record_login(e)
        raise
    record_login()


ROW = ("id, name, email, phone, method, address, day, pay, notes, items, total_cents, "
       "owner_emailed_at, customer_emailed_at, customer_skipped, created_at")


def order_from_row(row) -> dict:
    keys = [k.strip() for k in ROW.split(",")]
    o = dict(zip(keys, row))
    o["number"] = f"CC-{1000 + o['id']}"
    return o


def retry_delay_minutes(attempts: int) -> int:
    """1, 2, 4, 8 ... minutes, at most 6 hours between tries."""
    return min(2 ** max(attempts - 1, 0), 360)


# Failures where the email certainly didn't go out. After any other, such as a dropped connection,
# it may have.
NOT_SENT = (smtplib.SMTPAuthenticationError, smtplib.SMTPConnectError, smtplib.SMTPHeloError,
            smtplib.SMTPNotSupportedError, smtplib.SMTPSenderRefused, smtplib.SMTPRecipientsRefused,
            smtplib.SMTPDataError, ConnectionRefusedError, socket.gaierror)
CUSTOMER_LIMIT_LOCK = 1001  # any number, as long as nothing else in this database locks it


def reserve_customer_copy(o: dict) -> str | None:
    """Takes the customer's copy a place in the daily limits. None if it may be sent, else why not.

    The lock makes senders count one at a time, and is released before anything is sent. A place
    counts for a day from when it's taken, then from when the email is sent. A retry reuses its own.
    """
    with db() as conn, conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (CUSTOMER_LIMIT_LOCK,))
        # A separate statement, so it sees what the previous holder of the lock saved.
        total, mine = conn.execute(
            "SELECT count(*), count(*) FILTER (WHERE lower(email) = lower(%s)) FROM orders "
            "WHERE COALESCE(customer_emailed_at, customer_reserved_at) > now() - interval '1 day' "
            "AND id <> %s", (o["email"], o["id"])).fetchone()
        why_not = None
        if total >= PER_DAY:
            why_not = f"daily limit of {PER_DAY} customer emails reached"
        elif mine >= PER_RECIPIENT:
            why_not = f"daily limit of {PER_RECIPIENT} emails to this address reached"
        if why_not:
            conn.execute("UPDATE orders SET customer_skipped = %s, customer_reserved_at = NULL "
                         "WHERE id = %s", (why_not, o["id"]))
        else:  # also renews the claim, since emailing Ashley may have used most of it
            conn.execute("UPDATE orders SET customer_reserved_at = now(), "
                         "next_email_at = now() + interval '10 minutes' WHERE id = %s", (o["id"],))
    return why_not


def claim(order_id: int):
    """Takes the order's emails for the next 10 minutes, so two senders never send the same email."""
    with db() as conn:
        row = conn.execute(
            f"UPDATE orders SET next_email_at = now() + interval '10 minutes' WHERE id = %s "
            "AND email_wanted AND email_gave_up_at IS NULL AND next_email_at <= now() "
            f"RETURNING {ROW}", (order_id,)).fetchone()
    return row and order_from_row(row)


async def deliver(o: dict):
    """Sends whichever of the two emails hasn't gone out yet. Only call it on a claimed order."""
    domain = SMTP_USERNAME.split("@")[-1]
    try:
        if o["owner_emailed_at"] is None:
            await send(emails.build_message(o, True, SMTP_USERNAME, SMTP_USERNAME, domain))
            with db() as conn:
                conn.execute("UPDATE orders SET owner_emailed_at = now() WHERE id = %s", (o["id"],))
        if o["customer_emailed_at"] is None and o["customer_skipped"] is None:
            why_not = reserve_customer_copy(o)
            if why_not:
                log.warning("order %s: customer copy not sent, %s", o["number"], why_not)
            else:
                await send(emails.build_message(o, False, SMTP_USERNAME, SMTP_USERNAME, domain))
                with db() as conn:
                    conn.execute("UPDATE orders SET customer_emailed_at = now() WHERE id = %s", (o["id"],))
        with db() as conn:
            conn.execute("UPDATE orders SET next_email_at = NULL, last_email_error = NULL WHERE id = %s", (o["id"],))
    except Exception as e:
        err = describe(e)
        with db() as conn:
            attempts, created = conn.execute(
                "UPDATE orders SET email_attempts = email_attempts + 1, last_email_error = %s, "
                "customer_reserved_at = CASE WHEN %s THEN NULL ELSE customer_reserved_at END "
                "WHERE id = %s RETURNING email_attempts, created_at",
                (err, isinstance(e, NOT_SENT), o["id"])).fetchone()
            if datetime.now(created.tzinfo) - created > timedelta(days=RETRY_DAYS):
                conn.execute("UPDATE orders SET email_gave_up_at = now(), next_email_at = NULL WHERE id = %s", (o["id"],))
                log.error("order %s: GAVE UP emailing after %s tries: %s", o["number"], attempts, err)
            else:
                wait = retry_delay_minutes(attempts)
                conn.execute("UPDATE orders SET next_email_at = now() + make_interval(mins => %s) "
                             "WHERE id = %s", (wait, o["id"]))
                log.error("order %s: email failed (try %s), retrying in %s min: %s", o["number"], attempts, wait, err)


async def deliver_now(order_id: int):
    o = claim(order_id)
    if o:
        await deliver(o)


async def retry_due():
    """Sends emails that are due: failed ones after their wait, or ones whose sender stopped (for
    example because the backend restarted)."""
    if EMAIL_DRY_RUN:  # it would mark real unsent emails as sent
        return
    with db() as conn:
        ids = [r[0] for r in conn.execute(
            "SELECT id FROM orders WHERE email_wanted AND email_gave_up_at IS NULL "
            "AND next_email_at <= now() ORDER BY id LIMIT 20").fetchall()]
    for oid in ids:
        await deliver_now(oid)


async def retry_unsent():
    while True:
        await asyncio.sleep(60)
        try:
            await retry_due()
        except Exception as e:
            log.error("email retry loop: %s", describe(e))


_background: set = set()


def in_background(coro):
    task = asyncio.create_task(coro)
    _background.add(task)  # keeps a reference until it's done
    task.add_done_callback(_background.discard)


@asynccontextmanager
async def lifespan(_app):
    for _ in range(30):
        try:
            with db() as conn:
                for m in MIGRATIONS:
                    conn.execute(m)
            break
        except psycopg.OperationalError as e:
            log.warning("database not ready (%s), retrying", e)
            await asyncio.sleep(2)
    tasks = [asyncio.create_task(watch_email()), asyncio.create_task(retry_unsent())]
    yield
    for task in tasks:
        task.cancel()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def problem(msg: str, status: int = 400):
    return JSONResponse({"ok": False, "error": msg}, status_code=status)


@app.exception_handler(RequestValidationError)
async def bad_request(_request, exc):
    return invalid(exc.errors())


CHOOSE = "Please choose pickup or delivery and how you'd like to pay."
EMPTY_CART = "Your cart looks empty. Please add something and try again."
CHANGED_RETRY = ("We already got an order from this checkout, and some details are different this time. To "
                 "change your order, please email orders@ashleylates.com instead of ordering again.")
TOO_LONG = {
    "name": "That name is too long. Please shorten it.",
    "address": "That address is too long. Please shorten it.",
    "notes": "Your notes are too long. Please shorten them.",
    "items": "There are too many different items in your cart. Please remove some and try again.",
}
# Most important first: only one problem is shown at a time.
FIELD_PROBLEMS = {
    "email": "Please check your email address.",
    "date": "Please choose a day for your order.",
    "name": "Please add your name.",
    "phone": "Please check your phone number.",
    "address": "Please check your delivery address.",
    "notes": "Please check your notes.",
    "method": CHOOSE,
    "pay": CHOOSE,
    "qty": "Please choose between 1 and 50 of each item.",
    "items": EMPTY_CART,
    "id": EMPTY_CART,
}


def invalid(errors):
    fields = {str(e["loc"][-1]): e["type"] for e in errors if e.get("loc")}
    for field, msg in FIELD_PROBLEMS.items():
        if field in fields:
            too_long = fields[field] in ("string_too_long", "too_long")
            return problem(TOO_LONG.get(field, msg) if too_long else msg)
    return problem("Something went wrong with your order. Please refresh the page and try again.")


EMAIL_PROBLEMS = {
    "not set up": "SMTP_TOKEN is missing or still the placeholder. Add the Proton token, or set ORDERS_ENABLED=0.",
    "rejected": "The mail server refused the login. Replace SMTP_TOKEN, or set ORDERS_ENABLED=0.",
    "checking": "The first login to the mail server hasn't finished yet.",
    "unreachable": "The mail server can't be reached.",
}


@app.get("/api/healthz")
def healthz():
    """Public, so it only says what kind of problem there is."""
    status = {"orders_enabled": ORDERS_ENABLED, **email_health()}
    error = None
    if ORDERS_ENABLED and not email_ready():
        error = EMAIL_PROBLEMS.get(status["email"], "Email isn't working.")
    else:
        try:
            with db() as conn:
                conn.execute("SELECT 1 FROM orders LIMIT 1")
        except Exception as e:
            error = f"database: {describe(e)}"
    if error:
        return JSONResponse({"ok": False, "error": error, **status}, status_code=503)
    return {"ok": True, **status}


class Line(BaseModel):
    id: str = Field(max_length=80)
    size: str = Field(default="", max_length=80)
    qty: int = Field(ge=1, le=50)


class OrderIn(BaseModel):
    # Made by the browser once per checkout and sent again on retries, so a retry can't save twice.
    order_key: str = Field(min_length=16, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")
    name: str = Field(min_length=1, max_length=120)
    email: str = Field(max_length=200)
    phone: str = Field(default="", max_length=40)
    method: str = Field(max_length=80)
    address: str = Field(default="", max_length=500)
    pay: str = Field(max_length=80)
    date: date
    notes: str = Field(default="", max_length=2000)
    items: list[Line] = Field(min_length=1, max_length=30)
    # The total the customer saw. If the menu's prices give a different one, nothing is saved.
    total_cents: int = Field(ge=0)
    # Hidden spam trap: people never see it, bots fill it in. Not saved.
    trap: str = Field(default="", max_length=500)


_recent: dict[str, deque] = defaultdict(deque)


def too_many(ip: str, limit: int = 5, window: float = 600) -> bool:
    now, q = time.monotonic(), _recent[ip]
    while q and now - q[0] > window:
        q.popleft()
    if len(q) >= limit:
        return True
    q.append(now)
    return False


def clean_email(text: str) -> str | None:
    """The address with a lowercase domain, or None if it isn't one plain address."""
    text = text.strip()
    if not EMAIL_RE.fullmatch(text):
        return None
    local, domain = text.split("@")
    return f"{local}@{domain.lower()}"


def already_saved(conn, order: OrderIn):
    """The answer for a cleaned-up order whose order_key is already saved, or None if it isn't. A retry
    must match everything that was saved: otherwise the customer would think their change went through."""
    row = conn.execute(
        "SELECT id, name, email, phone, method, address, day, pay, notes, items, total_cents "
        "FROM orders WHERE order_key = %s", (order.order_key,)).fetchone()
    if row is None:
        return None
    order_id, name, email, phone, method, address, day, pay, notes, items, total = row
    # Saving drops a size sent for an item that has none, so that's no difference here either.
    no_sizes = {l["id"] for l in items if not l["size"]}
    saved = (name, email.lower(), phone, method, address, day, pay, notes, total,
             sorted((l["id"], l["size"], l["qty"]) for l in items))
    sent = (order.name, order.email.lower(), order.phone, order.method, order.address, order.date,
            order.pay, order.notes, order.total_cents,
            sorted((l.id, "" if l.id in no_sizes else l.size, l.qty) for l in order.items))
    if sent != saved:
        log.info("order refused: a retry had different details")
        return problem(CHANGED_RETRY, 409)
    return {"ok": True, "number": f"CC-{1000 + order_id}", "total_cents": total}


@app.post("/api/orders")
async def place_order(request: Request):
    if not ORDERS_ENABLED:  # before reading anything, so nothing is checked or saved
        return problem(CLOSED, 503)
    try:
        order = OrderIn.model_validate(await request.json())
    except ValidationError as e:
        return invalid(e.errors())
    except ValueError:
        return problem("Something went wrong with your order. Please refresh the page and try again.")
    if order.trap:
        # Visible, so a real customer whose browser filled it in by mistake isn't told it worked.
        log.info("order refused by the spam trap")
        return problem("Sorry, your order couldn't be placed. Please refresh the page and try again.")
    # Cleaned up once, here, so saving an order and checking a retry use the same details.
    order.name, order.email = " ".join(order.name.split()), clean_email(order.email) or ""
    order.phone, order.notes = order.phone.strip(), order.notes.strip()
    order.address = order.address.strip() if order.method == "Local delivery" else ""
    if not order.name:
        return problem(FIELD_PROBLEMS["name"])
    if not order.email:
        return problem(FIELD_PROBLEMS["email"])
    if order.method not in METHODS or order.pay not in PAYS:
        return problem(CHOOSE)
    if order.method == "Local delivery" and not order.address:
        return problem("Please add your delivery address.")
    with db() as conn:  # before reading the menu, so a retry is answered even if that's down or changed
        if (answer := already_saved(conn, order)):
            return answer
    if not email_ready():  # Ashley wouldn't hear about a new order
        log.error("order refused: email is %s", email_status())
        return problem(CLOSED, 503)
    try:
        menu, blocked, rules = await site_rules()
    except Exception as e:
        log.error("could not read the menu: %s", e)
        return problem("Sorry, ordering is having a hiccup. Please try again in a minute.", 503)

    msg = day_problem(order.date, datetime.now(TZ).date(), blocked, rules)
    if msg:
        return problem(msg)

    lines, total = [], 0
    for l in order.items:
        item = menu.get(l.id)
        if item is None:
            return problem("Something in your cart is no longer on the menu. Please remove it and try again.")
        if item.sizes:
            if l.size not in item.sizes:
                return problem(f"Please pick a size for {item.name}.")
            price = item.sizes[l.size]
        else:
            price, l.size = item.price_cents, ""
        if price is None:
            return problem(f"{item.name} doesn't have a price yet.")
        total += price * l.qty
        lines.append({"id": l.id, "name": item.name, "size": l.size, "qty": l.qty,
                      "price_cents": price, "line_cents": price * l.qty})

    if total != order.total_cents:
        log.info("order refused: cart total %s, menu total %s", money(order.total_cents), money(total))
        return problem(PRICES_CHANGED, 409)

    ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "")).split(",")[0].strip()
    if too_many(ip):
        return problem("Too many orders at once. Please wait a few minutes and try again.", 429)
    with db() as conn:
        row = conn.execute(
            "INSERT INTO orders (order_key, name, email, phone, method, address, day, pay, notes, "
            "items, total_cents, email_wanted, next_email_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, true, now()) "
            "ON CONFLICT (order_key) DO NOTHING RETURNING id",
            (order.order_key, order.name, order.email, order.phone, order.method, order.address,
             order.date, order.pay, order.notes, json.dumps(lines), total)).fetchone()
        if row is None:  # the same order arrived twice at once
            return already_saved(conn, order)
    number = f"CC-{1000 + row[0]}"
    log.info("order %s saved, total %s", number, money(total))
    in_background(deliver_now(row[0]))  # answer the customer now, email right after
    return {"ok": True, "number": number, "total_cents": total}
