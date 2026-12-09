import json
import unittest
import urllib.parse

from ai_tools import (
    ArxivClient, CitationManager, CitationRecommender, EuropePmcClient, LocalRetriever, Paper,
    PaperSummarizer, PeerReviewAid, SemanticScholarClient, SummarizerError, TfIdfIndex,
    build_prompt, compliance_check, extract_pdf_text, format_reference, pdf_literal_text, jaccard, parse_sections,
    readability, shingles, similar_papers_widget, similarity_check, split_sentences,
    statistics_check, t_test_p, to_bibtex, z_test_p, TEMPLATES,
)

PAPER = """Soil microbes and drought

Abstract
Drought reduces crop yield across many regions. We tested whether soil microbes protect wheat during drought.
Inoculated wheat kept higher yield under drought stress.

Introduction
Wheat is a staple crop. Drought events are becoming more frequent. Soil microbes interact with plant roots.

Methods
We grew 120 wheat plants in greenhouse pots. Half of the pots received a microbial inoculant (Bacillus strain B7).
Watering was stopped for 21 days. Yield was measured at harvest.

Results
We found that inoculated wheat produced 23% more grain under drought than controls.
Root biomass increased significantly in inoculated plants. Leaf water content was also higher in inoculated wheat.

Discussion
These results suggest that microbial inoculants could help farmers protect wheat yield during drought.
The effect may depend on soil type. Future research should test inoculants in field trials across several soils.

References
Smith J. 2020. Drought and wheat. Nature Plants.
"""


class FakeLLM:
    def __init__(self):
        self.prompts = []

    def complete(self, prompt, max_words):
        self.prompts.append((prompt, max_words))
        return "  model summary  "


class TextUtilTests(unittest.TestCase):
    def test_sentences_keep_abbreviations(self):
        s = split_sentences("We used e.g. sodium. Results were clear (Fig. 2). Done.")
        self.assertEqual(len(s), 3)

    def test_sections(self):
        names = [n for n, _ in parse_sections(PAPER)]
        self.assertEqual(names, ["body", "abstract", "introduction", "methods", "results", "discussion",
                                 "references"])
        self.assertIn("results", [n for n, _ in parse_sections("2. Results\nWe found it.")])


class SummarizerTests(unittest.TestCase):
    def setUp(self):
        self.s = PaperSummarizer()

    def test_abstract_mode_prefers_results_over_methods(self):
        out = self.s.summarize(PAPER, "abstract", max_sentences=3)
        self.assertEqual(out.engine, "extractive")
        self.assertIn("23% more grain", out.text)
        self.assertNotIn("Watering was stopped", out.text)
        self.assertNotIn("Nature Plants", out.text)  # references ignored

    def test_key_points(self):
        out = self.s.summarize(PAPER, "executive")
        self.assertTrue(any("23% more grain" in f for f in out.key_findings))
        self.assertTrue(any("could help farmers" in i for i in out.implications))
        self.assertTrue(any("Future research" in n for n in out.next_steps))
        for label in ("Overview:", "Key findings:", "Implications:", "Next steps:"):
            self.assertIn(label, out.text)

    def test_layperson_simplifies(self):
        out = self.s.summarize("Results\nThe drug showed efficacy in vitro (n = 30, p < 0.01). "
                               "Participants reported fewer symptoms.", "layperson")
        self.assertIn("how well it works", out.text)
        self.assertIn("in the lab", out.text)
        self.assertNotIn("p < 0.01", out.text)
        self.assertIn("people", out.text)

    def test_bad_mode_and_empty(self):
        with self.assertRaises(SummarizerError):
            self.s.summarize(PAPER, "tweet")
        with self.assertRaises(SummarizerError):
            self.s.summarize("   ")

    def test_llm_backend_is_pluggable(self):
        llm = FakeLLM()
        out = PaperSummarizer(llm).summarize(PAPER, "layperson")
        self.assertEqual(out.text, "model summary")
        self.assertEqual(out.engine, "FakeLLM")
        self.assertIn("non-scientist", llm.prompts[0][0])
        self.assertTrue(out.key_findings)  # extractive key points still attached
        self.assertIn("executive summary", build_prompt("x", "executive"))

    def test_pdf_path(self):
        pdf = (b"%PDF-1.4\n1 0 obj<<>>stream\nBT (Results) Tj T* (We found that yield rose.) Tj ET\n"
               b"endstream endobj\n%%EOF")
        text = pdf_literal_text(pdf)
        self.assertIn("We found that yield rose.", text)
        self.assertEqual(extract_pdf_text(pdf, reader=lambda b: "injected"), "injected")
        self.assertEqual(PaperSummarizer().summarize_pdf(pdf, reader=lambda b: PAPER).mode, "abstract")
        with self.assertRaises(SummarizerError):
            extract_pdf_text(b"not a pdf")


