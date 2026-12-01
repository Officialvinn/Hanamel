import json
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .models import Product, Sale, SaleItem


class TimberMathTests(TestCase):
    def test_volume_and_price(self):
        p = Product.objects.create(
            type=Product.TIMBER, name="Cypress", species="Cypress",
            width=Decimal("6"), thickness=Decimal("2"), length=Decimal("9"),
            rate_per_board_foot=Decimal("280"), stock_qty=Decimal("50"))
        # (6 x 2 x 9) / 12 = 9 board feet, at 280 = 2,520
        self.assertEqual(p.board_feet, Decimal("9"))
        self.assertEqual(p.unit_price(), Decimal("2520.00"))

    def test_equal_board_feet_sizes_price_the_same(self):
        """12x2x9, 6x4x9 and 6x2x18 are all 18 board feet."""
        sizes = [(12, 2, 9), (6, 4, 9), (6, 2, 18)]
        prices = set()
        for w, t, l in sizes:
            p = Product.objects.create(
                type=Product.TIMBER, name="Cypress", species="Cypress",
                width=Decimal(w), thickness=Decimal(t), length=Decimal(l),
                rate_per_board_foot=Decimal("280"))
            prices.add(p.unit_price())
        self.assertEqual(len(prices), 1)

    def test_finished_product_uses_fixed_price(self):
        p = Product.objects.create(type=Product.FINISHED, name="Dining Table",
                                   price=Decimal("35000"))
        self.assertIsNone(p.board_feet)
        self.assertEqual(p.unit_price(), Decimal("35000"))


class SaleFlowTests(TestCase):
    def setUp(self):
        User.objects.create_user("yardstaff", password="pw12345!")
        self.client.login(username="yardstaff", password="pw12345!")
        self.timber = Product.objects.create(
            type=Product.TIMBER, name="Cypress", species="Cypress",
            width=Decimal("6"), thickness=Decimal("2"), length=Decimal("9"),
            rate_per_board_foot=Decimal("280"), stock_qty=Decimal("50"))
        self.table = Product.objects.create(
            type=Product.FINISHED, name="Dining Table",
            price=Decimal("35000"), stock_qty=Decimal("4"))

    def test_pages_load(self):
        for name in ["dashboard", "product_list", "sale_list", "sale_create"]:
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)

    def test_login_required(self):
        self.client.logout()
        r = self.client.get(reverse("dashboard"))
        self.assertEqual(r.status_code, 302)
        self.assertIn("/accounts/login/", r.url)

    def test_recording_a_sale(self):
        r = self.client.post(reverse("sale_create"), {
            "customer_name": "Kamau Hardware",
            "product_id": [str(self.timber.pk), str(self.table.pk)],
            "qty": ["10", "1"]}, follow=True)
        self.assertEqual(r.status_code, 200)

        sale = Sale.objects.get()
        self.assertEqual(sale.number, f"SAL-{sale.date.year}-0001")
        # 10 pieces x 9 board feet x 280 = 25,200, plus a 35,000 table
        self.assertEqual(sale.total, Decimal("60200.00"))

        self.timber.refresh_from_db()
        self.table.refresh_from_db()
        self.assertEqual(self.timber.stock_qty, Decimal("40"))
        self.assertEqual(self.table.stock_qty, Decimal("3"))

    def test_rate_is_snapshotted(self):
        self.client.post(reverse("sale_create"), {
            "product_id": [str(self.timber.pk)], "qty": ["5"]})
        line = Sale.objects.get().items.get()

        self.timber.rate_per_board_foot = Decimal("400")
        self.timber.save()
        line.refresh_from_db()

        self.assertEqual(line.rate, Decimal("280"))         # history intact
        self.assertEqual(line.amount, Decimal("12600.00"))  # 5 x 9bf x 280

    def test_oversell_is_refused_and_nothing_changes(self):
        r = self.client.post(reverse("sale_create"), {
            "product_id": [str(self.timber.pk)], "qty": ["999"]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Sale.objects.count(), 0)
        self.timber.refresh_from_db()
        self.assertEqual(self.timber.stock_qty, Decimal("50"))

    def test_partial_failure_rolls_back_entirely(self):
        """Good line + oversold line = no sale, no stock moved."""
        self.client.post(reverse("sale_create"), {
            "product_id": [str(self.timber.pk), str(self.table.pk)],
            "qty": ["5", "999"]})
        self.assertEqual(Sale.objects.count(), 0)
        self.timber.refresh_from_db()
        self.assertEqual(self.timber.stock_qty, Decimal("50"))

    def test_empty_sale_refused(self):
        self.client.post(reverse("sale_create"), {"product_id": [], "qty": []})
        self.assertEqual(Sale.objects.count(), 0)

    def test_sale_numbers_increment(self):
        for _ in range(3):
            self.client.post(reverse("sale_create"), {
                "product_id": [str(self.timber.pk)], "qty": ["1"]})
        numbers = list(Sale.objects.order_by("pk").values_list("number", flat=True))
        year = Sale.objects.first().date.year
        self.assertEqual(numbers, [f"SAL-{year}-000{i}" for i in (1, 2, 3)])


class PaymentAndInvoiceTests(TestCase):
    def setUp(self):
        User.objects.create_user("yardstaff", password="pw12345!")
        self.client.login(username="yardstaff", password="pw12345!")
        self.timber = Product.objects.create(
            type=Product.TIMBER, name="Mahogany", species="Mahogany",
            width=Decimal("6"), thickness=Decimal("2"), length=Decimal("9"),
            rate_per_board_foot=Decimal("280"), stock_qty=Decimal("50"))

    def _sale(self, **extra):
        data = {"product_id": [str(self.timber.pk)], "qty": ["2"]}
        data.update(extra)
        self.client.post(reverse("sale_create"), data)
        return Sale.objects.latest("pk")

    def test_blank_amount_means_paid_in_full(self):
        sale = self._sale(payment_method="cash")
        self.assertEqual(sale.amount_paid, sale.total)
        self.assertEqual(sale.balance, Decimal("0.00"))
        self.assertTrue(sale.is_paid)

    def test_partial_payment_leaves_a_balance(self):
        sale = self._sale(payment_method="cash", amount_paid="1000")
        self.assertEqual(sale.amount_paid, Decimal("1000.00"))
        self.assertEqual(sale.balance, sale.total - Decimal("1000.00"))
        self.assertFalse(sale.is_paid)

    def test_mpesa_reference_is_kept(self):
        sale = self._sale(payment_method="mpesa", mpesa_receipt="SFG4H2K9LM")
        payment = sale.payments.get()
        self.assertEqual(payment.method, "mpesa")
        self.assertEqual(payment.mpesa_receipt, "SFG4H2K9LM")

    def test_mpesa_code_ignored_for_cash(self):
        sale = self._sale(payment_method="cash", mpesa_receipt="SHOULDNOTSTICK")
        self.assertEqual(sale.payments.get().mpesa_receipt, "")

    def test_payment_never_exceeds_the_total(self):
        sale = self._sale(payment_method="cash", amount_paid="999999")
        self.assertEqual(sale.amount_paid, sale.total)

    def test_invoice_page_renders(self):
        sale = self._sale()
        r = self.client.get(reverse("sale_invoice", args=[sale.pk]))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, sale.number)

    def test_reports_page_lists_the_month(self):
        self._sale()
        r = self.client.get(reverse("reports"))
        self.assertEqual(r.status_code, 200)

    def test_monthly_export_returns_a_spreadsheet(self):
        sale = self._sale()
        r = self.client.get(reverse("export_month", args=[sale.date.year, sale.date.month]))
        self.assertEqual(r.status_code, 200)
        self.assertIn("spreadsheetml", r["Content-Type"])
        self.assertTrue(r["Content-Disposition"].startswith("attachment"))
        self.assertGreater(len(r.content), 4000)

    def test_export_of_an_empty_month_still_works(self):
        r = self.client.get(reverse("export_month", args=[2020, 1]))
        self.assertEqual(r.status_code, 200)


class MonthBoundaryTests(TestCase):
    """A sale just after local midnight must land in the right month."""

    def setUp(self):
        User.objects.create_user("yardstaff", password="pw12345!")
        self.client.login(username="yardstaff", password="pw12345!")
        self.product = Product.objects.create(
            type=Product.FINISHED, name="Door frame",
            price=Decimal("8500"), stock_qty=Decimal("99"))

    def _sale_at(self, when):
        """`when` is wall-clock time in the yard (Nairobi), pinned explicitly so
        this test is independent of the TIME_ZONE setting."""
        from zoneinfo import ZoneInfo
        sale = Sale.objects.create(number=f"SAL-X-{when:%Y%m%d%H%M}",
                                   date=when.replace(tzinfo=ZoneInfo("Africa/Nairobi")))
        SaleItem.objects.create(sale=sale, product=self.product,
                                qty=Decimal("1"), rate=Decimal("8500"))
        sale.recalculate_total()
        return sale

    def test_sale_just_after_midnight_belongs_to_the_new_month(self):
        import io
        from datetime import datetime
        import openpyxl

        self._sale_at(datetime(2026, 8, 1, 1, 0))    # 1am EAT on the 1st
        self._sale_at(datetime(2026, 7, 31, 23, 0))  # 11pm EAT on the 31st

        def numbers_in(year, month):
            r = self.client.get(reverse("export_month", args=[year, month]))
            wb = openpyxl.load_workbook(io.BytesIO(r.content))
            ws = wb["Sales"]
            return [row[1] for row in ws.iter_rows(min_row=5, values_only=True)
                    if row[1] and str(row[1]).startswith("SAL-X")]

        self.assertEqual(len(numbers_in(2026, 7)), 1, "July should hold only the 31st sale")
        self.assertEqual(len(numbers_in(2026, 8)), 1, "August should hold the 1am sale")


