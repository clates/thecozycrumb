"""The two order emails: one to Ashley, one to the customer."""

from datetime import date
from html import escape

MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
          "October", "November", "December"]
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

BROWN, ROSE, MUTED, INK, LINE = "#4a3226", "#cf8f78", "#7a6858", "#2e211a", "#eadfd3"


def pretty_day(d: date) -> str:
    return f"{DAYS[d.weekday()]}, {MONTHS[d.month - 1]} {d.day}"


def money(cents: int) -> str:
    return f"${cents // 100}" if cents % 100 == 0 else f"${cents / 100:.2f}"


def _e(s) -> str:
    return escape(str(s if s is not None else "")).replace("\n", "<br>")


def subject(order: dict, for_owner: bool) -> str:
    if for_owner:
        return f"New order {order['number']} from {order['name']} for {pretty_day(order['day'])}"
    return f"We got your order! ({order['number']})"


def body_html(order: dict, for_owner: bool) -> str:
    delivery = order["method"] == "Local delivery"
    rows = "".join(
        f'<tr><td style="padding:6px 0">{_e(l["qty"])} &times; {_e(l["name"])}'
        + (f' <span style="color:{MUTED}">({_e(l["size"])})</span>' if l.get("size") else "")
        + f'</td><td style="padding:6px 0;text-align:right">{money(l["line_cents"])}</td></tr>'
        for l in order["items"])
    if for_owner:
        intro = (f'<p style="margin:0 0 16px">New order from the website. Reply to this email to '
                 f'write to {_e(order["name"])}.</p>')
    else:
        if order["pay"] == "Venmo":
            next_step = ("I'll check my baking schedule and email you to confirm, usually within "
                         "1–2 hours, with your Venmo link.")
        else:
            next_step = ("I'll check my baking schedule and email you to confirm, usually within "
                         f"1–2 hours. You can pay with cash at {'delivery' if delivery else 'pickup'}.")
        first = order["name"].split()[0] if order["name"].split() else order["name"]
        intro = (f'<h1 style="font-family:Georgia,serif;color:{BROWN};font-size:24px;margin:0 0 8px">'
                 f'Thank you, {_e(first)}!</h1>'
                 f"<p style=\"margin:0 0 16px\">Your order is in. Here's what you asked for. "
                 f"{_e(next_step)}</p>")
    details = [
        ("Order #", order["number"]),
        ("Day", pretty_day(order["day"])),
        ("Delivery to" if delivery else "Pickup", order["address"] if delivery else "Porch pickup in Herndon"),
        ("Payment", order["pay"]),
    ]
    if for_owner:
        details += [("Email", order["email"]), ("Phone", order.get("phone") or "")]
    if order.get("notes"):
        details.append(("Notes", order["notes"]))
    detail_rows = "".join(
        f'<tr><td style="padding:4px 12px 4px 0;color:{MUTED};vertical-align:top">{_e(k)}</td>'
        f'<td style="padding:4px 0">{_e(v)}</td></tr>' for k, v in details)
    footer = "" if for_owner else (
        f'<p style="margin:20px 0 0;color:{MUTED};font-size:13px">Questions or changes? Just reply '
        "to this email.<br>Made in a home kitchen that also handles wheat, dairy, eggs, and nuts.</p>")
    return (
        f'<div style="background:#ffffff;padding:24px;font-family:Helvetica,Arial,sans-serif;'
        f'color:{INK};font-size:15px;line-height:1.5">'
        f'<div style="max-width:520px;margin:0 auto;border:1px solid {LINE};border-radius:14px;padding:24px">'
        f'<p style="font-family:Georgia,serif;font-style:italic;color:{ROSE};margin:0 0 12px">The Cozy Crumb</p>'
        f"{intro}"
        f'<table style="width:100%;border-collapse:collapse;border-top:1px solid {LINE};border-bottom:1px solid {LINE}">'
        f'{rows}<tr><td style="padding:8px 0;font-weight:bold">Total</td>'
        f'<td style="padding:8px 0;text-align:right;font-weight:bold">{money(order["total_cents"])}</td></tr></table>'
        f'<table style="margin-top:16px;border-collapse:collapse">{detail_rows}</table>'
        f"{footer}</div></div>")


def body_text(order: dict, for_owner: bool) -> str:
    lines = [f"{l['qty']} x {l['name']}" + (f" ({l['size']})" if l.get("size") else "")
             + f" = {money(l['line_cents'])}" for l in order["items"]]
    parts = [("New order from the website." if for_owner else
              "Thank you! Your order is in. I'll email you to confirm, usually within 1–2 hours."),
             "", *lines, f"Total: {money(order['total_cents'])}", "",
             f"Order #: {order['number']}", f"Day: {pretty_day(order['day'])}",
             f"{order['method']}" + (f": {order['address']}" if order["method"] == "Local delivery" else ""),
             f"Payment: {order['pay']}"]
    if for_owner:
        parts += [f"Name: {order['name']}", f"Email: {order['email']}", f"Phone: {order.get('phone') or ''}"]
    if order.get("notes"):
        parts.append(f"Notes: {order['notes']}")
    return "\n".join(parts)
