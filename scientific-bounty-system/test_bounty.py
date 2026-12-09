import unittest
from datetime import date, datetime, timezone

from bounty import (
    AccessError, AuditLog, BountyError, Challenge, ChallengePortal, Criterion, Escrow, EscrowError,
    FeedbackThread, FixedClock, IPTerms, Milestone, PhaseError, Recipient, ReviewBoard,
    SubmissionEngine, Team, ValidationError, deliverable_checklist, split_cents,
)

START = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)


def base_kwargs(**over):
    kw = dict(
        id="c1", sponsor="acme", title="Better enzyme", problem="Raise turnover 2x",
        context="PET hydrolase at 60C", deliverables=["protocol", "data"],
        rubric=[Criterion("efficacy", 0.6), Criterion("cost", 0.4)],
        milestones=[Milestone("proposal", date(2026, 2, 1), 10_000, "proposal"),
                    Milestone("prototype", date(2026, 4, 1), 30_000, "prototype"),
                    Milestone("final", date(2026, 6, 1), 50_000, "final")],
        prize_cents=100_000, honorable_mention_cents=10_000,
    )
    kw.update(over)
    return kw


def solo(team_id="t1", anonymous=False, members=("ann", "ben")):
    return Team(team_id, f"Team {team_id}", members, institution="MIT", anonymous=anonymous)


class Fixture(unittest.TestCase):
    def setUp(self):
        self.clock = FixedClock(START)
        self.portal = ChallengePortal(self.clock)
        self.c = self.portal.post(Challenge(**base_kwargs()))
        self.engine = SubmissionEngine(self.portal, self.clock)


class PortalTests(Fixture):
    def test_post_and_schedule(self):
        self.assertEqual(self.c.created_at, START)
        self.assertEqual(self.c.payout_schedule()[0], ("proposal", date(2026, 2, 1), 10_000))

    def test_rubric_weights_must_sum_to_one(self):
        with self.assertRaises(ValidationError):
            self.portal.post(Challenge(**base_kwargs(id="c2", rubric=[Criterion("a", 0.5), Criterion("b", 0.4)])))

    def test_schedule_must_equal_prize(self):
        with self.assertRaises(ValidationError):
            self.portal.post(Challenge(**base_kwargs(id="c2", prize_cents=99_999)))

    def test_deadlines_increasing_and_future(self):
        ms = [Milestone("a", date(2026, 3, 1), 45_000), Milestone("b", date(2026, 2, 1), 45_000)]
        with self.assertRaises(ValidationError):
            self.portal.post(Challenge(**base_kwargs(id="c2", milestones=ms)))
        past = [Milestone("a", date(2025, 12, 1), 90_000)]
        with self.assertRaises(ValidationError):
            self.portal.post(Challenge(**base_kwargs(id="c3", milestones=past)))

    def test_misc_validation(self):
        bad = [dict(title=" "), dict(deliverables=[]), dict(deliverables=["x", "x"]),
               dict(visibility="secret"), dict(prize_cents=100_000.0), dict(ip=IPTerms("open")),
               dict(ip=IPTerms("weird"))]
        for i, over in enumerate(bad):
            with self.assertRaises(ValidationError, msg=str(over)):
                self.portal.post(Challenge(**base_kwargs(id=f"bad{i}", **over)))
        with self.assertRaises(ValidationError):
            self.portal.post(Challenge(**base_kwargs()))  # duplicate id

    def test_templates(self):
        for v in ("biotech", "materials", "climate", "ml", "chemistry"):
            kw = base_kwargs(id=f"t-{v}")
            del kw["deliverables"], kw["rubric"]
            c = self.portal.from_template(v, **kw)
            self.assertAlmostEqual(sum(cr.weight for cr in c.rubric), 1.0)
            self.assertEqual(c.vertical, v)
        with self.assertRaises(ValidationError):
            self.portal.from_template("astrology", **base_kwargs(id="x"))

    def test_private_listing(self):
        self.portal.post(Challenge(**base_kwargs(id="p1", visibility="private")))
        self.assertEqual(self.portal.listing("someone"), ["c1"])
        self.assertEqual(self.portal.listing("acme"), ["c1", "p1"])
        self.assertEqual(self.portal.listing("bob", invited=("bob",)), ["c1", "p1"])


