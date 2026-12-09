import json
import unittest

from graph import (
    AuthorExtractor, CitationExtractor, Document, ExtractionPipeline, Extractor, GraphError,
    KnowledgeGraph, Lexicon, LexiconExtractor, Mention, Person, Recommender, ToolExtractor,
    UserProfile, cosine, jaccard, normalize_doi, to_jsonld,
)

ADA = Person("Ada Lovelace", "MIT", "0000-0002-1825-0097")
BOB = Person("Bob Ray", "Stanford")
CY = Person("Cy Lee", "MIT")

NOTEBOOK_SRC = """import numpy as np
from sklearn.ensemble import RandomForestClassifier
import os
import pandas.io
library(Seurat)
# random forest on TP53 expression
"""


def build_corpus():
    return [
        Document("ds1", "dataset", "TP53 expression atlas", "Expression of p53 in breast cancer.",
                 [ADA], 2022, "oncology", "MIT", doi="10.5555/DS1", project="atlas",
                 funders=["NIH"], reproducibility=0.95),
        Document("prot1", "protocol", "CRISPR knockout protocol", "CRISPR screen for BRCA1.",
                 [BOB], 2022, "genomics", "Stanford", reproducibility=0.8),
        Document("p1", "paper", "TP53 in breast cancer",
                 "We study TP53 and BRCA1 in breast cancer using random forest. See doi:10.5555/ds1.",
                 [ADA, CY], 2023, "oncology", "MIT", doi="10.1000/P1", project="tumor-ml",
                 uses=["ds1", "prot1"], reproducibility=0.9),
        Document("p2", "paper", "Graphene sensors", "Graphene and perovskite films.",
                 [BOB], 2023, "materials", "Stanford", doi="10.1000/p2"),
        Document("nb1", "notebook", "Atlas analysis", NOTEBOOK_SRC, [CY], 2024, "oncology", "MIT",
                 project="tumor-ml", uses=["ds1"]),
        Document("p3", "paper", "KRAS and TP53 with transformers",
                 "A transformer model of TP53 and KRAS in lung cancer. Cites https://doi.org/10.1000/P1). "
                 "Builds on arXiv:2301.01234v2.", [CY, BOB], 2024, "oncology", "MIT",
                 project="lung", uses=["prot1"], reuses=["nb1"], reproducibility=0.6),
        Document("p4", "paper", "KRAS transformer follow up",
                 "transformer on KRAS signalling, see 10.1000/p1 and 10.5555/DS1.",
                 [BOB], 2024, "oncology", "Stanford", uses=["prot1"]),
    ]


def build_graph():
    g = KnowledgeGraph()
    for d in build_corpus():
        g.ingest(d)
    return g


