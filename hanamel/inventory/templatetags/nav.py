"""The app's navigation: four sections across the top, each with its own
sub-tabs. Which tab is lit comes from the current URL's name, so views don't
need to pass anything."""
from django import template
from django.urls import reverse

from .features import mpesa_enabled

register = template.Library()

# (key, label, landing url name, [(sub label, url name, {url names that light it})])
SECTIONS = [
    ("home", "Home", "dashboard", []),
    ("sell", "Sell", "sale_create", [
        ("Record sale", "sale_create", {"sale_create"}),
        ("Sales", "sale_list", {"sale_list", "sale_detail", "sale_invoice"}),
        ("Custom orders", "order_list", {"order_list", "order_create", "order_detail", "order_quote"}),
    ]),
    ("stock", "Stock", "product_list", [
        ("Stock", "product_list", {"product_list", "stock_update", "stock_history", "recut_losses"}),
        ("Doors", "door_list", {"door_list", "door_create", "door_edit"}),
        ("Purchases", "purchase_list", {"purchase_list", "purchase_create", "purchase_detail"}),
        ("Costs", "costs", {"costs"}),
    ]),
    ("reports", "Reports", "analytics", [
        ("Analytics", "analytics", {"analytics"}),
        ("Monthly books", "reports", {"reports", "export_month", "invoice_pack"}),
        ("M-Pesa", "mpesa_reconcile", {"mpesa_reconcile"}),
    ]),
]


@register.simple_tag(takes_context=True)
def nav_sections(context):
    """[{key, label, url, on, subs: [{label, url, on}]}] for the current page."""
    request = context.get("request")
    match = getattr(request, "resolver_match", None)
    current = match.url_name if match else ""
    show_mpesa = mpesa_enabled()
    out = []
    for key, label, landing, subs in SECTIONS:
        items = [{"label": sl, "url": reverse(name), "on": current in names}
                 for sl, name, names in subs if name != "mpesa_reconcile" or show_mpesa]
        on = current == landing or any(i["on"] for i in items)
        out.append({"key": key, "label": label, "url": reverse(landing), "on": on, "subs": items})
    return out