class SimilarityTests(unittest.TestCase):
    def test_shingles_and_jaccard(self):
        a = shingles("one two three four five six", 3)
        self.assertEqual(len(a), 4)
        self.assertEqual(jaccard(a, a), 1.0)
        self.assertEqual(jaccard(a, set()), 0.0)

    def test_detects_copied_paragraph(self):
        source = ("Soil microbes interact with plant roots and can improve water uptake during long dry "
                  "periods in temperate farming systems.")
        manuscript = "Our study is new. " + source + " We add field data from three sites."
        hits = similarity_check(manuscript, {"doc1": source, "doc2": "Quantum dots emit light."})
        self.assertEqual(hits[0]["source"], "doc1")
        self.assertGreater(hits[0]["containment"], 0.5)
        self.assertEqual(len(hits), 1)
        report = PeerReviewAid(corpus={"doc1": source}).review(manuscript)
        self.assertTrue(any(i.category == "similarity" and i.severity == "error" for i in report.issues))


class ReadabilityTests(unittest.TestCase):
    def test_metrics(self):
        easy = readability("The cat sat. The dog ran. We like it.")
        hard = readability("Heterogeneous mitochondrial bioenergetic dysregulation characterizes "
                           "neurodegenerative pathophysiology.")
        self.assertGreater(easy["flesch_reading_ease"], hard["flesch_reading_ease"])
        self.assertEqual(easy["sentences"], 3)

    def test_long_and_passive(self):
        long_s = " ".join(["word"] * 40) + "."
        r = readability(long_s + " The samples were collected by the team. We ran the test.")
        self.assertEqual(len(r["long_sentences"]), 1)
        self.assertEqual(r["passive_sentences"], ["The samples were collected by the team."])

    def test_style_issues(self):
        rep = PeerReviewAid().review("We think the the result is very clear.")
        msgs = " ".join(i.message for i in rep.issues)
        self.assertIn("repeated word 'the'", msgs)
        self.assertIn("'very'", msgs)
        self.assertIn("opinion phrasing", msgs)


class StatisticsTests(unittest.TestCase):
    def test_t_and_z_distribution(self):
        self.assertAlmostEqual(t_test_p(2.0, 10), 0.0734, places=3)
        self.assertAlmostEqual(t_test_p(2.228, 10), 0.05, places=3)
        self.assertAlmostEqual(z_test_p(1.96), 0.05, places=3)

    def test_inconsistent_p_flagged(self):
        issues = statistics_check("Groups differed, t(10) = 2.00, p = 0.01, d = 0.8.")
        self.assertTrue(any("t(10) = 2.00 gives p = 0.07" in i.message for i in issues))
        ok = statistics_check("Groups differed, t(10) = 2.00, p = .07, d = 0.8. Also z = 3.5, p < .001, d = 1.")
        self.assertFalse([i for i in ok if i.severity == "error"])
        bad_z = statistics_check("z = 1.0, p < .05, 95% CI [0.1, 0.4].")
        self.assertTrue(any("z = 1.0" in i.message for i in bad_z))

    def test_p_zero_missing_effect_and_cluster(self):
        issues = statistics_check("Effect A was found (p = 0.000). Effect B held, p = 0.049. "
                                  "Effect C held, p = 0.043, 95% CI [0.1, 0.9].")
        msgs = [i.message for i in issues]
        self.assertTrue(any("p = 0.000" in m for m in msgs))
        self.assertEqual(sum("without an effect size" in m for m in msgs), 2)
        self.assertTrue(any("between 0.04 and 0.05" in m for m in msgs))


