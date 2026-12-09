import json
import os
import tempfile
import textwrap
import unittest

from assistant import (
    DOMAIN_TEMPLATES, AssistantError, DomainCheck, DomainTemplate, GapFinder, Paper, PeerReviewer,
    ReproducibilityChecker, check_dependencies, parse_numeric_output, parse_sections, register_template,
    review_manuscript, run_sandboxed,
)

GOOD = textwrap.dedent("""\
    # Abstract
    We measured growth in yeast (Saccharomyces cerevisiae) under heat stress.

    # Introduction
    Heat stress slows growth [1]. Previous studies have shown similar effects (Smith et al., 2020).

    # Methods
    We used n = 120 cultures and a two-sided t-test. Holm correction was applied.

    # Results
    Growth fell by 20% (mean difference 0.2, 95% CI 0.1 to 0.3, p = 0.001).

    # Discussion
    The effect is consistent with earlier work [2].

    # References
    [1] A. Author. 2019.
    [2] B. Author. 2021.
    """)

BAD = textwrap.dedent("""\
    # Introduction
    Studies show that coffee improves memory. The HPA axis is involved.

    # Methods
    This was an observational cross-sectional survey of n = 12 adults.

    # Results
    Coffee drinkers scored higher (p = 0.049). Memory was significantly better in the morning.
    Group A differed (p = 0.03). Group B differed (p = 0.02). Group C differed (p = 0.01). Group D differed (p = 0.04).
    These results prove that coffee causes better memory.
    """)


def cats(report, category):
    return [f for f in report.findings if f.category == category]


