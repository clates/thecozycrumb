#!/usr/bin/env python3
"""Place test orders on a running copy that has EMAIL_DRY_RUN=1 (CI only,
never the live site): python3 deploy/check_orders.py http://localhost:8080
"""

import json
import re
import sys
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def post(base, body):
    req = urllib.request.Request(f"{base}/api/orders", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


def main(base):
    html = (ROOT / "index.html").read_text(encoding="utf-8")
    blocked = set(re.findall(r"\d{4}-\d{2}-\d{2}", (ROOT / "blocked-days.js").read_text()))
    m = re.search(r'class="item" data-id="([^"]+)"[^>]*data-price="([^"]+)"', html)
    item, cents = m.group(1), round(float(m.group(2)) * 100)
    day = date.today() + timedelta(days=5)
    while day.isoformat() in blocked:
        day += timedelta(days=1)

    def order(**kw):
        return {"order_key": uuid.uuid4().hex, "name": "CI Test", "email": "ci@example.com",
                "method": "Porch pickup in Herndon", "pay": "Venmo", "date": day.isoformat(),
                "items": [{"id": item, "qty": 2}], "total_cents": 2 * cents, **kw}

    good = order()
    checks = [
        ("a good order is saved", good, 200),
        ("an unknown item is refused", order(items=[{"id": "nope", "qty": 1}]), 400),
        ("a day that's too soon is refused", order(date=date.today().isoformat()), 400),
        ("a bad email is refused", order(email="not-an-email"), 400),
        ("two email addresses are refused", order(email="ci@example.com,ci2@example.com"), 400),
        ("an email with a name around it is refused", order(email="CI <ci@example.com>"), 400),
        ("an email with quotes is refused", order(email='"ci"@example.com'), 400),
        ("a quantity of 0 is refused", order(items=[{"id": item, "qty": 0}]), 400),
        ("a quantity over 50 is refused", order(items=[{"id": item, "qty": 51}]), 400),
        ("delivery needs an address", order(method="Local delivery"), 400),
        ("an unknown payment choice is refused", order(pay="Bitcoin"), 400),
        ("the spam trap shows an error", order(trap="http://spam.example"), 400),
        ("a cart total that doesn't match the menu is refused", order(total_cents=2 * cents - 100), 409),
    ]
    problems, first = 0, None
    for what, body, want in checks:
        status, res = post(base, body)
        ok = status == want and (res.get("ok") is (want == 200))
        if want == 200 and ok:
            ok = bool(re.fullmatch(r"CC-\d+", res.get("number", ""))) and res.get("total_cents", 0) > 0
            first = res
        print("ok     " if ok else "PROBLEM", what, status, res)
        problems += not ok

    def check(what, ok, *details):
        nonlocal problems
        print("ok     " if ok else "PROBLEM", what, *details)
        problems += not ok

    # Retries of the good order. Only new orders count toward the limit of 5 in 10 minutes.
    number = (first or {}).get("number")
    same = [("the same order again", {}),
            ("the same order with other spaces and capitals", {"name": " CI  Test ", "email": " CI@Example.com "})]
    for what, change in same:
        status, res = post(base, {**good, **change})
        check(f"{what} gets the same answer", status == 200 and number and res.get("number") == number, status, res)
    changes = [
        {"name": "Someone Else"}, {"email": "other@example.com"}, {"phone": "555-0100"}, {"notes": "Changed"},
        {"pay": "Cash at pickup/delivery"}, {"method": "Local delivery", "address": "1 Test St"},
        {"date": (day + timedelta(days=1)).isoformat()}, {"total_cents": cents},
        {"items": [{"id": item, "qty": 1}], "total_cents": cents},
    ]
    for change in changes:
        status, res = post(base, {**good, **change})
        check(f"a retry with a different {' and '.join(change)} is refused",
              status == 409 and set(res) == {"ok", "error"} and "orders@ashleylates.com" in res["error"], status, res)

    twin = order()
    with ThreadPoolExecutor(2) as pool:
        (s1, r1), (s2, r2) = pool.map(lambda body: post(base, body), [twin, twin])
    check("the same order twice at once is saved once",
          s1 == s2 == 200 and r1.get("number") == r2.get("number") != number, s1, r1, s2, r2)

    print(f"{len(checks) + len(same) + len(changes) + 1} order checks: {problems} problems")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1].rstrip("/")))