class InvoicePackTests(TestCase):
    def setUp(self):
        User.objects.create_user("yardstaff", password="pw12345!")
        self.client.login(username="yardstaff", password="pw12345!")
        self.product = Product.objects.create(
            type=Product.FINISHED, name="Door frame",
            price=Decimal("8500"), stock_qty=Decimal("99"))

    def _sale(self, number, when):
        from zoneinfo import ZoneInfo
        sale = Sale.objects.create(
            number=number, customer_name="Kamau Hardware",
            date=when.replace(tzinfo=ZoneInfo("Africa/Nairobi")))
        SaleItem.objects.create(sale=sale, product=self.product,
                                qty=Decimal("2"), rate=Decimal("8500"))
        sale.recalculate_total()
        return sale

    def test_pack_shows_every_invoice_for_the_month(self):
        from datetime import datetime
        self._sale("SAL-2026-0101", datetime(2026, 9, 3, 10, 0))
        self._sale("SAL-2026-0102", datetime(2026, 9, 20, 16, 0))
        self._sale("SAL-2026-0103", datetime(2026, 10, 1, 9, 0))   # next month

        r = self.client.get(reverse("invoice_pack", args=[2026, 9]))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "SAL-2026-0101")
        self.assertContains(r, "SAL-2026-0102")
        self.assertNotContains(r, "SAL-2026-0103")

    def test_empty_month_pack_is_not_an_error(self):
        r = self.client.get(reverse("invoice_pack", args=[2019, 5]))
        self.assertEqual(r.status_code, 200)

    def test_single_invoice_and_pack_render_the_same_body(self):
        """Both use the shared partial, so they can't drift apart."""
        from datetime import datetime
        sale = self._sale("SAL-2026-0201", datetime(2026, 11, 5, 11, 0))
        one = self.client.get(reverse("sale_invoice", args=[sale.pk])).content.decode()
        pack = self.client.get(reverse("invoice_pack", args=[2026, 11])).content.decode()
        for token in ("SAL-2026-0201", "Kamau Hardware", "17,000.00", "Billed to"):
            self.assertIn(token, one)
            self.assertIn(token, pack)


class MoneyFilterTests(TestCase):
    def test_grouping_and_currency(self):
        from inventory.templatetags.money import amount, money
        self.assertEqual(amount(Decimal("1234567.5")), "1,234,567.50")
        self.assertEqual(amount(Decimal("0")), "0.00")
        self.assertEqual(money(Decimal("42480")), "KSh 42,480.00")
        self.assertEqual(money(Decimal("1234567.5"), 0), "KSh 1,234,568")

    def test_missing_values_do_not_crash(self):
        from inventory.templatetags.money import amount, money
        for bad in (None, "", "not a number", []):
            self.assertEqual(amount(bad), "—")
            self.assertEqual(money(bad), "—")

    def test_dashboard_shows_grouped_currency(self):
        User.objects.create_user("s", password="pw12345!")
        self.client.login(username="s", password="pw12345!")
        product = Product.objects.create(type=Product.FINISHED, name="Table",
                                         price=Decimal("1250000"), stock_qty=Decimal("5"))
        sale = Sale.objects.create(number="SAL-2026-0301")
        SaleItem.objects.create(sale=sale, product=product,
                                qty=Decimal("1"), rate=Decimal("1250000"))
        sale.recalculate_total()
        r = self.client.get(reverse("dashboard"))
        self.assertContains(r, "<small>KSh</small>1,250,000")       # today's takings
        self.assertContains(r, "1,250,000</span>")                    # recent sales


class BoardFootPricingTests(TestCase):
    """The yard's own formula: (width x thickness x length_ft) / 12 x rate."""

    def _timber(self, w, t, l, rate="280"):
        return Product.objects.create(
            type=Product.TIMBER, name="Cypress", species="Cypress",
            width=Decimal(w), thickness=Decimal(t), length=Decimal(l),
            rate_per_board_foot=Decimal(rate), stock_qty=Decimal("40"))

    def test_the_worked_example(self):
        """(12 x 2 x 9) / 12 x 280 = 5,040."""
        p = self._timber(12, 2, 9)
        self.assertEqual(p.board_feet, Decimal("18"))
        self.assertEqual(p.unit_price(), Decimal("5040.00"))

    def test_every_common_size(self):
        expected = {
            (12, 2, 9): ("18", "5040.00"),
            (12, 2, 18): ("36", "10080.00"),
            (12, 4, 18): ("72", "20160.00"),
            (8, 4, 9): ("24", "6720.00"),
            (8, 4, 18): ("48", "13440.00"),
            (6, 4, 9): ("18", "5040.00"),
            (6, 4, 18): ("36", "10080.00"),
            (6, 2, 9): ("9", "2520.00"),
            (6, 2, 18): ("18", "5040.00"),
        }
        for (w, t, l), (bf, price) in expected.items():
            p = self._timber(w, t, l)
            self.assertEqual(p.board_feet, Decimal(bf), f"{w}x{t}x{l} board feet")
            self.assertEqual(p.unit_price(), Decimal(price), f"{w}x{t}x{l} price")

    def test_board_feet_snapshot_survives_a_rate_change(self):
        User.objects.create_user("s2", password="pw12345!")
        self.client.login(username="s2", password="pw12345!")
        p = self._timber(12, 2, 9)
        self.client.post(reverse("sale_create"),
                         {"product_id": [str(p.pk)], "qty": ["3"]})
        line = Sale.objects.get().items.get()
        self.assertEqual(line.board_feet_per_piece, Decimal("18"))
        self.assertEqual(line.amount, Decimal("15120.00"))   # 3 x 18 x 280

        p.rate_per_board_foot = Decimal("320")
        p.save()
        line.refresh_from_db()
        self.assertEqual(line.rate, Decimal("280"))
        self.assertEqual(line.amount, Decimal("15120.00"))


class BrandingAndPwaTests(TestCase):
    def setUp(self):
        User.objects.create_user("s3", password="pw12345!")
        self.client.login(username="s3", password="pw12345!")

    def test_manifest_is_valid_json_with_icons(self):
        import json
        r = self.client.get(reverse("site_manifest"))
        self.assertEqual(r.status_code, 200)
        self.assertIn("manifest+json", r["Content-Type"])
        data = json.loads(r.content)
        self.assertEqual(data["short_name"], "Hanamel")
        self.assertEqual(data["display"], "standalone")
        self.assertEqual(data["theme_color"], "#041E50")
        sizes = {i["sizes"] for i in data["icons"]}
        self.assertIn("192x192", sizes)
        self.assertIn("512x512", sizes)
        purposes = {i["purpose"] for i in data["icons"]}
        self.assertIn("maskable", purposes)   # Android crops to a circle

    def test_service_worker_served_from_root_scope(self):
        r = self.client.get("/sw.js")
        self.assertEqual(r.status_code, 200)
        self.assertIn("javascript", r["Content-Type"])

    def test_pages_carry_the_brand_mark_and_icons(self):
        html = self.client.get(reverse("dashboard")).content.decode()
        self.assertIn("logo-mark-80", html)
        self.assertIn("apple-touch-icon", html)
        self.assertIn('name="theme-color"', html)
        self.assertIn("site.webmanifest", html)

    def test_manifest_and_worker_do_not_require_login(self):
        """The browser fetches these without the user's session."""
        self.client.logout()
        self.assertEqual(self.client.get(reverse("site_manifest")).status_code, 200)
        self.assertEqual(self.client.get("/sw.js").status_code, 200)


class StockUpdateTests(TestCase):
    def setUp(self):
        from .models import StockMovement
        self.SM = StockMovement
        self.user = User.objects.create_user("yardstaff", password="pw12345!")
        self.client.login(username="yardstaff", password="pw12345!")
        self.timber = Product.objects.create(
            type=Product.TIMBER, name="Cypress", species="Cypress",
            width=Decimal("6"), thickness=Decimal("2"), length=Decimal("9"),
            rate_per_board_foot=Decimal("280"), stock_qty=Decimal("40"))
        self.table = Product.objects.create(
            type=Product.FINISHED, name="Door frame",
            price=Decimal("8500"), stock_qty=Decimal("5"))

    def test_page_loads_with_current_quantities(self):
        r = self.client.get(reverse("stock_update"))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'value="40"')

    def test_delivery_adds_to_stock_on_hand(self):
        self.client.post(reverse("stock_update"), {
            "reason": "received", "note": "delivery from Kitale",
            f"qty_{self.timber.pk}": "25",         # pieces that arrived
            f"qty_{self.table.pk}": ""})           # nothing arrived
        self.timber.refresh_from_db()
        self.assertEqual(self.timber.stock_qty, Decimal("65"))

        m = self.SM.objects.get()                  # only the changed one is logged
        self.assertEqual(m.product, self.timber)
        self.assertEqual(m.delta, Decimal("25"))
        self.assertEqual(m.resulting_qty, Decimal("65"))
        self.assertEqual(m.reason, "received")
        self.assertEqual(m.note, "delivery from Kitale")
        self.assertEqual(m.user, self.user)

    def test_stock_take_sets_the_absolute_count(self):
        self.client.post(reverse("stock_update"), {
            "reason": "count",
            f"qty_{self.timber.pk}": "65",
            f"qty_{self.table.pk}": "5"})          # unchanged
        self.timber.refresh_from_db()
        self.assertEqual(self.timber.stock_qty, Decimal("65"))

        m = self.SM.objects.get()
        self.assertEqual(m.product, self.timber)
        self.assertEqual(m.delta, Decimal("25"))

    def test_reducing_stock_records_a_negative_delta(self):
        self.client.post(reverse("stock_update"),
                         {"reason": "count", f"qty_{self.timber.pk}": "12"})
        self.assertEqual(self.SM.objects.get().delta, Decimal("-28"))

    def test_negative_quantity_is_refused(self):
        self.client.post(reverse("stock_update"),
                         {"reason": "count", f"qty_{self.timber.pk}": "-5"})
        self.timber.refresh_from_db()
        self.assertEqual(self.timber.stock_qty, Decimal("40"))
        self.assertEqual(self.SM.objects.count(), 0)

    def test_rubbish_input_changes_nothing(self):
        self.client.post(reverse("stock_update"),
                         {"reason": "count", f"qty_{self.timber.pk}": "abc"})
        self.timber.refresh_from_db()
        self.assertEqual(self.timber.stock_qty, Decimal("40"))

    def test_a_sale_also_writes_a_movement(self):
        self.client.post(reverse("sale_create"),
                         {"product_id": [str(self.timber.pk)], "qty": ["4"]})
        m = self.SM.objects.get()
        self.assertEqual(m.reason, "sale")
        self.assertEqual(m.delta, Decimal("-4"))
        self.assertEqual(m.resulting_qty, Decimal("36"))
        self.assertIsNotNone(m.sale)

    def test_history_page_shows_movements(self):
        self.client.post(reverse("stock_update"),
                         {"reason": "received", f"qty_{self.timber.pk}": "70"})
        r = self.client.get(reverse("stock_history", args=[self.timber.pk]))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Delivery received")

    def test_stock_update_requires_login(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse("stock_update")).status_code, 302)


