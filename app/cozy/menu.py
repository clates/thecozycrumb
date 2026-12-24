"""Reads prices and blocked days from the website itself, so index.html and blocked-days.js stay the
only places Ashley changes them. Anything the browser sends about prices is ignored."""

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from html.parser import HTMLParser

LEAD_DAYS = 2  # matches LEAD_DAYS in script.js
MONTHS_AHEAD = 6  # matches MONTHS_AHEAD in script.js


@dataclass
class Item:
    id: str
    name: str
    price: int | None = None  # items without sizes
    sizes: dict[str, int] = field(default_factory=dict)  # "Half dozen" -> 12


class _MenuParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.items: dict[str, Item] = {}

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        if tag == "article" and "item" in classes and a.get("data-id"):
            price = a.get("data-price")
            self.items[a["data-id"]] = Item(a["data-id"], a.get("data-name") or a["data-id"],
                                            int(price) if price else None)
        elif tag == "input" and (a.get("name") or "").startswith("size-") and a.get("data-price"):
            item = self.items.get(a["name"][len("size-"):])
            if item is not None:
                item.sizes[a.get("value") or ""] = int(a["data-price"])


def parse_menu(html: str) -> dict[str, Item]:
    p = _MenuParser()
    p.feed(html)
    return p.items


def parse_blocked_days(js: str) -> set[date]:
    return {date.fromisoformat(d) for d in re.findall(r"['\"](\d{4}-\d{2}-\d{2})['\"]", js)}


def add_months(d: date, months: int) -> date:
    m = d.month - 1 + months
    return date(d.year + m // 12, m % 12 + 1, 1)


def day_problem(day: date, today: date, blocked: set[date]) -> str | None:
    """Same rules as the order calendar in script.js."""
    if day < today + timedelta(days=LEAD_DAYS):
        return "That day is too soon. Please allow 1–2 days for baking."
    if day in blocked:
        return "Sorry, I'm not baking that day. Please pick another."
    if day >= add_months(today.replace(day=1), MONTHS_AHEAD + 1):
        return "That day is too far ahead. Please pick an earlier one."
    return None
