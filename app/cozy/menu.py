"""Reads the menu, prices, ordering options and calendar rules from the website itself, so
index.html, script.js and blocked-days.js stay the only places they're changed. Anything the browser
sends about prices is ignored."""

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser


def to_cents(text: str) -> int:
    """'12' -> 1200, '12.50' -> 1250. Raises ValueError for anything else."""
    try:
        d = Decimal(text.strip().lstrip("$"))
    except InvalidOperation:
        raise ValueError(f"not a price: {text!r}") from None
    cents = d * 100
    if d < 0 or cents != cents.to_integral_value():
        raise ValueError(f"not a price: {text!r}")
    return int(cents)


@dataclass
class Item:
    id: str
    name: str
    price_cents: int | None = None  # items without sizes
    sizes: dict[str, int] = field(default_factory=dict)  # "Half dozen" -> 1200


class _MenuParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.items: dict[str, Item] = {}
        self.radios: dict[str, list[str]] = {}

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        if tag == "article" and "item" in classes and a.get("data-id"):
            price = a.get("data-price")
            self.items[a["data-id"]] = Item(a["data-id"], a.get("data-name") or a["data-id"],
                                            to_cents(price) if price else None)
        elif tag == "input" and a.get("type") == "radio" and a.get("name"):
            name = a["name"]
            if name.startswith("size-") and a.get("data-price"):
                item = self.items.get(name[len("size-"):])
                if item is not None:
                    item.sizes[a.get("value") or ""] = to_cents(a["data-price"])
            else:
                self.radios.setdefault(name, []).append(a.get("value") or "")


def parse_menu(html: str) -> dict[str, Item]:
    p = _MenuParser()
    p.feed(html)
    return p.items


def parse_radio_options(html: str) -> dict[str, list[str]]:
    """The order form's radio choices, such as {'method': [...], 'pay': [...]}."""
    p = _MenuParser()
    p.feed(html)
    return p.radios


def parse_blocked_days(js: str) -> set[date]:
    return {date.fromisoformat(d) for d in re.findall(r"['\"](\d{4}-\d{2}-\d{2})['\"]", js)}


@dataclass
class CalendarRules:
    lead_days: int
    months_ahead: int


def parse_calendar_rules(script_js: str) -> CalendarRules:
    """Reads `var LEAD_DAYS = 2;` and `var MONTHS_AHEAD = 6;` from script.js."""
    def number(name):
        m = re.search(rf"\b(?:var|let|const)\s+{name}\s*=\s*(\d+)\s*;", script_js)
        if not m:
            raise ValueError(f"{name} not found in script.js")
        return int(m.group(1))
    return CalendarRules(number("LEAD_DAYS"), number("MONTHS_AHEAD"))


def add_months(d: date, months: int) -> date:
    m = d.month - 1 + months
    return date(d.year + m // 12, m % 12 + 1, 1)


def day_problem(day: date, today: date, blocked: set[date], rules: CalendarRules) -> str | None:
    """Same rules as the order calendar in script.js."""
    if day < today + timedelta(days=rules.lead_days):
        return "That day is too soon. Please allow 1–2 days for baking."
    if day in blocked:
        return "Sorry, I'm not baking that day. Please pick another."
    if day >= add_months(today.replace(day=1), rules.months_ahead + 1):
        return "That day is too far ahead. Please pick an earlier one."
    return None


def money(cents: int) -> str:
    return f"${cents // 100}" if cents % 100 == 0 else f"${cents // 100}.{cents % 100:02d}"
