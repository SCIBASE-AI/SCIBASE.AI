import math
import unittest
from datetime import datetime, timezone

from reputation import (
    CREDIT_ROLES, AccessError, Anchor, Community, FixedClock, Project, User,
    ValidationError, pseudonym, review_template,
)

START = datetime(2026, 3, 2, 9, tzinfo=timezone.utc)  # a Monday

BIO = {"summary": "s", "experimental_design": "d", "controls_and_replicates": "c",
       "statistics": "t", "ethics": "e"}
GENERAL = {"summary": "s", "strengths": "a", "weaknesses": "b", "recommendation": "accept"}


class Fixture(unittest.TestCase):
    def setUp(self):
        self.clock = FixedClock(START)
        self.c = Community(self.clock)
        reg = self.c.registry
        reg.add_user(User("ann", "Ann Lee", "biology", "europe", "Oxford"))
        reg.add_user(User("ben", "Ben Ito", "biology", "asia", "Kyoto"))
        reg.add_user(User("cal", "Cal Moss", "physics", "europe", "CERN"))
        reg.add_user(User("dee", "Dee Park", "biology", "americas", "MIT"))
        reg.add_user(User("eve", "Eve Ruiz", "physics", "americas", "MIT"))
        self.p = reg.add_project(Project("p1", "Gut microbiome", ("ann", "ben"), "biology"))
        self.rb = self.c.reviews
        self.rep = self.c.reputation
        self.log = self.c.credits

    def review(self, reviewer="cal", mode="public", **kw):
        kw.setdefault("discipline", "biology")
        sections = BIO if kw["discipline"] == "biology" else GENERAL
        return self.rb.submit("p1", reviewer, sections, mode=mode, **kw)


class ReviewTests(Fixture):
    def test_templates_per_discipline(self):
        self.assertIn("error_analysis", review_template("physics"))
        self.assertIn("sampling_and_data", review_template("social_sciences"))
        with self.assertRaises(ValidationError):
            review_template("astrology")

    def test_submit_requires_template_sections(self):
        with self.assertRaises(ValidationError):
            self.rb.submit("p1", "cal", {"summary": "s"}, discipline="biology")
        with self.assertRaises(ValidationError):
            self.rb.submit("p1", "cal", dict(BIO, extra="x"), discipline="biology")

    def test_optional_scores_validated(self):
        r = self.review(scores={"clarity": 4, "rigor": 5})
        self.assertEqual(r.scores, {"clarity": 4, "rigor": 5})
        self.assertEqual(self.review("dee").scores, {})
        for bad in ({"clarity": 6}, {"clarity": 0}, {"style": 3}, {"rigor": 3.5}):
            with self.assertRaises(ValidationError):
                self.review("eve", scores=bad)

    def test_authors_cannot_review_and_private_projects_blocked(self):
        with self.assertRaises(ValidationError):
            self.review("ann")
        self.c.registry.add_project(Project("p2", "Hidden", ("ann",), public=False))
        with self.assertRaises(AccessError):
            self.rb.submit("p2", "cal", GENERAL)

    def test_public_review_visible_to_all(self):
        r = self.review()
        v = self.rb.view(r.id, None)
        self.assertEqual(v["reviewer"], "cal")
        self.assertEqual(v["authors"], ["ann", "ben"])

    def test_semi_private_visible_to_authors_and_reviewers_only(self):
        r = self.review(mode="semi_private")
        other = self.review("dee")
        self.assertEqual(self.rb.view(r.id, "ann")["reviewer"], "cal")
        self.assertEqual(self.rb.view(r.id, "dee")["id"], r.id)  # fellow reviewer
        for outsider in (None, "eve"):
            with self.assertRaises(AccessError):
                self.rb.view(r.id, outsider)
        self.assertEqual([v["id"] for v in self.rb.reviews_for("p1", None)], [other.id])

    def test_single_blind_masks_reviewer_only(self):
        r = self.review(mode="single_blind")
        v = self.rb.view(r.id, "ann")
        self.assertEqual(v["reviewer"], pseudonym("Reviewer", r.id, "cal"))
        self.assertNotIn("cal", v["reviewer"])
        self.assertEqual(v["authors"], ["ann", "ben"])
        self.assertEqual(self.rb.view(r.id, "cal")["reviewer"], "cal")

    def test_double_blind_masks_both_sides(self):
        r = self.review(mode="double_blind")
        reviewer_view = self.rb.view(r.id, "cal")
        self.assertTrue(all(a.startswith("Author-") for a in reviewer_view["authors"]))
        author_view = self.rb.view(r.id, "ann")
        self.assertTrue(author_view["reviewer"].startswith("Reviewer-"))
        self.assertEqual(author_view["authors"], ["ann", "ben"])
        with self.assertRaises(AccessError):
            self.rb.view(r.id, None)

    def test_blind_reviews_not_logged_on_contributor_graph(self):
        self.review(mode="double_blind")
        self.review("dee")
        users = {e.user for e in self.log.for_project("p1")}
        self.assertEqual(users, {"dee"})

    def test_profile_history_hides_blind_reviews_from_others(self):
        self.review(mode="double_blind")
        self.c.registry.add_project(Project("p2", "Quarks", ("eve",), "physics"))
        self.rb.submit("p2", "cal", GENERAL)
        self.assertEqual([h["project_id"] for h in self.rb.history("cal", None)], ["p2"])
        self.assertEqual(len(self.rb.history("cal", "cal")), 2)
        self.assertEqual(self.c.profile("cal", None)["reviews_total"], 2)

    def test_rating_review_quality(self):
        r = self.review()
        self.rb.rate(r.id, "ann", 5)
        self.rb.rate(r.id, "ben", 3)
        self.assertEqual(r.quality, 4.0)
        with self.assertRaises(AccessError):
            self.rb.rate(r.id, "dee", 5)
        with self.assertRaises(ValidationError):
            self.rb.rate(r.id, "ann", 9)