class MpesaC2BTests(TestCase):
    """Safaricom's callback is the only thing that may record money."""

    def setUp(self):
        from .models import MpesaTransaction
        self.MT = MpesaTransaction
        self.user = User.objects.create_user("yardstaff", password="pw12345!")
        self.product = Product.objects.create(
            type=Product.TIMBER, name="Cypress", species="Cypress",
            width=Decimal("12"), thickness=Decimal("2"), length=Decimal("9"),
            rate_per_board_foot=Decimal("280"), stock_qty=Decimal("40"))
        self.sale = Sale.objects.create(number="SAL-2026-0042",
                                        customer_name="Kamau Hardware")
        SaleItem.objects.create(sale=self.sale, product=self.product,
                                qty=Decimal("1"), board_feet_per_piece=Decimal("18"),
                                rate=Decimal("280"))
        self.sale.recalculate_total()          # 5,040

    def _post(self, **over):
        payload = {
            "TransactionType": "Pay Bill",
            "TransID": "SFG4H2K9LM",
            "TransTime": "20260724143000",
            "TransAmount": "5040.00",
            "BusinessShortCode": "123456",
            "BillRefNumber": "SAL-2026-0042",
            "MSISDN": "2547XXXXX678",
            "FirstName": "JOHN",
            "LastName": "KAMAU",
        }
        payload.update(over)
        return self.client.post(reverse("mpesa_confirmation"),
                                data=json.dumps(payload),
                                content_type="application/json")

    def test_confirmation_records_and_matches_the_payment(self):
        r = self._post()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["ResultCode"], 0)

        txn = self.MT.objects.get()
        self.assertEqual(txn.trans_id, "SFG4H2K9LM")
        self.assertEqual(txn.amount, Decimal("5040.00"))
        self.assertEqual(txn.payer_name, "JOHN KAMAU")
        self.assertEqual(txn.sale, self.sale)
        self.assertTrue(txn.matched_automatically)

        self.sale.refresh_from_db()
        self.assertEqual(self.sale.amount_paid, Decimal("5040.00"))
        self.assertTrue(self.sale.is_paid)
        payment = self.sale.payments.get()
        self.assertEqual(payment.method, "mpesa")
        self.assertEqual(payment.mpesa_receipt, "SFG4H2K9LM")

    def test_repeated_callbacks_do_not_double_pay(self):
        """Safaricom retries if it doesn't get a clean 200."""
        for _ in range(4):
            self.assertEqual(self._post().status_code, 200)
        self.assertEqual(self.MT.objects.count(), 1)
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.payments.count(), 1)
        self.assertEqual(self.sale.amount_paid, Decimal("5040.00"))

    def test_loosely_typed_account_numbers_still_match(self):
        for ref in ["sal 2026 0042", "SAL20260042", " sal-2026-0042 "]:
            Sale.objects.filter(number="SAL-2026-0042").update()
            self.MT.objects.all().delete()
            self.sale.payments.all().delete()
            self._post(TransID=f"T{abs(hash(ref)) % 10**8}", BillRefNumber=ref)
            self.assertTrue(self.MT.objects.get().is_matched, ref)

    def test_wrong_account_number_is_kept_but_unmatched(self):
        self._post(BillRefNumber="NONSENSE")
        txn = self.MT.objects.get()
        self.assertFalse(txn.is_matched)
        self.assertEqual(txn.amount, Decimal("5040.00"))   # money is never lost
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.amount_paid, Decimal("0.00"))

    def test_partial_payment_leaves_the_balance(self):
        self._post(TransAmount="2000.00")
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.amount_paid, Decimal("2000.00"))
        self.assertEqual(self.sale.balance, Decimal("3040.00"))
        self.assertFalse(self.sale.is_paid)

    def test_malformed_payload_still_answers_200(self):
        """Anything but a 200 makes Safaricom retry forever."""
        r = self.client.post(reverse("mpesa_confirmation"),
                             data="not json at all",
                             content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.MT.objects.count(), 0)

    def test_missing_transid_is_ignored_not_stored(self):
        self._post(TransID="")
        self.assertEqual(self.MT.objects.count(), 0)

    def test_validation_endpoint_accepts(self):
        r = self.client.post(reverse("mpesa_validation"),
                             data=json.dumps({}), content_type="application/json")
        self.assertEqual(r.json()["ResultCode"], 0)

    def test_callbacks_need_no_login_or_csrf_token(self):
        """Safaricom has neither a session nor a CSRF token."""
        self.assertEqual(self._post().status_code, 200)

    def test_manual_matching_from_the_reconcile_page(self):
        self._post(BillRefNumber="TYPO")
        txn = self.MT.objects.get()
        self.assertFalse(txn.is_matched)

        self.client.login(username="yardstaff", password="pw12345!")
        self.client.post(reverse("mpesa_reconcile"),
                         {"txn": txn.pk, "sale_number": "SAL-2026-0042"})
        txn.refresh_from_db()
        self.assertTrue(txn.is_matched)
        self.assertFalse(txn.matched_automatically)
        self.assertEqual(txn.matched_by, self.user)
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.amount_paid, Decimal("5040.00"))

    def test_cannot_match_the_same_payment_twice(self):
        self._post()
        txn = self.MT.objects.get()
        self.client.login(username="yardstaff", password="pw12345!")
        self.client.post(reverse("mpesa_reconcile"),
                         {"txn": txn.pk, "sale_number": "SAL-2026-0042"})
        self.sale.refresh_from_db()
        self.assertEqual(self.sale.payments.count(), 1)

    def test_reconcile_page_requires_login(self):
        self.assertEqual(self.client.get(reverse("mpesa_reconcile")).status_code, 302)


class FeatureFlagTests(TestCase):
    def setUp(self):
        User.objects.create_user("s4", password="pw12345!")
        self.client.login(username="s4", password="pw12345!")

    def test_mpesa_hidden_from_nav_until_configured(self):
        import os
        old = os.environ.pop("MPESA_CONSUMER_KEY", None)
        try:
            html = self.client.get(reverse("analytics")).content.decode()
            self.assertIn(">Monthly books<", html)                       # Reports sub-tabs render
            self.assertNotIn(">M-Pesa<", html)
        finally:
            if old is not None:
                os.environ["MPESA_CONSUMER_KEY"] = old

    def test_mpesa_appears_once_credentials_are_set(self):
        import os
        os.environ["MPESA_CONSUMER_KEY"] = "test-key"
        try:
            # M-Pesa lives under Reports now
            html = self.client.get(reverse("analytics")).content.decode()
            self.assertIn(">M-Pesa<", html)
        finally:
            os.environ.pop("MPESA_CONSUMER_KEY", None)

    def test_the_page_itself_still_works_when_hidden(self):
        """Hidden from the nav, not disabled — you can still reach it directly."""
        import os
        os.environ.pop("MPESA_CONSUMER_KEY", None)
        self.assertEqual(self.client.get(reverse("mpesa_reconcile")).status_code, 200)

class CustomOrderTests(TestCase):
    def setUp(self):
        from .models import CustomOrder, CustomOrderPayment
        self.CO = CustomOrder
        self.COP = CustomOrderPayment
        self.user = User.objects.create_user("yardstaff", password="pw12345!")
        self.client.login(username="yardstaff", password="pw12345!")

    def _create(self, **over):
        data = {"customer_name": "Jane Wanjiru",
                "description": "Mahogany panel door 3x7ft",
                "quoted_price": "25000"}
        data.update(over)
        return self.client.post(reverse("order_create"), data, follow=True)

    def test_create_order_assigns_number(self):
        self._create()
        order = self.CO.objects.get()
        self.assertEqual(order.number, f"CO-{order.created_at.year}-0001")
        self.assertEqual(order.status, "quoted")
        self.assertEqual(order.quoted_price, Decimal("25000"))
        self.assertEqual(order.balance, Decimal("25000"))

    def test_deposit_at_creation_is_recorded(self):
        self._create(deposit="10000", deposit_method="mpesa",
                     deposit_mpesa="SFG4H2K9LM")
        order = self.CO.objects.get()
        self.assertEqual(order.amount_paid, Decimal("10000"))
        self.assertEqual(order.balance, Decimal("15000"))
        p = order.payments.get()
        self.assertTrue(p.is_deposit)
        self.assertEqual(p.mpesa_receipt, "SFG4H2K9LM")

    def test_missing_fields_are_rejected(self):
        self.client.post(reverse("order_create"),
                         {"customer_name": "", "description": "", "quoted_price": "x"})
        self.assertEqual(self.CO.objects.count(), 0)

    def test_adding_a_payment_reduces_balance(self):
        self._create()
        order = self.CO.objects.get()
        self.client.post(reverse("order_payment", args=[order.pk]),
                         {"amount": "5000", "method": "cash"})
        order.refresh_from_db()
        self.assertEqual(order.amount_paid, Decimal("5000"))
        self.assertEqual(order.balance, Decimal("20000"))

    def test_payment_cannot_exceed_balance(self):
        self._create()
        order = self.CO.objects.get()
        self.client.post(reverse("order_payment", args=[order.pk]),
                         {"amount": "999999", "method": "cash"})
        order.refresh_from_db()
        self.assertEqual(order.amount_paid, Decimal("25000"))
        self.assertTrue(order.is_paid)

    def test_status_transitions(self):
        self._create()
        order = self.CO.objects.get()
        for status in ["in_progress", "ready", "collected"]:
            self.client.post(reverse("order_status", args=[order.pk]),
                             {"status": status})
            order.refresh_from_db()
            self.assertEqual(order.status, status)

    def test_invalid_status_is_ignored(self):
        self._create()
        order = self.CO.objects.get()
        self.client.post(reverse("order_status", args=[order.pk]),
                         {"status": "nonsense"})
        order.refresh_from_db()
        self.assertEqual(order.status, "quoted")

    def test_open_filter_excludes_collected(self):
        self._create()
        o = self.CO.objects.get()
        self._create(customer_name="Second", description="Table", quoted_price="8000")
        o.status = "collected"; o.save()
        r = self.client.get(reverse("order_list") + "?show=open")
        self.assertNotContains(r, o.number)
        self.assertContains(r, "Second")

    def test_pages_load(self):
        self._create()
        order = self.CO.objects.get()
        for url in [reverse("order_list"), reverse("order_create"),
                    reverse("order_detail", args=[order.pk])]:
            self.assertEqual(self.client.get(url).status_code, 200)

    def test_orders_require_login(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse("order_list")).status_code, 302)


