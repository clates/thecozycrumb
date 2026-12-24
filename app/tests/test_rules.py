from datetime import date
from pathlib import Path

import pytest

from cozy import main
from cozy.menu import (CalendarRules, day_problem, money, parse_blocked_days, parse_calendar_rules,
                       parse_menu, parse_radio_options, to_cents)

SITE = Path(__file__).resolve().parents[2]
INDEX = (SITE / "index.html").read_text(encoding="utf-8")


def test_reads_every_item_and_price_from_the_real_menu():
    menu = parse_menu(INDEX)
    assert menu, "no items found in index.html"
    for item in menu.values():
        assert item.name
        assert item.sizes or item.price_cents is not None, f"{item.id} has no price"
        for size, price in item.sizes.items():
            assert size and price > 0


def test_sizes_and_cents():
    html = ('<article class="item" data-id="cc" data-name="Cookies"><fieldset class="sizes">'
            '<input type="radio" name="size-cc" value="Half dozen" data-price="12">'
            '<input type="radio" name="size-cc" value="Dozen" data-price="24.50"></fieldset></article>'
            '<article class="item" data-id="loaf" data-name="Loaf" data-price="12.50"></article>')
    menu = parse_menu(html)
    assert menu["cc"].sizes == {"Half dozen": 1200, "Dozen": 2450}
    assert menu["loaf"].price_cents == 1250 and not menu["loaf"].sizes


@pytest.mark.parametrize("text,cents", [("12", 1200), ("12.50", 1250), ("12.5", 1250), ("0.99", 99)])
def test_to_cents(text, cents):
    assert to_cents(text) == cents


@pytest.mark.parametrize("text", ["", "abc", "12.345", "-1"])
def test_to_cents_refuses(text):
    with pytest.raises(ValueError):
        to_cents(text)


def test_money():
    assert money(1200) == "$12" and money(1250) == "$12.50" and money(1205) == "$12.05"


def test_blocked_days():
    sample = "window.BLOCKED_DAYS = [\n  '2026-12-24', \"2027-01-08\"\n];"
    assert parse_blocked_days(sample) == {date(2026, 12, 24), date(2027, 1, 8)}
    assert parse_blocked_days("window.BLOCKED_DAYS = [];") == set()
    # The real file may be empty, but it must parse.
    parse_blocked_days((SITE / "blocked-days.js").read_text(encoding="utf-8"))


def test_calendar_rules_come_from_the_real_script():
    rules = parse_calendar_rules((SITE / "script.js").read_text(encoding="utf-8"))
    assert rules.lead_days >= 0 and rules.months_ahead >= 1


def test_form_choices_match_the_backend():
    """A new or renamed pickup or payment option in index.html must also be added in main.py."""
    radios = parse_radio_options(INDEX)
    assert tuple(radios["method"]) == main.METHODS
    assert tuple(radios["pay"]) == main.PAYS


def test_day_rules():
    today, rules = date(2026, 12, 23), CalendarRules(lead_days=2, months_ahead=6)
    blocked = {date(2026, 12, 28)}
    assert day_problem(date(2026, 12, 24), today, blocked, rules)  # too soon
    assert day_problem(date(2026, 12, 25), today, set(), rules) is None  # 2 days out is fine
    assert day_problem(date(2026, 12, 28), today, blocked, rules)  # blocked
    assert day_problem(date(2027, 6, 30), today, set(), rules) is None  # last month the calendar shows
    assert day_problem(date(2027, 7, 1), today, set(), rules)  # past it
    assert day_problem(date(2026, 12, 25), today, set(), CalendarRules(3, 6))  # longer lead time
