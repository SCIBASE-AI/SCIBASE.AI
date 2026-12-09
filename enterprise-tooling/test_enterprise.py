import json
import unittest
import xml.etree.ElementTree as ET
from datetime import date, datetime

from enterprise import (
    Activity, AdminDashboard, ApiKeyStore, Author, EnterpriseError, Project, WebhookDispatcher,
    export, latex_escape, sign_payload, to_bibtex, to_jats, to_latex, to_zenodo, valid_orcid,
    verify_signature,
)

GOOD_ORCID = "0000-0002-1825-0097"  # ORCID's documented example


def make_projects():
    return [
        Project("p1", "uni", "bio", "Gene & Cell", "A <study>.", [Author("Ada Lovelace", GOOD_ORCID, "MIT")],
                doi="10.1234/abc", funder_mandates=["NIH-PAP"], open_access=True,
                reproducibility_score=0.9, versions=[("v1", "2026-01-01"), ("v2", "2026-02-01")],
                published=date(2026, 2, 1)),
        Project("p2", "uni", "bio", "Closed", "x", [Author("Bob Ray")], visibility="private",
                funder_mandates=["NIH-PAP"], open_access=False, reproducibility_score=0.4,
                published=date(2026, 3, 1)),
        Project("p3", "uni", "chem", "Catalysts", "y", [Author("Cy Lee")]),
        Project("x1", "other", "bio", "Not ours", "z", [Author("Zed")]),
    ]


def make_activity():
    mon = datetime(2026, 1, 5, 9)  # a Monday
    tue = datetime(2026, 1, 6, 9)
    return [
        Activity("uni", "ada", "bio", "login", None, mon),
        Activity("uni", "ada", "bio", "submission", "p1", mon, storage_bytes=1000),
        Activity("uni", "ada", "bio", "ai_review", "p1", tue, compute_units=40),
        Activity("uni", "cy", "chem", "commit", "p1", tue),
        Activity("uni", "cy", "chem", "peer_review", "p3", tue),
        Activity("uni", "bob", "bio", "commit", "p3", tue),
        Activity("other", "zed", "bio", "submission", "x1", mon, storage_bytes=999999),
    ]


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.d = AdminDashboard("uni", make_projects(), make_activity())

    def test_org_isolation(self):
        self.assertEqual(self.d.projects_overview()["total"], 3)
        self.assertEqual(self.d.usage()["storage_bytes"], 1000)

    def test_overview_and_usage(self):
        self.assertEqual(self.d.projects_overview(),
                         {"total": 3, "public": 2, "private": 1, "per_lab": {"bio": 2, "chem": 1}})
        self.assertEqual(self.d.usage(), {"logins": 1, "submissions": 1, "storage_bytes": 1000, "compute_units": 40})

    def test_contributor_analytics(self):
        self.assertEqual(self.d.top_researchers(2), [("ada", 2), ("cy", 2)])
        self.assertEqual(self.d.heatmap()["ada"][:2], [2, 1])
        self.assertEqual(self.d.cross_lab_collaborations(), [("bio", "chem", 2)])

    def test_productivity(self):
        prod = self.d.productivity()
        self.assertEqual(prod["bio"], {"projects": 2, "ai_reviews": 1, "peer_reviews": 0})
        self.assertEqual(prod["chem"], {"projects": 1, "ai_reviews": 0, "peer_reviews": 1})

    def test_compliance(self):
        issues = self.d.compliance()
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["project"], "p2")
        self.assertIn("funder mandate requires open access", issues[0]["problems"])
        self.assertIn("published without DOI", issues[0]["problems"])
        self.assertTrue(any("reproducibility" in s for s in issues[0]["problems"]))

    def test_tags(self):
        self.d.tag("p1", "grant-tracked")
        self.d.tag("p1", "GRANT-TRACKED")
        self.assertEqual(self.d.by_tag("grant-tracked"), ["p1"])
        with self.assertRaises(EnterpriseError):
            self.d.tag("p1", "<script>")
        with self.assertRaises(EnterpriseError):
            self.d.tag("x1", "DOCTORAL WORK")  # other org

    def test_summary_is_json_serializable(self):
        json.dumps(self.d.summary())


class ApiKeyTests(unittest.TestCase):
    def test_issue_authorize_revoke(self):
        store = ApiKeyStore()
        key = store.issue("uni", {"projects:read"})
        self.assertEqual(store.authorize(key, "projects:read"), "uni")
        with self.assertRaises(EnterpriseError):
            store.authorize(key, "projects:write")
        store.revoke(key)
        with self.assertRaises(EnterpriseError):
            store.authorize(key, "projects:read")
        with self.assertRaises(EnterpriseError):
            store.issue("uni", {"root"})

    def test_raw_key_not_stored(self):
        store = ApiKeyStore()
        key = store.issue("uni", {"projects:read"})
        self.assertNotIn(key, repr(store._keys))


class WebhookTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.sleeps = []
        self.statuses = []

        def transport(url, headers, body):
            self.calls.append((url, headers, body))
            s = self.statuses.pop(0)
            if isinstance(s, Exception):
                raise s
            return s

        self.wh = WebhookDispatcher(transport, max_attempts=4, sleep=self.sleeps.append, clock=lambda: 1_000_000)
        self.sub = self.wh.subscribe("uni", "https://repo.example.edu/hook", {"project.published"})

    def test_signed_delivery_verifies(self):
        self.statuses = [200]
        [d] = self.wh.emit("uni", "project.published", {"id": "p1"}, "evt_1")
        self.assertTrue(d.delivered)
        _, headers, body = self.calls[0]
        self.assertTrue(verify_signature(self.sub.secret, headers["X-Scibase-Signature"], body, now=1_000_010))
        self.assertFalse(verify_signature(self.sub.secret, headers["X-Scibase-Signature"], body, now=1_001_000))
        self.assertFalse(verify_signature("wrong", headers["X-Scibase-Signature"], body, now=1_000_010))
        self.assertFalse(verify_signature(self.sub.secret, "garbage", body))

    def test_retry_with_backoff_then_success(self):
        self.statuses = [500, ConnectionError("down"), 429, 204]
        [d] = self.wh.emit("uni", "project.published", {}, "evt_2")
        self.assertTrue(d.delivered)
        self.assertEqual(d.attempts, 4)
        self.assertEqual(self.sleeps, [1.0, 2.0, 4.0])

    def test_client_error_stops_retrying(self):
        self.statuses = [404]
        [d] = self.wh.emit("uni", "project.published", {}, "evt_3")
        self.assertFalse(d.delivered)
        self.assertEqual(d.attempts, 1)

    def test_idempotent_and_filtered(self):
        self.statuses = [200]
        self.wh.emit("uni", "project.published", {}, "evt_4")
        self.assertEqual(self.wh.emit("uni", "project.published", {}, "evt_4"), [])
        self.assertEqual(self.wh.emit("other", "project.published", {}, "evt_5"), [])
        self.wh.subscribe("uni", "https://a.example/h", {"review.completed"})
        self.assertEqual(len(self.calls), 1)

    def test_subscription_validation(self):
        with self.assertRaises(EnterpriseError):
            self.wh.subscribe("uni", "http://insecure.example/h", {"project.published"})
        with self.assertRaises(EnterpriseError):
            self.wh.subscribe("uni", "https://a.example/h", {"user.deleted"})
        with self.assertRaises(EnterpriseError):
            self.wh.emit("uni", "nope", {}, "e")

    def test_sign_payload_stable(self):
        self.assertEqual(sign_payload("s", 1, b"x"), sign_payload("s", 1, b"x"))


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.p1, self.p2 = make_projects()[:2]

    def test_orcid_checksum(self):
        self.assertTrue(valid_orcid(GOOD_ORCID))
        self.assertTrue(valid_orcid("0000-0002-9079-593X"))
        self.assertFalse(valid_orcid("0000-0002-1825-0098"))
        self.assertFalse(valid_orcid("1234"))

    def test_jats_is_valid_xml_with_metadata(self):
        root = ET.fromstring(to_jats(self.p1))
        self.assertEqual(root.find(".//article-title").text, "Gene & Cell")
        self.assertEqual(root.find(".//article-id").text, "10.1234/abc")
        self.assertIn(GOOD_ORCID, root.find(".//contrib-id").text)
        self.assertEqual(root.find(".//surname").text, "Lovelace")
        self.assertEqual(len(root.findall(".//history/date")), 2)
        self.assertEqual(root.find(".//abstract/p").text, "A <study>.")

    def test_latex(self):
        tex = to_latex(self.p1)
        self.assertIn(r"\title{Gene \& Cell}", tex)
        self.assertIn("ORCID: " + GOOD_ORCID, tex)
        self.assertIn(r"10.1234/abc", tex)
        self.assertIn("v2 (2026-02-01)", tex)
        self.assertEqual(latex_escape("50%_$"), r"50\%\_\$")

    def test_bibtex(self):
        bib = to_bibtex(self.p1)
        self.assertTrue(bib.startswith("@article{lovelace2026,"))
        self.assertIn("doi = {10.1234/abc}", bib)

    def test_zenodo(self):
        meta = to_zenodo(self.p1)["metadata"]
        self.assertEqual(meta["creators"][0], {"name": "Ada Lovelace", "affiliation": "MIT", "orcid": GOOD_ORCID})
        self.assertEqual(meta["version"], "v2")
        self.assertEqual(meta["access_right"], "open")
        self.assertEqual(meta["publication_date"], "2026-02-01")

    def test_bad_orcid_blocks_export(self):
        bad = Project("b", "uni", "bio", "t", "a", [Author("X Y", "0000-0000-0000-0000")])
        with self.assertRaises(EnterpriseError):
            to_jats(bad)

    def test_private_export_needs_same_org_key(self):
        store = ApiKeyStore()
        with self.assertRaises(EnterpriseError):
            export(self.p2, "bibtex")
        other = store.issue("other", {"exports:write"})
        with self.assertRaises(EnterpriseError):
            export(self.p2, "bibtex", other, store)
        mine = store.issue("uni", {"exports:write"})
        self.assertIn("@article", export(self.p2, "bibtex", mine, store))
        self.assertIn("<article", export(self.p1, "jats"))
        with self.assertRaises(EnterpriseError):
            export(self.p1, "docx")


if __name__ == "__main__":
    unittest.main()