class DoorTests(TestCase):
    def setUp(self):
        from .models import StockMovement
        self.SM = StockMovement
        self.user = User.objects.create_user("yardstaff", password="pw12345!")
        self.client.login(username="yardstaff", password="pw12345!")

    def make_door(self, **kw):
        fields = dict(type=Product.DOOR, name="Panel door", species="Mahogany",
                      door_height=2100, door_width=900, door_thickness=45,
                      price=Decimal("25000"), stock_qty=Decimal("4"))
        fields.update(kw)
        return Product.objects.create(**fields)

    def test_door_prices_and_labels(self):
        d = self.make_door()
        self.assertEqual(d.unit_price(), Decimal("25000"))
        self.assertIsNone(d.board_feet)
        self.assertEqual(str(d), "Mahogany Panel door 2100×900mm")
        self.assertEqual(d.door_size_imperial, "≈ 6'11\" × 2'11\"")
        self.assertIn("Main entrance", d.door_standard_label)
        self.assertEqual(self.make_door(door_width=777).door_standard_label, "Custom size")

    def test_pages_load(self):
        d = self.make_door()
        for url in [reverse("door_list"), reverse("door_create"),
                    reverse("door_edit", args=[d.pk])]:
            self.assertEqual(self.client.get(url).status_code, 200, url)
        r = self.client.get(reverse("door_list"))
        self.assertContains(r, "900 × 2100 mm")
        self.assertContains(r, 'KSh 25,000')
        self.assertContains(r, reverse("order_create"))      # custom doors route

    def test_add_standard_size_logs_opening_stock(self):
        self.client.post(reverse("door_create"), {
            "name": "Flush door", "species": "Cypress", "size": "2100x800",
            "thickness": "35", "price": "9500", "opening_stock": "6",
            "low_stock_threshold": "2"})
        d = Product.objects.get(type=Product.DOOR)
        self.assertEqual((d.door_height, d.door_width, d.door_thickness), (2100, 800, 35))
        self.assertEqual(d.stock_qty, Decimal("6"))
        m = self.SM.objects.get(product=d)
        self.assertEqual((m.delta, m.reason), (Decimal("6"), "received"))

    def test_add_custom_size(self):
        self.client.post(reverse("door_create"), {
            "name": "Store door", "size": "custom", "height": "1950",
            "width": "650", "thickness": "40", "price": "7000"})
        d = Product.objects.get(type=Product.DOOR)
        self.assertEqual((d.door_height, d.door_width), (1950, 650))
        self.assertFalse(self.SM.objects.exists())     # no opening stock, no movement

    def test_implausible_size_is_refused(self):
        self.client.post(reverse("door_create"), {
            "name": "Odd", "size": "custom", "height": "210", "width": "90",
            "thickness": "45", "price": "7000"})
        self.assertFalse(Product.objects.filter(type=Product.DOOR).exists())

    def test_edit_keeps_stock(self):
        d = self.make_door()
        self.client.post(reverse("door_edit", args=[d.pk]), {
            "name": "Panel door", "species": "Mahogany", "size": "2100x900",
            "thickness": "45", "price": "27000", "opening_stock": "99",
            "low_stock_threshold": "1"})
        d.refresh_from_db()
        self.assertEqual(d.price, Decimal("27000"))
        self.assertEqual(d.stock_qty, Decimal("4"))

    def test_sell_button_only_when_in_stock(self):
        d = self.make_door()
        gone = self.make_door(name="Flush door", stock_qty=Decimal("0"))
        r = self.client.get(reverse("door_list"))
        self.assertContains(r, f'{reverse("sale_create")}?add={d.pk}"')
        self.assertNotContains(r, f'?add={gone.pk}"')
        self.assertContains(r, "Out of stock")

    def test_selling_a_door(self):
        d = self.make_door()
        self.assertContains(self.client.get(reverse("sale_create")), "Doors")
        self.client.post(reverse("sale_create"), {
            "product_id": [str(d.pk)], "qty": ["2"]})
        item = SaleItem.objects.get()
        self.assertEqual(item.amount, Decimal("50000.00"))
        self.assertIsNone(item.board_feet_per_piece)
        d.refresh_from_db()
        self.assertEqual(d.stock_qty, Decimal("2"))


    def test_inch_size_matches_how_customers_ask(self):
        d = self.make_door(door_height=2032, door_width=813)
        self.assertEqual(d.door_size_inches, '32" × 80"')

    def test_thickness_is_optional(self):
        self.client.post(reverse("door_create"), {
            "name": "Panel door", "size": "2032x813", "thickness": "",
            "price": "35000"})
        d = Product.objects.get(type=Product.DOOR)
        self.assertIsNone(d.door_thickness)
        self.assertEqual(self.client.get(reverse("door_edit", args=[d.pk])).status_code, 200)


