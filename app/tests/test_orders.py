"""Retries, email addresses and form errors for POST /api/orders. No database needed: FakeOrders stands
in for the orders table. deploy/check_orders.py checks the same rules against the real one."""

import json
import re
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from cozy import main
from cozy.menu import CalendarRules, Item

DAY = (date.today() + timedelta(days=10)).isoformat()
ORDER = {"order_key": "test-key-0123456789", "name": "Jane Doe", "email": "jane@example.com",
         "phone": "555-0100", "method": "Local delivery", "address": "1 Main St", "pay": "Venmo",
         "date": DAY, "notes": "Nut-free please", "total_cents": 4400,
         "items": [{"id": "loaf", "qty": 2}, {"id": "cookies", "size": "Dozen", "qty": 1}]}
MENU = {"loaf": Item("loaf", "Loaf", 1000),
        "cookies": Item("cookies", "Cookies", sizes={"Half dozen": 1200, "Dozen": 2400})}

# One change to each thing the customer can fill in.
CHANGES = [
    {"name": "Janet Doe"}, {"email": "janet@example.com"}, {"phone": "555-0199"},
    {"address": "2 Main St"}, {"method": "Porch pickup in Herndon"}, {"pay": "Cash at pickup/delivery"},
    {"date": (date.today() + timedelta(days=11)).isoformat()}, {"notes": "No nuts"}, {"total_cents": 4500},
    {"items": [{"id": "loaf", "qty": 3}, {"id": "cookies", "size": "Dozen", "qty": 1}]},
    {"items": [{"id": "loaf", "qty": 2}, {"id": "cookies", "size": "Half dozen", "qty": 1}]},
    {"items": [{"id": "bagel", "qty": 2}, {"id": "cookies", "size": "Dozen", "qty": 1}]},
    {"items": [{"id": "loaf", "qty": 2}]},
    {"items": ORDER["items"] + [{"id": "loaf", "qty": 1}]},
]


class FakeOrders:
    """The orders table, by order_key. With hide_first_lookup, the first SELECT finds nothing, as when
    the same order arrives twice at once."""

    def __init__(self):
        self.rows, self.hide_first_lookup, self.found = {}, False, None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, sql, params):
        if sql.startswith("INSERT"):
            assert "ON CONFLICT (order_key) DO NOTHING" in sql
            row = dict(zip(re.search(r"\((.*?)\)", sql).group(1).split(", "), params))
            row["items"] = json.loads(row["items"])
            row["id"] = len(self.rows) + 1
            new = self.rows.setdefault(row["order_key"], row) is row
            self.found = (row["id"],) if new else None
        else:
            row = self.rows.get(params[0])
            columns = re.search(r"SELECT (.*?) FROM", sql).group(1).split(", ")
            self.found = row and tuple(row[c] for c in columns)
            if self.hide_first_lookup:
                self.found, self.hide_first_lookup = None, False
        return self

    def fetchone(self):
        return self.found


@pytest.fixture
def orders(monkeypatch):
    table = FakeOrders()

    async def site_rules():
        return MENU, set(), CalendarRules(2, 6)

    async def deliver_now(_order_id):
        pass

    monkeypatch.setattr(main, "ORDERS_ENABLED", True)
    monkeypatch.setattr(main, "EMAIL_DRY_RUN", True)
    monkeypatch.setattr(main, "db", lambda: table)
    monkeypatch.setattr(main, "site_rules", site_rules)
    monkeypatch.setattr(main, "deliver_now", deliver_now)
    main._recent.clear()
    return table


def place(**changes):
    return TestClient(main.app).post("/api/orders", json={**ORDER, **changes})


def assert_refused_as_changed(r):
    assert r.status_code == 409 and r.json()["ok"] is False
    assert set(r.json()) == {"ok", "error"}
    assert "orders@ashleylates.com" in r.json()["error"]
    for saved in ("CC-", "Jane", "jane@", "555-0100", "1 Main St", "Nut-free", "44"):
        assert saved not in r.json()["error"]


# ---- Retries ----
def test_same_order_again_gets_the_same_answer(orders):
    first = place()
    assert first.status_code == 200
    again = place()
    assert again.status_code == 200 and again.json() == first.json()
    assert len(orders.rows) == 1


def test_retry_ignores_differences_that_are_not_saved(orders):
    first = place()
    again = place(name="  Jane   Doe ", email=" Jane@Example.com ", phone=" 555-0100 ", address="1 Main St\n",
                  notes=" Nut-free please ", items=[ORDER["items"][1], {"id": "loaf", "size": "Any", "qty": 2}])
    assert again.status_code == 200 and again.json() == first.json()


def test_retry_of_a_pickup_order_ignores_the_address(orders):
    first = place(method="Porch pickup in Herndon")
    again = place(method="Porch pickup in Herndon", address="")
    assert again.status_code == 200 and again.json() == first.json()