class PeerReviewTests(unittest.TestCase):
    def test_parse_sections_markdown_and_plain(self):
        secs = parse_sections("# 1. Introduction\nhello\nMethods\nworld\n")
        self.assertEqual(secs, {"introduction": "hello", "methods": "world"})

    def test_clean_manuscript_scores_high(self):
        report = review_manuscript(GOOD, "Yeast")
        self.assertEqual(cats(report, "statistics"), [])
        self.assertEqual(cats(report, "citations"), [])
        self.assertEqual(cats(report, "claims"), [])
        self.assertGreaterEqual(report.score, 90)
        self.assertEqual(report.recommendation, "accept")

    def test_missing_sections_and_undefined_acronym(self):
        report = review_manuscript(BAD)
        messages = " ".join(f.message for f in cats(report, "clarity"))
        for name in ("abstract", "discussion", "references"):
            self.assertIn(f"Missing standard section: {name}", messages)
        self.assertIn("'HPA'", messages)

    def test_defined_acronym_not_flagged(self):
        report = review_manuscript("# Methods\nWe used mass spectrometry (MS). MS data were analysed.")
        self.assertFalse(any("'MS'" in f.message for f in report.findings))

    def test_long_sentence(self):
        text = "# Results\n" + " ".join(["word"] * 50) + "."
        report = PeerReviewer(long_sentence_words=40).review(text)
        self.assertTrue(any("Long sentence (50 words)" in f.message for f in report.findings))

    def test_statistical_red_flags(self):
        msgs = [f.message for f in cats(review_manuscript(BAD), "statistics")]
        self.assertTrue(any("without effect size" in m for m in msgs))
        self.assertTrue(any("0.049 is just under 0.05" in m for m in msgs))
        self.assertTrue(any("n = 12" in m for m in msgs))
        self.assertTrue(any("multiple comparison" in m for m in msgs))
        self.assertTrue(any("'Significant' used without" in m for m in msgs))

    def test_correction_suppresses_multiple_comparison_flag(self):
        text = BAD + "\nP-values were adjusted with Bonferroni.\n"
        msgs = [f.message for f in review_manuscript(text).findings]
        self.assertFalse(any("multiple comparison correction" in m for m in msgs))

    def test_missing_citation(self):
        found = cats(review_manuscript(BAD), "citations")
        self.assertEqual(len(found), 1)
        self.assertIn("Studies show", found[0].excerpt)

    def test_causal_claim_in_observational_design_is_high(self):
        claims = cats(review_manuscript(BAD), "claims")
        self.assertTrue(claims)
        self.assertTrue(all(f.severity == "high" for f in claims))

    def test_causal_claim_in_randomized_design_is_low(self):
        text = "# Methods\nParticipants were randomized.\n# Results\nThe drug causes weight loss."
        claims = cats(review_manuscript(text), "claims")
        self.assertEqual([f.severity for f in claims], ["low"])

    def test_clinical_trial_template(self):
        report = review_manuscript(BAD, domain="clinical_trials")
        labels = {f.section for f in cats(report, "domain")}
        self.assertTrue({"registration", "consort", "randomization", "blinding"} <= labels)
        ok = BAD + "\nRegistered as NCT01234567. Reported per CONSORT. Patients were randomized and double-blind."
        labels = {f.section for f in cats(review_manuscript(ok, domain="clinical_trials"), "domain")}
        self.assertFalse({"registration", "consort", "randomization", "blinding"} & labels)

    def test_other_domains_and_custom_template(self):
        self.assertTrue(cats(review_manuscript(GOOD, domain="quantum_physics"), "domain"))
        self.assertTrue(cats(review_manuscript(GOOD, domain="molecular_biology"), "domain"))
        register_template(DomainTemplate("ecology", [DomainCheck("site", r"field site", "No field site.")]))
        try:
            self.assertEqual(cats(review_manuscript(GOOD, domain="ecology"), "domain")[0].message, "No field site.")
        finally:
            DOMAIN_TEMPLATES.pop("ecology")
        with self.assertRaises(AssistantError):
            review_manuscript(GOOD, domain="astrology")

    def test_llm_hook_is_optional_and_failure_tolerant(self):
        seen = {}

        def hook(text, draft):
            seen["score"] = draft["score"]
            return [{"severity": "medium", "message": "Figure 2 axis is unlabeled.", "section": "results"}]

        report = review_manuscript(GOOD, llm_hook=hook)
        self.assertIn("score", seen)
        self.assertEqual(cats(report, "llm")[0].message, "Figure 2 axis is unlabeled.")

        def broken(text, draft):
            raise RuntimeError("model offline")

        report = review_manuscript(GOOD, llm_hook=broken)
        self.assertIn("model offline", report.llm_error)
        self.assertEqual(cats(report, "llm"), [])

    def test_outputs_dict_and_markdown(self):
        report = review_manuscript(BAD, "Coffee", domain="clinical_trials")
        data = report.to_dict()
        json.dumps(data)
        self.assertEqual(data["recommendation"], "major revision")
        self.assertEqual(sum(data["counts"].values()), len(data["findings"]))
        md = report.to_markdown()
        self.assertTrue(md.startswith("# Review report: Coffee"))
        self.assertIn("## Statistics", md)


def write(root, files):
    for rel, content in files.items():
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(content)


GOOD_PROJECT = {
    "analyze.py": "import csv\nrows = list(csv.reader(open('data/raw.csv')))\n"
                  "vals = [float(r[0]) for r in rows]\nprint('mean:', sum(vals) / len(vals))\nprint('n = %d' % len(vals))\n"
                  "open('out.txt', 'w').write(str(sum(vals)))\n",
    "data/raw.csv": "1\n2\n3\n4\n",
    "requirements.txt": "",
    "tests/test_analyze.py": "import unittest\n",
    "README.md": "Run analyze.py\n",
}


class ReproducibilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def project(self, name, files):
        path = os.path.join(self.root, name)
        write(path, files)
        return path

    def test_parse_numeric_output(self):
        self.assertEqual(parse_numeric_output("mean: 2.5\nn = 4\nnoise\nloss=1e-3"),
                         {"mean": 2.5, "n": 4.0, "loss": 0.001})

    def test_sandbox_isolates_and_does_not_touch_source(self):
        path = self.project("p", GOOD_PROJECT)
        result = run_sandboxed(path, "analyze.py")
        self.assertTrue(result.ok)
        self.assertIn("out.txt", result.output_hashes)
        self.assertFalse(os.path.exists(os.path.join(path, "out.txt")))
        env = self.project("e", {"env.py": "import os, sys\nprint('SECRET' in os.environ, sys.flags.isolated)\n"})
        os.environ["SECRET"] = "x"
        try:
            self.assertEqual(run_sandboxed(env, "env.py").stdout.strip(), "False 1")
        finally:
            del os.environ["SECRET"]

    def test_timeout(self):
        path = self.project("slow", {"slow.py": "import time\ntime.sleep(5)\n"})
        result = run_sandboxed(path, "slow.py", timeout=0.5)
        self.assertTrue(result.timed_out)
        self.assertFalse(result.ok)

    def test_good_project_scores_full(self):
        path = self.project("good", GOOD_PROJECT)
        attempt = ReproducibilityChecker().check("good", path, ["analyze.py"], {"mean": 2.5, "n": 4})
        self.assertEqual(attempt.score, 100, attempt.breakdown)
        self.assertTrue(all(c["match"] for c in attempt.details["comparisons"]))

    def test_mismatch_nondeterminism_and_missing_items(self):
        path = self.project("bad", {
            "run.py": "import random\nprint('accuracy:', random.random())\n",
            "requirements.txt": "numpy\n",
        })
        attempt = ReproducibilityChecker().check("bad", path, ["run.py"], {"accuracy": 0.95})
        items = {b["item"]: b for b in attempt.breakdown}
        self.assertEqual(items["executes"]["points"], 25)
        self.assertEqual(items["deterministic"]["points"], 0)
        self.assertIn("non-deterministic", items["deterministic"]["note"])
        self.assertEqual(items["results_match"]["points"], 0)
        self.assertEqual(items["dependencies"]["points"], 0)
        for name in ("raw_data", "tests", "readme"):
            self.assertEqual(items[name]["points"], 0)
        self.assertLess(attempt.score, 50)
        self.assertEqual(sum(b["max"] for b in attempt.breakdown), 100)

    def test_relative_tolerance(self):
        path = self.project("tol", {"r.py": "print('auc: 0.90009')\n"})
        checker = ReproducibilityChecker(rel_tol=1e-3)
        self.assertTrue(checker.check("tol", path, ["r.py"], {"auc": 0.9}).details["comparisons"][0]["match"])
        self.assertFalse(checker.check("tol", path, ["r.py"], {"auc": 0.95}).details["comparisons"][0]["match"])

    def test_failing_script(self):
        path = self.project("fail", {"boom.py": "raise SystemExit(3)\n"})
        attempt = ReproducibilityChecker().check("fail", path, ["boom.py"])
        self.assertEqual(attempt.details["runs"][0]["returncode"], 3)
        self.assertEqual(attempt.breakdown[0]["points"], 0)

    def test_dependency_integrity(self):
        path = self.project("deps", {
            "a.py": "import json\nimport helper\nimport requests\nimport zz_not_a_real_pkg\n",
            "helper.py": "",
            "requirements.txt": "zz_not_a_real_pkg==1.0  # pinned\nflask>=2\n",
        })
        deps = check_dependencies(path)
        self.assertEqual(deps["pinned"], ["zz_not_a_real_pkg==1.0"])
        self.assertEqual(deps["unpinned"], ["flask>=2"])
        self.assertEqual(deps["undeclared_imports"], ["requests"])
        self.assertIn("zz_not_a_real_pkg", deps["not_installed"])
        self.assertNotIn("helper", deps["third_party_imports"])

    def test_history_links_attempts_and_persists(self):
        path = self.project("h", GOOD_PROJECT)
        hist = os.path.join(self.root, "history.json")
        checker = ReproducibilityChecker(history_path=hist)
        first = checker.check("h", path, ["analyze.py"], {"mean": 99})
        second = checker.check("h", path, ["analyze.py"], {"mean": 2.5})
        self.assertIsNone(first.previous_attempt)
        self.assertEqual(second.previous_attempt, "h#1")
        self.assertEqual(second.score_delta, second.score - first.score)
        self.assertGreater(second.score_delta, 0)
        reloaded = ReproducibilityChecker(history_path=hist)
        self.assertEqual([a.attempt_id for a in reloaded.attempts("h")], ["h#1", "h#2"])
        third = reloaded.check("h", path, ["analyze.py"])
        self.assertEqual(third.previous_attempt, "h#2")

    def test_bad_input(self):
        with self.assertRaises(AssistantError):
            ReproducibilityChecker().check("x", os.path.join(self.root, "nope"), ["a.py"])
        with self.assertRaises(AssistantError):
            ReproducibilityChecker().check("x", self.root, [])