class DoorPhotoTests(TestCase):
    def setUp(self):
        import tempfile
        from django.test import override_settings
        self.media = tempfile.mkdtemp()
        self.override = override_settings(MEDIA_ROOT=self.media)
        self.override.enable()
        User.objects.create_user("yardstaff", password="pw12345!")
        self.client.login(username="yardstaff", password="pw12345!")

    def tearDown(self):
        import shutil
        self.override.disable()
        shutil.rmtree(self.media, ignore_errors=True)

    def png(self, w, h):
        from io import BytesIO
        from django.core.files.uploadedfile import SimpleUploadedFile
        from PIL import Image
        buf = BytesIO()
        Image.new("RGB", (w, h), (200, 140, 100)).save(buf, "PNG")
        return SimpleUploadedFile("door.png", buf.getvalue(), content_type="image/png")

    def post(self, **extra):
        data = {"name": "Panel door", "species": "Mahogany", "size": "2032x813",
                "thickness": "40", "price": "35000"}
        data.update(extra)
        return self.client.post(reverse("door_create"), data)

    def test_photo_is_saved_as_a_shrunk_jpeg(self):
        from PIL import Image
        self.post(photo=self.png(1800, 2400))
        d = Product.objects.get(type=Product.DOOR)
        self.assertTrue(d.photo.name.endswith(".jpg"))
        with Image.open(d.photo.path) as img:
            self.assertEqual(img.format, "JPEG")
            self.assertLessEqual(max(img.size), 1400)
        self.assertContains(self.client.get(reverse("door_list")), d.photo.url)

    def test_non_image_is_refused(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        self.post(photo=SimpleUploadedFile("door.png", b"not an image"))
        self.assertFalse(Product.objects.filter(type=Product.DOOR).exists())

    def test_photo_can_be_replaced_and_removed(self):
        import os
        self.post(photo=self.png(300, 400))
        d = Product.objects.get(type=Product.DOOR)
        first = d.photo.path
        edit = {"name": "Panel door", "size": "2032x813", "thickness": "40", "price": "35000"}
        self.client.post(reverse("door_edit", args=[d.pk]), {**edit, "photo": self.png(300, 400)})
        d.refresh_from_db()
        self.assertFalse(os.path.exists(first))          # old file cleaned up
        self.client.post(reverse("door_edit", args=[d.pk]), {**edit, "remove_photo": "on"})
        d.refresh_from_db()
        self.assertFalse(d.photo)


# --- Analytics ------------------------------------------------------------------

from datetime import date, datetime, timedelta  # noqa: E402

from django.utils import timezone  # noqa: E402

from . import analytics  # noqa: E402
from .models import Payment, RecutLoss, StockMovement  # noqa: E402

TODAY = date(2026, 10, 14)


def at(d, hour=12):
    """Aware local datetime at midday on date d (clear of any midnight edge)."""
    return timezone.make_aware(datetime(d.year, d.month, d.day, hour))


class AnalyticsFixtures:
    """Small builders so each test states only the numbers it cares about."""
    n = 0

    def product(self, name="Cypress", w=6, t=2, l=9, stock=50, **kw):
        return Product.objects.create(
            type=Product.TIMBER, name=name, species=name, width=Decimal(w),
            thickness=Decimal(t), length=Decimal(l), rate_per_board_foot=Decimal("100"),
            stock_qty=Decimal(stock), **kw)

    def sale(self, d, total=None, lines=(), customer=""):
        """lines: (product_or_None, qty, amount). Movements are logged for
        product lines, as the sale form does."""
        AnalyticsFixtures.n += 1
        s = Sale.objects.create(number=f"T-{AnalyticsFixtures.n}", date=at(d), customer_name=customer)
        for product, qty, amount in lines:
            SaleItem.objects.create(sale=s, product=product, qty=Decimal(qty),
                                    rate=Decimal(amount) / Decimal(qty),
                                    custom_description="" if product else "custom cut")
            if product:
                StockMovement.objects.create(product=product, delta=-Decimal(qty),
                                             resulting_qty=product.stock_qty,
                                             reason=StockMovement.SALE, sale=s)
        if total is not None:
            s.total = Decimal(total)
            s.save(update_fields=["total"])
        else:
            s.recalculate_total()
        return s


class RevenueAnalyticsTests(AnalyticsFixtures, TestCase):
    def test_current_vs_previous_period_and_change(self):
        start, end = date(2026, 9, 1), date(2026, 9, 30)          # 30 days
        self.sale(date(2026, 9, 1), total=1000)                   # first day counts
        self.sale(date(2026, 9, 30), total=2000)                  # last day counts
        self.sale(date(2026, 8, 2), total=2000)                   # previous: 2 Aug – 31 Aug
        self.sale(date(2026, 8, 1), total=9999)                   # just outside both
        self.sale(date(2026, 10, 1), total=9999)                  # after the range
        r = analytics.revenue(start, end)
        self.assertEqual(r["current"], Decimal("3000"))
        self.assertEqual(r["current_count"], 2)
        self.assertEqual(r["previous"], Decimal("2000"))
        self.assertEqual((r["previous_start"], r["previous_end"]), (date(2026, 8, 2), date(2026, 8, 31)))
        self.assertEqual(r["change_pct"], Decimal("50.0"))

    def test_drop_and_no_previous_sales(self):
        self.sale(date(2026, 9, 10), total=500)
        self.sale(date(2026, 8, 10), total=1000)
        r = analytics.revenue(date(2026, 9, 1), date(2026, 9, 30))
        self.assertEqual(r["change_pct"], Decimal("-50.0"))
        self.assertEqual(r["change_abs"], Decimal("50.0"))
        r = analytics.revenue(date(2026, 8, 1), date(2026, 8, 31))
        self.assertIsNone(r["change_pct"])                        # nothing in July

    def test_month_and_week_series_fill_gaps(self):
        self.sale(date(2026, 7, 15), total=100)
        self.sale(date(2026, 9, 2), total=300)                    # Wednesday
        self.sale(date(2026, 9, 6), total=200)                    # Sunday, same week
        r = analytics.revenue(date(2026, 7, 1), date(2026, 9, 30))
        self.assertEqual([(m["period"], m["total"]) for m in r["months"]],
                         [(date(2026, 7, 1), Decimal("100")), (date(2026, 8, 1), Decimal("0")),
                          (date(2026, 9, 1), Decimal("500"))])
        weeks = {w["period"]: w["total"] for w in r["weeks"]}
        self.assertTrue(all(p.weekday() == 0 for p in weeks))     # weeks start Monday
        self.assertEqual(weeks[date(2026, 8, 31)], Decimal("500"))
        self.assertEqual(weeks[date(2026, 8, 10)], Decimal("0"))
        self.assertEqual(sum(weeks.values()), Decimal("600"))


class SlowMoverAnalyticsTests(AnalyticsFixtures, TestCase):
    def test_slow_movers_buckets_and_order(self):
        fresh = self.product("Fresh")
        mid = self.product("Mid")
        old = self.product("Old")
        never = self.product("Never")
        empty = self.product("Empty", stock=0)
        retired = self.product("Retired", is_active=False)
        self.sale(TODAY - timedelta(days=10), lines=[(fresh, 1, 100)])
        self.sale(TODAY - timedelta(days=45), lines=[(mid, 1, 100)])
        self.sale(TODAY - timedelta(days=100), lines=[(old, 1, 100), (empty, 1, 100)])
        rows = analytics.slow_movers(TODAY)
        self.assertEqual([(r["product"], r["bucket"]) for r in rows],
                         [(never, "Never sold"), (old, "90+ days"), (mid, "30–59 days")])
        self.assertNotIn(retired, [r["product"] for r in rows])
        self.assertEqual(rows[1]["idle_days"], 100)

    def test_slow_movers_count_recuts_as_sales(self):
        src = self.product("Source")
        s = self.sale(TODAY - timedelta(days=5), lines=[(None, 1, 500)])   # recut line: no product
        StockMovement.objects.create(product=src, delta=-1, resulting_qty=49,
                                     reason=StockMovement.SALE, sale=s)
        self.assertNotIn(src, [r["product"] for r in analytics.slow_movers(TODAY)])


class RunwayAnalyticsTests(AnalyticsFixtures, TestCase):
    def test_days_left_from_last_30_days_pace(self):
        fast = self.product("Fast", stock=6)
        slow = self.product("Slow", stock=30)
        self.sale(TODAY - timedelta(days=2), lines=[(fast, 20, 2000), (slow, 3, 300)])
        self.sale(TODAY - timedelta(days=29), lines=[(fast, 10, 1000)])       # still in window
        self.sale(TODAY - timedelta(days=30), lines=[(slow, 50, 5000)])       # day 31: excluded
        rows = {r["product"]: r for r in analytics.stock_runway(TODAY)}
        self.assertEqual(rows[fast]["units"], Decimal("30"))
        self.assertEqual(rows[fast]["per_day"], Decimal("1.00"))
        self.assertEqual(rows[fast]["days_left"], Decimal("6.0"))
        self.assertTrue(rows[fast]["low"])
        self.assertEqual(rows[slow]["units"], Decimal("3"))
        self.assertEqual(rows[slow]["days_left"], Decimal("300.0"))
        self.assertFalse(rows[slow]["low"])
        self.assertEqual(list(rows)[0], fast)                     # best-seller first

    def test_out_of_stock_best_seller_has_zero_days(self):
        p = self.product("Gone", stock=0)
        self.sale(TODAY, lines=[(p, 5, 500)])
        r = analytics.stock_runway(TODAY)[0]
        self.assertEqual(r["days_left"], Decimal("0.0"))
        self.assertTrue(r["low"])


class RecutAnalyticsTests(AnalyticsFixtures, TestCase):
    def loss(self, d, src, value, bf="1", qty=1):
        s = self.sale(d, lines=[(None, 1, 100)])
        return RecutLoss.objects.create(sale=s, source_product=src, sold_width=4,
                                        sold_thickness=2, sold_length=9, qty=Decimal(qty),
                                        board_feet_lost=Decimal(bf), value_lost=Decimal(value))

    def test_monthly_losses_and_top_sources(self):
        a, b = self.product("A"), self.product("B")
        self.loss(date(2026, 8, 3), a, 300, bf="3")
        self.loss(date(2026, 8, 20), a, 200, bf="2", qty=2)
        self.loss(date(2026, 9, 5), b, 800, bf="8")
        self.loss(date(2026, 5, 1), b, 9999)                      # outside the range
        r = analytics.recut_losses(date(2026, 7, 1), date(2026, 9, 30))
        self.assertEqual([(m["period"], m["value"]) for m in r["months"]],
                         [(date(2026, 7, 1), Decimal("0")), (date(2026, 8, 1), Decimal("500")),
                          (date(2026, 9, 1), Decimal("800"))])
        self.assertEqual([(t["product"], t["value"], t["pieces"]) for t in r["top"]],
                         [(b, Decimal("800"), Decimal("1")), (a, Decimal("500"), Decimal("3"))])
        self.assertEqual(r["total"], Decimal("1300"))
        self.assertEqual(r["total_bf"], Decimal("13"))

    def test_top_sources_limited_to_five(self):
        for i in range(7):
            self.loss(date(2026, 9, 1), self.product(f"S{i}"), 100 + i)
        self.assertEqual(len(analytics.recut_losses(date(2026, 9, 1), date(2026, 9, 30))["top"]), 5)


class OutstandingAnalyticsTests(AnalyticsFixtures, TestCase):
    def owing(self, days_ago, total, paid=0):
        s = self.sale(TODAY - timedelta(days=days_ago), total=total)
        if paid:
            Payment.objects.create(sale=s, amount=Decimal(paid), method=Payment.CASH)
            Payment.objects.create(sale=s, amount=Decimal("0.00"), method=Payment.MPESA)
        return s

    def test_balances_grouped_by_age(self):
        self.owing(0, 1000, paid=400)          # 600, 0–30
        self.owing(30, 500)                    # 500, 0–30 (boundary)
        self.owing(31, 700, paid=200)          # 500, 31–60
        self.owing(61, 300)                    # 300, 61–90
        self.owing(90, 100)                    # 100, 61–90 (boundary)
        self.owing(91, 2000, paid=1000)        # 1000, 90+
        self.owing(10, 800, paid=800)          # paid in full: excluded
        self.owing(10, 800, paid=900)          # overpaid: excluded
        r = analytics.outstanding(TODAY)
        self.assertEqual([(b["label"], b["total"], b["count"]) for b in r["buckets"]],
                         [("0–30 days", Decimal("1100"), 2), ("31–60 days", Decimal("500"), 1),
                          ("61–90 days", Decimal("400"), 2), ("90+ days", Decimal("1000"), 1)])
        self.assertEqual(r["total"], Decimal("3000"))
        self.assertEqual(r["count"], 6)

    def test_cents_kept_and_float_noise_ignored(self):
        s = self.owing(5, "4060.00", paid="4059.91")              # 9 cents genuinely owed
        paid = self.sale(TODAY - timedelta(days=5), total="0.30")  # paid in three parts
        for part in ("0.10", "0.10", "0.10"):
            Payment.objects.create(sale=paid, amount=Decimal(part), method=Payment.CASH)
        r = analytics.outstanding(TODAY)
        self.assertEqual(r["count"], 1)
        self.assertEqual(r["buckets"][0]["sales"][0]["sale"], s)
        self.assertEqual(r["buckets"][0]["sales"][0]["owing"], Decimal("0.09"))
        self.assertEqual(str(r["total"]), "0.09")

    def test_future_dated_sale_counts_as_new(self):
        self.owing(-2, 100)
        self.assertEqual(analytics.outstanding(TODAY)["buckets"][0]["count"], 1)


class AnalyticsPageTests(AnalyticsFixtures, TestCase):
    def setUp(self):
        self.user = User.objects.create_user("yardstaff", password="pw12345!")

    def test_requires_login(self):
        r = self.client.get(reverse("analytics"))
        self.assertEqual(r.status_code, 302)
        self.assertIn(reverse("login"), r["Location"])

    def test_default_range_is_all_time(self):
        self.client.force_login(self.user)
        today = timezone.localdate()
        self.sale(today - timedelta(days=200), total=100)               # the first sale
        r = self.client.get(reverse("analytics"))
        self.assertEqual(r.status_code, 200)
        self.assertEqual((r.context["start"], r.context["end"]), (today - timedelta(days=200), today))
        self.assertTrue(r.context["all_time"])
        self.assertFalse(r.context["compare"])                          # nothing before all time
        self.assertFalse(r.context["weekly"])                           # 201 days: monthly
        self.assertEqual(self.client.get(reverse("analytics"), {"range": "all"}).context["start"],
                         today - timedelta(days=200))
        self.assertContains(r, f'href="{reverse("analytics")}"')     # nav link
        self.assertContains(r, "chart.umd.min.js")

    def test_short_ranges_compare_and_chart_by_week(self):
        self.client.force_login(self.user)
        today = timezone.localdate()
        r = self.client.get(reverse("analytics"), {"start": (today - timedelta(days=29)).isoformat(),
                                                   "end": today.isoformat()})
        self.assertTrue(r.context["compare"])
        self.assertTrue(r.context["weekly"])
        self.assertFalse(r.context["all_time"])

    def test_custom_and_invalid_ranges(self):
        self.client.force_login(self.user)
        r = self.client.get(reverse("analytics"), {"start": "2026-08-01", "end": "2026-08-31"})
        self.assertEqual((r.context["start"], r.context["end"]), (date(2026, 8, 1), date(2026, 8, 31)))
        r = self.client.get(reverse("analytics"), {"start": "2026-09-30", "end": "2026-09-01"})
        self.assertTrue(r.context["all_time"])                          # falls back to all time
        self.assertContains(r, "start date is after the end date")
        r = self.client.get(reverse("analytics"), {"start": "not-a-date"})
        self.assertContains(r, "weren&#x27;t valid")

    def test_query_count_does_not_grow_with_data(self):
        self.client.force_login(self.user)
        today = timezone.localdate()

        def load(n):
            for i in range(n):
                p = self.product(f"Q{n}-{i}", stock=5)
                s = self.sale(today - timedelta(days=i % 40), lines=[(p, 1, 100)])
                RecutLoss.objects.create(sale=s, source_product=p, sold_width=4,
                                         sold_thickness=2, sold_length=9, qty=1,
                                         board_feet_lost=1, value_lost=100)
            from django.db import connection
            from django.test.utils import CaptureQueriesContext
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self.client.get(reverse("analytics")).status_code, 200)
            return len(ctx)

        self.assertEqual(load(3), load(25))