class ComplianceTests(unittest.TestCase):
    FULL = ("The study was approved by the university ethics committee and informed consent was obtained. "
            "Data availability: all data are available at https://zenodo.org/x. "
            "The authors declare no competing interests. Funding: supported by the National Science Foundation grant 123.")

    def test_all_present(self):
        found, issues = compliance_check(self.FULL, TEMPLATES["biology"])
        self.assertTrue(all(found[k] for k in ("ethics", "data_availability", "conflict_of_interest", "funding")))
        self.assertFalse([i for i in issues if i.severity == "error"])

    def test_templates_change_requirements(self):
        text = "Data are available on request. No conflict of interest. Funded by the DOE. Energy was 5.1 ± 0.2 eV."
        bio = PeerReviewAid("biology").review(text)
        phys = PeerReviewAid("physics").review(text)
        self.assertIn("missing ethics statement", [i.message for i in bio.issues])
        self.assertNotIn("missing ethics statement", [i.message for i in phys.issues])
        no_unc = PeerReviewAid("physics").review("Energy was 5.1 eV. Funded by the DOE.")
        self.assertIn("no measurement uncertainty reported", [i.message for i in no_unc.issues])
        social = PeerReviewAid("social_science").review(self.FULL)
        self.assertIn("consider adding a preregistration statement", [i.message for i in social.issues])
        with self.assertRaises(ValueError):
            PeerReviewAid("astrology")

    def test_report_shape_and_score(self):
        rep = PeerReviewAid("biology").review(self.FULL + " Yield rose, p = 0.000.")
        d = rep.to_dict()
        self.assertEqual(d["template"], "biology")
        self.assertLess(rep.score, 100)
        self.assertIn("statistics", rep.by_category())
        json.dumps(d)  # serializable for dashboards


CORPUS = [
    Paper("p1", "Microbial inoculants improve wheat drought tolerance", ["Jane A. Smith", "Bo Li"], 2021,
          "Nature Plants", "Bacterial inoculants raise wheat yield under drought stress.", "10.1/np.1", "7", "3",
          "100-110"),
    Paper("p2", "Graphene transistors at high frequency", ["Ravi Kumar"], 2019, "Physical Review B",
          "We report graphene transistors operating at terahertz frequency.", "10.1/prb.2", "99", "", "1-9"),
    Paper("p3", "Root microbiome and soil water", ["Ana Costa", "Lee Park", "Tom Ng"], 2020, "ISME Journal",
          "The root microbiome changes soil water retention and drought response in crops.", "10.1/isme.3"),
    Paper("p4", "Deep learning for protein folding", ["Kim Ho"], 2022, "Science",
          "Neural networks predict protein structure.", "10.1/sci.4"),
]

S2_SAMPLE = {"total": 1, "data": [{"paperId": "abc", "title": "Drought tolerance from soil bacteria",
                                   "authors": [{"name": "Maria Rossi"}], "year": 2018, "venue": "Plant Cell",
                                   "abstract": "Soil bacteria confer drought tolerance to wheat.",
                                   "externalIds": {"DOI": "10.9/pc.1"},
                                   "journal": {"name": "Plant Cell", "volume": "30", "pages": " 5-12"}}]}
ARXIV_SAMPLE = """<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
 <entry><id>http://arxiv.org/abs/2101.00001v1</id><published>2021-01-01T00:00:00Z</published>
  <title>Modeling crop drought
   with microbes</title><summary>A model of microbes and wheat drought yield.</summary>
  <author><name>Ken Adams</name></author><author><name>Sue Bell</name></author></entry>
</feed>"""
EPMC_SAMPLE = {"resultList": {"result": [{"id": "123", "title": "Wheat rhizobacteria under drought.",
                                          "authorString": "Chen X, Gupta R.", "pubYear": "2017",
                                          "journalTitle": "Front Microbiol", "doi": "10.3/fm.9",
                                          "abstractText": "<p>Rhizobacteria help wheat survive drought.</p>",
                                          "journalVolume": "8", "issue": "2", "pageInfo": "44-50"}]}}


