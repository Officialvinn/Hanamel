"""Business analytics for the Analytics page.

Every function is a handful of aggregate queries (no per-row queries) so the
page stays cheap on a small server. Each takes explicit dates so tests can pin
"today" and the range.

Where the numbers come from:
- Revenue: Sale.total, by Sale.date (local time).
- Units sold / last sold: StockMovement rows with reason "sale". These cover
  catalog lines, doors AND recuts (a recut is stock leaving the source piece),
  which SaleItem alone can't, because recut lines carry no product.
- Revenue and profit per stocked piece: catalog lines plus recuts, which
  count against the piece they were cut from (SaleItem.source_product).
  Custom cuts aren't from a stocked piece, so they appear only by category.
- Cost: SaleItem.unit_cost frozen at sale time, or estimated from today's
  costs for older lines (see profit()).
"""
import re
from collections import Counter
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.db.models import Count, DecimalField, F, Max, Q, Sum, Value
from django.db.models.functions import Coalesce, TruncMonth, TruncWeek
from django.utils import timezone

from .models import Product, RecutLoss, Sale, SaleItem, StockMovement

ZERO = Decimal("0")
MONEY = DecimalField(max_digits=14, decimal_places=2)

SLOW_BUCKETS = [(90, "90+ days"), (60, "60–89 days"), (30, "30–59 days")]
AGE_BUCKETS = [("0–30 days", 0, 30), ("31–60 days", 31, 60),
               ("61–90 days", 61, 90), ("90+ days", 91, None)]
LOW_DAYS = 7
# SQLite does sum/subtract on decimals in floating point, so "fully paid" can
# come back as 1e-13. Anything under half a cent is treated as settled.
HALF_CENT = Decimal("0.005")
CENT = Decimal("0.01")


# --- dates -------------------------------------------------------------------

def day_start(d):
    """Aware datetime for local midnight at the start of date d."""
    return timezone.make_aware(datetime.combine(d, time.min))


def bounds(start, end):
    """[start 00:00, (end+1) 00:00) in local time — end date is inclusive."""
    return day_start(start), day_start(end + timedelta(days=1))


def _local_date(value):
    """TruncWeek/TruncMonth give aware datetimes (or dates); normalise to date."""
    if isinstance(value, datetime):
        return timezone.localtime(value).date()
    return value


def first_sale_date():
    first = Sale.objects.order_by("date").values_list("date", flat=True).first()
    return timezone.localtime(first).date() if first else None


def _pct(current, previous):
    if not previous:
        return None
    return ((current - previous) / previous * 100).quantize(Decimal("0.1"))


# --- 1. revenue ----------------------------------------------------------------

def revenue(start, end):
    """Totals for the range and the equal-length range just before it, plus
    month and week series with empty periods filled in as zero."""
    lo, hi = bounds(start, end)
    length = (end - start).days + 1
    prev_end = start - timedelta(days=1)
    prev_start = prev_end - timedelta(days=length - 1)
    plo, phi = bounds(prev_start, prev_end)

    totals = Sale.objects.aggregate(
        cur=Coalesce(Sum("total", filter=Q(date__gte=lo, date__lt=hi)), Value(ZERO), output_field=MONEY),
        cur_n=Count("pk", filter=Q(date__gte=lo, date__lt=hi)),
        prev=Coalesce(Sum("total", filter=Q(date__gte=plo, date__lt=phi)), Value(ZERO), output_field=MONEY),
        prev_n=Count("pk", filter=Q(date__gte=plo, date__lt=phi)),
    )

    in_range = Sale.objects.filter(date__gte=lo, date__lt=hi)
    by_month = {_local_date(r["p"]).replace(day=1): r["t"] for r in
                in_range.annotate(p=TruncMonth("date")).values("p").annotate(t=Sum("total"))}
    by_week = {_local_date(r["p"]): r["t"] for r in
               in_range.annotate(p=TruncWeek("date")).values("p").annotate(t=Sum("total"))}

    months, m = [], start.replace(day=1)
    while m <= end:
        months.append({"period": m, "total": by_month.get(m, ZERO)})
        m = (m + timedelta(days=32)).replace(day=1)

    weeks, w = [], start - timedelta(days=start.weekday())     # Monday
    while w <= end:
        weeks.append({"period": w, "total": by_week.get(w, ZERO)})
        w += timedelta(days=7)

    return {
        "current": totals["cur"], "current_count": totals["cur_n"],
        "previous": totals["prev"], "previous_count": totals["prev_n"],
        "previous_start": prev_start, "previous_end": prev_end,
        "change_pct": (pct := _pct(totals["cur"], totals["prev"])),
        "change_abs": abs(pct) if pct is not None else None,
        "months": months, "weeks": weeks,
    }