# --- Costs and profit ---------------------------------------------------------------

class CostModelTests(TestCase):
    def test_unit_cost_and_margin(self):
        t = Product.objects.create(type=Product.TIMBER, name="Cypress", species="Cypress",
                                   width=Decimal("6"), thickness=Decimal("2"), length=Decimal("9"),
                                   rate_per_board_foot=Decimal("280"),
                                   cost_per_board_foot=Decimal("210"))
        self.assertEqual(t.unit_cost(), Decimal("1890.00"))        # 9 bd ft x 210
        self.assertEqual(t.margin_pct(), Decimal("25.0"))
        d = Product.objects.create(type=Product.DOOR, name="Panel door", price=Decimal("35000"),
                                   cost_price=Decimal("28000"), door_height=2032, door_width=813)
        self.assertEqual(d.unit_cost(), Decimal("28000"))
        self.assertEqual(d.margin_pct(), Decimal("20.0"))
        t.cost_per_board_foot = None
        self.assertIsNone(t.unit_cost())
        self.assertIsNone(t.margin_pct())


class SaleCostSnapshotTests(TestCase):
    def setUp(self):
        User.objects.create_user("yardstaff", password="pw12345!")
        self.client.login(username="yardstaff", password="pw12345!")
        self.timber = Product.objects.create(
            type=Product.TIMBER, name="Mahogany", species="Mahogany",
            width=Decimal("12"), thickness=Decimal("4"), length=Decimal("9"),
            rate_per_board_foot=Decimal("290"), cost_per_board_foot=Decimal("200"),
            stock_qty=Decimal("10"))                                   # 36 bd ft

    def test_catalog_line_freezes_cost(self):
        self.client.post(reverse("sale_create"), {"product_id": [self.timber.pk], "qty": ["2"]})
        item = SaleItem.objects.get()
        self.assertEqual(item.unit_cost, Decimal("7200.00"))
        self.timber.cost_per_board_foot = Decimal("999")              # later cost change
        self.timber.save()
        item.refresh_from_db()
        self.assertEqual(item.unit_cost, Decimal("7200.00"))          # history unchanged

    def test_recut_costs_the_whole_source_piece(self):
        self.client.post(reverse("sale_create"), {
            "recut_source": [self.timber.pk], "recut_width": ["10"], "recut_thick": ["4"],
            "recut_length": ["9"], "recut_qty": ["1"]})
        item = SaleItem.objects.get()
        self.assertEqual(item.source_product, self.timber)
        self.assertEqual(item.unit_cost, Decimal("7200.00"))          # all 36 bd ft

    def test_custom_cut_costs_by_species_rate(self):
        self.client.post(reverse("sale_create"), {
            "cut_species": ["Mahogany"], "cut_width": ["6"], "cut_thick": ["2"],
            "cut_length": ["9"], "cut_qty": ["1"]})
        item = SaleItem.objects.get()
        self.assertEqual(item.unit_cost, Decimal("1800.00"))          # 9 bd ft x 200

    def test_no_cost_recorded_leaves_blank(self):
        self.timber.cost_per_board_foot = None
        self.timber.save()
        self.client.post(reverse("sale_create"), {"product_id": [self.timber.pk], "qty": ["1"]})
        self.assertIsNone(SaleItem.objects.get().unit_cost)


class ProfitAnalyticsTests(AnalyticsFixtures, TestCase):
    START, END = date(2026, 9, 1), date(2026, 9, 30)

    def line(self, d, product=None, qty=1, amount=0, unit_cost=None, source=None, desc=""):
        AnalyticsFixtures.n += 1
        s = Sale.objects.create(number=f"P-{AnalyticsFixtures.n}", date=at(d))
        item = SaleItem.objects.create(
            sale=s, product=product, source_product=source, qty=Decimal(qty),
            rate=Decimal(amount) / Decimal(qty), custom_description=desc,
            unit_cost=Decimal(unit_cost) if unit_cost is not None else None)
        s.recalculate_total()
        return item

    def costed(self, name, cost_bf=None, **kw):
        p = self.product(name, **kw)        # 6x2x9 = 9 bd ft
        if cost_bf is not None:
            p.cost_per_board_foot = Decimal(cost_bf)
            p.save()
        return p

    def test_totals_use_frozen_cost_then_estimate(self):
        a = self.costed("A", cost_bf=100)                       # today's cost: 900/piece
        self.line(date(2026, 9, 3), a, qty=2, amount=3000, unit_cost=1000)   # frozen 1000
        self.line(date(2026, 9, 4), a, qty=1, amount=1500)                    # estimated 900
        r = analytics.profit(self.START, self.END)["total"]
        self.assertEqual(r["revenue"], Decimal("4500"))
        self.assertEqual(r["cost"], Decimal("2900.00"))
        self.assertEqual(r["profit"], Decimal("1600.00"))
        self.assertEqual(r["margin"], Decimal("35.6"))
        self.assertEqual(r["estimated_lines"], 1)
        self.assertEqual(r["coverage"], 100)

    def test_lines_without_cost_are_left_out_of_margin(self):
        a, b = self.costed("A", cost_bf=100), self.costed("B")   # B has no cost
        self.line(date(2026, 9, 3), a, amount=1000, unit_cost=600)
        self.line(date(2026, 9, 3), b, amount=3000)
        r = analytics.profit(self.START, self.END)["total"]
        self.assertEqual((r["revenue"], r["costed_revenue"]), (Decimal("4000"), Decimal("1000")))
        self.assertEqual(r["margin"], Decimal("40.0"))
        self.assertEqual(r["coverage"], 25)

    def test_recut_counts_toward_source_and_can_lose_money(self):
        src = self.costed("Src", cost_bf=100)                   # 900 per whole piece
        self.line(date(2026, 9, 5), src, amount=1200)                          # direct sale
        self.line(date(2026, 9, 6), None, amount=700, source=src,
                  desc="Src 4x2x9 (recut from 6x2x9, cracked)")               # est. 900
        r = analytics.profit(self.START, self.END)
        cats = {c["key"]: c for c in r["categories"]}
        self.assertEqual(cats["recut"]["profit"], Decimal("-200.00"))
        self.assertEqual(cats["timber"]["profit"], Decimal("300.00"))
        top = r["top_revenue"][0]
        self.assertEqual((top["product"], top["revenue"], top["qty"], top["recuts"]),
                         (src, Decimal("1900"), Decimal("2"), Decimal("1")))
        self.assertEqual(top["profit"], Decimal("100.00"))

    def test_custom_cut_estimated_from_species_cost(self):
        self.costed("Mahogany", cost_bf=200)
        s = Sale.objects.create(number="P-cut", date=at(date(2026, 9, 7)))
        SaleItem.objects.create(sale=s, qty=Decimal("1"), board_feet_per_piece=Decimal("9"),
                                rate=Decimal("290"), custom_description="Mahogany 6x2x9 (custom cut)")
        cats = {c["key"]: c for c in analytics.profit(self.START, self.END)["categories"]}
        self.assertEqual(cats["custom"]["cost"], Decimal("1800.00"))
        self.assertEqual(cats["custom"]["margin"], Decimal("31.0"))

    def test_previous_period_and_change(self):
        a = self.costed("A", cost_bf=100)
        self.line(date(2026, 9, 10), a, amount=2000, unit_cost=1000)         # profit 1000
        self.line(date(2026, 8, 10), a, amount=1500, unit_cost=1000)         # profit 500
        r = analytics.profit(self.START, self.END)
        self.assertEqual(r["previous"]["profit"], Decimal("500.00"))
        self.assertEqual(r["profit_change_pct"], Decimal("100.0"))

    def test_monthly_series_and_lowest_margins(self):
        a, b, c = self.costed("A", cost_bf=100), self.costed("B", cost_bf=100), self.costed("C")
        self.line(date(2026, 8, 20), a, amount=2000, unit_cost=1000)
        self.line(date(2026, 9, 20), b, amount=950, unit_cost=1000)           # loss
        self.line(date(2026, 9, 21), c, amount=5000)                          # no cost
        r = analytics.profit(date(2026, 8, 1), self.END)
        self.assertEqual([(m["period"], m["profit"]) for m in r["months"]],
                         [(date(2026, 8, 1), Decimal("1000.00")), (date(2026, 9, 1), Decimal("-50.00"))])
        self.assertEqual([(x["product"], x["margin"]) for x in r["lowest_margin"]],
                         [(b, Decimal("-5.3")), (a, Decimal("50.0"))])        # C: no cost, left out
        top = {x["product"]: x for x in r["top_revenue"]}
        self.assertIsNone(top[c]["profit"])

    def test_stock_value(self):
        self.costed("A", cost_bf=100, stock=10)       # 10 x 900 cost, 10 x 900 price (rate 100)
        p = self.costed("B", cost_bf=50, stock=2)     # 2 x 450 cost, 2 x 900 price
        self.costed("C", stock=5)                     # no cost: price only
        self.costed("D", cost_bf=100, stock=0)        # nothing in stock
        r = analytics.stock_value()
        self.assertEqual(r["at_cost"], Decimal("9900.00"))
        self.assertEqual(r["at_price"], Decimal("15300.00"))
        self.assertEqual(r["potential_profit"], Decimal("900.00"))           # only costed stock
        self.assertEqual(r["missing"], 1)


class CostsPageTests(TestCase):
    def setUp(self):
        User.objects.create_user("yardstaff", password="pw12345!")
        self.timber = Product.objects.create(
            type=Product.TIMBER, name="Mahogany", species="Mahogany",
            width=Decimal("12"), thickness=Decimal("2"), length=Decimal("9"),
            rate_per_board_foot=Decimal("290"), cost_per_board_foot=Decimal("150"))
        self.door = Product.objects.create(type=Product.DOOR, name="Panel door",
                                           price=Decimal("35000"), door_height=2032, door_width=813)

    def test_requires_login(self):
        self.assertEqual(self.client.get(reverse("costs")).status_code, 302)

    def test_sets_and_clears_costs(self):
        self.client.login(username="yardstaff", password="pw12345!")
        self.assertContains(self.client.get(reverse("costs")), f'name="cost_{self.door.pk}"')
        r = self.client.post(reverse("costs"), {f"cost_{self.timber.pk}": "",
                                                f"cost_{self.door.pk}": "28,000"})
        self.assertRedirects(r, reverse("costs"))
        self.timber.refresh_from_db(); self.door.refresh_from_db()
        self.assertIsNone(self.timber.cost_per_board_foot)
        self.assertEqual(self.door.cost_price, Decimal("28000"))

    def test_negative_or_bad_costs_refused(self):
        self.client.login(username="yardstaff", password="pw12345!")
        self.client.post(reverse("costs"), {f"cost_{self.timber.pk}": "-5",
                                            f"cost_{self.door.pk}": "abc"})
        self.timber.refresh_from_db(); self.door.refresh_from_db()
        self.assertEqual(self.timber.cost_per_board_foot, Decimal("150"))
        self.assertIsNone(self.door.cost_price)

    def test_door_form_saves_cost(self):
        self.client.login(username="yardstaff", password="pw12345!")
        self.client.post(reverse("door_edit", args=[self.door.pk]), {
            "name": "Panel door", "size": "2032x813", "price": "35000", "cost_price": "27500"})
        self.door.refresh_from_db()
        self.assertEqual(self.door.cost_price, Decimal("27500"))


