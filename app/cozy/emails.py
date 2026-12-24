"""The two order emails: one to Ashley, one to the customer.

The customer's copy contains nothing the customer typed (name, address, phone, notes), only the menu
items, the day and choices from the form. Anyone can type any address into the order form, so this
keeps it from being used to send a stranger a message from orders@.
"""

from datetime import date
from email.message import EmailMessage
from email.utils import formataddr, formatdate
from html import escape

from .menu import money

MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
          "October", "November", "December"]
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

BROWN, ROSE, MUTED, INK, LINE = "#4a3226", "#cf8f78", "#7a6858", "#2e211a", "#eadfd3"
ALLERGENS = "Made in a home kitchen that also handles wheat, dairy, eggs, and nuts."


def pretty_day(d: date) -> str:
    return f"{DAYS[d.weekday()]}, {MONTHS[d.month - 1]} {d.day}"


def _e(s) -> str:
    return escape(str(s if s is not None else "")).replace("\n", "<br>")


def _item_label(l: dict) -> str:
    return f"{l['qty']} x {l['name']}" + (f" ({l['size']})" if l.get("size") else "")


def subject(order: dict, for_owner: bool) -> str:
    if for_owner:
        return f"New order {order['number']} from {order['name']} for {pretty_day(order['day'])}"
    return f"We got your order! ({order['number']})"


def _next_step(order: dict) -> str:
    where = "delivery" if order["method"] == "Local delivery" else "pickup"
    if order["pay"] == "Venmo":
        return ("I'll check my baking schedule and email you to confirm, usually within 1–2 hours, "
                "with your Venmo link.")
    return ("I'll check my baking schedule and email you to confirm, usually within 1–2 hours. "
            f"You can pay with cash at {where}.")


def _details(order: dict, for_owner: bool) -> list[tuple[str, str]]:
    delivery = order["method"] == "Local delivery"
    rows = [("Order #", order["number"]), ("Day", pretty_day(order["day"]))]
    if for_owner:
        rows += [("Delivery to" if delivery else "Pickup", order["address"] if delivery else "Porch pickup in Herndon"),
                 ("Payment", order["pay"]), ("Name", order["name"]), ("Email", order["email"]),
                 ("Phone", order.get("phone") or "")]
        if order.get("notes"):
            rows.append(("Notes", order["notes"]))
    else:
        rows += [("Pickup or delivery", "Local delivery" if delivery else "Porch pickup in Herndon"),
                 ("Payment", order["pay"])]
    return rows


def body_html(order: dict, for_owner: bool) -> str:
    rows = "".join(
        f'<tr><td style="padding:6px 0">{_e(l["qty"])} &times; {_e(l["name"])}'
        + (f' <span style="color:{MUTED}">({_e(l["size"])})</span>' if l.get("size") else "")
        + f'</td><td style="padding:6px 0;text-align:right">{money(l["line_cents"])}</td></tr>'
        for l in order["items"])
    if for_owner:
        intro = (f'<p style="margin:0 0 16px">New order from the website. Reply to this email to '
                 f'write to {_e(order["name"])}.</p>')
    else:
        intro = (f'<h1 style="font-family:Georgia,serif;color:{BROWN};font-size:24px;margin:0 0 8px">'
                 f"Thank you!</h1><p style=\"margin:0 0 16px\">Your order is in. Here's what you asked "
                 f"for. {_e(_next_step(order))}</p>")
    detail_rows = "".join(
        f'<tr><td style="padding:4px 12px 4px 0;color:{MUTED};vertical-align:top">{_e(k)}</td>'
        f'<td style="padding:4px 0">{_e(v)}</td></tr>' for k, v in _details(order, for_owner))
    footer = "" if for_owner else (
        f'<p style="margin:20px 0 0;color:{MUTED};font-size:13px">Questions or changes? Just reply '
        f"to this email.<br>{ALLERGENS}</p>")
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
    lines = [f"{_item_label(l)} = {money(l['line_cents'])}" for l in order["items"]]
    intro = ("New order from the website. Reply to this email to write to the customer." if for_owner
             else f"Thank you! Your order is in. {_next_step(order)}")
    parts = [intro, "", *lines, f"Total: {money(order['total_cents'])}", ""]
    parts += [f"{k}: {v}" for k, v in _details(order, for_owner)]
    if not for_owner:
        parts += ["", "Questions or changes? Just reply to this email.", ALLERGENS]
    return "\n".join(parts)


def build_message(order: dict, for_owner: bool, sender: str, owner: str, domain: str) -> EmailMessage:
    """for_owner goes to `owner` with Reply-To the customer; otherwise to the customer with Reply-To
    `owner`. The Message-ID is the same every time, so a retried email is the same email."""
    msg = EmailMessage()
    msg["From"] = formataddr(("The Cozy Crumb website" if for_owner else "The Cozy Crumb", sender))
    msg["To"] = owner if for_owner else order["email"]
    msg["Reply-To"] = order["email"] if for_owner else owner
    msg["Subject"] = subject(order, for_owner)
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = f"<order-{order['id']}-{'owner' if for_owner else 'customer'}@{domain}>"
    msg.set_content(body_text(order, for_owner))
    msg.add_alternative(body_html(order, for_owner), subtype="html")
    return msg