# --- 2. slow movers ----------------------------------------------

def last_sold_dates():
    """{product_id: last sale datetime} from the stock ledger, topped up with
    sale lines for any old sales recorded before the ledger existed."""
    last = dict(StockMovement.objects.filter(reason=StockMovement.SALE, sale__isnull=False)
                .values("product").annotate(d=Max("sale__date")).values_list("product", "d"))
    for pid, d in (SaleItem.objects.filter(product__isnull=False)
                   .values("product").annotate(d=Max("sale__date"))
                   .values_list("product", "d")):
        if pid not in last or d > last[pid]:
            last[pid] = d
    return last


def slow_movers(today, limit=10):
    """In-stock products with no sale for 30+ days (or never), stalest first."""
    last = last_sold_dates()
    rows = []
    for p in Product.objects.filter(is_active=True, stock_qty__gt=0):
        sold = last.get(p.pk)
        idle = (today - timezone.localtime(sold).date()).days if sold else None
        if idle is not None and idle < 30:
            continue
        bucket = "Never sold" if idle is None else next(
            label for days, label in SLOW_BUCKETS if idle >= days)
        cost = p.unit_cost()
        rows.append({"product": p, "last_sold": sold, "idle_days": idle, "bucket": bucket,
                     "value": (p.stock_qty * (p.unit_price() or ZERO)).quantize(Decimal("1")),
                     "cost_value": (p.stock_qty * cost).quantize(Decimal("1")) if cost is not None else None})
    # never-sold first, then longest idle; most money tied up breaks ties
    rows.sort(key=lambda r: (r["idle_days"] is not None, -(r["idle_days"] or 0),
                             -(r["cost_value"] if r["cost_value"] is not None else r["value"])))
    return rows[:limit]


# --- 3. days of stock left -----------------------------------------------------

def stock_runway(today, window=30, limit=10):
    """Best-sellers over the last `window` days and how long current stock
    lasts at that pace."""
    lo, hi = bounds(today - timedelta(days=window - 1), today)
    rows = list(StockMovement.objects
                .filter(reason=StockMovement.SALE, sale__date__gte=lo, sale__date__lt=hi)
                .values("product").annotate(units=-Sum("delta"))
                .filter(units__gt=0).order_by("-units")[:limit])
    products = Product.objects.in_bulk([r["product"] for r in rows])
    out = []
    for r in rows:
        p = products[r["product"]]
        per_day = r["units"] / Decimal(window)
        days = (p.stock_qty / per_day).quantize(Decimal("0.1")) if per_day else None
        out.append({"product": p, "units": r["units"], "per_day": per_day.quantize(Decimal("0.01")),
                    "stock": p.stock_qty, "days_left": days,
                    "low": days is not None and days < LOW_DAYS})
    return out


# --- 4. recut losses -------------------------------------------------------------

def recut_losses(start, end, limit=5):
    lo, hi = bounds(start, end)
    losses = RecutLoss.objects.filter(sale__date__gte=lo, sale__date__lt=hi)
    by_month = {_local_date(r["p"]).replace(day=1): r for r in
                losses.annotate(p=TruncMonth("sale__date")).values("p")
                .annotate(value=Sum("value_lost"), bf=Sum("board_feet_lost"))}
    months, m = [], start.replace(day=1)
    while m <= end:
        r = by_month.get(m, {})
        months.append({"period": m, "value": r.get("value") or ZERO, "bf": r.get("bf") or ZERO})
        m = (m + timedelta(days=32)).replace(day=1)

    rows = list(losses.values("source_product")
                .annotate(value=Sum("value_lost"), bf=Sum("board_feet_lost"), pieces=Sum("qty"))
                .order_by("-value")[:limit])
    products = Product.objects.in_bulk([r["source_product"] for r in rows])
    top = [{"product": products[r["source_product"]], "value": r["value"],
            "bf": r["bf"], "pieces": r["pieces"]} for r in rows]
    peak = top[0]["value"] if top else ZERO
    for t in top:
        t["share"] = int(t["value"] / peak * 100) if peak else 0
    totals = losses.aggregate(
        value=Coalesce(Sum("value_lost"), Value(ZERO), output_field=MONEY),
        bf=Coalesce(Sum("board_feet_lost"), Value(ZERO),
                    output_field=DecimalField(max_digits=14, decimal_places=3)))
    return {"months": months, "top": top, "total": totals["value"], "total_bf": totals["bf"]}