class RecutBackfillTests(TestCase):
    def test_existing_recut_lines_are_linked_to_their_source(self):
        import importlib

        from django.apps import apps as real_apps
        mig = importlib.import_module("inventory.migrations.0015_costs")
        src = Product.objects.create(type=Product.TIMBER, name="Mahogany", species="Mahogany",
                                     width=Decimal("12"), thickness=Decimal("4"), length=Decimal("9"),
                                     rate_per_board_foot=Decimal("290"))
        s = Sale.objects.create(number="B-1")
        line = dict(sale=s, qty=Decimal("1"), rate=Decimal("290"), board_feet_per_piece=Decimal("30"))
        good = SaleItem.objects.create(
            **line, custom_description="Mahogany 10x4x9 (recut from 12x4x9, cracked)")
        odd = SaleItem.objects.create(
            **line, custom_description="Cypress 10x4x9 (recut from 12x4x9, cracked)")
        mig.link_recut_sources(real_apps, None)
        good.refresh_from_db(); odd.refresh_from_db()
        self.assertEqual(good.source_product, src)
        self.assertIsNone(odd.source_product)           # no Cypress 12x4x9 in stock list


class AnalyticsProfitPageTests(AnalyticsFixtures, TestCase):
    def setUp(self):
        self.user = User.objects.create_user("yardstaff", password="pw12345!")
        self.client.force_login(self.user)

    def test_prompts_for_costs_when_none_recorded(self):
        self.sale(timezone.localdate(), lines=[(self.product("A"), 1, 900)])
        r = self.client.get(reverse("analytics"))
        self.assertContains(r, "Add your costs to see profit")
        self.assertContains(r, reverse("costs"))

    def test_shows_profit_once_costs_exist(self):
        p = self.product("A")
        p.cost_per_board_foot = Decimal("60")
        p.save()
        self.sale(timezone.localdate(), lines=[(p, 1, 900)])
        r = self.client.get(reverse("analytics"))
        self.assertNotContains(r, "Add your costs to see profit")
        self.assertEqual(r.context["profit"]["total"]["profit"], Decimal("360.00"))  # 900 - 9x60
        self.assertContains(r, "Gross profit")
        self.assertContains(r, "chTrend")
        self.assertContains(r, "What stands out")


# --- Purchases --------------------------------------------------------------------

from . import purchasing  # noqa: E402
from .models import Purchase, PurchaseCharge  # noqa: E402


class PurchaseMathTests(TestCase):
    def test_to_kes_and_weighted_cost(self):
        self.assertEqual(purchasing.to_kes("USD", Decimal("22213"), Decimal("130")), Decimal("2887690.00"))
        self.assertEqual(purchasing.to_kes("KES", Decimal("77738"), Decimal("130")), Decimal("77738.00"))
        w = purchasing.weighted_cost
        self.assertEqual(w(Decimal("10"), None, Decimal("30"), Decimal("250")), Decimal("250"))       # no old cost
        self.assertEqual(w(Decimal("0"), Decimal("200"), Decimal("30"), Decimal("250")), Decimal("250"))  # no old stock
        self.assertEqual(w(Decimal("10"), Decimal("200"), Decimal("30"), Decimal("250")), Decimal("237.50"))

    def test_numbers_restart_each_year(self):
        self.assertEqual(purchasing.next_number(2026), "PUR-2026-001")
        Purchase.objects.create(number="PUR-2026-001")
        Purchase.objects.create(number="PUR-2025-007")
        self.assertEqual(purchasing.next_number(2026), "PUR-2026-002")
        self.assertEqual(purchasing.next_number(2025), "PUR-2025-008")


class RecordPurchaseTests(TestCase):
    # the notebook trip: USD 22,213 at 130 plus KSh expenses = 4,103,730
    CHARGES = [("Timber", "USD", Decimal("22213")), ("Paperwork", "KES", Decimal("77738")),
               ("Loading", "KES", Decimal("31802")), ("Truck", "KES", Decimal("270000")),
               ("Driver", "KES", Decimal("5000")), ("Clearing", "KES", Decimal("777000")),
               ("George expenses", "KES", Decimal("30000")), ("Offloading", "KES", Decimal("18000")),
               ("Nakuru", "KES", Decimal("4600")), ("Nakuru", "KES", Decimal("1900"))]

    def setUp(self):
        self.user = User.objects.create_user("yardstaff", password="pw12345!")
        mk = lambda w, t, l, **kw: Product.objects.create(  # noqa: E731
            type=Product.TIMBER, name="Mahogany", species="Mahogany", width=Decimal(w),
            thickness=Decimal(t), length=Decimal(l), rate_per_board_foot=Decimal("290"), **kw)
        self.big = mk(12, 4, 9, stock_qty=Decimal("10"), cost_per_board_foot=Decimal("200"))  # 36 bd ft
        self.long = mk(12, 2, 18)                                                              # 36 bd ft, no cost

    def record(self, items, update_costs=True):
        return purchasing.record_purchase(
            date=date(2026, 10, 20), reference="Kampala", rate=Decimal("130"), note="",
            charges=self.CHARGES, items=items, update_costs=update_costs, user=self.user)

    def test_landed_cost_stock_and_costs(self):
        p = self.record([(self.big, Decimal("300")), (self.long, Decimal("150")),
                         (self.big, Decimal("50"))])                   # same size twice: merged
        self.assertEqual(p.total_cost, Decimal("4103730.00"))
        self.assertEqual(p.total_pieces, Decimal("500"))
        self.assertEqual(p.total_board_feet, Decimal("18000"))
        self.assertEqual(p.cost_per_board_foot, Decimal("227.99"))     # 4,103,730 / 18,000 = 227.985
        self.assertEqual(p.charges.count(), 10)
        self.assertEqual(p.items.count(), 2)

        self.big.refresh_from_db(); self.long.refresh_from_db()
        self.assertEqual(self.big.stock_qty, Decimal("360"))
        # 10 old pieces at 200 + 350 new at 227.99 -> weighted average
        self.assertEqual(self.big.cost_per_board_foot, Decimal("227.21"))
        self.assertEqual(self.long.cost_per_board_foot, Decimal("227.99"))
        item = p.items.get(product=self.big)
        self.assertEqual((item.cost_before, item.cost_after), (Decimal("200.00"), Decimal("227.21")))

        m = StockMovement.objects.filter(purchase=p)
        self.assertEqual(m.count(), 2)
        self.assertTrue(all(x.reason == StockMovement.RECEIVED for x in m))
        self.assertEqual(m.get(product=self.big).delta, Decimal("350"))
        self.assertIn(p.number, m.first().note)

    def test_can_leave_costs_alone(self):
        self.record([(self.big, Decimal("10"))], update_costs=False)
        self.big.refresh_from_db()
        self.assertEqual(self.big.cost_per_board_foot, Decimal("200"))
        self.assertEqual(self.big.stock_qty, Decimal("20"))

    def test_new_sales_pick_up_the_trip_cost(self):
        self.record([(self.long, Decimal("100"))])
        self.client.force_login(self.user)
        self.client.post(reverse("sale_create"), {"product_id": [self.long.pk], "qty": ["1"]})
        # 36 bd ft x (4,103,730 / 3,600 = 1,139.93)
        self.assertEqual(SaleItem.objects.get().unit_cost, Decimal("41037.48"))


class PurchasePageTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("yardstaff", password="pw12345!")
        self.timber = Product.objects.create(
            type=Product.TIMBER, name="Mahogany", species="Mahogany", width=Decimal("12"),
            thickness=Decimal("4"), length=Decimal("9"), rate_per_board_foot=Decimal("290"))
        self.door = Product.objects.create(type=Product.DOOR, name="Panel door", price=Decimal("35000"),
                                           door_height=2032, door_width=813)

    def post(self, **over):
        data = {"date": "2026-10-20", "reference": "Kampala", "exchange_rate": "130",
                "charge_desc": ["Timber", "Clearing"], "charge_currency": ["USD", "KES"],
                "charge_amount": ["1,000", "20000"], "item_product": [str(self.timber.pk)],
                "item_qty": ["10"], "update_costs": "on"}
        data.update(over)
        return self.client.post(reverse("purchase_create"), data)

    def test_requires_login(self):
        for name in ("purchase_list", "purchase_create"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 302)

    def test_pages_load(self):
        self.client.force_login(self.user)
        self.assertContains(self.client.get(reverse("purchase_list")), "No purchases recorded yet")
        r = self.client.get(reverse("purchase_create"))
        self.assertContains(r, f'value="{self.timber.pk}"')
        self.assertNotContains(r, f'value="{self.door.pk}"')             # timber only
        self.assertContains(self.client.get(reverse("product_list")), reverse("purchase_list"))

    def test_records_trip_and_shows_it(self):
        self.client.force_login(self.user)
        r = self.post()
        p = Purchase.objects.get()
        self.assertRedirects(r, reverse("purchase_detail", args=[p.pk]))
        self.assertEqual(p.total_cost, Decimal("150000.00"))              # 1,000 x 130 + 20,000
        self.assertEqual(p.cost_per_board_foot, Decimal("416.67"))        # / 360 bd ft
        self.timber.refresh_from_db()
        self.assertEqual(self.timber.stock_qty, Decimal("10"))
        self.assertEqual(self.timber.cost_per_board_foot, Decimal("416.67"))
        r = self.client.get(reverse("purchase_detail", args=[p.pk]))
        self.assertContains(r, "Clearing")
        self.assertContains(self.client.get(reverse("purchase_list")), p.number)

    def test_bad_input_saves_nothing_and_keeps_rows(self):
        self.client.force_login(self.user)
        cases = [
            {"item_product": [""], "item_qty": [""]},                           # nothing arrived
            {"charge_desc": [""], "charge_currency": ["KES"], "charge_amount": [""]},  # nothing paid
            {"charge_amount": ["abc", "20000"]},
            {"charge_desc": ["", "Clearing"]},                                  # amount without a name
            {"item_product": [str(self.door.pk)]},                              # not timber
            {"item_qty": ["0"]},
            {"exchange_rate": "0"},
            {"date": "someday"},
        ]
        for over in cases:
            r = self.post(**over)
            self.assertEqual(r.status_code, 200, over)
            self.assertFalse(Purchase.objects.exists(), over)
        self.timber.refresh_from_db()
        self.assertEqual(self.timber.stock_qty, Decimal("0"))
        self.assertContains(r, 'value="Clearing"')                              # rows kept



