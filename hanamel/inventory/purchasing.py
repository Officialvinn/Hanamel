"""Recording a buying trip.

A trip's landed cost (timber paid in USD at the trip's exchange rate, plus
every KSh expense: clearing, truck, paperwork, offloading...) is spread over
the board feet that arrived, giving one cost per board foot. Each size's cost
then becomes the weighted average of what was already in stock and what just
arrived, so pieces from an older, cheaper trip keep their share of the old cost.
"""
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.utils import timezone

from .models import Product, Purchase, PurchaseCharge, PurchaseItem, StockMovement

CENT = Decimal("0.01")


def to_kes(currency, amount, rate):
    kes = amount * rate if currency == PurchaseCharge.USD else amount
    return kes.quantize(CENT, rounding=ROUND_HALF_UP)


def weighted_cost(stock, old_cost, qty, new_cost):
    """Average cost per board foot after `qty` pieces at `new_cost` join
    `stock` pieces at `old_cost`. All pieces of one size have the same board
    feet, so averaging per piece and per board foot give the same answer."""
    if old_cost is None or stock <= 0:
        return new_cost
    return ((stock * old_cost + qty * new_cost) / (stock + qty)).quantize(CENT, rounding=ROUND_HALF_UP)


def next_number(year=None):
    """PUR-2026-001, restarting each year."""
    prefix = f"PUR-{year or timezone.localdate().year}-"
    last = (Purchase.objects.filter(number__startswith=prefix)
            .order_by("-number").values_list("number", flat=True).first())
    seq = int(last.split("-")[-1]) + 1 if last else 1
    return f"{prefix}{seq:03d}"


def summarise(charges, items, rate):
    """Totals for a trip before it is saved. charges: [(desc, currency, amount)],
    items: [(product, qty)]."""
    total = sum((to_kes(c, a, rate) for _, c, a in charges), Decimal("0"))
    pieces = sum((q for _, q in items), Decimal("0"))
    bf = sum((q * p.board_feet for p, q in items), Decimal("0"))
    per_bf = (total / bf).quantize(CENT, rounding=ROUND_HALF_UP) if bf else None
    return {"total": total, "pieces": pieces, "board_feet": bf, "cost_per_board_foot": per_bf}


@transaction.atomic
def record_purchase(*, date, reference, rate, note, charges, items, update_costs, user=None):
    """Save the trip, add the stock, and (optionally) update costs.
    Items for the same size are merged. Returns the Purchase."""
    merged = {}
    for product, qty in items:
        merged[product.pk] = merged.get(product.pk, Decimal("0")) + qty
    locked = {p.pk: p for p in Product.objects.select_for_update().filter(pk__in=merged)}
    lines = [(locked[pk], qty) for pk, qty in merged.items()]
    s = summarise(charges, lines, rate)

    purchase = Purchase.objects.create(
        number=next_number(date.year), date=date, reference=reference, exchange_rate=rate,
        note=note, total_cost=s["total"], total_pieces=s["pieces"],
        total_board_feet=s["board_feet"], cost_per_board_foot=s["cost_per_board_foot"],
        created_by=user)
    for desc, currency, amount in charges:
        PurchaseCharge.objects.create(purchase=purchase, description=desc, currency=currency,
                                      amount=amount, amount_kes=to_kes(currency, amount, rate))

    for p, qty in lines:
        before = p.cost_per_board_foot
        after = before
        if update_costs:
            after = weighted_cost(p.stock_qty, before, qty, s["cost_per_board_foot"])
        PurchaseItem.objects.create(purchase=purchase, product=p, qty=qty,
                                    board_feet=qty * p.board_feet,
                                    cost_before=before, cost_after=after)
        p.stock_qty += qty
        p.cost_per_board_foot = after
        p.save(update_fields=["stock_qty", "cost_per_board_foot"])
        StockMovement.objects.create(
            product=p, delta=qty, resulting_qty=p.stock_qty, reason=StockMovement.RECEIVED,
            note=f"{purchase.number}{' · ' + reference if reference else ''}"[:140],
            purchase=purchase, user=user)
    return purchase