class CommentTests(Fixture):
    def test_anchors_for_each_target(self):
        Anchor.make("document", "paper.md", section="Methods", line_start=3, line_end=7)
        Anchor.make("dataset", "otu.csv", row=12, column="abundance")
        Anchor.make("code", "repo", path="src/fit.py", line_start=10, line_end=10)
        Anchor.make("notebook", "eda.ipynb", cell=4)
        with self.assertRaises(ValidationError):
            Anchor.make("notebook", "eda.ipynb")
        with self.assertRaises(ValidationError):
            Anchor.make("code", "repo", path="a.py", line_start=9, line_end=2)
        with self.assertRaises(ValidationError):
            Anchor.make("slide", "deck")

    def test_threads_resolution_and_credit(self):
        a = Anchor.make("dataset", "otu.csv", row=1, column="id")
        root = self.rb.comment("p1", "cal", a, "Duplicate id here")
        reply = self.rb.comment("p1", "ann", Anchor.make("notebook", "x", cell=1), "Fixed", parent_id=root.id)
        self.assertEqual(reply.anchor, a)  # replies inherit the root anchor
        self.assertEqual([c.id for c in self.rb.thread(root.id)], [root.id, reply.id])
        self.assertEqual(len(self.rb.comments_on("p1", "dataset", "otu.csv")), 2)
        with self.assertRaises(AccessError):
            self.rb.resolve(root.id, "cal")
        self.rb.resolve(root.id, "ann")
        kinds = [e.kind for e in self.log.for_project("p1")]
        self.assertEqual(kinds, ["comment", "comment", "issue_resolution"])
        with self.assertRaises(ValidationError):
            self.rb.comment("p1", "cal", a, "   ")


class CreditTests(Fixture):
    def test_fourteen_credit_roles(self):
        self.assertEqual(len(CREDIT_ROLES), 14)

    def test_record_defaults_and_validates_roles(self):
        e = self.log.record("p1", "ann", "dataset_upload")
        self.assertEqual(e.roles, ("data_curation",))
        self.assertEqual(e.timestamp, START)
        e2 = self.log.record("p1", "ben", "code_commit", roles=("software", "validation"))
        self.assertEqual(e2.roles, ("software", "validation"))
        with self.assertRaises(ValidationError):
            self.log.record("p1", "ann", "code_commit", roles=("vibes",))
        with self.assertRaises(ValidationError):
            self.log.record("p1", "ann", "tweeting")

    def test_contributor_graph_by_week(self):
        self.log.record("p1", "ann", "paper_authorship")
        self.clock.advance(days=2)
        self.log.record("p1", "ann", "code_commit")
        self.clock.advance(days=7)
        self.log.record("p1", "ann", "code_commit")
        self.log.record("p1", "ben", "analysis_script")
        g = self.log.contributor_graph("p1")
        self.assertEqual([n for _, n in g["ann"]], [2, 1])
        self.assertEqual(g["ann"][0][0].weekday(), 0)
        self.assertEqual(self.log.top_contributors("p1"), [("ann", 3), ("ben", 1)])

    def test_profile_and_citation_credits(self):
        self.log.record("p1", "ann", "protocol_authorship")
        self.log.record("p1", "ann", "code_commit")
        self.log.record("p1", "ben", "dataset_curation")
        self.assertEqual(self.log.credits_for("ann"), {"p1": ["methodology", "software"]})
        self.assertEqual(self.log.citation_credits("p1"),
                         ["Ann Lee: Methodology, Software", "Ben Ito: Data curation"])


