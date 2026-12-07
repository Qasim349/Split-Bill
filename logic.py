"""Pure money, split and ledger logic (no Flask, no database).

All money is handled as integer minor units ("cents") so nothing is ever
rounded by floating point.

Balance model
-------------
A member's balance is what they have "in the pot":

  + contributions   money they handed to the fund holder (admin)
  + credits         bills they paid out of their own pocket
  - shares          their part of every approved expense they took part in
  - payouts         cash the fund gave back to them

Positive = in credit, negative = they have used more than they put in.
The sum of all member balances always equals the cash the fund holds.
"""
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from fractions import Fraction

MAX_CENTS = 10 ** 12  # 10 billion units, far beyond any household
MAX_WEIGHT = Fraction(1000)


# --------------------------------------------------------------------------
# Money parsing / formatting
# --------------------------------------------------------------------------
def to_cents(text):
    """'1,234.5' -> 123450. Raises ValueError for anything that is not a number."""
    s = str(text).replace(",", "").replace(" ", "").strip()
    if not s:
        raise ValueError("empty amount")
    try:
        d = Decimal(s)
        if not d.is_finite():
            raise ValueError("not a number")
        if abs(d) > Decimal(10) ** 11:
            raise ValueError("amount too large")
        return int((d * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    except ArithmeticError:  # InvalidOperation, Overflow, ...
        raise ValueError("not a number")


def format_cents(cents):
    """123450 -> '1,234.50', -5 -> '-0.05'."""
    sign = "-" if cents < 0 else ""
    c = abs(int(cents))
    return "{}{:,}.{:02d}".format(sign, c // 100, c % 100)


def cents_to_input(cents):
    """Plain '1234.50' for putting back into a form field."""
    sign = "-" if cents < 0 else ""
    c = abs(int(cents))
    return "{}{}.{:02d}".format(sign, c // 100, c % 100)


# --------------------------------------------------------------------------
# Splitting
# --------------------------------------------------------------------------
def parse_weight(text):
    """Share weight such as '1', '2', '1.5'. Must be > 0."""
    try:
        w = Fraction(Decimal(str(text).strip()))
    except (InvalidOperation, ValueError):
        raise ValueError("not a number")
    if w <= 0 or w > MAX_WEIGHT:
        raise ValueError("weight out of range")
    return w


def split_by_weights(total, weights):
    """Split `total` cents in proportion to `weights` ({user_id: Fraction}).

    Uses the largest-remainder method so the parts always add up to the total
    exactly. Equal split is simply every weight == 1.
    Ties on the remainder go to the earlier person in the dict's order.
    """
    if not weights:
        raise ValueError("nobody to split between")
    order = list(weights)
    whole = sum(weights.values())
    raw = {u: Fraction(total) * weights[u] / whole for u in order}
    parts = {u: int(raw[u]) for u in order}  # floor (all values are >= 0)
    left = total - sum(parts.values())
    by_remainder = sorted(order, key=lambda u: (-(raw[u] - parts[u]), order.index(u)))
    for u in by_remainder[:left]:
        parts[u] += 1
    return parts


def split_equal(total, user_ids):
    return split_by_weights(total, {u: Fraction(1) for u in user_ids})


def split_exact(total, amounts):
    """Validate custom amounts ({user_id: cents}) against the bill total."""
    if any(a < 0 for a in amounts.values()):
        raise ValueError("amounts cannot be negative")
    s = sum(amounts.values())
    if s != total:
        raise ValueError("amounts add up to {} but the bill is {}".format(
            format_cents(s), format_cents(total)))
    return dict(amounts)


# --------------------------------------------------------------------------
# Ledger
# --------------------------------------------------------------------------
def ledger_events(entries, shares_by_entry):
    """Turn approved entries into per-person balance events.

    entries: iterable of dicts with id, kind, entry_date, title, amount_cents,
             paid_by (None = common fund) and user_id.
    shares_by_entry: {entry_id: {user_id: cents}} for expenses.
    Returns a list of dicts: date, user_id, delta, kind, entry_id, title.
    kind is one of: share, credit, contribution, payout.
    """
    events = []
    for e in entries:
        base = {"date": e["entry_date"], "entry_id": e["id"], "title": e["title"]}
        if e["kind"] == "expense":
            for uid, cents in shares_by_entry.get(e["id"], {}).items():
                events.append(dict(base, user_id=uid, delta=-cents, kind="share"))
            if e["paid_by"] is not None:
                events.append(dict(base, user_id=e["paid_by"], delta=e["amount_cents"], kind="credit"))
        elif e["kind"] == "contribution":
            events.append(dict(base, user_id=e["user_id"], delta=e["amount_cents"], kind="contribution"))
        elif e["kind"] == "payout":
            events.append(dict(base, user_id=e["user_id"], delta=-e["amount_cents"], kind="payout"))
    return events


def balances(events, user_ids=()):
    out = {u: 0 for u in user_ids}
    for ev in events:
        out[ev["user_id"]] = out.get(ev["user_id"], 0) + ev["delta"]
    return out


def fund_cash(entries):
    """Cash the fund holder should physically have (approved entries only)."""
    cash = 0
    for e in entries:
        if e["kind"] == "contribution":
            cash += e["amount_cents"]
        elif e["kind"] == "payout":
            cash -= e["amount_cents"]
        elif e["kind"] == "expense" and e["paid_by"] is None:
            cash -= e["amount_cents"]
    return cash


def month_report(events, start, end, user_ids):
    """Per-member statement for one month (start/end are inclusive ISO dates)."""
    rows = {u: {"user_id": u, "opening": 0, "contribution": 0, "credit": 0,
                "share": 0, "payout": 0} for u in user_ids}
    for ev in events:
        if ev["date"] > end:
            continue
        r = rows.setdefault(ev["user_id"], {"user_id": ev["user_id"], "opening": 0,
                                            "contribution": 0, "credit": 0, "share": 0, "payout": 0})
        if ev["date"] < start:
            r["opening"] += ev["delta"]
        else:
            r[ev["kind"]] += ev["delta"]
    result = []
    for r in rows.values():
        r["closing"] = r["opening"] + r["contribution"] + r["credit"] + r["share"] + r["payout"]
        result.append(r)
    return result


# --------------------------------------------------------------------------
# Month helpers
# --------------------------------------------------------------------------
_MONTH_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")


def valid_month(s):
    return bool(s) and bool(_MONTH_RE.match(s))


def month_bounds(ym):
    """'2026-12' -> ('2026-12-01', '2026-12-31')."""
    import calendar
    y, m = int(ym[:4]), int(ym[5:7])
    last = calendar.monthrange(y, m)[1]
    return "{:04d}-{:02d}-01".format(y, m), "{:04d}-{:02d}-{:02d}".format(y, m, last)


def shift_month(ym, delta):
    y, m = int(ym[:4]), int(ym[5:7])
    idx = y * 12 + (m - 1) + delta
    return "{:04d}-{:02d}".format(idx // 12, idx % 12 + 1)