class ExtractionTests(unittest.TestCase):
    def test_lexicon_concepts_with_ontology_ids(self):
        doc = build_corpus()[2]
        ids = {m.entity_id for m in LexiconExtractor().extract(doc)}
        self.assertTrue({"uniprot:P04637", "uniprot:P38398", "mesh:D001943", "algo:random-forest"} <= ids)

    def test_synonym_maps_to_same_id(self):
        doc = Document("x", "paper", "p53 study", "TP53 again")
        ms = ExtractionPipeline([LexiconExtractor()]).run(doc)
        self.assertEqual([m.entity_id for m in ms], ["uniprot:P04637"])
        self.assertEqual(ms[0].name, "TP53")

    def test_word_boundaries(self):
        doc = Document("x", "paper", "t", "EGFRX and pre-KRAS are not matches")
        self.assertEqual(LexiconExtractor().extract(doc), [])

    def test_custom_lexicon(self):
        lex = Lexicon("Custom", "material", {"MOF-5": ("pubchem:CID1", "MOF-5")})
        ms = LexiconExtractor([lex]).extract(Document("x", "paper", "t", "We grew mof-5 crystals."))
        self.assertEqual(ms[0].entity_id, "pubchem:CID1")

    def test_authors_and_affiliations(self):
        ms = AuthorExtractor().extract(build_corpus()[2])
        ids = [m.entity_id for m in ms]
        self.assertIn("author:ada-lovelace", ids)
        self.assertIn("org:mit", ids)

    def test_tools_from_imports(self):
        ms = ToolExtractor().extract(Document("nb", "notebook", "t", NOTEBOOK_SRC))
        names = [m.name for m in ms]
        self.assertEqual(names, sorted(names))
        for t in ("numpy", "scikit-learn", "pandas", "seurat"):
            self.assertIn(t, names)
        self.assertNotIn("os", names)

    def test_doi_normalization(self):
        self.assertEqual(normalize_doi("https://doi.org/10.1000/ABC.)"), "10.1000/abc")
        self.assertEqual(normalize_doi("doi:10.1/X;"), "10.1/x")

    def test_citations_doi_and_arxiv(self):
        doc = build_corpus()[5]
        ms = CitationExtractor().extract(doc)
        self.assertEqual([m.entity_id for m in ms], ["doi:10.1000/p1", "arxiv:2301.01234"])

    def test_self_doi_not_cited(self):
        doc = Document("x", "paper", "t", "Our DOI is 10.1/self.", doi="10.1/SELF")
        self.assertEqual(CitationExtractor().extract(doc), [])

    def test_pluggable_extractor(self):
        class FakeModel(Extractor):
            name = "model"

            def extract(self, doc):
                return [Mention("concept", "mesh:D000001", "Thing", doc.id, category="disease")]

        g = KnowledgeGraph(ExtractionPipeline([FakeModel()]))
        g.ingest(Document("x", "paper", "t", "anything"))
        self.assertIn("mesh:D000001", g.nodes)

    def test_unknown_kind_rejected(self):
        with self.assertRaises(GraphError):
            Document("x", "video", "t")

    def test_jsonld_paper(self):
        doc = build_corpus()[2]
        data = json.loads(to_jsonld(doc, ExtractionPipeline().run(doc)))
        self.assertEqual(data["@context"], "https://schema.org")
        self.assertEqual(data["@type"], "ScholarlyArticle")
        self.assertEqual(data["identifier"]["value"], "10.1000/p1")
        self.assertEqual(data["author"][0]["@type"], "Person")
        self.assertEqual(data["author"][0]["affiliation"]["name"], "MIT")
        terms = {t["@id"]: t for t in data["about"]}
        self.assertEqual(terms["uniprot:P04637"]["@type"], "DefinedTerm")
        self.assertEqual(terms["uniprot:P04637"]["inDefinedTermSet"], "uniprot")
        self.assertEqual(data["citation"][0]["url"], "https://doi.org/10.5555/ds1")

    def test_jsonld_dataset_and_tools(self):
        corpus = build_corpus()
        ds = json.loads(to_jsonld(corpus[0], ExtractionPipeline().run(corpus[0])))
        self.assertEqual(ds["@type"], "Dataset")
        self.assertEqual(ds["funder"][0]["name"], "NIH")
        nb = json.loads(to_jsonld(corpus[4], ExtractionPipeline().run(corpus[4])))
        self.assertIn({"@type": "SoftwareApplication", "name": "numpy"}, nb["mentions"])


class GraphTests(unittest.TestCase):
    def setUp(self):
        self.g = build_graph()

    def test_doi_citation_resolves_to_document(self):
        self.assertEqual(self.g.citing("ds1"), ["p1", "p4"])
        self.assertEqual(self.g.citing("doi:10.1000/P1"), ["p3", "p4"])
        self.assertNotIn("doi:10.5555/ds1", self.g.nodes)

    def test_placeholder_merged_when_cited_doc_arrives_later(self):
        g = KnowledgeGraph()
        g.ingest(Document("a", "paper", "A", "cites 10.9999/later."))
        self.assertIn("doi:10.9999/later", g.nodes)
        g.ingest(Document("b", "paper", "B", "", doi="10.9999/LATER"))
        self.assertNotIn("doi:10.9999/later", g.nodes)
        self.assertEqual(g.citing("b"), ["a"])

    def test_projects_citing_dataset(self):
        self.assertEqual(self.g.projects_citing("ds1"), ["project:tumor-ml"])

    def test_papers_using_protocol_filtered_by_domain(self):
        self.assertEqual(self.g.using("prot1"), ["p1", "p3", "p4"])
        self.assertEqual(self.g.using("prot1", domain="oncology", node_type="paper"), ["p1", "p3", "p4"])
        self.assertEqual(self.g.using("prot1", domain="genomics"), [])

    def test_reused_notebook(self):
        self.assertEqual(self.g.reused_by("nb1"), ["p3"])

    def test_filters(self):
        g = self.g
        self.assertEqual(g.filter_nodes("paper", institution="Stanford"), ["p2", "p4"])
        self.assertEqual(g.filter_nodes("paper", year_from=2024, year_to=2024), ["p3", "p4"])
        self.assertEqual(g.filter_nodes(min_citations=2), ["ds1", "p1"])
        self.assertEqual(g.filter_nodes(min_reproducibility=0.85), ["ds1", "p1"])
        self.assertEqual(g.filter_nodes("paper", domain="materials"), ["p2"])

    def test_shortest_path(self):
        path = self.g.shortest_path("mesh:D008175", "author:ada-lovelace")
        self.assertEqual(path[0], "mesh:D008175")
        self.assertEqual(path[-1], "author:ada-lovelace")
        self.assertEqual(path, ["mesh:D008175", "p3", "p1", "author:ada-lovelace"])
        self.assertEqual(path, self.g.shortest_path("mesh:D008175", "author:ada-lovelace"))

    def test_shortest_path_unreachable_and_unknown(self):
        g = KnowledgeGraph()
        g.ingest(Document("a", "paper", "A"))
        g.ingest(Document("b", "paper", "B"))
        self.assertEqual(g.shortest_path("a", "b"), [])
        with self.assertRaises(GraphError):
            g.shortest_path("a", "zzz")

    def test_explore_journey(self):
        j = self.g.explore("uniprot:P04637")
        self.assertIn("ds1", j["datasets"])
        self.assertIn("author:ada-lovelace", j["collaborators"])
        self.assertEqual(j["documents"], sorted(j["documents"]))

    def test_collaboration_graph(self):
        cg = self.g.collaboration_graph()
        self.assertEqual(cg["author:ada-lovelace"], {"author:cy-lee": 1})
        self.assertEqual(cg["author:cy-lee"]["author:bob-ray"], 1)

    def test_entity_page(self):
        page = self.g.entity_page("uniprot:P04637")
        self.assertEqual(page["type"], "concept")
        self.assertEqual(page["mentioned_in"], ["ds1", "nb1", "p1", "p3"])
        self.assertTrue(any("TP53" in c for c in page["contexts"]))
        ds = self.g.entity_page("doi:10.5555/DS1")
        self.assertEqual(ds["cited_by"], ["p1", "p4"])
        self.assertEqual(ds["used_by"], ["nb1", "p1"])

    def test_invalid_types_rejected(self):
        with self.assertRaises(GraphError):
            self.g.add_node("x", "planet", "x")
        with self.assertRaises(GraphError):
            self.g.add_edge("p1", "likes", "p2")

    def test_duplicate_edges_ignored(self):
        n = len(self.g.edges)
        self.g.add_edge("p1", "uses", "ds1")
        self.assertEqual(len(self.g.edges), n)


