from datetime import date
from pathlib import Path

from cozy import emails
from cozy.menu import day_problem, parse_blocked_days, parse_menu

SITE = Path(__file__).resolve().parents[2]


def test_reads_every_item_and_price_from_the_real_menu():
    menu = parse_menu((SITE / "index.html").read_text(encoding="utf-8"))
    assert menu, "no items found in index.html"
    for item in menu.values():
        assert item.name
        assert item.sizes or item.price is not None, f"{item.id} has no price"
        for size, price in item.sizes.items():
            assert size and price > 0


def test_sizes():
    html = ('<article class="item" data-id="cc" data-name="Cookies"><fieldset class="sizes">'
            '<input type="radio" name="size-cc" value="Half dozen" data-price="12">'
            '<input type="radio" name="size-cc" value="Dozen" data-price="24"></fieldset></article>'
            '<article class="item" data-id="loaf" data-name="Loaf" data-price="10"></article>')
    menu = parse_menu(html)
    assert menu["cc"].sizes == {"Half dozen": 12, "Dozen": 24}
    assert menu["loaf"].price == 10 and not menu["loaf"].sizes


def test_blocked_days_file():
    days = parse_blocked_days((SITE / "blocked-days.js").read_text(encoding="utf-8"))
    assert days and all(isinstance(d, date) for d in days)


def test_day_rules():
    today = date(2026, 12, 23)
    blocked = {date(2026, 12, 28)}
    assert day_problem(date(2026, 12, 24), today, blocked)  # too soon
    assert day_problem(date(2026, 12, 25), today, set()) is None  # 2 days out is fine
    assert day_problem(date(2026, 12, 28), today, blocked)  # blocked
    assert day_problem(date(2027, 6, 30), today, set()) is None  # last month the calendar shows
    assert day_problem(date(2027, 7, 1), today, set())  # past it


def order(**kw):
    o = dict(number="CC-1001", name="Jane <b>Doe</b>", email="jane@example.com", phone="",
             method="Local delivery", address="12 Elm St", day=date(2027, 1, 2), pay="Venmo",
             notes="Nut-free", total_cents=3400,
             items=[{"qty": 1, "name": "Loaf", "size": "", "line_cents": 1000},
                    {"qty": 1, "name": "Cookies", "size": "Dozen", "line_cents": 2400}])
    o.update(kw)
    return o


def test_emails():
    o = order()
    assert emails.subject(o, True) == "New order CC-1001 from Jane <b>Doe</b> for Saturday, January 2"
    customer = emails.body_html(o, False)
    assert "<b>" not in customer and "Jane" in customer and "$34" in customer
    assert "1–2 hours" in customer and "Venmo" in customer
    assert "jane@example.com" in emails.body_html(o, True)
    cash = emails.body_html(order(pay="Cash at pickup/delivery", method="Porch pickup in Herndon"), False)
    assert "cash at pickup" in cash