class AnalyticsTakeawayTests(AnalyticsFixtures, TestCase):
    START, END = date(2026, 9, 1), date(2026, 9, 30)

    def item(self, d, product=None, qty=1, amount=0, unit_cost=None, source=None, desc=""):
        AnalyticsFixtures.n += 1
        s = Sale.objects.create(number=f"K-{AnalyticsFixtures.n}", date=at(d))
        SaleItem.objects.create(sale=s, product=product, source_product=source, qty=Decimal(qty),
                                rate=Decimal(amount) / Decimal(qty), custom_description=desc,
                                unit_cost=Decimal(unit_cost) if unit_cost is not None else None)
        s.recalculate_total()

    def costed(self, name, cost_bf, **kw):
        p = self.product(name, **kw)
        p.cost_per_board_foot = Decimal(cost_bf)
        p.save()
        return p

    def texts(self, today=TODAY):
        prof = analytics.profit(self.START, self.END)
        slow = analytics.slow_movers(today)
        out = analytics.takeaways(prof, slow, analytics.stock_value(), analytics.outstanding(today))
        return [(t["tone"], t["text"]) for t in out]

    def test_recut_losses_and_loss_making_sizes_come_first(self):
        big = self.costed("Big", 100, stock=0)          # 900 per piece
        src = self.costed("Src", 100, stock=0)
        self.item(date(2026, 9, 3), big, qty=10, amount=12000, unit_cost=900)    # +3,000
        for _ in range(3):                                                        # 3 x -400
            self.item(date(2026, 9, 4), None, amount=500, unit_cost=900, source=src,
                      desc="Src 4x2x9 (recut from 6x2x9, cracked)")
        t = self.texts()
        self.assertEqual(t[0][0], "bad")
        self.assertIn("Recuts lost KSh 1,200, wiping out 40% of the profit on full pieces", t[0][1])
        self.assertTrue(any("sold at a loss overall: Src 6x2x9 — mostly as recuts" in x for _, x in t))
        self.assertTrue(any(tone == "good" and "Big 6x2x9 made the most profit: KSh 3,000 (" in x
                            for tone, x in t))

    def test_top_revenue_with_thin_margin_is_flagged(self):
        a = self.costed("A", 100, stock=0)
        b = self.costed("B", 100, stock=0)
        self.item(date(2026, 9, 3), a, amount=10000, unit_cost=9500)              # big, thin
        self.item(date(2026, 9, 3), b, amount=3000, unit_cost=1000)               # small, fat
        t = dict((x, tone) for tone, x in self.texts())
        warn = [x for x in t if "brings in the most money" in x]
        self.assertEqual(len(warn), 1)
        self.assertIn("A 6x2x9 brings in the most money (KSh 10,000) but keeps only 5.0%", warn[0])

    def test_idle_stock_missing_costs_and_estimates(self):
        idle = self.costed("Idle", 100, stock=20)                                  # 20 x 900
        self.product("NoCost", stock=3)
        self.item(TODAY - timedelta(days=70), idle, amount=1000)                  # no frozen cost
        self.START = TODAY - timedelta(days=90)
        self.END = TODAY
        t = self.texts()
        # 20 x 900 at cost, plus 3 never-sold pieces with no cost at selling price (3 x 900)
        self.assertTrue(any("KSh 20,700 of stock hasn't sold in 60+ days, mostly Idle 6x2x9 (20 pieces)"
                            in x for _, x in t))
        self.assertTrue(any("1 item has no cost recorded" in x for _, x in t))
        self.assertTrue(any("1 sale line is from before costs were tracked; its profit" in x for _, x in t))

    def test_weekly_series_and_slow_stock_at_cost(self):
        a = self.costed("A", 100, stock=4)
        self.item(date(2026, 9, 2), a, amount=1000, unit_cost=600)
        self.item(date(2026, 9, 6), a, amount=1000, unit_cost=600)                # same week
        weeks = {w["period"]: w for w in analytics.profit(self.START, self.END)["weeks"]}
        self.assertEqual(weeks[date(2026, 8, 31)]["profit"], Decimal("800.00"))
        self.assertFalse(weeks[date(2026, 9, 7)]["has_cost"])
        slow = {r["product"]: r for r in analytics.slow_movers(TODAY)}
        self.assertEqual(slow[a]["cost_value"], Decimal("3600"))                   # 4 x 900
        self.assertEqual(slow[a]["value"], Decimal("3600"))                        # rate 100 too



# --- Navigation and home ------------------------------------------------------------

class NavigationTests(TestCase):
    def setUp(self):
        User.objects.create_user("yardstaff", password="pw12345!")
        self.client.login(username="yardstaff", password="pw12345!")

    def sections(self, url):
        r = self.client.get(url)
        self.assertEqual(r.status_code, 200, url)
        from inventory.templatetags.nav import nav_sections
        return {s["key"]: s for s in nav_sections({"request": r.wsgi_request})}

    def test_four_sections_light_up_with_their_pages(self):
        cases = {
            reverse("dashboard"): ("home", None),
            reverse("sale_create"): ("sell", "Record sale"),
            reverse("sale_list"): ("sell", "Sales"),
            reverse("order_list"): ("sell", "Custom orders"),
            reverse("product_list"): ("stock", "Stock"),
            reverse("door_list"): ("stock", "Doors"),
            reverse("purchase_list"): ("stock", "Purchases"),
            reverse("costs"): ("stock", "Costs"),
            reverse("analytics"): ("reports", "Analytics"),
            reverse("reports"): ("reports", "Monthly books"),
        }
        for url, (section, sub) in cases.items():
            s = self.sections(url)
            self.assertEqual([k for k, v in s.items() if v["on"]], [section], url)
            if sub:
                self.assertEqual([i["label"] for i in s[section]["subs"] if i["on"]], [sub], url)

    def test_tabs_sub_tabs_and_log_out_render(self):
        html = self.client.get(reverse("door_list")).content.decode()
        for label in (">Home<", ">Sell<", ">Stock<", ">Reports<", ">Purchases<", ">Costs<"):
            self.assertIn(label, html)
        self.assertNotIn(">Custom orders<", html)                     # other sections' tabs hidden
        self.assertIn(f'action="{reverse("logout")}"', html)
        self.assertNotIn("navtoggle", html)                           # no hamburger any more

    def test_log_out_works(self):
        r = self.client.post(reverse("logout"))
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 302)


class HomeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("yardstaff", password="pw12345!", first_name="wanjiru")
        self.client.force_login(self.user)

    def timber(self, name, stock, threshold=10):
        return Product.objects.create(type=Product.TIMBER, name=name, species=name, width=Decimal("6"),
                                      thickness=Decimal("2"), length=Decimal("9"),
                                      rate_per_board_foot=Decimal("100"), stock_qty=Decimal(stock),
                                      low_stock_threshold=Decimal(threshold))

    def sell(self, product, days_ago=1, qty=1):
        s = Sale.objects.create(number=f"H-{product.pk}-{days_ago}",
                                date=timezone.now() - timedelta(days=days_ago))
        SaleItem.objects.create(sale=s, product=product, qty=Decimal(qty), rate=Decimal("900"))
        s.recalculate_total()
        Payment.objects.create(sale=s, amount=s.total)
        StockMovement.objects.create(product=product, delta=-Decimal(qty), resulting_qty=product.stock_qty,
                                     reason=StockMovement.SALE, sale=s)

    def test_primary_action_and_greeting(self):
        r = self.client.get(reverse("dashboard"))
        self.assertContains(r, "Record a sale")
        self.assertContains(r, f'href="{reverse("sale_create")}" class="primary"')
        self.assertContains(r, "Wanjiru")
        self.assertContains(r, "Nothing needs attention right now.")

    def test_only_relevant_low_stock_is_flagged(self):
        never = self.timber("Never", 0)          # empty size nobody buys: not news
        selling = self.timber("Selling", 3)      # low and selling
        gone = self.timber("Gone", 0)            # sold out recently
        self.timber("Plenty", 50)
        self.sell(selling, days_ago=2)
        self.sell(gone, days_ago=5)
        texts = [a["text"] for a in self.client.get(reverse("dashboard")).context["attention"]]
        self.assertIn("Gone 6x2x9: out of stock", texts)
        self.assertIn("Selling 6x2x9: 3 left", texts)                # 90 days at this pace: no countdown
        self.assertFalse(any("Never" in t or "Plenty" in t for t in texts), texts)

    def test_countdown_shown_when_running_out_soon(self):
        fast = self.timber("Fast", 4)
        self.sell(fast, days_ago=1, qty=30)                          # 1 a day: 4 days left
        texts = [a["text"] for a in self.client.get(reverse("dashboard")).context["attention"]]
        self.assertIn("Fast 6x2x9: 4 left — about 4 days at the current pace", texts)

    def test_orders_needing_action_and_money_owed(self):
        from .models import CustomOrder
        today = timezone.localdate()
        CustomOrder.objects.create(number="O-1", customer_name="Ann", quoted_price=1000,
                                   status=CustomOrder.READY)
        CustomOrder.objects.create(number="O-2", customer_name="Ben", quoted_price=1000,
                                   status=CustomOrder.IN_PROGRESS, target_date=today - timedelta(days=1))
        CustomOrder.objects.create(number="O-3", customer_name="Cy", quoted_price=1000,
                                   status=CustomOrder.IN_PROGRESS, target_date=today + timedelta(days=20))
        Sale.objects.create(number="OWE-1", total=Decimal("2500"))
        texts = [a["text"] for a in self.client.get(reverse("dashboard")).context["attention"]]
        self.assertIn("O-1 for Ann is ready — call them to collect", texts)
        self.assertTrue(any(t.startswith("O-2 for Ben was due") for t in texts), texts)
        self.assertFalse(any("O-3" in t for t in texts))
        self.assertIn("Customers owe 2,500 KSh across 1 sale", texts)