@pytest.mark.parametrize("change", CHANGES, ids=str)
def test_changed_retry_is_refused(orders, change):
    place()
    assert_refused_as_changed(place(**change))
    assert len(orders.rows) == 1


def test_retries_are_answered_without_the_menu(orders, monkeypatch):
    first = place()

    async def broken():
        raise RuntimeError("website is down")

    monkeypatch.setattr(main, "site_rules", broken)
    assert place().json() == first.json()
    assert_refused_as_changed(place(notes="No nuts"))
    assert place(order_key="another-key-0123456789").status_code == 503


def test_rejected_mail_login_pauses_new_orders_but_not_retries(orders, monkeypatch):
    first = place()

    async def menu_was_read():
        raise AssertionError("read the menu for an order that can't be taken")

    monkeypatch.setattr(main, "site_rules", menu_was_read)
    monkeypatch.setattr(main, "EMAIL_DRY_RUN", False)
    monkeypatch.setattr(main, "SMTP_TOKEN", "test-token")
    monkeypatch.setattr(main, "_mail", main.MailState(login="rejected"))
    again = place()
    assert again.status_code == 200 and again.json() == first.json()
    assert_refused_as_changed(place(notes="No nuts"))
    new = place(order_key="another-key-0123456789")
    assert new.status_code == 503 and new.json() == {"ok": False, "error": main.CLOSED}
    assert len(orders.rows) == 1


def test_same_order_twice_at_once_gets_the_same_answer(orders):
    first = place()
    orders.hide_first_lookup = True
    again = place()
    assert again.status_code == 200 and again.json() == first.json()


def test_changed_order_twice_at_once_is_refused(orders):
    place()
    orders.hide_first_lookup = True
    assert_refused_as_changed(place(notes="No nuts"))
    assert len(orders.rows) == 1


# ---- Email addresses ----
@pytest.mark.parametrize("email", [
    "", "jane", "jane@", "@example.com", "jane@example", "jane@@example.com", "jane doe@example.com",
    "jane@example.com,joe@example.com", "jane@example.com;joe@example.com", "jane,joe@example.com",
    "Jane <jane@example.com>", "<jane@example.com>", '"jane"@example.com', "jane@example.com(home)",
    "jane\\@example.com", "team:jane@example.com", "jane@[127.0.0.1]", "jane@127.0.0.1",
    "jane%example.org@example.com", "example.org!jane@example.com", "jane@example.com\r\nBcc: joe@example.com",
    "jane\x00@example.com", "jané@example.com", "jane@exämple.com", ".jane@example.com", "jane.@example.com",
    "jane..doe@example.com", "jane@.example.com", "jane@example..com", "jane@-example.com",
    "jane@example-.com", "jane@example.com.", "j" * 65 + "@example.com",
])
def test_anything_but_one_plain_email_address_is_refused(orders, email):
    r = place(email=email)
    assert r.status_code == 400 and "email" in r.json()["error"]
    assert not orders.rows


@pytest.mark.parametrize("email", ["jane@example.com", "jane.doe+cakes@mail.example.co.uk", "o'brien_1@ex-ample.com",
                                   "j@example.xn--p1ai"])
def test_plain_email_addresses_are_accepted(orders, email):
    assert place(email=email).status_code == 200
    assert orders.rows[ORDER["order_key"]]["email"] == email


def test_email_is_saved_trimmed_with_a_lowercase_domain(orders):
    assert place(email=" Jane@Example.COM ").status_code == 200
    assert orders.rows[ORDER["order_key"]]["email"] == "Jane@example.com"


# ---- Form errors ----
@pytest.mark.parametrize("change,words", [
    ({"items": [{"id": "loaf", "qty": 0}]}, "between 1 and 50"),
    ({"items": [{"id": "loaf", "qty": 51}]}, "between 1 and 50"),
    ({"items": [{"id": "loaf", "qty": "lots"}]}, "between 1 and 50"),
    ({"items": []}, "cart looks empty"),
    ({"items": [{"id": "loaf", "qty": 1}] * 31}, "too many different items"),
    ({"name": ""}, "add your name"),
    ({"name": "  "}, "add your name"),
    ({"name": "J" * 121}, "name is too long"),
    ({"phone": "5" * 41}, "phone number"),
    ({"address": "a" * 501}, "address is too long"),
    ({"notes": "n" * 2001}, "notes are too long"),
    ({"date": "someday"}, "choose a day"),
    ({"method": None}, "pickup or delivery"),
    ({"pay": None}, "pickup or delivery"),
])
def test_form_errors_say_what_to_fix(orders, change, words):
    r = place(**change)
    assert r.status_code == 400 and words in r.json()["error"]
    assert not orders.rows
