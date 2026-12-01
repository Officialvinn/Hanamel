from django.urls import path

from . import views

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("products/", views.product_list, name="product_list"),
    path("products/update/", views.stock_update, name="stock_update"),
    path("products/<int:pk>/history/", views.stock_history, name="stock_history"),
    path("products/recut-losses/", views.recut_losses, name="recut_losses"),
    path("products/costs/", views.costs, name="costs"),
    path("purchases/", views.purchase_list, name="purchase_list"),
    path("purchases/new/", views.purchase_create, name="purchase_create"),
    path("purchases/<int:pk>/", views.purchase_detail, name="purchase_detail"),
    path("doors/", views.door_list, name="door_list"),
    path("doors/new/", views.door_form, name="door_create"),
    path("doors/<int:pk>/edit/", views.door_form, name="door_edit"),
    path("orders/", views.order_list, name="order_list"),
    path("orders/new/", views.order_create, name="order_create"),
    path("orders/<int:pk>/", views.order_detail, name="order_detail"),
    path("orders/<int:pk>/quote/", views.order_quote, name="order_quote"),
    path("orders/<int:pk>/status/", views.order_status, name="order_status"),
    path("orders/<int:pk>/payment/", views.order_payment, name="order_payment"),
    path("sales/", views.sale_list, name="sale_list"),
    path("sales/new/", views.sale_create, name="sale_create"),
    path("sales/<int:pk>/", views.sale_detail, name="sale_detail"),
    path("sales/<int:pk>/invoice/", views.sale_invoice, name="sale_invoice"),
    path("mpesa/", views.mpesa_reconcile, name="mpesa_reconcile"),
    path("reports/", views.reports, name="reports"),
    path("analytics/", views.analytics_view, name="analytics"),
    path("reports/<int:year>/<int:month>/export/", views.export_month, name="export_month"),
    path("reports/<int:year>/<int:month>/invoices/", views.invoice_pack, name="invoice_pack"),
]