class SubmissionTests(Fixture):
    def test_project_space_is_private_and_versioned(self):
        sp = self.engine.register("c1", solo())
        v1 = sp.upload("ann", "protocol", b"v1")
        v2 = sp.upload("ben", "protocol", b"v2")
        self.assertEqual((v1.version, v2.version), (1, 2))
        self.assertNotEqual(v1.sha256, v2.sha256)
        self.assertEqual(sp.read("ann", "protocol", 1), b"v1")
        self.assertEqual(sp.read("ann", "protocol"), b"v2")
        with self.assertRaises(AccessError):
            sp.read("mallory", "protocol")
        with self.assertRaises(AccessError):
            sp.upload("mallory", "data", b"x")

    def test_audit_chain_and_tamper_detection(self):
        sp = self.engine.register("c1", solo())
        sp.upload("ann", "protocol", b"a")
        self.clock.advance(hours=1)
        sp.upload("ann", "data", b"b")
        entries = sp.log.entries
        self.assertEqual(entries[0].prev_hash, AuditLog.GENESIS)
        self.assertEqual(entries[2].prev_hash, entries[1].hash)
        self.assertTrue(sp.log.verify())
        forged = entries[1].__class__(**{**entries[1].__dict__, "detail": "forged"})
        sp.log._entries[1] = forged
        self.assertFalse(sp.log.verify())

    def test_manifest_flags_missing_deliverables(self):
        sp = self.engine.register("c1", solo())
        sp.upload("ann", "protocol", b"a")
        sub = self.engine.submit("c1", "t1", "ann")
        self.assertFalse(sub.complete)
        self.assertEqual(sub.missing, ["data"])
        self.assertEqual(deliverable_checklist(self.c, sub), [("protocol", True), ("data", False)])
        sp.upload("ann", "data", b"d")
        sub = self.engine.submit("c1", "t1", "ann")
        self.assertTrue(sub.complete)
        self.assertEqual(sub.manifest["data"], sp.latest()["data"].sha256)

    def test_phase_advancement_requires_qualification(self):
        sp = self.engine.register("c1", solo())
        with self.assertRaises(PhaseError):
            self.engine.qualify("acme", "c1", "t1", True)  # nothing submitted
        sp.upload("ann", "protocol", b"a")
        self.engine.submit("c1", "t1", "ann")
        with self.assertRaises(PhaseError):
            self.engine.advance("c1", "t1")
        with self.assertRaises(AccessError):
            self.engine.qualify("ann", "c1", "t1", True)
        self.engine.qualify("acme", "c1", "t1", False)
        with self.assertRaises(PhaseError):
            self.engine.advance("c1", "t1")
        self.engine.qualify("acme", "c1", "t1", True)
        self.assertEqual(self.engine.advance("c1", "t1"), "prototype")
        self.assertEqual(self.engine.current_phase("c1", "t1"), "prototype")
        with self.assertRaises(PhaseError):
            self.engine.advance("c1", "t1")  # not yet qualified in prototype

    def test_prequalification_and_nda(self):
        self.portal.post(Challenge(**base_kwargs(id="c2", prequalification=True, nda_required=True)))
        with self.assertRaises(AccessError):
            self.engine.register("c2", solo())
        self.engine.prequalify("acme", "c2", "t1")
        with self.assertRaises(AccessError):
            self.engine.register("c2", solo())
        self.engine.sign_nda("c2", "t1")
        self.engine.register("c2", solo())
        with self.assertRaises(AccessError):
            self.engine.prequalify("ann", "c2", "t9")

    def test_anonymous_dashboard_hides_identity(self):
        self.engine.register("c1", solo("t1", anonymous=True))
        self.engine.register("c1", solo("t2", members=("cy",)))
        rows = self.engine.sponsor_dashboard("acme", "c1")
        anon, named = rows
        self.assertTrue(anon["team"].startswith("Team-"))
        self.assertNotIn("members", anon)
        self.assertNotIn("institution", anon)
        self.assertEqual(named["team"], "Team t2")
        self.assertEqual(named["members"], ["cy"])
        self.assertEqual(anon["missing"], ["protocol", "data"])
        self.assertTrue(anon["audit_ok"])
        with self.assertRaises(AccessError):
            self.engine.sponsor_dashboard("ann", "c1")

    def test_duplicate_registration(self):
        self.engine.register("c1", solo())
        with self.assertRaises(ValidationError):
            self.engine.register("c1", solo())
        with self.assertRaises(BountyError):
            self.engine.space("c1", "nobody")


