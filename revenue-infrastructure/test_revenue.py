import hashlib
import hmac
import unittest
from datetime import date

from revenue import (
    ANNUAL, MONTHLY, AnalyticsLicensing, BillingError, ComputeMeter, Consortium, Coupon,
    InvoiceProvider, License, ProjectRecord, SubscriptionBook, add_months, collect,
    verify_webhook, volume_discount_pct,
)

D = date(2026, 1, 1)


class FakeCard:
    name = "fake"

    def __init__(self):
        self.charges = []

    def charge(self, account_id, amount_cents, idempotency_key):
        self.charges.append((account_id, amount_cents, idempotency_key))
        return f"ch_{len(self.charges)}"


class SubscriptionTests(unittest.TestCase):
    def setUp(self):
        self.book = SubscriptionBook()

    def test_monthly_pro_after_trial(self):
        self.book.subscribe("alice", "pro", start=D)
        trial = self.book.invoice("alice", D)
        self.assertEqual(trial.total_cents, 0)
        paid = self.book.invoice("alice", date(2026, 2, 1))
        self.assertEqual(paid.total_cents, 1500)

    def test_annual_discount(self):
        self.book.subscribe("bob", "pro", cycle=ANNUAL, start=D, with_trial=False)
        inv = self.book.invoice("bob", D)
        self.assertEqual(inv.total_cents, 1500 * 12 * 80 // 100)
        self.assertEqual(inv.period_end, date(2027, 1, 1))

    def test_volume_discount_tiers(self):
        self.assertEqual(volume_discount_pct(1), 0)
        self.assertEqual(volume_discount_pct(10), 5)
        self.assertEqual(volume_discount_pct(199), 10)
        self.assertEqual(volume_discount_pct(5000), 20)
        self.book.subscribe("uni", "institution", seats=50, start=D)
        inv = self.book.invoice("uni", D)
        self.assertEqual(inv.total_cents, 3000 * 50 * 90 // 100)

    def test_consortium_and_coupon_stack_in_order(self):
        cons = Consortium("EU-OPEN", frozenset({"lab1"}), 10)
        coupon = Coupon("WELCOME", amount_off_cents=1000)
        self.book.subscribe("lab1", "lab", seats=2, start=D, consortium=cons, coupon=coupon,
                            with_trial=False)
        inv = self.book.invoice("lab1", D)
        # 8000 -> 10% consortium -> 7200 -> minus $10 -> 6200
        self.assertEqual(inv.total_cents, 6200)

    def test_consortium_membership_enforced(self):
        cons = Consortium("EU-OPEN", frozenset({"lab1"}), 10)
        with self.assertRaises(BillingError):
            self.book.subscribe("other", "lab", consortium=cons, start=D)

    def test_coupon_rules(self):
        expired = Coupon("OLD", percent_off=50, expires=date(2025, 1, 1))
        with self.assertRaises(BillingError):
            self.book.subscribe("a", "pro", coupon=expired, start=D)
        once = Coupon("ONCE", percent_off=50, max_redemptions=1)
        self.book.subscribe("a", "pro", coupon=once, start=D)
        with self.assertRaises(BillingError):
            self.book.subscribe("b", "pro", coupon=once, start=D)
        lab_only = Coupon("LAB", percent_off=10, plans=frozenset({"lab"}))
        with self.assertRaises(BillingError):
            self.book.subscribe("c", "pro", coupon=lab_only, start=D)

    def test_coupon_never_goes_negative(self):
        self.assertEqual(Coupon("BIG", amount_off_cents=10**6).apply(500), 0)

    def test_canceled_subscription_bills_nothing(self):
        self.book.subscribe("x", "pro", start=D, with_trial=False)
        self.book.cancel("x")
        self.assertEqual(self.book.invoice("x", D).total_cents, 0)

    def test_bad_inputs(self):
        with self.assertRaises(BillingError):
            self.book.subscribe("x", "nope")
        with self.assertRaises(BillingError):
            self.book.subscribe("x", "pro", seats=0)
        with self.assertRaises(BillingError):
            self.book.subscribe("x", "pro", cycle="weekly")

    def test_add_months_clamps_day(self):
        self.assertEqual(add_months(date(2026, 1, 31), 1), date(2026, 2, 28))
        self.assertEqual(add_months(date(2028, 1, 31), 1), date(2028, 2, 29))
        self.assertEqual(add_months(date(2026, 12, 15), 1), date(2027, 1, 15))


class ComputeTests(unittest.TestCase):
    def setUp(self):
        self.book = SubscriptionBook()
        self.meter = ComputeMeter()
        sub = self.book.subscribe("lab", "lab", seats=1, start=D, with_trial=False)
        self.meter.set_allowance_from(sub)  # 1500 units

    def test_allowance_then_credits_then_overage(self):
        self.meter.record("lab", "reproducibility", 30)  # 1200 units
        m = self.meter.meter("lab")
        self.assertEqual((m["used"], m["allowance_remaining"], m["overage_units"]), (1200, 300, 0))
        self.meter.top_up("lab", 200)
        self.meter.record("lab", "training_gpu_hour", 2)  # +600 -> 1800
        m = self.meter.meter("lab")
        self.assertEqual(m["allowance_remaining"], 0)
        self.assertEqual(m["credits_remaining"], 0)
        self.assertEqual(m["overage_units"], 100)
        self.assertEqual(m["overage_cents"], 200)

    def test_close_period_adds_overage_and_resets(self):
        self.meter.top_up("lab", 1000)
        self.meter.record("lab", "quantum_run", 2)  # 2000 units: 1500 allowance + 500 credits
        inv = self.book.invoice("lab", D)
        self.meter.close_period("lab", inv)
        self.assertEqual(inv.total_cents, 4000)  # no overage line
        self.assertEqual(self.meter.credits["lab"], 500)
        self.assertEqual(self.meter.used("lab"), 0)

        self.meter.record("lab", "quantum_run", 3)  # 3000: 1500 + 500 credits + 1000 over
        inv2 = self.book.invoice("lab", date(2026, 2, 1))
        self.meter.close_period("lab", inv2)
        self.assertEqual(inv2.total_cents, 4000 + 1000 * 2)

    def test_hard_cap(self):
        self.meter.set_hard_cap("lab", 100)
        self.meter.record("lab", "peer_review", 4)
        with self.assertRaises(BillingError):
            self.meter.record("lab", "peer_review", 1)

    def test_bad_usage(self):
        with self.assertRaises(BillingError):
            self.meter.record("lab", "mining", 1)
        with self.assertRaises(BillingError):
            self.meter.record("lab", "inference", 0)
        with self.assertRaises(BillingError):
            self.meter.top_up("lab", -5)


class PaymentTests(unittest.TestCase):
    def test_collect_charges_once_with_idempotency_key(self):
        book = SubscriptionBook()
        book.subscribe("a", "pro", start=D, with_trial=False)
        inv = book.invoice("a", D)
        card = FakeCard()
        collect(inv, card)
        collect(inv, card)  # already paid, no second charge
        self.assertEqual(card.charges, [("a", 1500, "a:2026-01-01")])
        self.assertEqual(inv.status, "paid")
        self.assertEqual(inv.payment_ref, "ch_1")

    def test_zero_invoice_skips_provider(self):
        book = SubscriptionBook()
        book.subscribe("a", "free", start=D)
        inv = book.invoice("a", D)
        card = FakeCard()
        collect(inv, card)
        self.assertEqual(card.charges, [])
        self.assertEqual(inv.status, "paid")

    def test_institutional_invoice_provider(self):
        book = SubscriptionBook()
        book.subscribe("uni", "institution", seats=10, cycle=MONTHLY, start=D)
        inv = collect(book.invoice("uni", D), InvoiceProvider())
        self.assertTrue(inv.payment_ref.startswith("po:"))

    def test_webhook_signature(self):
        secret, body = b"whsec", b'{"type":"invoice.paid"}'
        sig = hmac.new(secret, body, hashlib.sha256).hexdigest()
        self.assertTrue(verify_webhook(secret, body, sig))
        self.assertFalse(verify_webhook(secret, body + b" ", sig))


class LicensingTests(unittest.TestCase):
    def records(self):
        rows = [ProjectRecord(f"g{i}", "genomics", "crispr", 10 + i, 1, 0.8) for i in range(5)]
        rows += [ProjectRecord(f"p{i}", "physics", "simulation", 3, 0, 0.5) for i in range(2)]
        rows += [ProjectRecord(f"s{i}", "genomics", "crispr", 999, 9, 1.0, private=True) for i in range(3)]
        return rows

    def test_aggregate_suppresses_small_cohorts_and_private(self):
        lic = AnalyticsLicensing(min_cohort=5)
        lic.grant(License("nih", "api", date(2027, 1, 1), frozenset({"trends:topic"})))
        out = lic.aggregate("nih", self.records(), "topic", today=D)
        self.assertEqual(list(out), ["genomics"])
        self.assertEqual(out["genomics"]["projects"], 5)
        self.assertEqual(out["genomics"]["mean_citations"], 12.0)
        self.assertEqual(out["genomics"]["dataset_reuse"], 5)

    def test_license_checks(self):
        lic = AnalyticsLicensing()
        with self.assertRaises(BillingError):
            lic.aggregate("nobody", [], "topic", today=D)
        lic.grant(License("eu", "dashboard", date(2025, 1, 1), frozenset({"trends:topic"})))
        with self.assertRaises(BillingError):
            lic.aggregate("eu", [], "topic", today=D)
        lic.grant(License("eu", "dashboard", date(2027, 1, 1), frozenset({"trends:topic"})))
        with self.assertRaises(BillingError):
            lic.aggregate("eu", [], "method", today=D)
        with self.assertRaises(BillingError):
            AnalyticsLicensing(min_cohort=1)


if __name__ == "__main__":
    unittest.main()