class RecommendationTests(unittest.TestCase):
    def setUp(self):
        self.g = build_graph()
        self.r = Recommender(self.g)

    def test_similarity_helpers(self):
        self.assertAlmostEqual(jaccard({"a", "b"}, {"b", "c"}), 1 / 3)
        self.assertEqual(jaccard(set(), set()), 0.0)
        self.assertAlmostEqual(cosine({"a": 1.0}, {"a": 2.0}), 1.0)
        self.assertEqual(cosine({"a": 1.0}, {}), 0.0)

    def test_co_citation(self):
        self.assertEqual(self.r.co_citation("ds1", "p1"), 1)

    def test_recommend_excludes_seen_and_has_reasons(self):
        prof = UserProfile("ada", interests=["uniprot:P04637"], cited=["ds1"], authored=["p1"])
        recs = self.r.recommend(prof, k=10)
        items = [x.item for x in recs]
        self.assertNotIn("ds1", items)
        self.assertNotIn("p1", items)
        self.assertIn("p3", items)
        self.assertTrue(all(x.reason for x in recs))
        self.assertEqual(recs, sorted(recs, key=lambda x: (-x.score, x.item)))

    def test_field_reason(self):
        prof = UserProfile("dan", interests=["uniprot:P01116"])
        recs = {x.item: x for x in self.r.recommend(prof, k=20)}
        self.assertEqual(recs["prot1"].reason, "Researchers in your field are using this method")

    def test_recommend_deterministic(self):
        prof = UserProfile("ada", interests=["uniprot:P04637"])
        self.assertEqual(self.r.recommend(prof), self.r.recommend(prof))

    def test_trends(self):
        tr = self.r.trends((2022, 2023), (2024, 2024))
        ids = [t[0] for t in tr]
        self.assertIn("uniprot:P01116", ids)
        self.assertIn("algo:transformer", ids)
        self.assertNotIn("uniprot:P04637", ids)
        kras = next(t for t in tr if t[0] == "uniprot:P01116")
        self.assertEqual(kras[1:3], (0, 2))

    def test_emerging_clusters(self):
        cl = self.r.emerging_clusters(2024)
        self.assertEqual(cl[0], (("algo:transformer", "uniprot:P01116"), 2))
        pairs = [p for p, _ in cl]
        self.assertNotIn(("mesh:D001943", "uniprot:P04637"), pairs)

    def test_weekly_digest(self):
        prof = UserProfile("ada", interests=["uniprot:P04637"], authored=["p1"])
        text = self.r.weekly_digest(prof, (2022, 2023), (2024, 2024))
        self.assertTrue(text.startswith("Weekly research digest for ada"))
        self.assertIn("Trending:", text)
        self.assertIn("KRAS: 0 -> 2 mentions", text)
        self.assertIn("Transformer + KRAS (2 documents)", text)
        self.assertEqual(text, self.r.weekly_digest(prof, (2022, 2023), (2024, 2024)))


if __name__ == "__main__":
    unittest.main()