class ReviewTests(Fixture):
    def setUp(self):
        super().setUp()
        self.board = ReviewBoard(self.c, disagreement_threshold=3.0)
        for r in ("r1", "r2"):
            self.board.add_reviewer(r)

    def test_weighted_and_aggregate(self):
        self.assertEqual(self.board.score("r1", "t1", {"efficacy": 10, "cost": 5}), 8.0)
        self.board.score("r2", "t1", {"efficacy": 6, "cost": 6})
        agg = self.board.aggregate("t1")
        self.assertEqual(agg["mean"], 7.0)
        self.assertEqual(agg["reviews"], 2)
        self.assertFalse(agg["flagged"])

    def test_disagreement_flag_and_ranking(self):
        self.board.score("r1", "t1", {"efficacy": 10, "cost": 10})
        self.board.score("r2", "t1", {"efficacy": 2, "cost": 2})
        self.board.score("r1", "t2", {"efficacy": 7, "cost": 7})
        self.assertTrue(self.board.aggregate("t1")["flagged"])
        self.assertEqual(self.board.ranking(["t1", "t2", "t3"]), [("t2", 7.0), ("t1", 6.0)])

    def test_score_validation(self):
        with self.assertRaises(AccessError):
            self.board.score("stranger", "t1", {"efficacy": 1, "cost": 1})
        with self.assertRaises(ValidationError):
            self.board.score("r1", "t1", {"efficacy": 1})
        with self.assertRaises(ValidationError):
            self.board.score("r1", "t1", {"efficacy": 11, "cost": 1})


class FeedbackTests(Fixture):
    def test_thread_roles_and_anonymity(self):
        t = FeedbackThread("acme", solo(anonymous=True), self.clock)
        t.post("acme", "Please add controls")
        t.post("ann", "Added")
        self.assertEqual([m["from"] for m in t.view("acme")], ["acme", "anonymous"])
        self.assertEqual(t.view("ann")[1]["from"], "ann")
        with self.assertRaises(AccessError):
            t.post("mallory", "hi")
        with self.assertRaises(ValidationError):
            t.post("ann", "  ")