# --- 5. outstanding balances ---------------------------------------------------------

def outstanding(today):
    """Unpaid sale balances as of today, grouped by how old the sale is."""
    sales = (Sale.objects
             .annotate(paid=Coalesce(Sum("payments__amount"), Value(ZERO), output_field=MONEY))
             .annotate(owing=F("total") - F("paid"))
             .filter(owing__gt=HALF_CENT)
             .order_by("date"))
    buckets = [{"label": label, "lo": lo, "hi": hi, "total": ZERO, "count": 0, "sales": []}
               for label, lo, hi in AGE_BUCKETS]
    for s in sales:
        owing = Decimal(s.owing).quantize(CENT)
        age = max((today - timezone.localtime(s.date).date()).days, 0)
        b = next(b for b in buckets if age >= b["lo"] and (b["hi"] is None or age <= b["hi"]))
        b["total"] += owing
        b["count"] += 1
        b["sales"].append({"sale": s, "owing": owing, "age": age})
    return {"buckets": buckets, "total": sum((b["total"] for b in buckets), ZERO),
            "count": sum(b["count"] for b in buckets)}


# --- 6. profit -----------------------------------------------------------------
#
# A line's cost is its frozen SaleItem.unit_cost when there is one; older
# lines (sold before costs were tracked) are estimated from today's cost and
# flagged. Margins are worked out only over lines whose cost is known, and the
# page says how much revenue that covers.

CUSTOM_CUT = re.compile(r"^(?P<species>.+?) \S+ \(custom cut\)$")

CATEGORIES = [("timber", "Timber"), ("door", "Doors"), ("finished", "Finished products"),
              ("recut", "Recuts"), ("custom", "Custom cuts")]


def species_costs():
    """{species: cost per board foot}, the most common cost among that
    species' timber — what a custom cut of that species costs per board foot."""
    seen = {}
    for sp, cost in (Product.objects.filter(type=Product.TIMBER, cost_per_board_foot__isnull=False)
                     .exclude(species="").values_list("species", "cost_per_board_foot")):
        seen.setdefault(sp, Counter())[cost] += 1
    return {sp: c.most_common(1)[0][0] for sp, c in seen.items()}


def line_category(item):
    if item.product_id:
        return item.product.type
    if item.source_product_id or "recut from" in item.custom_description:
        return "recut"
    return "custom"


def line_cost(item, costs):
    """(cost of the whole line or None, estimated?)."""
    if item.unit_cost is not None:
        return item.unit_cost * item.qty, False
    unit = None
    if item.product_id:
        unit = item.product.unit_cost()
    elif item.source_product_id:
        unit = item.source_product.unit_cost()          # whole source piece
    else:
        m = CUSTOM_CUT.match(item.custom_description)
        if m and m["species"] in costs and item.board_feet_per_piece:
            unit = item.board_feet_per_piece * costs[m["species"]]
    return (unit * item.qty if unit is not None else None), True


def _blank():
    return {"revenue": ZERO, "costed_revenue": ZERO, "cost": ZERO, "lines": 0,
            "costed_lines": 0, "estimated_lines": 0}


def _finish(t):
    """Add profit, margin and coverage to a running total."""
    t["profit"] = (t["costed_revenue"] - t["cost"]).quantize(CENT)
    t["cost"] = t["cost"].quantize(CENT)
    t["margin"] = ((t["profit"] / t["costed_revenue"]) * 100).quantize(Decimal("0.1")) \
        if t["costed_revenue"] else None
    t["coverage"] = int(t["costed_revenue"] / t["revenue"] * 100) if t["revenue"] else 0
    t["has_cost"] = t["costed_lines"] > 0
    return t


