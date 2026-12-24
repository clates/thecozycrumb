"""The Cozy Crumb order backend.

POST /api/orders  checks an order against the website's menu and calendar, and saves it.
GET  /api/healthz 200 only when the database works.

Ordering is switched off unless ORDERS_ENABLED=1. Emailing orders isn't part of this version, so
ordering can only be switched on together with EMAIL_DRY_RUN=1, which CI uses for its test orders.

Settings (environment variables, kept in /srv/thecozycrumb/.env on the server, never in this repo):
  DATABASE_URL     postgresql://...
  ORDERS_ENABLED   1 accepts orders, 0 (default) refuses them with a 503 and saves nothing
  EMAIL_DRY_RUN    1 only in CI
  SITE_URL         where to read the menu and calendar (default http://web:8080, the website container)
"""

import asyncio
import json
import logging
import os
import re
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import date, datetime
from zoneinfo import ZoneInfo

import httpx
import psycopg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError

from .menu import (day_problem, money, parse_blocked_days, parse_calendar_rules, parse_menu,
                   parse_radio_options)

log = logging.getLogger("cozy")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

DATABASE_URL = os.environ.get("DATABASE_URL", "")
ORDERS_ENABLED = os.environ.get("ORDERS_ENABLED", "0") == "1"
EMAIL_DRY_RUN = os.environ.get("EMAIL_DRY_RUN") == "1"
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
]

# Must match the order form's radio values in index.html (checked by app/tests/test_rules.py).
METHODS = ("Porch pickup in Herndon", "Local delivery")
PAYS = ("Venmo", "Cash at pickup/delivery")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

CLOSED = "Ordering on the website isn't open yet. Please email your order to orders@ashleylates.com."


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
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def problem(msg: str, status: int = 400):
    return JSONResponse({"ok": False, "error": msg}, status_code=status)


@app.exception_handler(RequestValidationError)
async def bad_request(_request, exc):
    return invalid(exc.errors())


def invalid(errors):
    fields = {str(e["loc"][-1]) for e in errors if e.get("loc")}
    if "email" in fields:
        return problem("Please check your email address.")
    if "date" in fields:
        return problem("Please choose a day for your order.")
    if "name" in fields:
        return problem("Please add your name.")
    if fields & {"items", "qty", "id"}:
        return problem("Your cart looks empty. Please add something and try again.")
    return problem("Something went wrong with your order. Please refresh the page and try again.")


@app.get("/api/healthz")
def healthz():
    if ORDERS_ENABLED and not EMAIL_DRY_RUN:
        return JSONResponse({"ok": False, "error": "ORDERS_ENABLED=1 needs order emails, which this "
                             "version doesn't send yet. Leave it at 0."}, status_code=503)
    try:
        with db() as conn:
            conn.execute("SELECT 1 FROM orders LIMIT 1")
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"database: {e}"}, status_code=503)
    return {"ok": True, "orders_enabled": ORDERS_ENABLED}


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


def existing(conn, key: str):
    row = conn.execute("SELECT id, total_cents FROM orders WHERE order_key = %s", (key,)).fetchone()
    return row and {"ok": True, "number": f"CC-{1000 + row[0]}", "total_cents": row[1]}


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
    name, email = order.name.strip(), order.email.strip()
    if not name:
        return problem("Please add your name.")
    if not EMAIL_RE.match(email):
        return problem("Please check your email address.")
    if order.method not in METHODS or order.pay not in PAYS:
        return problem("Please choose pickup or delivery and how you'd like to pay.")
    if order.method == "Local delivery" and not order.address.strip():
        return problem("Please add your delivery address.")
    try:
        menu, blocked, rules = await site_rules()
    except Exception as e:
        log.error("could not read the menu: %s", e)
        return problem("Sorry, ordering is having a hiccup. Please try again in a minute.", 503)

    with db() as conn:
        if (done := existing(conn, order.order_key)):  # a retry of an order that was already saved
            return done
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

    ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "")).split(",")[0].strip()
    if too_many(ip):
        return problem("Too many orders at once. Please wait a few minutes and try again.", 429)
    with db() as conn:
        row = conn.execute(
            "INSERT INTO orders (order_key, name, email, phone, method, address, day, pay, notes, "
            "items, total_cents) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (order_key) DO NOTHING RETURNING id",
            (order.order_key, name, email, order.phone.strip(), order.method,
             order.address.strip() if order.method == "Local delivery" else "", order.date, order.pay,
             order.notes.strip(), json.dumps(lines), total)).fetchone()
        if row is None:  # the same order arrived twice at once
            return existing(conn, order.order_key)
    number = f"CC-{1000 + row[0]}"
    log.info("order %s saved, total %s", number, money(total))
    return {"ok": True, "number": number, "total_cents": total}