class RetrieverTests(unittest.TestCase):
    def test_tfidf_local(self):
        idx = TfIdfIndex({p.id: p.text for p in CORPUS})
        top = idx.query("wheat drought microbes", 2)
        self.assertEqual([t[0] for t in top][0], "p1")
        self.assertNotIn("p2", [t[0] for t in top])

    def test_semantic_scholar(self):
        c = SemanticScholarClient()
        url = c.build_url("soil microbes protect wheat during drought", 5)
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        self.assertTrue(url.startswith("https://api.semanticscholar.org/graph/v1/paper/search?"))
        self.assertEqual(q["limit"], ["5"])
        self.assertIn("wheat", q["query"][0])
        papers = c.parse(json.dumps(S2_SAMPLE))
        self.assertEqual((papers[0].doi, papers[0].pages, papers[0].venue), ("10.9/pc.1", "5-12", "Plant Cell"))
        with self.assertRaises(RuntimeError):
            c.search("x")
        self.assertEqual(SemanticScholarClient(lambda u: json.dumps(S2_SAMPLE)).search("x")[0].id, "s2:abc")

    def test_arxiv(self):
        c = ArxivClient()
        self.assertIn("search_query=all%3Awheat", c.build_url("wheat drought", 3))
        p = c.parse(ARXIV_SAMPLE)[0]
        self.assertEqual(p.id, "arxiv:2101.00001v1")
        self.assertEqual(p.title, "Modeling crop drought with microbes")
        self.assertEqual((p.year, p.authors), (2021, ["Ken Adams", "Sue Bell"]))

    def test_europe_pmc(self):
        c = EuropePmcClient()
        self.assertIn("format=json", c.build_url("wheat"))
        p = c.parse(EPMC_SAMPLE)[0]
        self.assertEqual(p.authors, ["Chen X", "Gupta R"])
        self.assertEqual(p.abstract, "Rhizobacteria help wheat survive drought.")
        self.assertEqual(format_reference(p, "apa").split(" (")[0], "Chen, X., & Gupta, R.")

    def test_recommender_merges_and_ranks(self):
        rec = CitationRecommender([
            LocalRetriever(CORPUS),
            SemanticScholarClient(lambda u: json.dumps(S2_SAMPLE)),
            ArxivClient(lambda u: ARXIV_SAMPLE),
            EuropePmcClient(),  # no fetcher: skipped, not fatal
        ])
        out = rec.recommend(document=PAPER, highlighted="soil bacteria give wheat drought tolerance", k=4)
        ids = [p.id for p, _ in out]
        self.assertIn("s2:abc", ids[:2])
        self.assertNotIn("p2", ids)
        self.assertEqual(out, sorted(out, key=lambda x: -x[1]))
        excl = rec.recommend(highlighted="wheat drought", exclude=["p1"])
        self.assertNotIn("p1", [p.id for p, _ in excl])
        self.assertEqual(rec.recommend(), [])


class FormattingTests(unittest.TestCase):
    def test_styles(self):
        p = CORPUS[0]
        self.assertEqual(format_reference(p, "apa"),
                         "Smith, J. A., & Li, B. (2021). Microbial inoculants improve wheat drought tolerance. "
                         "Nature Plants, 7(3), 100-110. https://doi.org/10.1/np.1")
        self.assertEqual(format_reference(p, "mla"),
                         'Smith, Jane A., and Bo Li. "Microbial inoculants improve wheat drought tolerance." '
                         "Nature Plants, vol. 7, no. 3, 2021, pp. 100-110. https://doi.org/10.1/np.1.")
        self.assertEqual(format_reference(p, "nature"),
                         "Smith, J. A. & Li, B. Microbial inoculants improve wheat drought tolerance. "
                         "Nature Plants 7, 100-110 (2021). https://doi.org/10.1/np.1")
        self.assertIn("Costa, Ana, et al.", format_reference(CORPUS[2], "mla"))
        with self.assertRaises(ValueError):
            format_reference(p, "chicago-ish")

    def test_bibtex(self):
        bib = to_bibtex([CORPUS[0]])
        self.assertTrue(bib.startswith("@article{smith2021microbial,"))
        self.assertIn("author = {Smith, Jane A. and Li, Bo}", bib)
        self.assertIn("pages = {100--110}", bib)

    def test_insert_citation(self):
        m = CitationManager("nature")
        text = "Microbes help wheat."
        t1 = m.insert(text, len("Microbes help wheat"), CORPUS[0])
        self.assertEqual(t1, "Microbes help wheat [1].")
        t2 = m.insert(t1, 8, CORPUS[2])
        self.assertEqual(t2, "Microbes [2] help wheat [1].")
        m.insert(t2, 0, CORPUS[0])  # same paper keeps number 1
        self.assertEqual(len(m.references), 2)
        self.assertTrue(m.bibliography()[0].startswith("1. Smith, J. A."))
        apa = CitationManager("apa")
        self.assertEqual(apa.insert("See this.", 8, CORPUS[2]), "See this (Costa et al., 2020).")
        self.assertEqual(apa.insert("x", 1, CORPUS[0]), "x (Smith & Li, 2021)")
        with self.assertRaises(ValueError):
            apa.insert("x", 5, CORPUS[0])

    def test_similar_papers_widget(self):
        w = similar_papers_widget(CORPUS[0], CORPUS, k=3)
        self.assertEqual(w[0]["id"], "p3")
        self.assertNotIn("p1", [x["id"] for x in w])
        self.assertEqual(w[0]["link"], "https://doi.org/10.1/isme.3")
        self.assertIn("reference", w[0])


if __name__ == "__main__":
    unittest.main()