def corpus():
    papers = []
    for i in range(6):
        papers.append(Paper(f"crispr{i}", f"CRISPR paper {i}", "We edited genes in mice.",
                            ["CRISPR", "mice"], 2024, citations=10, replicated=(i == 0)))
    for i in range(6):
        papers.append(Paper(f"ml{i}", f"ML paper {i}", "Deep learning predicts protein folds.",
                            ["machine learning", "protein structure"], 2023, citations=50, replicated=True))
    papers.append(Paper("x1", "CRISPR meets ML", "We used machine learning to design CRISPR guides. "
                        "Off-target effects remain unclear.", ["CRISPR", "machine learning"], 2025,
                        limitations="Small sample of guides."))
    papers.append(Paper("neg", "Null CRISPR", "Contrary to prior reports, CRISPR editing did not improve survival in mice. "
                        "The mechanism is an open question for future work.", ["CRISPR", "mice"], 2025, replicated=False))
    return papers


class GapFinderTests(unittest.TestCase):
    def setUp(self):
        self.finder = GapFinder(corpus())

    def test_underexplored_intersections(self):
        gaps = self.finder.underexplored_intersections()
        top = gaps[0]
        self.assertIn(top.title, ("crispr + machine learning", "machine learning + mice", "crispr + protein structure"))
        pair = next(g for g in gaps if g.title == "crispr + machine learning")
        self.assertIn("co-occur in 1 papers", pair.reason)
        self.assertGreater(pair.score, 0)
        self.assertFalse(any(g.title == "crispr + mice" for g in gaps))
        self.assertTrue(all(a.score >= b.score for a, b in zip(gaps, gaps[1:])))

    def test_triples(self):
        triples = self.finder.underexplored_intersections(size=3)
        self.assertTrue(triples)
        self.assertTrue(all(len(t.keywords) == 3 for t in triples))

    def test_unresolved_questions(self):
        qs = {q.title: q for q in self.finder.unresolved_questions()}
        self.assertIn("crispr", qs)
        self.assertEqual(qs["crispr"].score, 2.0)
        self.assertTrue(any("remain unclear" in e for e in qs["crispr"].evidence))

    def test_low_replication(self):
        topics = {t.title for t in self.finder.low_replication_topics()}
        self.assertIn("crispr", topics)
        self.assertNotIn("protein structure", topics)

    def test_negative_results(self):
        neg = self.finder.negative_results()
        self.assertEqual(neg[0].title, "Null CRISPR")
        self.assertIn("negative or null", neg[0].reason)
        self.assertIn("CRISPR meets ML", [n.title for n in neg])

    def test_opportunities_feed(self):
        feed = self.finder.opportunities_feed(["CRISPR"], ["mice"])
        self.assertTrue(feed)
        self.assertTrue(all("crispr" in o.reason.lower() for o in feed))
        self.assertTrue(all(o.reason.startswith("Matches your interests") for o in feed))
        self.assertTrue(all(a.score >= b.score for a, b in zip(feed, feed[1:])))
        self.assertIn("lab capabilities ['mice']", feed[0].reason)
        self.assertEqual(self.finder.opportunities_feed(["astronomy"]), [])
        with self.assertRaises(AssistantError):
            self.finder.opportunities_feed([])

    def test_empty_corpus(self):
        with self.assertRaises(AssistantError):
            GapFinder([])


if __name__ == "__main__":
    unittest.main()
