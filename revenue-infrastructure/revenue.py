"""Revenue infrastructure for SCIBASE (issue #20).

Pure Python, standard library only. Money is always integer cents so totals
never drift. Payment providers (Stripe, PayPal, invoicing) sit behind a small
interface so the billing logic can be tested without network access.

Three revenue streams:
  1. Tiered subscription billing (plans, monthly/annual cycles, trials,
     coupons, seat volume discounts, consortium pricing).
  2. AI compute billing (metered usage, quotas bundled with plans, prepaid
     top-ups, overage).
  3. Analytics licensing (aggregated, anonymized metadata only, with a
     minimum cohort size so no single project can be singled out).
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Dict, Iterable, List, Optional, Protocol


class BillingError(ValueError):
    pass


# ---------------------------------------------------------------------------
# Plans and pricing
# ---------------------------------------------------------------------------

MONTHLY = "monthly"
ANNUAL = "annual"


@dataclass(frozen=True)
class Plan:
    code: str
    name: str
    audience: str  # individual | lab | institution
    monthly_cents: int  # price per seat per month
    annual_discount_pct: int = 0  # discount when billed annually
    included_compute_units: int = 0  # per seat per month
    features: frozenset = frozenset()
    trial_days: int = 0

    def seat_price(self, cycle: str) -> int:
        if cycle == MONTHLY:
            return self.monthly_cents
        if cycle == ANNUAL:
            gross = self.monthly_cents * 12
            return gross - (gross * self.annual_discount_pct) // 100
        raise BillingError(f"unknown billing cycle: {cycle}")


DEFAULT_PLANS: Dict[str, Plan] = {
    "free": Plan("free", "Free", "individual", 0, features=frozenset({"public_projects"})),
    "pro": Plan(
        "pro", "Pro", "individual", 1500, annual_discount_pct=20,
        included_compute_units=500, trial_days=14,
        features=frozenset({"public_projects", "private_projects", "analytics", "extra_ai_tokens"}),
    ),
    "lab": Plan(
        "lab", "Lab", "lab", 4000, annual_discount_pct=20,
        included_compute_units=1500, trial_days=30,
        features=frozenset({"public_projects", "private_projects", "analytics",
                            "shared_workspaces", "group_permissions", "priority_support"}),
    ),
    "institution": Plan(
        "institution", "Institution", "institution", 3000, annual_discount_pct=25,
        included_compute_units=2000,
        features=frozenset({"public_projects", "private_projects", "analytics",
                            "shared_workspaces", "group_permissions", "priority_support",
                            "admin_dashboard", "sso", "custom_integrations", "sla"}),
    ),
}

# (minimum seats, percent off). Applied to the highest tier reached.
DEFAULT_VOLUME_TIERS = ((1, 0), (10, 5), (50, 10), (200, 15), (1000, 20))


def volume_discount_pct(seats: int, tiers=DEFAULT_VOLUME_TIERS) -> int:
    pct = 0
    for min_seats, off in tiers:
        if seats >= min_seats:
            pct = off
    return pct


@dataclass(frozen=True)
class Coupon:
    code: str
    percent_off: int = 0
    amount_off_cents: int = 0
    expires: Optional[date] = None
    max_redemptions: Optional[int] = None
    plans: Optional[frozenset] = None  # None means any plan

    def validate(self, plan_code: str, today: date, redemptions: int) -> None:
        if not (0 <= self.percent_off <= 100) or self.amount_off_cents < 0:
            raise BillingError(f"coupon {self.code} is malformed")
        if self.expires and today > self.expires:
            raise BillingError(f"coupon {self.code} expired")
        if self.max_redemptions is not None and redemptions >= self.max_redemptions:
            raise BillingError(f"coupon {self.code} fully redeemed")
        if self.plans is not None and plan_code not in self.plans:
            raise BillingError(f"coupon {self.code} not valid for plan {plan_code}")

    def apply(self, cents: int) -> int:
        cents -= (cents * self.percent_off) // 100
        return max(0, cents - self.amount_off_cents)


@dataclass(frozen=True)
class Consortium:
    """A group of institutions that negotiated a shared discount."""
    code: str
    members: frozenset  # account ids
    percent_off: int


# ---------------------------------------------------------------------------
# Subscriptions and invoices
# ---------------------------------------------------------------------------

@dataclass
class LineItem:
    description: str
    amount_cents: int


@dataclass
class Invoice:
    account_id: str
    period_start: date
    period_end: date
    lines: List[LineItem] = field(default_factory=list)
    status: str = "open"  # open | paid | void
    payment_ref: Optional[str] = None

    @property
    def total_cents(self) -> int:
        return max(0, sum(line.amount_cents for line in self.lines))


@dataclass
class Subscription:
    account_id: str
    plan: Plan
    cycle: str
    seats: int
    start: date
    trial_end: Optional[date] = None
    coupon: Optional[Coupon] = None
    consortium: Optional[Consortium] = None
    status: str = "active"  # trialing | active | canceled

    def period_end(self, period_start: date) -> date:
        if self.cycle == MONTHLY:
            return add_months(period_start, 1)
        return add_months(period_start, 12)


def add_months(d: date, months: int) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    year, month = d.year + y, m + 1
    # clamp day (e.g. Jan 31 + 1 month -> Feb 28/29)
    for day in (d.day, 30, 29, 28):
        try:
            return date(year, month, day)
        except ValueError:
            continue
    raise BillingError("unreachable date")


class SubscriptionBook:
    def __init__(self, plans: Optional[Dict[str, Plan]] = None, volume_tiers=DEFAULT_VOLUME_TIERS):
        self.plans = dict(plans or DEFAULT_PLANS)
        self.volume_tiers = volume_tiers
        self.subscriptions: Dict[str, Subscription] = {}
        self.coupon_redemptions: Dict[str, int] = {}

    def subscribe(self, account_id: str, plan_code: str, cycle: str = MONTHLY, seats: int = 1,
                  start: Optional[date] = None, coupon: Optional[Coupon] = None,
                  consortium: Optional[Consortium] = None, with_trial: bool = True) -> Subscription:
        if plan_code not in self.plans:
            raise BillingError(f"unknown plan: {plan_code}")
        if seats < 1:
            raise BillingError("seats must be >= 1")
        if cycle not in (MONTHLY, ANNUAL):
            raise BillingError(f"unknown billing cycle: {cycle}")
        plan = self.plans[plan_code]
        start = start or date.today()
        if coupon:
            coupon.validate(plan_code, start, self.coupon_redemptions.get(coupon.code, 0))
            self.coupon_redemptions[coupon.code] = self.coupon_redemptions.get(coupon.code, 0) + 1
        if consortium and account_id not in consortium.members:
            raise BillingError(f"{account_id} is not a member of consortium {consortium.code}")
        trial_end = start + timedelta(days=plan.trial_days) if with_trial and plan.trial_days else None
        sub = Subscription(account_id, plan, cycle, seats, start, trial_end, coupon, consortium,
                           "trialing" if trial_end else "active")
        self.subscriptions[account_id] = sub
        return sub

    def cancel(self, account_id: str) -> None:
        self.subscriptions[account_id].status = "canceled"

    def change_seats(self, account_id: str, seats: int) -> None:
        if seats < 1:
            raise BillingError("seats must be >= 1")
        self.subscriptions[account_id].seats = seats

    def invoice(self, account_id: str, period_start: date) -> Invoice:
        sub = self.subscriptions[account_id]
        end = sub.period_end(period_start)
        inv = Invoice(account_id, period_start, end)
        if sub.status == "canceled":
            return inv
        if sub.trial_end and period_start < sub.trial_end:
            inv.lines.append(LineItem(f"{sub.plan.name} trial", 0))
            return inv
        base = sub.plan.seat_price(sub.cycle) * sub.seats
        inv.lines.append(LineItem(f"{sub.plan.name} x{sub.seats} ({sub.cycle})", base))
        running = base
        vol = volume_discount_pct(sub.seats, self.volume_tiers)
        if vol:
            off = (running * vol) // 100
            inv.lines.append(LineItem(f"Volume discount {vol}%", -off))
            running -= off
        if sub.consortium:
            off = (running * sub.consortium.percent_off) // 100
            inv.lines.append(LineItem(f"Consortium {sub.consortium.code} {sub.consortium.percent_off}%", -off))
            running -= off
        if sub.coupon:
            off = running - sub.coupon.apply(running)
            if off:
                inv.lines.append(LineItem(f"Coupon {sub.coupon.code}", -off))
        return inv


# ---------------------------------------------------------------------------
# Compute metering
# ---------------------------------------------------------------------------

# Compute units consumed per unit of work, per job kind.
DEFAULT_RATES = {
    "inference": 1,          # per 1k tokens
    "summarization": 2,      # per document
    "peer_review": 25,       # per review
    "reproducibility": 40,   # per notebook run
    "training_gpu_hour": 300,
    "quantum_run": 1000,
}


@dataclass
class UsageEvent:
    account_id: str
    kind: str
    quantity: int
    units: int
    day: date


class ComputeMeter:
    """Tracks compute units per account per billing period.

    Order of consumption: plan allowance, then prepaid top-up credits, then
    overage billed at `overage_cents_per_unit`. A hard cap (if set) rejects
    jobs that would exceed it so labs never get a surprise bill.
    """

    def __init__(self, rates: Optional[Dict[str, int]] = None, overage_cents_per_unit: int = 2):
        self.rates = dict(rates or DEFAULT_RATES)
        self.overage_cents_per_unit = overage_cents_per_unit
        self.allowance: Dict[str, int] = {}
        self.credits: Dict[str, int] = {}
        self.hard_cap: Dict[str, Optional[int]] = {}
        self.events: List[UsageEvent] = []

    def set_allowance_from(self, sub: Subscription) -> None:
        self.allowance[sub.account_id] = sub.plan.included_compute_units * sub.seats

    def top_up(self, account_id: str, units: int) -> int:
        if units <= 0:
            raise BillingError("top-up must be positive")
        self.credits[account_id] = self.credits.get(account_id, 0) + units
        return self.credits[account_id]

    def set_hard_cap(self, account_id: str, units: Optional[int]) -> None:
        self.hard_cap[account_id] = units

    def used(self, account_id: str) -> int:
        return sum(e.units for e in self.events if e.account_id == account_id)

    def quote(self, kind: str, quantity: int) -> int:
        if kind not in self.rates:
            raise BillingError(f"unknown compute kind: {kind}")
        if quantity <= 0:
            raise BillingError("quantity must be positive")
        return self.rates[kind] * quantity

    def record(self, account_id: str, kind: str, quantity: int, day: Optional[date] = None) -> UsageEvent:
        units = self.quote(kind, quantity)
        cap = self.hard_cap.get(account_id)
        if cap is not None and self.used(account_id) + units > cap:
            raise BillingError(f"{account_id} would exceed hard cap of {cap} units")
        ev = UsageEvent(account_id, kind, quantity, units, day or date.today())
        self.events.append(ev)
        return ev

    def meter(self, account_id: str) -> Dict[str, int]:
        """Real-time usage meter for dashboards."""
        used = self.used(account_id)
        allowance = self.allowance.get(account_id, 0)
        credits = self.credits.get(account_id, 0)
        from_allowance = min(used, allowance)
        from_credits = min(used - from_allowance, credits)
        overage = used - from_allowance - from_credits
        return {
            "used": used,
            "allowance": allowance,
            "allowance_remaining": allowance - from_allowance,
            "credits_remaining": credits - from_credits,
            "overage_units": overage,
            "overage_cents": overage * self.overage_cents_per_unit,
        }

    def close_period(self, account_id: str, invoice: Invoice) -> Invoice:
        """Add overage to the invoice, burn used credits, reset usage."""
        m = self.meter(account_id)
        if m["overage_units"]:
            invoice.lines.append(LineItem(f"Compute overage {m['overage_units']} units", m["overage_cents"]))
        self.credits[account_id] = m["credits_remaining"]
        self.events = [e for e in self.events if e.account_id != account_id]
        return invoice


# ---------------------------------------------------------------------------
# Payments
# ---------------------------------------------------------------------------

class PaymentProvider(Protocol):
    name: str

    def charge(self, account_id: str, amount_cents: int, idempotency_key: str) -> str: ...


class InvoiceProvider:
    """Institutional invoicing: no card charge, the invoice is sent and paid by PO."""
    name = "invoice"

    def __init__(self):
        self.sent: List[str] = []

    def charge(self, account_id, amount_cents, idempotency_key):
        self.sent.append(idempotency_key)
        return f"po:{idempotency_key}"


def collect(invoice: Invoice, provider: PaymentProvider) -> Invoice:
    if invoice.status != "open":
        return invoice
    if invoice.total_cents == 0:
        invoice.status = "paid"
        return invoice
    key = f"{invoice.account_id}:{invoice.period_start.isoformat()}"
    invoice.payment_ref = provider.charge(invoice.account_id, invoice.total_cents, key)
    invoice.status = "paid"
    return invoice


def verify_webhook(secret: bytes, payload: bytes, signature_hex: str) -> bool:
    """HMAC-SHA256 check for provider webhooks (Stripe style signing)."""
    expected = hmac.new(secret, payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_hex)


# ---------------------------------------------------------------------------
# Analytics licensing
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ProjectRecord:
    project_id: str
    topic: str
    method: str
    citations: int
    dataset_reuse: int
    reproducibility_score: float  # 0..1
    private: bool = False


@dataclass(frozen=True)
class License:
    licensee: str
    tier: str  # dashboard | api | white_label
    expires: date
    scopes: frozenset


class AnalyticsLicensing:
    """Sells aggregated metadata, never private content.

    Private projects are excluded entirely. Any group smaller than
    `min_cohort` is suppressed so a single project can not be identified.
    """

    def __init__(self, min_cohort: int = 5):
        if min_cohort < 2:
            raise BillingError("min_cohort must be at least 2")
        self.min_cohort = min_cohort
        self.licenses: Dict[str, License] = {}

    def grant(self, lic: License) -> None:
        self.licenses[lic.licensee] = lic

    def check(self, licensee: str, scope: str, today: date) -> License:
        lic = self.licenses.get(licensee)
        if lic is None:
            raise BillingError(f"{licensee} has no license")
        if today > lic.expires:
            raise BillingError(f"license for {licensee} expired")
        if scope not in lic.scopes:
            raise BillingError(f"license for {licensee} does not cover {scope}")
        return lic

    def aggregate(self, licensee: str, records: Iterable[ProjectRecord], by: str,
                  today: Optional[date] = None) -> Dict[str, Dict[str, float]]:
        if by not in ("topic", "method"):
            raise BillingError("can only group by topic or method")
        self.check(licensee, f"trends:{by}", today or date.today())
        groups: Dict[str, List[ProjectRecord]] = {}
        for r in records:
            if r.private:
                continue
            groups.setdefault(getattr(r, by), []).append(r)
        out = {}
        for key, rows in sorted(groups.items()):
            if len(rows) < self.min_cohort:
                continue
            n = len(rows)
            out[key] = {
                "projects": n,
                "mean_citations": round(sum(r.citations for r in rows) / n, 2),
                "dataset_reuse": sum(r.dataset_reuse for r in rows),
                "mean_reproducibility": round(sum(r.reproducibility_score for r in rows) / n, 3),
            }
        return out