class EscrowTests(Fixture):
    def setUp(self):
        super().setUp()
        self.e = Escrow(self.c, self.clock)
        self.team = [Recipient("t1", "team", 10000)]

    def test_fund_hold_release_refund(self):
        self.e.fund("acme", 60_000)
        self.e.hold("h1", 20_000)
        self.assertEqual((self.e.available, self.e.balance), (40_000, 60_000))
        with self.assertRaises(EscrowError):
            self.e.refund(50_000)  # held money is not refundable
        self.e.release("h1", "t1", self.team)
        self.e.refund(10_000)
        self.assertEqual(self.e.balance, 30_000)
        self.assertEqual([x.kind for x in self.e.ledger], ["fund", "hold", "release", "refund"])
        self.assertEqual(self.e.ledger[-1].balance_after, 30_000)

    def test_never_exceeds_escrow(self):
        with self.assertRaises(AccessError):
            self.e.fund("ann", 100)
        with self.assertRaises(EscrowError):
            self.e.fund("acme", 100_001)
        with self.assertRaises(EscrowError):
            self.e.fund("acme", 10.5)
        self.e.fund("acme", 5_000)
        with self.assertRaises(EscrowError):
            self.e.hold("h", 5_001)
        with self.assertRaises(EscrowError):
            self.e.pay_milestone("proposal", "t1", self.team)  # needs 10_000
        self.assertEqual(self.e.available, 5_000)
        self.assertEqual(self.e.holds, {})

    def test_cancel_hold_and_double_hold(self):
        self.e.fund("acme", 10_000)
        self.e.hold("h", 4_000)
        with self.assertRaises(EscrowError):
            self.e.hold("h", 1)
        self.e.cancel_hold("h")
        self.assertEqual(self.e.available, 10_000)
        with self.assertRaises(EscrowError):
            self.e.release("h", "t1", self.team)

    def test_split_remainder_is_deterministic(self):
        rs = [Recipient("a", "individual", 3333), Recipient("b", "individual", 3333),
              Recipient("uni", "institution", 3334)]
        out = split_cents(100, rs)
        self.assertEqual(sum(out.values()), 100)
        self.assertEqual(out, {"a": 33, "b": 33, "uni": 34})
        out = split_cents(1, [Recipient("a", "individual", 5000), Recipient("b", "individual", 5000)])
        self.assertEqual(out, {"a": 1, "b": 0})
        with self.assertRaises(ValidationError):
            split_cents(100, [Recipient("a", "individual", 9000)])
        with self.assertRaises(ValidationError):
            split_cents(100, [Recipient("a", "robot", 10000)])

    def test_partial_milestones_and_honorable_mentions(self):
        self.e.fund("acme", 100_000)
        rs = [Recipient("ann", "individual", 7000), Recipient("MIT", "institution", 3000)]
        self.assertEqual(self.e.pay_milestone("proposal", "t1", rs), {"ann": 7_000, "MIT": 3_000})
        with self.assertRaises(EscrowError):
            self.e.pay_milestone("proposal", "t1", rs)  # no double payment
        with self.assertRaises(PhaseError):
            self.e.pay_milestone("prototype", "t1", rs, qualified=False)
        hm = self.e.honorable_mentions({"t3": [Recipient("t3", "team", 10000)],
                                        "t2": [Recipient("t2", "team", 10000)],
                                        "t4": [Recipient("t4", "team", 10000)]})
        self.assertEqual(hm, {"t2": 3_334, "t3": 3_333, "t4": 3_333})
        self.assertEqual(self.e.balance, 80_000)


class IPTests(Fixture):
    def _escrow(self, ip):
        c = self.portal.post(Challenge(**base_kwargs(id=f"ip-{ip.mode}", ip=ip)))
        e = Escrow(c, self.clock)
        e.fund("acme", 100_000)
        return e

    def test_solver_retains_until_full_payment(self):
        e = self._escrow(IPTerms())
        rs = [Recipient("t1", "team", 10000)]
        e.pay_milestone("proposal", "t1", rs)
        e.pay_milestone("prototype", "t1", rs)
        self.assertEqual(e.ip_status("t1")["owner"], "solver")
        e.pay_milestone("final", "t1", rs)
        self.assertEqual(e.ip_status("t1"), {"mode": "solver_retains", "transferred": True,
                                             "owner": "sponsor", "license": None})

    def test_sponsored_and_open(self):
        e = self._escrow(IPTerms("sponsored", "MIT"))
        self.assertFalse(e.ip_status("t1")["transferred"])
        e.pay_milestone("proposal", "t1", [Recipient("t1", "team", 10000)])
        self.assertEqual(e.ip_status("t1")["license"], "MIT")
        self.assertTrue(e.ip_status("t1")["transferred"])
        o = self._escrow(IPTerms("open", "Apache-2.0"))
        self.assertEqual(o.ip_status("t1")["owner"], "public")


if __name__ == "__main__":
    unittest.main()