def _add(t, item, cost, estimated):
    t["revenue"] += item.amount
    t["lines"] += 1
    if cost is not None:
        t["costed_revenue"] += item.amount
        t["cost"] += cost
        t["costed_lines"] += 1
        t["estimated_lines"] += estimated


def _range_lines(start, end):
    lo, hi = bounds(start, end)
    return (SaleItem.objects.filter(sale__date__gte=lo, sale__date__lt=hi)
            .select_related("product", "source_product", "sale"))


def _with_share(rows):
    """Bar length for each row: its profit as a share of the best (0 for losses)."""
    peak = max((r["profit"] for r in rows), default=ZERO)
    for r in rows:
        r["profit_share"] = int(r["profit"] / peak * 100) if peak > 0 and r["profit"] > 0 else 0
    return rows


def profit(start, end, limit=10):
    """Revenue, cost and gross profit for the range: totals (with the previous
    equal-length range), per month, per category, and per stocked piece."""
    costs = species_costs()
    total, months, weeks, cats, pieces = _blank(), {}, {}, {}, {}
    for item in _range_lines(start, end):
        cost, est = line_cost(item, costs)
        _add(total, item, cost, est)
        day = timezone.localtime(item.sale.date).date()
        _add(months.setdefault(day.replace(day=1), _blank()), item, cost, est)
        _add(weeks.setdefault(day - timedelta(days=day.weekday()), _blank()), item, cost, est)
        _add(cats.setdefault(line_category(item), _blank()), item, cost, est)
        piece = item.product or item.source_product         # recut -> its source
        if piece is not None:
            row = pieces.setdefault(piece.pk, {**_blank(), "product": piece, "qty": ZERO, "recuts": ZERO})
            _add(row, item, cost, est)
            row["qty"] += item.qty
            if not item.product_id:
                row["recuts"] += item.qty

    length = (end - start).days + 1
    prev_end = start - timedelta(days=1)
    prev = _blank()
    for item in _range_lines(prev_end - timedelta(days=length - 1), prev_end):
        _add(prev, item, *line_cost(item, costs))

    series, m = [], start.replace(day=1)
    while m <= end:
        series.append({"period": m, **_finish(months.get(m, _blank()))})
        m = (m + timedelta(days=32)).replace(day=1)
    week_series, w = [], start - timedelta(days=start.weekday())
    while w <= end:
        week_series.append({"period": w, **_finish(weeks.get(w, _blank()))})
        w += timedelta(days=7)

    rows = [_finish(r) for r in pieces.values()]
    for r in rows:
        r["profit"] = r["profit"] if r["has_cost"] else None
    by_revenue = sorted(rows, key=lambda r: -r["revenue"])[:limit]
    peak = by_revenue[0]["revenue"] if by_revenue else ZERO
    for r in by_revenue:
        r["share"] = int(r["revenue"] / peak * 100) if peak else 0
    costed = [r for r in rows if r["has_cost"] and r["coverage"] == 100]

    total, prev = _finish(total), _finish(prev)
    return {
        "total": total, "previous": prev,
        "profit_change_pct": _pct(total["profit"], prev["profit"]) if prev["has_cost"] else None,
        "months": series, "weeks": week_series,
        "categories": [{"key": k, "label": label, **_finish(cats[k])} for k, label in CATEGORIES if k in cats],
        "top_revenue": by_revenue,
        "top_profit": _with_share(sorted(costed, key=lambda r: -r["profit"])[:limit]),
        "lowest_margin": sorted(costed, key=lambda r: r["margin"])[:5],
    }


def stock_value():
    """What's in the yard now, at cost and at selling price."""
    at_cost = at_price = priced_at_cost = ZERO
    missing = 0
    for p in Product.objects.filter(is_active=True, stock_qty__gt=0):
        price, cost = p.unit_price() or ZERO, p.unit_cost()
        at_price += p.stock_qty * price
        if cost is None:
            missing += 1
        else:
            at_cost += p.stock_qty * cost
            priced_at_cost += p.stock_qty * price
    return {"at_cost": at_cost.quantize(CENT), "at_price": at_price.quantize(CENT),
            "potential_profit": (priced_at_cost - at_cost).quantize(CENT),
            "missing": missing}


