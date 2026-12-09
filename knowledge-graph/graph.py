"""Scientific knowledge graph for SCIBASE (issue #17).

Standard library only. Three parts:
  1. Entity extraction from uploaded papers, datasets, notebooks and
     protocols: concepts from pluggable lexicons, authors and affiliations,
     tools and libraries, DOIs and arXiv ids. Output is schema.org JSON-LD.
  2. Knowledge navigation over an in-memory typed property graph: citation
     and usage queries, filters, BFS exploration paths, collaboration graph.
  3. Research recommendations from user activity using co-citation and
     concept similarity, plus trend detection, emerging clusters and a
     plain text weekly digest.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple


class GraphError(ValueError):
    pass


NODE_TYPES = {"author", "concept", "tool", "dataset", "protocol", "funder",
              "project", "paper", "notebook"}
EDGE_TYPES = {"cites", "uses", "authored_by", "reuses", "funded_by", "mentions",
              "affiliated_with", "part_of"}
DOC_KINDS = {"paper", "dataset", "notebook", "protocol"}


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


# ---------------------------------------------------------------------------
# Input records
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Person:
    name: str
    affiliation: Optional[str] = None
    orcid: Optional[str] = None


@dataclass
class Document:
    id: str
    kind: str  # paper | dataset | notebook | protocol
    title: str
    text: str = ""
    authors: List[Person] = field(default_factory=list)
    year: Optional[int] = None
    domain: Optional[str] = None
    institution: Optional[str] = None
    doi: Optional[str] = None
    project: Optional[str] = None
    funders: List[str] = field(default_factory=list)
    uses: List[str] = field(default_factory=list)    # ids of datasets/protocols used
    reuses: List[str] = field(default_factory=list)  # ids of notebooks/datasets reused
    reproducibility: Optional[float] = None

    def __post_init__(self):
        if self.kind not in DOC_KINDS:
            raise GraphError(f"unknown document kind: {self.kind}")


@dataclass(frozen=True)
class Mention:
    entity_type: str      # concept | author | tool | citation
    entity_id: str        # e.g. "uniprot:P04637", "tool:numpy", "doi:10.1/x"
    name: str
    source: str           # document id
    context: str = ""
    category: str = ""    # gene | disease | material | algorithm | affiliation ...


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------

@dataclass
class Lexicon:
    """Dictionary of surface forms mapped to (ontology id, canonical name)."""
    name: str
    category: str
    terms: Dict[str, Tuple[str, str]]

    def __post_init__(self):
        alts = sorted(self.terms, key=lambda t: (-len(t), t))
        self._re = re.compile(r"(?<![\w-])(" + "|".join(re.escape(t) for t in alts) + r")(?![\w-])",
                              re.IGNORECASE) if alts else None
        self._lower = {t.lower(): v for t, v in self.terms.items()}

    def find(self, text: str) -> List[Tuple[str, str, int]]:
        if not self._re:
            return []
        out = []
        for m in self._re.finditer(text):
            ident, canon = self._lower[m.group(1).lower()]
            out.append((ident, canon, m.start()))
        return out


SAMPLE_LEXICONS = [
    Lexicon("UniProt", "gene", {
        "TP53": ("uniprot:P04637", "TP53"), "p53": ("uniprot:P04637", "TP53"),
        "BRCA1": ("uniprot:P38398", "BRCA1"), "EGFR": ("uniprot:P00533", "EGFR"),
        "KRAS": ("uniprot:P01116", "KRAS"),
    }),
    Lexicon("MeSH", "disease", {
        "breast cancer": ("mesh:D001943", "Breast Neoplasms"),
        "lung cancer": ("mesh:D008175", "Lung Neoplasms"),
        "diabetes": ("mesh:D003920", "Diabetes Mellitus"),
        "alzheimer's disease": ("mesh:D000544", "Alzheimer Disease"),
    }),
    Lexicon("PubChem", "material", {
        "graphene": ("pubchem:CID123591", "Graphene"),
        "perovskite": ("pubchem:CID14794", "Perovskite"),
        "cisplatin": ("pubchem:CID5702198", "Cisplatin"),
    }),
    Lexicon("Algorithms", "algorithm", {
        "random forest": ("algo:random-forest", "Random Forest"),
        "transformer": ("algo:transformer", "Transformer"),
        "CRISPR": ("algo:crispr", "CRISPR"),
        "gradient boosting": ("algo:gradient-boosting", "Gradient Boosting"),
    }),
]

KNOWN_TOOLS = {"numpy", "pandas", "scipy", "scikit-learn", "sklearn", "pytorch", "torch",
               "tensorflow", "biopython", "matplotlib", "seurat", "gromacs", "imagej", "r"}
SKIP_IMPORTS = {"os", "sys", "re", "json", "math", "collections", "itertools",
                "typing", "pathlib", "__future__", "dataclasses", "datetime", "random"}
TOOL_ALIASES = {"sklearn": "scikit-learn", "torch": "pytorch", "bio": "biopython"}

DOI_RE = re.compile(r"\b(10\.\d{4,9}/[^\s\"'<>]+)", re.IGNORECASE)
ARXIV_RE = re.compile(r"\barxiv:\s*(\d{4}\.\d{4,5})(v\d+)?", re.IGNORECASE)
IMPORT_RE = re.compile(r"^\s*(?:import\s+([\w\.]+)|from\s+([\w\.]+)\s+import)", re.MULTILINE)
LIBRARY_RE = re.compile(r"\blibrary\(\s*([\w\.]+)\s*\)")


def normalize_doi(raw: str) -> str:
    doi = raw.strip()
    doi = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:\s*)", "", doi, flags=re.IGNORECASE)
    doi = doi.rstrip(".,;:)]}>'\"")
    return doi.lower()


def _context(text: str, pos: int, width: int = 40) -> str:
    return " ".join(text[max(0, pos - width): pos + width].split())


class Extractor:
    """Interface. Subclass and override extract(); a fine tuned NLP model can
    be wrapped the same way and dropped into ExtractionPipeline."""
    name = "base"

    def extract(self, doc: Document) -> List[Mention]:
        raise NotImplementedError


class LexiconExtractor(Extractor):
    name = "lexicon"

    def __init__(self, lexicons: Sequence[Lexicon] = tuple(SAMPLE_LEXICONS)):
        self.lexicons = list(lexicons)

    def extract(self, doc):
        text = f"{doc.title}\n{doc.text}"
        out = []
        for lex in self.lexicons:
            for ident, canon, pos in lex.find(text):
                out.append(Mention("concept", ident, canon, doc.id, _context(text, pos), lex.category))
        return out


class AuthorExtractor(Extractor):
    name = "authors"

    def extract(self, doc):
        out = []
        for p in doc.authors:
            out.append(Mention("author", f"author:{slug(p.name)}", p.name, doc.id, category="person"))
            if p.affiliation:
                out.append(Mention("author", f"org:{slug(p.affiliation)}", p.affiliation, doc.id,
                                   category="affiliation", context=p.name))
        return out


class ToolExtractor(Extractor):
    name = "tools"

    def __init__(self, known: Iterable[str] = KNOWN_TOOLS):
        self.known = {k.lower() for k in known}

    def extract(self, doc):
        found: Dict[str, str] = {}
        for m in IMPORT_RE.finditer(doc.text):
            mod = (m.group(1) or m.group(2) or "").split(".")[0].lower()
            if mod in SKIP_IMPORTS:
                continue
            found.setdefault(TOOL_ALIASES.get(mod, mod), "import")
        for m in LIBRARY_RE.finditer(doc.text):
            found.setdefault(m.group(1).lower(), "library()")
        for word in re.findall(r"[A-Za-z][\w\-]+", doc.text):
            w = word.lower()
            if w in self.known and len(w) > 1:
                found.setdefault(TOOL_ALIASES.get(w, w), "mention")
        return [Mention("tool", f"tool:{t}", t, doc.id, how, "software")
                for t, how in sorted(found.items())]


class CitationExtractor(Extractor):
    name = "citations"

    def extract(self, doc):
        seen, out = set(), []
        for m in DOI_RE.finditer(doc.text):
            doi = normalize_doi(m.group(1))
            if doi != (doc.doi or "").lower() and doi not in seen:
                seen.add(doi)
                out.append(Mention("citation", f"doi:{doi}", doi, doc.id, _context(doc.text, m.start()), "doi"))
        for m in ARXIV_RE.finditer(doc.text):
            aid = m.group(1)
            if aid not in seen:
                seen.add(aid)
                out.append(Mention("citation", f"arxiv:{aid}", aid, doc.id, _context(doc.text, m.start()), "arxiv"))
        return out


class ExtractionPipeline:
    def __init__(self, extractors: Optional[Sequence[Extractor]] = None):
        self.extractors = list(extractors) if extractors is not None else [
            LexiconExtractor(), AuthorExtractor(), ToolExtractor(), CitationExtractor()]

    def run(self, doc: Document) -> List[Mention]:
        out, seen = [], set()
        for ex in self.extractors:
            for m in ex.extract(doc):
                key = (m.entity_type, m.entity_id, m.category)
                if key not in seen:
                    seen.add(key)
                    out.append(m)
        return out


SCHEMA_TYPES = {"paper": "ScholarlyArticle", "dataset": "Dataset",
                "notebook": "SoftwareSourceCode", "protocol": "HowTo"}


def to_jsonld(doc: Document, mentions: Sequence[Mention]) -> str:
    obj: Dict[str, Any] = {
        "@context": "https://schema.org",
        "@type": SCHEMA_TYPES[doc.kind],
        "@id": doc.id,
        "name": doc.title,
    }
    if doc.doi:
        obj["identifier"] = {"@type": "PropertyValue", "propertyID": "DOI", "value": normalize_doi(doc.doi)}
    if doc.year:
        obj["datePublished"] = str(doc.year)
    authors = []
    for p in doc.authors:
        a = {"@type": "Person", "name": p.name}
        if p.affiliation:
            a["affiliation"] = {"@type": "Organization", "name": p.affiliation}
        if p.orcid:
            a["identifier"] = f"https://orcid.org/{p.orcid}"
        authors.append(a)
    if authors:
        obj["author"] = authors
    about = [{"@type": "DefinedTerm", "@id": m.entity_id, "name": m.name,
              "termCode": m.entity_id.split(":", 1)[1], "inDefinedTermSet": m.entity_id.split(":", 1)[0],
              "additionalType": m.category}
             for m in mentions if m.entity_type == "concept"]
    if about:
        obj["about"] = about
    tools = [{"@type": "SoftwareApplication", "name": m.name} for m in mentions if m.entity_type == "tool"]
    if tools:
        obj["mentions"] = tools
    cites = [{"@type": "CreativeWork", "@id": m.entity_id,
              "url": f"https://doi.org/{m.name}" if m.category == "doi" else f"https://arxiv.org/abs/{m.name}"}
             for m in mentions if m.entity_type == "citation"]
    if cites:
        obj["citation"] = cites
    if doc.funders:
        obj["funder"] = [{"@type": "Organization", "name": f} for f in doc.funders]
    return json.dumps(obj, indent=2, sort_keys=True)


# ---------------------------------------------------------------------------
# Graph
# ---------------------------------------------------------------------------

@dataclass
class Node:
    id: str
    type: str
    label: str
    props: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Edge:
    src: str
    type: str
    dst: str
    year: Optional[int] = None
    context: str = ""


class KnowledgeGraph:
    def __init__(self, pipeline: Optional[ExtractionPipeline] = None):
        self.pipeline = pipeline or ExtractionPipeline()
        self.nodes: Dict[str, Node] = {}
        self.edges: List[Edge] = []
        self._out: Dict[str, List[Edge]] = defaultdict(list)
        self._in: Dict[str, List[Edge]] = defaultdict(list)
        self._doi_alias: Dict[str, str] = {}
        self._edge_keys: Set[Tuple[str, str, str]] = set()

    # -- building -----------------------------------------------------------
    def add_node(self, node_id: str, node_type: str, label: str, **props) -> Node:
        if node_type not in NODE_TYPES:
            raise GraphError(f"unknown node type: {node_type}")
        node = self.nodes.get(node_id)
        if node is None:
            node = self.nodes[node_id] = Node(node_id, node_type, label, {})
        node.props.update({k: v for k, v in props.items() if v is not None})
        return node

    def add_edge(self, src: str, etype: str, dst: str, year=None, context="") -> None:
        if etype not in EDGE_TYPES:
            raise GraphError(f"unknown edge type: {etype}")
        for n in (src, dst):
            if n not in self.nodes:
                raise GraphError(f"unknown node: {n}")
        if (src, etype, dst) in self._edge_keys:
            return
        self._edge_keys.add((src, etype, dst))
        e = Edge(src, etype, dst, year, context)
        self.edges.append(e)
        self._out[src].append(e)
        self._in[dst].append(e)

    def resolve(self, ref: str) -> str:
        if ref.startswith("doi:"):
            return self._doi_alias.get(ref[4:].lower(), ref)
        return self._doi_alias.get(ref.lower(), ref)

    def ingest(self, doc: Document) -> List[Mention]:
        """Extract entities from a document and link them into the graph."""
        mentions = self.pipeline.run(doc)
        self.add_node(doc.id, doc.kind, doc.title, year=doc.year, domain=doc.domain,
                      institution=doc.institution, reproducibility=doc.reproducibility,
                      doi=normalize_doi(doc.doi) if doc.doi else None)
        if doc.doi:
            doi = normalize_doi(doc.doi)
            self._doi_alias[doi] = doc.id
            if f"doi:{doi}" in self.nodes:  # earlier placeholder: move its edges
                self._merge(f"doi:{doi}", doc.id)
        if doc.project:
            self.add_node(f"project:{doc.project}", "project", doc.project)
            self.add_edge(doc.id, "part_of", f"project:{doc.project}", doc.year)
        for f in doc.funders:
            self.add_node(f"funder:{slug(f)}", "funder", f)
            self.add_edge(doc.id, "funded_by", f"funder:{slug(f)}", doc.year)
        for ref in doc.uses:
            self._link(doc, "uses", ref)
        for ref in doc.reuses:
            self._link(doc, "reuses", ref)
        for m in mentions:
            if m.entity_type == "concept":
                self.add_node(m.entity_id, "concept", m.name, category=m.category)
                self.add_edge(doc.id, "mentions", m.entity_id, doc.year, m.context)
            elif m.entity_type == "tool":
                self.add_node(m.entity_id, "tool", m.name)
                self.add_edge(doc.id, "uses", m.entity_id, doc.year, m.context)
            elif m.entity_type == "citation":
                self._link(doc, "cites", m.entity_id, m.context)
        for p in doc.authors:
            aid = f"author:{slug(p.name)}"
            self.add_node(aid, "author", p.name, orcid=p.orcid, institution=p.affiliation)
            self.add_edge(doc.id, "authored_by", aid, doc.year)
        return mentions

    def _link(self, doc, etype, ref, context=""):
        target = self.resolve(ref)
        if target not in self.nodes:
            self.add_node(target, "paper", target, placeholder=True)
        self.add_edge(doc.id, etype, target, doc.year, context)

    def _merge(self, old: str, new: str) -> None:
        moved = [e for e in self.edges if e.src == old or e.dst == old]
        self.edges = [e for e in self.edges if e not in moved]
        self._edge_keys = {(e.src, e.type, e.dst) for e in self.edges}
        self._out, self._in = defaultdict(list), defaultdict(list)
        for e in self.edges:
            self._out[e.src].append(e)
            self._in[e.dst].append(e)
        del self.nodes[old]
        for e in moved:
            self.add_edge(new if e.src == old else e.src, e.type, new if e.dst == old else e.dst,
                          e.year, e.context)

    # -- basic access -------------------------------------------------------
    def incoming(self, node_id: str, etype: Optional[str] = None) -> List[Edge]:
        return [e for e in self._in.get(node_id, []) if etype is None or e.type == etype]

    def outgoing(self, node_id: str, etype: Optional[str] = None) -> List[Edge]:
        return [e for e in self._out.get(node_id, []) if etype is None or e.type == etype]

    def citation_count(self, node_id: str) -> int:
        return len(self.incoming(self.resolve(node_id), "cites"))

    # -- queries ------------------------------------------------------------
    def citing(self, target: str) -> List[str]:
        return sorted({e.src for e in self.incoming(self.resolve(target), "cites")})

    def projects_citing(self, target: str) -> List[str]:
        """All projects that have at least one document citing or using target."""
        tid = self.resolve(target)
        docs = {e.src for e in self.incoming(tid) if e.type in ("cites", "uses", "reuses")}
        return sorted({e.dst for d in docs for e in self.outgoing(d, "part_of")})

    def using(self, target: str, domain: Optional[str] = None, node_type: Optional[str] = None) -> List[str]:
        out = set()
        for e in self.incoming(self.resolve(target), "uses"):
            n = self.nodes[e.src]
            if domain and n.props.get("domain") != domain:
                continue
            if node_type and n.type != node_type:
                continue
            out.add(e.src)
        return sorted(out)

    def reused_by(self, target: str) -> List[str]:
        return sorted({e.src for e in self.incoming(self.resolve(target), "reuses")})

    def filter_nodes(self, node_type: Optional[str] = None, domain: Optional[str] = None,
                     institution: Optional[str] = None, year_from: Optional[int] = None,
                     year_to: Optional[int] = None, min_citations: int = 0,
                     min_reproducibility: Optional[float] = None) -> List[str]:
        out = []
        for nid in sorted(self.nodes):
            n = self.nodes[nid]
            p = n.props
            if node_type and n.type != node_type:
                continue
            if domain and p.get("domain") != domain:
                continue
            if institution and p.get("institution") != institution:
                continue
            year = p.get("year")
            if year_from is not None and (year is None or year < year_from):
                continue
            if year_to is not None and (year is None or year > year_to):
                continue
            if self.citation_count(nid) < min_citations:
                continue
            if min_reproducibility is not None and (p.get("reproducibility") is None
                                                    or p["reproducibility"] < min_reproducibility):
                continue
            out.append(nid)
        return out

    def neighbors(self, node_id: str, edge_types: Optional[Set[str]] = None) -> List[str]:
        out = {e.dst for e in self._out.get(node_id, []) if not edge_types or e.type in edge_types}
        out |= {e.src for e in self._in.get(node_id, []) if not edge_types or e.type in edge_types}
        return sorted(out)

    def shortest_path(self, start: str, goal: str, edge_types: Optional[Set[str]] = None) -> List[str]:
        """Undirected BFS. Neighbors are visited in sorted order so ties are stable."""
        start, goal = self.resolve(start), self.resolve(goal)
        if start not in self.nodes or goal not in self.nodes:
            raise GraphError("unknown node in path query")
        prev: Dict[str, Optional[str]] = {start: None}
        q = deque([start])
        while q:
            cur = q.popleft()
            if cur == goal:
                path = []
                while cur is not None:
                    path.append(cur)
                    cur = prev[cur]
                return path[::-1]
            for nb in self.neighbors(cur, edge_types):
                if nb not in prev:
                    prev[nb] = cur
                    q.append(nb)
        return []

    def explore(self, concept: str) -> Dict[str, List[str]]:
        """Exploration journey: concept -> documents and datasets -> collaborators."""
        docs = sorted({e.src for e in self.incoming(concept, "mentions")})
        datasets = sorted({d for d in docs if self.nodes[d].type == "dataset"} |
                          {e.dst for d in docs for e in self.outgoing(d, "uses")
                           if self.nodes[e.dst].type == "dataset"})
        people = sorted({e.dst for d in docs + datasets for e in self.outgoing(d, "authored_by")})
        return {"documents": docs, "datasets": datasets, "collaborators": people}

    def collaboration_graph(self) -> Dict[str, Dict[str, int]]:
        pairs: Dict[str, Counter] = defaultdict(Counter)
        for nid in sorted(self.nodes):
            authors = sorted(e.dst for e in self.outgoing(nid, "authored_by"))
            for a in authors:
                for b in authors:
                    if a != b:
                        pairs[a][b] += 1
        return {a: dict(sorted(c.items())) for a, c in sorted(pairs.items())}

    def entity_page(self, node_id: str) -> Dict[str, object]:
        nid = self.resolve(node_id)
        if nid not in self.nodes:
            raise GraphError(f"unknown node: {node_id}")
        n = self.nodes[nid]
        inc = sorted(self.incoming(nid), key=lambda e: (e.type, e.src))
        return {
            "id": nid, "type": n.type, "label": n.label, "props": dict(sorted(n.props.items())),
            "mentioned_in": sorted({e.src for e in inc if e.type == "mentions"}),
            "cited_by": sorted({e.src for e in inc if e.type == "cites"}),
            "used_by": sorted({e.src for e in inc if e.type in ("uses", "reuses")}),
            "contexts": [e.context for e in inc if e.context],
            "outgoing": sorted((e.type, e.dst) for e in self.outgoing(nid)),
        }


# ---------------------------------------------------------------------------
# Recommendations and trends
# ---------------------------------------------------------------------------

@dataclass
class UserProfile:
    user: str
    interests: List[str] = field(default_factory=list)  # concept ids
    cited: List[str] = field(default_factory=list)       # node ids or DOIs
    viewed: List[str] = field(default_factory=list)
    authored: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class Recommendation:
    item: str
    score: float
    reason: str


def jaccard(a: Set[str], b: Set[str]) -> float:
    return len(a & b) / len(a | b) if a | b else 0.0


def cosine(a: Dict[str, float], b: Dict[str, float]) -> float:
    dot = sum(v * b.get(k, 0.0) for k, v in a.items())
    na = math.sqrt(sum(v * v for v in a.values()))
    nb = math.sqrt(sum(v * v for v in b.values()))
    return dot / (na * nb) if na and nb else 0.0


class Recommender:
    ITEM_TYPES = {"paper", "dataset", "notebook", "protocol", "tool"}

    def __init__(self, graph: KnowledgeGraph):
        self.g = graph

    def concepts_of(self, nid: str) -> Set[str]:
        return {e.dst for e in self.g.outgoing(nid, "mentions")}

    def co_citation(self, a: str, b: str) -> int:
        ca = {e.src for e in self.g.incoming(a, "cites")}
        cb = {e.src for e in self.g.incoming(b, "cites")}
        return len(ca & cb)

    def recommend(self, profile: UserProfile, k: int = 5) -> List[Recommendation]:
        g = self.g
        seen = {g.resolve(x) for x in profile.cited + profile.viewed + profile.authored}
        interests = set(profile.interests)
        for d in profile.authored + profile.viewed:
            interests |= self.concepts_of(g.resolve(d))
        user_vec = {c: 1.0 for c in interests}
        cited = [g.resolve(c) for c in profile.cited]
        field_docs = {e.src for c in interests for e in g.incoming(c, "mentions")} - seen
        recs = []
        for nid in sorted(g.nodes):
            n = g.nodes[nid]
            if nid in seen or n.type not in self.ITEM_TYPES or n.props.get("placeholder"):
                continue
            scores = {}
            cc = sum(self.co_citation(nid, c) for c in cited)
            if cc:
                scores["cocite"] = (0.5 * cc, f"Often cited together with work you cite ({cc} shared citers)")
            sim = cosine({c: 1.0 for c in self.concepts_of(nid)}, user_vec)
            if sim:
                shared = sorted(g.nodes[c].label for c in self.concepts_of(nid) & interests)
                scores["concept"] = (sim, f"Matches your interests: {', '.join(shared)}")
            peers = len({e.src for e in g.incoming(nid) if e.type in ("cites", "uses")} & field_docs)
            if peers:
                verb = "using this tool" if n.type == "tool" else (
                    "using this method" if n.type == "protocol" else "citing this work")
                scores["field"] = (0.3 * peers, f"Researchers in your field are {verb}")
            if not scores:
                continue
            total = round(sum(s for s, _ in scores.values()), 4)
            best = max(scores.values(), key=lambda t: (t[0], t[1]))[1]
            recs.append(Recommendation(nid, total, best))
        recs.sort(key=lambda r: (-r.score, r.item))
        return recs[:k]

    def mention_counts(self, start: int, end: int) -> Counter:
        c = Counter()
        for e in self.g.edges:
            if e.type in ("mentions", "uses") and e.year is not None and start <= e.year <= end:
                c[e.dst] += 1
        return c

    def trends(self, prev: Tuple[int, int], cur: Tuple[int, int], min_count: int = 2) -> List[Tuple[str, int, int, float]]:
        """(entity, previous count, current count, growth ratio) sorted by growth."""
        a, b = self.mention_counts(*prev), self.mention_counts(*cur)
        out = []
        for nid in sorted(set(a) | set(b)):
            if b[nid] < min_count or b[nid] <= a[nid]:
                continue
            growth = round((b[nid] - a[nid]) / max(a[nid], 1), 4)
            out.append((nid, a[nid], b[nid], growth))
        out.sort(key=lambda t: (-t[3], -t[2], t[0]))
        return out

    def emerging_clusters(self, since: int, min_support: int = 2) -> List[Tuple[Tuple[str, str], int]]:
        """Concept pairs co-mentioned in at least min_support documents from `since`
        on, and never co-mentioned before it."""
        recent, older = Counter(), Counter()
        for nid in sorted(self.g.nodes):
            year = self.g.nodes[nid].props.get("year")
            if not isinstance(year, int):
                continue
            cs = sorted(self.concepts_of(nid))
            pairs = [(x, y) for i, x in enumerate(cs) for y in cs[i + 1:]]
            (recent if year >= since else older).update(pairs)
        out = [(p, n) for p, n in recent.items() if n >= min_support and older[p] == 0]
        out.sort(key=lambda t: (-t[1], t[0]))
        return out

    def weekly_digest(self, profile: UserProfile, prev: Tuple[int, int], cur: Tuple[int, int], k: int = 5) -> str:
        g = self.g
        lines = [f"Weekly research digest for {profile.user}", "", "Recommended for you:"]
        recs = self.recommend(profile, k)
        lines += [f"  {i}. {g.nodes[r.item].label} [{r.item}]: {r.reason}" for i, r in enumerate(recs, 1)] or ["  nothing new"]
        lines += ["", "Trending:"]
        tr = self.trends(prev, cur)[:k]
        lines += [f"  {g.nodes[n].label}: {a} -> {b} mentions" for n, a, b, _ in tr] or ["  no clear trends"]
        lines += ["", "Emerging topic clusters:"]
        cl = self.emerging_clusters(cur[0])[:k]
        lines += [f"  {g.nodes[x].label} + {g.nodes[y].label} ({n} documents)" for (x, y), n in cl] or ["  none"]
        return "\n".join(lines) + "\n"
