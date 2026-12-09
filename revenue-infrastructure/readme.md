# Revenue Infrastructure

Reference billing engine for issue #20. Python 3.8+, standard library only, no network calls.

Money is stored as integer cents everywhere, so totals never drift from float rounding.

## What is in `revenue.py`

**Subscriptions**
- Plans: Free, Pro (individual), Lab, Institution. Each has a per-seat monthly price, annual discount, included compute units, feature flags and trial length.
- Monthly and annual cycles, seat changes, cancel.
- Discounts are applied in a fixed order: seat volume tier, then consortium, then coupon.
- Coupons support percent or fixed amount, expiry, redemption limit and plan restriction.

**AI compute billing**
- Per-kind rates (inference, summarization, peer review, reproducibility runs, GPU hours, quantum runs).
- Usage draws from the plan allowance first, then prepaid top-up credits, then overage.
- `meter()` returns a live view for dashboards. Optional hard cap rejects jobs that would go over.
- `close_period()` adds the overage line to the invoice, keeps unused credits and resets usage.

**Payments**
- `PaymentProvider` interface. Stripe or PayPal adapters only need a `charge()` method.
- `InvoiceProvider` covers institutional PO invoicing.
- `collect()` charges once per invoice with an idempotency key; zero invoices skip the provider.
- `verify_webhook()` checks HMAC-SHA256 webhook signatures.

**Analytics licensing**
- Licenses per licensee with tier, expiry and scopes.
- `aggregate()` groups public project metadata by topic or method. Private projects are dropped and any group smaller than `min_cohort` is suppressed.

## Tests

```
cd revenue-infrastructure
python3 -m unittest -v
```