# --- 7. what stands out ------------------------------------------------------------

def _money(v):
    return f"KSh {v:,.0f}"


def takeaways(profit, slow, stock, owed):
    """A few plain sentences about the numbers that matter most, worst news
    first. Each is {"tone": good|warn|bad|info, "text": ..., "link": optional}."""
    out = []
    total = profit["total"]
    cats = {c["key"]: c for c in profit["categories"]}

    recut = cats.get("recut")
    timber = cats.get("timber")
    if recut and recut["has_cost"] and recut["profit"] < 0:
        share = ""
        if timber and timber["has_cost"] and timber["profit"] > 0:
            share = f", wiping out {abs(recut['profit']) / timber['profit'] * 100:.0f}% of the profit on full pieces"
        out.append({"tone": "bad", "text": (
            f"Recuts lost {_money(abs(recut['profit']))}{share}. Each one uses a whole stocked "
            f"piece but sells as a smaller one.")})

    losers = [r for r in profit["lowest_margin"] if r["margin"] < 0]
    if losers:
        names = ", ".join(str(r["product"]) for r in losers[:3])
        out.append({"tone": "bad", "text": (
            f"{len(losers)} size{'s' if len(losers) != 1 else ''} sold at a loss overall: {names}"
            f"{' — mostly as recuts' if all(r['recuts'] * 2 >= r['qty'] for r in losers[:3]) else ''}.")})

    if total["has_cost"]:
        tone = "good" if total["margin"] >= 20 else "warn" if total["margin"] >= 0 else "bad"
        out.append({"tone": tone, "text": (
            f"You kept {total['margin']}% of sales as gross profit: {_money(total['profit'])} "
            f"on {_money(total['costed_revenue'])}.")})

    if profit["top_profit"]:
        best = profit["top_profit"][0]
        out.append({"tone": "good", "text": (
            f"{best['product']} made the most profit: {_money(best['profit'])} ({best['margin']}% margin).")})
        top_rev = profit["top_revenue"][0] if profit["top_revenue"] else None
        if top_rev and top_rev["product"] != best["product"] and top_rev["has_cost"]:
            out.append({"tone": "warn", "text": (
                f"{top_rev['product']} brings in the most money ({_money(top_rev['revenue'])}) "
                f"but keeps only {top_rev['margin']}% of it.")})

    idle = [r for r in slow if r["idle_days"] is None or r["idle_days"] >= 60]
    if idle:
        tied = sum((r["cost_value"] if r["cost_value"] is not None else r["value"] for r in idle), ZERO)
        worst = max(idle, key=lambda r: r["cost_value"] if r["cost_value"] is not None else r["value"])
        out.append({"tone": "warn", "text": (
            f"{_money(tied)} of stock hasn't sold in 60+ days, mostly {worst['product']} "
            f"({worst['product'].stock_qty:,.0f} pieces).")})

    if owed["total"] >= 1:
        out.append({"tone": "warn" if owed["buckets"][2]["total"] + owed["buckets"][3]["total"] else "info",
                    "text": f"Customers owe {_money(owed['total'])} across {owed['count']} "
                            f"sale{'s' if owed['count'] != 1 else ''}."})

    if stock["missing"]:
        out.append({"tone": "info", "link": "costs", "text": (
            f"{stock['missing']} item{'s have' if stock['missing'] != 1 else ' has'} no cost recorded, "
            f"so {'their' if stock['missing'] != 1 else 'its'} profit isn't counted.")})
    n = total["estimated_lines"]
    if n:
        out.append({"tone": "info", "text": (
            f"{n} sale line{'s are' if n != 1 else ' is'} from before costs were tracked; "
            f"{'their' if n != 1 else 'its'} profit uses today's cost, so treat it as an estimate.")})
    order = {"bad": 0, "warn": 1, "good": 2, "info": 3}
    return sorted(out, key=lambda t: order[t["tone"]])