class ReputationTests(Fixture):
    def test_breakdown_sums_to_score(self):
        self.rep.cite("p1", 7)
        self.rep.fork("p1", "cal")
        self.rep.endorse("cal", "ann", "metagenomics")
        self.rep.verify_reproduction("p1", "dee")
        self.rep.complete_bounty("ann", "b1", won=True)
        b = self.rep.breakdown("ann")
        self.assertEqual(b["citations"]["points"], 30.0)  # 10 * log2(8)
        self.assertEqual(b["forks"]["points"], 8.0)
        self.assertEqual(b["endorsements"]["points"], 5.0)
        self.assertEqual(b["reproducibility"]["points"], 25.0)
        self.assertEqual(b["bounties"]["points"], 30.0)
        self.assertEqual(self.rep.score("ann"), round(sum(c["points"] for c in b.values()), 2))
        self.assertEqual(self.rep.score("ann"), 98.0)

    def test_self_endorsement_and_duplicates_rejected(self):
        with self.assertRaises(ValidationError):
            self.rep.endorse("ann", "ann", "biology")
        self.rep.endorse("cal", "ann", "biology")
        with self.assertRaises(ValidationError):
            self.rep.endorse("cal", "ann", "biology")

    def test_coauthor_endorsements_count_half(self):
        self.rep.endorse("ben", "ann", "biology")
        b = self.rep.breakdown("ann")["endorsements"]
        self.assertEqual((b["count"], b["coauthor"], b["points"]), (1, 1, 2.5))

    def test_self_forks_and_self_verification_ignored(self):
        self.rep.fork("p1", "ann")
        self.assertEqual(self.rep.breakdown("ann")["forks"]["count"], 0)
        with self.assertRaises(ValidationError):
            self.rep.verify_reproduction("p1", "ben")

    def test_review_points_weighted_by_quality(self):
        good = self.review("cal")
        self.rb.rate(good.id, "ann", 5)
        self.rb.rate(good.id, "ben", 4)
        b = self.rep.breakdown("cal")["reviews"]
        self.assertEqual(b["avg_quality"], 4.5)
        self.assertEqual(b["points"], 4.5)  # 3 * (4.5 / 3)

    def test_bounty_recorded_once(self):
        self.rep.complete_bounty("eve", "b9")
        with self.assertRaises(ValidationError):
            self.rep.complete_bounty("eve", "b9")

    def test_leaderboards_by_domain_region_institution(self):
        self.rep.cite("p1", 3)
        self.rep.complete_bounty("eve", "b1", won=True)
        self.rep.complete_bounty("dee", "b2")
        self.assertEqual(self.rep.leaderboard()[0][0], "eve")
        self.assertEqual([u for u, _ in self.rep.leaderboard("domain", "physics")], ["eve", "cal"])
        self.assertEqual([u for u, _ in self.rep.leaderboard("institution", "MIT")], ["eve", "dee"])
        self.assertEqual([u for u, _ in self.rep.leaderboard("region", "europe")], ["ann", "cal"])
        with self.assertRaises(ValidationError):
            self.rep.leaderboard("height", "tall")

    def test_trusted_reviewer_badge(self):
        for i in range(5):
            pid = f"q{i}"
            self.c.registry.add_project(Project(pid, f"Paper {i}", ("ann",)))
            r = self.rb.submit(pid, "cal", GENERAL)
            self.rb.rate(r.id, "ann", 4)
        self.assertIn("Trusted Reviewer", self.rep.badges("cal"))
        self.assertNotIn("Trusted Reviewer", self.rep.badges("dee"))

    def test_open_science_champion_badge_and_tiers(self):
        for i in range(3):
            self.c.registry.add_project(Project(f"o{i}", f"Open {i}", ("dee",)))
        self.assertEqual(self.rep.tier("dee"), "Newcomer")
        self.rep.verify_reproduction("o0", "cal")
        self.rep.verify_reproduction("o1", "cal")
        self.assertIn("Open Science Champion", self.rep.badges("dee"))
        self.assertIn("Reproducibility Verified", self.rep.badges("dee"))
        self.assertEqual(self.rep.tier("dee"), "Contributor")
        self.rep.cite("o2", 255)  # 10 * log2(256) = 80, total 130
        self.assertEqual(self.rep.tier("dee"), "Established")

    def test_citation_scale_is_logarithmic(self):
        self.rep.cite("p1", 1023)
        self.assertEqual(self.rep.breakdown("ann")["citations"]["points"], round(10 * math.log2(1024), 2))


class ProfileTimelineTests(Fixture):
    def test_profile_contents(self):
        self.log.record("p1", "ann", "paper_authorship")
        prof = self.c.profile("ann")
        self.assertEqual(prof["credits"], {"p1": ["writing_original_draft"]})
        self.assertEqual(prof["tier"], "Newcomer")
        self.assertEqual(set(prof["breakdown"]), {"citations", "forks", "endorsements", "reviews",
                                                  "reproducibility", "bounties"})

    def test_timeline_orders_events_and_masks_blind_reviewers(self):
        self.log.record("p1", "ann", "dataset_upload")
        self.clock.advance(hours=1)
        r = self.review(mode="single_blind")
        self.clock.advance(hours=1)
        self.rb.comment("p1", "dee", Anchor.make("notebook", "nb", cell=2), "Nice plot")
        tl = self.c.timeline("p1", "ann")
        self.assertEqual([e["type"] for e in tl], ["dataset_upload", "review", "comment"])
        self.assertEqual(tl[1]["who"], pseudonym("Reviewer", r.id, "cal"))
        self.assertEqual([e["type"] for e in self.c.timeline("p1", None)], ["dataset_upload", "comment"])


if __name__ == "__main__":
    unittest.main()
