"""AI-assisted research tools for SCIBASE (issue #13).

Standard library only. Three parts:
  1. Paper summarizer: abstract, executive and layperson modes. The default
     engine is extractive (term frequency sentence scoring with section
     weights). Any model can be plugged in through the ``LLMBackend``
     protocol. Also extracts key findings, implications and next steps.
  2. Peer review aid: shingle based similarity check against a supplied
     corpus, readability and style metrics, statistical checks (p-values
     versus t/z statistics, missing effect sizes or intervals, p = 0.000,
     clustering just under 0.05), compliance checks and domain templates.
  3. Citation tool: TF-IDF recommendations from a local corpus, a retriever
     protocol with Semantic Scholar, arXiv and Europe PMC clients (HTTP is
     injected, so nothing touches the network unless you pass a fetcher),
     APA, MLA and Nature formatting, BibTeX export, citation insertion and
     similar-paper widget data.
"""

from __future__ import annotations

import math
import re
import urllib.parse
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Protocol, Sequence, Tuple

# ---------------------------------------------------------------------------
# Text utilities
# ---------------------------------------------------------------------------

STOPWORDS = frozenset("""
a about above after again against all also am an and any are as at be because been before being below
between both but by can could did do does doing down during each few for from further had has have having
he her here hers herself him himself his how i if in into is it its itself just me more most my myself no
nor not now of off on once only or other our ours ourselves out over own same she should so some such than
that the their theirs them themselves then there these they this those through to too under until up very
was we were what when where which while who whom why will with would you your yours yourself yourselves
et al using used use however thus therefore may might within without among per via
""".split())

SECTION_NAMES = {
    "abstract": "abstract", "summary": "abstract", "introduction": "introduction", "background": "introduction",
    "methods": "methods", "materials and methods": "methods", "methodology": "methods", "method": "methods",
    "results": "results", "findings": "results", "discussion": "discussion", "conclusion": "conclusion",
    "conclusions": "conclusion", "references": "references", "bibliography": "references",
    "acknowledgements": "acknowledgements", "acknowledgments": "acknowledgements",
}
SECTION_WEIGHTS = {
    "abstract": 1.4, "results": 1.5, "conclusion": 1.5, "discussion": 1.2, "introduction": 0.9,
    "body": 1.0, "methods": 0.6, "acknowledgements": 0.0, "references": 0.0,
}

_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(\[])")
_ABBREV = re.compile(r"\b(e\.g|i\.e|et al|Fig|Figs|Eq|vs|approx|cf|Dr|No)\.\s", re.I)
_WORD = re.compile(r"[A-Za-z][A-Za-z\-']*")


def split_sentences(text: str) -> List[str]:
    text = re.sub(r"\s+", " ", text or "").strip()
    if not text:
        return []
    protected = _ABBREV.sub(lambda m: m.group(0).replace(". ", "<DOT> "), text)
    return [s.replace("<DOT>", ".").strip() for s in _SENT_SPLIT.split(protected) if s.strip()]


def words(text: str) -> List[str]:
    return _WORD.findall(text or "")


def tokenize(text: str) -> List[str]:
    return [w.lower() for w in words(text) if w.lower() not in STOPWORDS and len(w) > 2]


def parse_sections(text: str) -> List[Tuple[str, str]]:
    """Split plain text into (section, body) pairs using heading lines.

    A heading is a short line such as ``Results``, ``2. Methods`` or
    ``MATERIALS AND METHODS``. Text before the first heading is ``body``.
    """
    sections: List[Tuple[str, List[str]]] = [("body", [])]
    for line in (text or "").splitlines():
        key = re.sub(r"^\s*(\d+(\.\d+)*|[IVX]+)[.)]?\s+", "", line).strip().rstrip(":").lower()
        if key in SECTION_NAMES and len(line.strip()) < 40:
            sections.append((SECTION_NAMES[key], []))
        else:
            sections[-1][1].append(line)
    out = [(name, "\n".join(lines).strip()) for name, lines in sections]
    return [(n, b) for n, b in out if b]


# ---------------------------------------------------------------------------
# 1. Paper summarizer
# ---------------------------------------------------------------------------

class SummarizerError(ValueError):
    pass


class LLMBackend(Protocol):
    """Anything with ``complete(prompt, max_words)`` can replace the extractive engine."""

    def complete(self, prompt: str, max_words: int) -> str: ...


MODES = ("abstract", "executive", "layperson")

FINDING_CUES = ("we found", "we find", "we show", "results show", "results indicate", "we observed",
                "we demonstrate", "significantly", "increased", "decreased", "reduced", "improved",
                "outperform", "associated with", "was higher", "was lower", "revealed")
IMPLICATION_CUES = ("suggest", "implies", "implication", "could enable", "may enable", "could inform",
                    "may help", "highlights", "important for", "has potential", "could be used",
                    "relevance", "inform policy", "clinical")
NEXT_STEP_CUES = ("future work", "future studies", "future research", "further research",
                  "further work", "further studies", "remains to be", "will investigate", "next step",
                  "should be tested", "we plan", "warrant", "needed to", "open question")

LAYPERSON_GLOSSARY = {
    "in vitro": "in the lab", "in vivo": "in living organisms", "statistically significant": "unlikely to be chance",
    "efficacy": "how well it works", "cohort": "group", "participants": "people", "subjects": "people",
    "hypothesis": "idea being tested", "phenotype": "observable trait", "pathogen": "germ",
    "approximately": "about", "utilize": "use", "demonstrate": "show", "demonstrated": "showed",
    "significant": "clear", "methodology": "method", "subsequently": "later", "prior to": "before",
}


@dataclass
class ScoredSentence:
    text: str
    section: str
    position: int
    score: float


@dataclass
class Summary:
    mode: str
    text: str
    key_findings: List[str]
    implications: List[str]
    next_steps: List[str]
    engine: str


def extract_pdf_text(path_or_bytes, reader: Optional[Callable[[bytes], str]] = None) -> str:
    """Minimal PDF text path.

    Uses ``reader`` when supplied (for example a wrapper around pypdf), then
    pypdf if installed, then a fallback that reads literal strings from
    uncompressed ``Tj``/``TJ`` operators. Compressed PDFs need a real reader.
    """
    data = path_or_bytes
    if isinstance(path_or_bytes, str):
        with open(path_or_bytes, "rb") as fh:
            data = fh.read()
    if not isinstance(data, (bytes, bytearray)) or not data.startswith(b"%PDF"):
        raise SummarizerError("not a PDF")
    if reader is not None:
        return reader(bytes(data))
    try:  # pragma: no cover - optional dependency
        import io
        import pypdf  # type: ignore
        return "\n".join(p.extract_text() or "" for p in pypdf.PdfReader(io.BytesIO(bytes(data))).pages)
    except ImportError:
        pass
    return pdf_literal_text(bytes(data))


def pdf_literal_text(data: bytes) -> str:
    """Read literal strings from uncompressed Tj/TJ operators (no dependencies)."""
    chunks = []
    for m in re.finditer(rb"\[(.*?)\]\s*TJ|\((.*?)(?<!\\)\)\s*Tj|(T\*|ET)", data, re.S):
        if m.group(3):
            chunks.append("\n")
        elif m.group(1) is not None:
            chunks.append("".join(s.decode("latin-1") for s in re.findall(rb"\((.*?)(?<!\\)\)", m.group(1))))
        else:
            chunks.append(m.group(2).decode("latin-1"))
    text = "".join(chunks).replace("\\(", "(").replace("\\)", ")")
    if not text.strip():
        raise SummarizerError("no extractable text; install pypdf or pass a reader")
    return text.strip()


class PaperSummarizer:
    def __init__(self, backend: Optional[LLMBackend] = None):
        self.backend = backend

    # -- scoring -----------------------------------------------------------
    def score_sentences(self, text: str) -> List[ScoredSentence]:
        sections = parse_sections(text)
        all_tokens = [t for _, body in sections if SECTION_WEIGHTS.get(_, 1.0) > 0 for t in tokenize(body)]
        if not all_tokens:
            return []
        freq = Counter(all_tokens)
        top = max(freq.values())
        scored, pos = [], 0
        for name, body in sections:
            weight = SECTION_WEIGHTS.get(name, 1.0)
            sents = split_sentences(body)
            for i, s in enumerate(sents):
                toks = tokenize(s)
                if not toks or weight == 0:
                    pos += 1
                    continue
                base = sum(freq[t] / top for t in toks) / math.sqrt(len(toks))
                lead = 1.15 if i == 0 else 1.0  # first sentence of a section is usually topical
                cue = 1.2 if _has_cue(s, FINDING_CUES) else 1.0
                scored.append(ScoredSentence(s, name, pos, base * weight * lead * cue))
                pos += 1
        return scored

    def _top(self, scored: List[ScoredSentence], n: int, sections: Optional[Iterable[str]] = None) -> List[str]:
        pool = [s for s in scored if sections is None or s.section in set(sections)]
        best = sorted(pool, key=lambda s: (-s.score, s.position))[:n]
        return [s.text for s in sorted(best, key=lambda s: s.position)]

    def _cued(self, scored: List[ScoredSentence], cues: Sequence[str], n: int,
              exclude: Iterable[str] = ()) -> List[str]:
        skip = set(exclude)
        hits = [s for s in scored if _has_cue(s.text, cues) and s.text not in skip]
        best = sorted(hits, key=lambda s: (-s.score, s.position))[:n]
        return [s.text for s in sorted(best, key=lambda s: s.position)]

    # -- public API --------------------------------------------------------
    def key_points(self, text: str, n: int = 3) -> Dict[str, List[str]]:
        scored = self.score_sentences(text)
        findings = self._cued([s for s in scored if s.section in ("abstract", "results", "discussion",
                                                                   "conclusion", "body")], FINDING_CUES, n)
        implications = self._cued(scored, IMPLICATION_CUES, n, exclude=findings)
        next_steps = self._cued(scored, NEXT_STEP_CUES, n, exclude=findings + implications)
        return {"key_findings": findings, "implications": implications, "next_steps": next_steps}

    def summarize(self, text: str, mode: str = "abstract", max_sentences: int = 5) -> Summary:
        if mode not in MODES:
            raise SummarizerError(f"unknown mode {mode!r}; choose from {MODES}")
        if not (text or "").strip():
            raise SummarizerError("empty document")
        points = self.key_points(text)
        if self.backend is not None:
            prompt = build_prompt(text, mode)
            out = self.backend.complete(prompt, max_words=250 if mode == "executive" else 180)
            return Summary(mode, out.strip(), points["key_findings"], points["implications"],
                           points["next_steps"], engine=type(self.backend).__name__)
        scored = self.score_sentences(text)
        if mode == "abstract":
            body = " ".join(self._top(scored, max_sentences))
        elif mode == "executive":
            overview = self._top(scored, 2, sections=("abstract", "introduction", "body")) or self._top(scored, 2)
            parts = ["Overview: " + " ".join(overview)]
            for label, key in (("Key findings", "key_findings"), ("Implications", "implications"),
                               ("Next steps", "next_steps")):
                if points[key]:
                    parts.append(label + ":\n" + "\n".join("- " + p for p in points[key]))
            body = "\n\n".join(parts)
        else:
            picks = sorted(scored, key=lambda s: (-(s.score / (1 + len(words(s.text)) / 25)), s.position))
            chosen = sorted(picks[:max(2, max_sentences - 2)], key=lambda s: s.position)
            body = " ".join(simplify(s.text) for s in chosen)
        return Summary(mode, body, points["key_findings"], points["implications"], points["next_steps"],
                       engine="extractive")

    def summarize_pdf(self, pdf, mode: str = "abstract", reader=None) -> Summary:
        return self.summarize(extract_pdf_text(pdf, reader), mode)


def _has_cue(sentence: str, cues: Sequence[str]) -> bool:
    low = sentence.lower()
    return any(c in low for c in cues)


def simplify(sentence: str) -> str:
    out = re.sub(r"\s*\([^)]*\)", "", sentence)  # drop parentheticals (stats, abbreviations)
    for term, plain in LAYPERSON_GLOSSARY.items():
        out = re.sub(rf"\b{re.escape(term)}\b", plain, out, flags=re.I)
    return re.sub(r"\s+", " ", out).strip()


def build_prompt(text: str, mode: str) -> str:
    style = {
        "abstract": "Write a 150 word abstract with background, methods, results and conclusion.",
        "executive": "Write an executive summary with an overview, key findings, implications and next steps.",
        "layperson": "Explain this paper to a non-scientist in plain words, under 150 words, no jargon.",
    }[mode]
    return f"{style}\nOnly use claims stated in the paper.\n\nPAPER:\n{text[:20000]}"


# ---------------------------------------------------------------------------
# 2. Peer review aid
# ---------------------------------------------------------------------------

@dataclass
class Issue:
    category: str      # similarity, readability, style, statistics, compliance
    severity: str      # info, warning, error
    message: str
    excerpt: str = ""


@dataclass
class ReviewTemplate:
    name: str
    required: Tuple[str, ...]            # compliance items that must be present
    statistics: bool = True              # run p-value checks
    require_uncertainty: bool = False    # numbers need error bars / uncertainty
    recommended: Tuple[str, ...] = ()    # missing ones are warnings, not errors


COMPLIANCE_PATTERNS = {
    "ethics": r"ethics (statement|approval|committee)|institutional review board|\bIRB\b|informed consent|"
              r"approved by the [\w ]*(committee|board)|animal care|declaration of helsinki",
    "data_availability": r"data (availability|are available|is available|will be made available)|"
                         r"deposited (in|at)|available (at|from) (https?://|zenodo|github|figshare|dryad)",
    "conflict_of_interest": r"conflicts? of interest|competing (financial )?interests?",
    "funding": r"\bfunding\b|funded by|supported by (a |the )?[\w ]*(grant|foundation|council|agency)|grant (no\.|number)",
    "preregistration": r"pre-?registered|preregistration|osf\.io|clinicaltrials\.gov|registered report",
    "code_availability": r"code (availability|is available|are available)|source code",
}

TEMPLATES = {
    "general": ReviewTemplate("general", ("data_availability", "conflict_of_interest", "funding"),
                              recommended=("ethics",)),
    "biology": ReviewTemplate("biology", ("ethics", "data_availability", "conflict_of_interest", "funding"),
                              recommended=("code_availability",)),
    "physics": ReviewTemplate("physics", ("data_availability", "conflict_of_interest", "funding"),
                              statistics=False, require_uncertainty=True, recommended=("code_availability",)),
    "social_science": ReviewTemplate("social_science",
                                     ("ethics", "data_availability", "conflict_of_interest", "funding"),
                                     recommended=("preregistration",)),
}

EFFECT_MARKERS = re.compile(
    r"\bCI\b|confidence interval|credible interval|effect size|cohen'?s|\bd\s*=|\bg\s*=|\bη²|eta.?squared|"
    r"odds ratio|\bOR\s*=|\bRR\s*=|\bHR\s*=|\br\s*=|\bR²|\bR2\b|β\s*=|\bbeta\s*=|±|\bSE\s*=|\bSD\s*=", re.I)
P_VALUE = re.compile(r"\bp\s*(=|<|>|≤|<=)\s*(0?\.\d+|[01](?:\.\d+)?)", re.I)
T_STAT = re.compile(r"\bt\s*\(\s*(\d+(?:\.\d+)?)\s*\)\s*=\s*(-?\d+(?:\.\d+)?)\s*,\s*p\s*(=|<|>|≤|<=)\s*(0?\.\d+)", re.I)
Z_STAT = re.compile(r"\bz\s*=\s*(-?\d+(?:\.\d+)?)\s*,\s*p\s*(=|<|>|≤|<=)\s*(0?\.\d+)", re.I)
PASSIVE = re.compile(r"\b(am|is|are|was|were|be|been|being)\s+(\w+ly\s+)?(\w+ed|built|done|found|given|"
                     r"known|made|seen|shown|taken|written|chosen|drawn|grown|held|kept|left|run|set|"
                     r"sent|spent|taught|thought|told)\b", re.I)
WEAK_WORDS = ("very", "really", "obviously", "clearly", "basically", "actually", "a lot", "huge",
              "amazing", "of course", "totally", "kind of")


def shingles(text: str, n: int = 5) -> set:
    w = [x.lower() for x in words(text)]
    return {tuple(w[i:i + n]) for i in range(max(0, len(w) - n + 1))}


def jaccard(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def similarity_check(text: str, corpus: Dict[str, str], n: int = 5,
                     threshold: float = 0.05) -> List[Dict[str, object]]:
    """Compare the manuscript to each corpus document.

    ``jaccard`` measures overall overlap; ``containment`` is the share of the
    manuscript's shingles found in the source, which catches a copied
    paragraph inside a long paper. Sorted by containment, highest first.
    """
    mine = shingles(text, n)
    out = []
    for doc_id, other in corpus.items():
        theirs = shingles(other, n)
        shared = mine & theirs
        containment = len(shared) / len(mine) if mine else 0.0
        if containment >= threshold:
            out.append({"source": doc_id, "jaccard": round(jaccard(mine, theirs), 4),
                        "containment": round(containment, 4), "shared_shingles": len(shared)})
    return sorted(out, key=lambda r: (-r["containment"], r["source"]))


def count_syllables(word: str) -> int:
    w = word.lower().strip("'")
    if len(w) <= 3:
        return 1
    w = re.sub(r"(?:[^laeiouy]es|ed|[^laeiouy]e)$", "", w)
    w = re.sub(r"^y", "", w)
    return max(1, len(re.findall(r"[aeiouy]{1,2}", w)))


def readability(text: str, long_sentence: int = 35) -> Dict[str, object]:
    sents = split_sentences(text)
    w = words(text)
    if not sents or not w:
        return {"sentences": 0, "words": 0, "flesch_reading_ease": None, "long_sentences": [],
                "passive_sentences": [], "passive_ratio": 0.0, "avg_sentence_length": 0.0}
    syll = sum(count_syllables(x) for x in w)
    flesch = 206.835 - 1.015 * (len(w) / len(sents)) - 84.6 * (syll / len(w))
    passive = [s for s in sents if PASSIVE.search(s)]
    return {
        "sentences": len(sents), "words": len(w), "avg_sentence_length": round(len(w) / len(sents), 1),
        "flesch_reading_ease": round(flesch, 1),
        "long_sentences": [s for s in sents if len(words(s)) > long_sentence],
        "passive_sentences": passive, "passive_ratio": round(len(passive) / len(sents), 2),
    }


def _betacf(a: float, b: float, x: float) -> float:
    qab, qap, qam = a + b, a + 1, a - 1
    c, d = 1.0, 1 - qab * x / qap
    d = 1 / (d if abs(d) > 1e-30 else 1e-30)
    h = d
    for m in range(1, 300):
        m2 = 2 * m
        for aa in (m * (b - m) * x / ((qam + m2) * (a + m2)), -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))):
            d = 1 + aa * d
            d = 1 / (d if abs(d) > 1e-30 else 1e-30)
            c = 1 + aa / c
            c = c if abs(c) > 1e-30 else 1e-30
            h *= d * c
            last = d * c
        if abs(last - 1) < 3e-12:
            break
    return h


def betainc(a: float, b: float, x: float) -> float:
    """Regularized incomplete beta I_x(a, b)."""
    if x <= 0:
        return 0.0
    if x >= 1:
        return 1.0
    lbeta = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log(1 - x)
    if x < (a + 1) / (a + b + 2):
        return math.exp(lbeta) * _betacf(a, b, x) / a
    return 1 - math.exp(lbeta) * _betacf(b, a, 1 - x) / b


def t_test_p(t: float, df: float) -> float:
    """Two-tailed p-value for a t statistic."""
    return betainc(df / 2, 0.5, df / (df + t * t))


def z_test_p(z: float) -> float:
    return math.erfc(abs(z) / math.sqrt(2))


def _p_consistent(computed: float, op: str, reported: float) -> bool:
    if op in ("<", "<=", "≤"):
        return computed < reported + 1e-9
    if op == ">":
        return computed > reported - 1e-9
    decimals = len(str(reported).split(".")[-1]) if "." in str(reported) else 0
    tol = max(0.5 * 10 ** -decimals, 0.0005) + 1e-9
    return abs(computed - reported) <= tol


def statistics_check(text: str) -> List[Issue]:
    issues: List[Issue] = []
    near_05 = []
    for sent in split_sentences(text):
        ps = P_VALUE.findall(sent)
        for op, val in ps:
            v = float(val)
            if op == "=" and v == 0:
                issues.append(Issue("statistics", "error", "p = 0.000 is impossible; report p < 0.001", sent))
            if v > 1:
                issues.append(Issue("statistics", "error", f"p-value {val} is above 1", sent))
            if op == "=" and 0.04 <= v <= 0.05:
                near_05.append(sent)
        if ps and not EFFECT_MARKERS.search(sent):
            issues.append(Issue("statistics", "warning",
                                "p-value reported without an effect size or confidence interval", sent))
        for df, t, op, p in T_STAT.findall(sent):
            computed = t_test_p(float(t), float(df))
            if not _p_consistent(computed, op, float(p)):
                issues.append(Issue("statistics", "error",
                                    f"t({df}) = {t} gives p = {computed:.4f}, but p {op} {p} is reported", sent))
        for z, op, p in Z_STAT.findall(sent):
            computed = z_test_p(float(z))
            if not _p_consistent(computed, op, float(p)):
                issues.append(Issue("statistics", "error",
                                    f"z = {z} gives p = {computed:.4f}, but p {op} {p} is reported", sent))
    if len(near_05) >= 2:
        issues.append(Issue("statistics", "warning",
                            f"{len(near_05)} p-values fall between 0.04 and 0.05; check for selective reporting",
                            near_05[0]))
    return issues


def compliance_check(text: str, template: ReviewTemplate) -> Tuple[Dict[str, bool], List[Issue]]:
    found = {k: bool(re.search(p, text, re.I)) for k, p in COMPLIANCE_PATTERNS.items()}
    issues = []
    for item in template.required:
        if not found[item]:
            issues.append(Issue("compliance", "error", f"missing {item.replace('_', ' ')} statement"))
    for item in template.recommended:
        if not found[item]:
            issues.append(Issue("compliance", "info", f"consider adding a {item.replace('_', ' ')} statement"))
    return found, issues


def style_check(text: str) -> List[Issue]:
    issues = []
    for m in re.finditer(r"\b(\w+)\s+\1\b", text, re.I):
        if not m.group(1).isdigit():
            issues.append(Issue("style", "warning", f"repeated word '{m.group(1)}'", m.group(0)))
    low = text.lower()
    for w in WEAK_WORDS:
        n = len(re.findall(rf"\b{re.escape(w)}\b", low))
        if n:
            issues.append(Issue("style", "info", f"informal or vague wording '{w}' used {n} time(s)"))
    if re.search(r"\b(I|we) (think|believe|feel)\b", text, re.I):
        issues.append(Issue("style", "info", "opinion phrasing; state the evidence instead"))
    return issues


@dataclass
class ReviewReport:
    template: str
    issues: List[Issue]
    readability: Dict[str, object]
    similarity: List[Dict[str, object]]
    compliance: Dict[str, bool]

    @property
    def score(self) -> int:
        """0 to 100: errors cost 10, warnings 4, info 1."""
        cost = {"error": 10, "warning": 4, "info": 1}
        return max(0, 100 - sum(cost[i.severity] for i in self.issues))

    def by_category(self) -> Dict[str, List[Issue]]:
        out: Dict[str, List[Issue]] = {}
        for i in self.issues:
            out.setdefault(i.category, []).append(i)
        return out

    def to_dict(self) -> Dict[str, object]:
        return {"template": self.template, "score": self.score,
                "issues": [vars(i) for i in self.issues], "readability": self.readability,
                "similarity": self.similarity, "compliance": self.compliance}


class PeerReviewAid:
    def __init__(self, template: str = "general", corpus: Optional[Dict[str, str]] = None,
                 similarity_threshold: float = 0.15):
        if template not in TEMPLATES:
            raise ValueError(f"unknown template {template!r}; choose from {sorted(TEMPLATES)}")
        self.template = TEMPLATES[template]
        self.corpus = dict(corpus or {})
        self.similarity_threshold = similarity_threshold

    def review(self, text: str) -> ReviewReport:
        issues: List[Issue] = []
        sim = similarity_check(text, self.corpus, threshold=0.02) if self.corpus else []
        for match in sim:
            if match["containment"] >= self.similarity_threshold:
                issues.append(Issue("similarity", "error",
                                    f"{match['containment']:.0%} of text overlaps with {match['source']}"))
        read = readability(text)
        fre = read["flesch_reading_ease"]
        if fre is not None and fre < 10:
            issues.append(Issue("readability", "warning", f"very hard to read (Flesch {fre})"))
        for s in read["long_sentences"]:
            issues.append(Issue("readability", "info", "long sentence; consider splitting", s[:120]))
        if read["passive_ratio"] > 0.5:
            issues.append(Issue("readability", "info",
                                f"{read['passive_ratio']:.0%} of sentences look passive"))
        issues.extend(style_check(text))
        if self.template.statistics:
            issues.extend(statistics_check(text))
        if self.template.require_uncertainty and not re.search(
                r"±|\+/-|uncertaint|error bars?|standard (error|deviation)|\bσ\b|sigma", text, re.I):
            issues.append(Issue("statistics", "error", "no measurement uncertainty reported"))
        found, comp = compliance_check(text, self.template)
        issues.extend(comp)
        return ReviewReport(self.template.name, issues, read, sim, found)


# ---------------------------------------------------------------------------
# 3. Citation tool
# ---------------------------------------------------------------------------

@dataclass
class Paper:
    id: str
    title: str
    authors: List[str]
    year: Optional[int] = None
    venue: str = ""
    abstract: str = ""
    doi: str = ""
    volume: str = ""
    issue: str = ""
    pages: str = ""
    url: str = ""
    source: str = "local"

    @property
    def text(self) -> str:
        return f"{self.title}. {self.title}. {self.abstract}"  # title counted twice

    def key(self) -> str:
        return (self.doi or re.sub(r"\W+", "", self.title.lower()))


class TfIdfIndex:
    def __init__(self, docs: Dict[str, str]):
        self.ids = list(docs)
        tokens = {i: tokenize(docs[i]) for i in self.ids}
        df = Counter(t for toks in tokens.values() for t in set(toks))
        n = len(self.ids)
        self.idf = {t: math.log((1 + n) / (1 + c)) + 1 for t, c in df.items()}
        self.vectors = {i: self._vec(toks) for i, toks in tokens.items()}

    def _vec(self, toks: List[str]) -> Dict[str, float]:
        tf = Counter(toks)
        v = {t: (1 + math.log(c)) * self.idf.get(t, 0.0) for t, c in tf.items() if t in self.idf}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        return {t: x / norm for t, x in v.items()}

    def query(self, text: str, k: int = 5, exclude: Iterable[str] = ()) -> List[Tuple[str, float]]:
        q = self._vec(tokenize(text))
        skip = set(exclude)
        scores = [(i, sum(w * self.vectors[i].get(t, 0.0) for t, w in q.items()))
                  for i in self.ids if i not in skip]
        return sorted([s for s in scores if s[1] > 0], key=lambda s: (-s[1], s[0]))[:k]


class Retriever(Protocol):
    def search(self, query: str, limit: int = 10) -> List[Paper]: ...


class LocalRetriever:
    def __init__(self, papers: Sequence[Paper]):
        self.papers = {p.id: p for p in papers}
        self.index = TfIdfIndex({p.id: p.text for p in papers})

    def search(self, query: str, limit: int = 10) -> List[Paper]:
        return [self.papers[i] for i, _ in self.index.query(query, limit)]


HttpGet = Callable[[str], str]


def _query_terms(query: str, n: int = 12) -> str:
    return " ".join(list(dict.fromkeys(tokenize(query)))[:n]) or query.strip()


class _OnlineClient:
    def __init__(self, http_get: Optional[HttpGet] = None):
        self.http_get = http_get

    def build_url(self, query: str, limit: int = 10) -> str:
        raise NotImplementedError

    def parse(self, body) -> List[Paper]:
        raise NotImplementedError

    def search(self, query: str, limit: int = 10) -> List[Paper]:
        if self.http_get is None:
            raise RuntimeError(f"{type(self).__name__} needs an http_get callable to reach the network")
        return self.parse(self.http_get(self.build_url(query, limit)))


class SemanticScholarClient(_OnlineClient):
    BASE = "https://api.semanticscholar.org/graph/v1/paper/search"
    FIELDS = "title,authors,year,venue,abstract,externalIds,url,journal"

    def build_url(self, query: str, limit: int = 10) -> str:
        return self.BASE + "?" + urllib.parse.urlencode(
            {"query": _query_terms(query), "limit": limit, "fields": self.FIELDS})

    def parse(self, body) -> List[Paper]:
        import json
        data = json.loads(body) if isinstance(body, str) else body
        out = []
        for r in data.get("data", []):
            journal = r.get("journal") or {}
            out.append(Paper(
                id="s2:" + str(r.get("paperId", "")), title=r.get("title") or "",
                authors=[a.get("name", "") for a in r.get("authors") or []], year=r.get("year"),
                venue=journal.get("name") or r.get("venue") or "", abstract=r.get("abstract") or "",
                doi=(r.get("externalIds") or {}).get("DOI", ""), volume=str(journal.get("volume") or ""),
                pages=(journal.get("pages") or "").strip(), url=r.get("url") or "", source="semantic_scholar"))
        return out


class ArxivClient(_OnlineClient):
    BASE = "http://export.arxiv.org/api/query"
    NS = {"a": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}

    def build_url(self, query: str, limit: int = 10) -> str:
        terms = " AND ".join(f"all:{t}" for t in _query_terms(query, 6).split())
        return self.BASE + "?" + urllib.parse.urlencode(
            {"search_query": terms, "start": 0, "max_results": limit})

    def parse(self, body: str) -> List[Paper]:
        root = ET.fromstring(body)
        out = []
        for e in root.findall("a:entry", self.NS):
            arxiv_id = (e.findtext("a:id", "", self.NS) or "").rsplit("/abs/", 1)[-1]
            published = e.findtext("a:published", "", self.NS)
            out.append(Paper(
                id="arxiv:" + arxiv_id, title=" ".join((e.findtext("a:title", "", self.NS)).split()),
                authors=[a.findtext("a:name", "", self.NS) for a in e.findall("a:author", self.NS)],
                year=int(published[:4]) if published[:4].isdigit() else None, venue="arXiv",
                abstract=" ".join((e.findtext("a:summary", "", self.NS)).split()),
                doi=e.findtext("arxiv:doi", "", self.NS), pages=arxiv_id,
                url=f"https://arxiv.org/abs/{arxiv_id}", source="arxiv"))
        return out


class EuropePmcClient(_OnlineClient):
    BASE = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"

    def build_url(self, query: str, limit: int = 10) -> str:
        return self.BASE + "?" + urllib.parse.urlencode(
            {"query": _query_terms(query), "format": "json", "pageSize": limit, "resultType": "core"})

    def parse(self, body) -> List[Paper]:
        import json
        data = json.loads(body) if isinstance(body, str) else body
        out = []
        for r in (data.get("resultList") or {}).get("result", []):
            authors = [a.get("fullName", "") for a in (r.get("authorList") or {}).get("author", [])]
            if not authors and r.get("authorString"):
                authors = [a.strip().rstrip(".") for a in r["authorString"].split(",")]
            journal = (r.get("journalInfo") or {})
            out.append(Paper(
                id="pmc:" + str(r.get("id", "")), title=(r.get("title") or "").rstrip("."), authors=authors,
                year=int(r["pubYear"]) if str(r.get("pubYear", "")).isdigit() else None,
                venue=(journal.get("journal") or {}).get("title") or r.get("journalTitle", ""),
                abstract=re.sub(r"<[^>]+>", "", r.get("abstractText") or ""), doi=r.get("doi", ""),
                volume=str(journal.get("volume") or r.get("journalVolume") or ""),
                issue=str(journal.get("issue") or r.get("issue") or ""), pages=r.get("pageInfo", ""),
                source="europe_pmc"))
        return out


class CitationRecommender:
    """Gathers candidates from retrievers, dedupes them and ranks by TF-IDF cosine."""

    def __init__(self, retrievers: Sequence[Retriever]):
        self.retrievers = list(retrievers)

    def recommend(self, document: str = "", highlighted: str = "", k: int = 5,
                  exclude: Iterable[str] = ()) -> List[Tuple[Paper, float]]:
        if not (document or highlighted).strip():
            return []
        # highlighted text dominates; the document adds context
        query = " ".join([highlighted] * 3 + [document])
        retrieval_query = highlighted or document
        candidates: Dict[str, Paper] = {}
        skip = set(exclude)
        for r in self.retrievers:
            try:
                found = r.search(retrieval_query, limit=max(k * 3, 10))
            except RuntimeError:
                continue  # offline client without a fetcher
            for p in found:
                if p.id not in skip and p.key() not in skip:
                    candidates.setdefault(p.key(), p)
        if not candidates:
            return []
        index = TfIdfIndex({key: p.text for key, p in candidates.items()})
        return [(candidates[key], round(score, 4)) for key, score in index.query(query, k)]


# -- formatting ---------------------------------------------------------------

def _split_name(name: str) -> Tuple[str, List[str]]:
    name = name.strip()
    if "," in name:
        last, first = [x.strip() for x in name.split(",", 1)]
        return last, first.split()
    parts = name.split()
    if len(parts) > 1 and all(len(p.rstrip(".")) <= 2 and p.rstrip(".").isupper() for p in parts[1:]):
        return parts[0], [c for p in parts[1:] for c in p.rstrip(".")]  # "Smith JA" (PubMed style)
    return parts[-1], parts[:-1]


def _initials(given: List[str], sep: str = " ") -> str:
    return sep.join(g[0].upper() + "." for g in given if g)


def _ensure_period(s: str) -> str:
    s = s.strip()
    return s if s.endswith((".", "?", "!")) else s + "."


def format_reference(p: Paper, style: str = "apa") -> str:
    style = style.lower()
    names = [_split_name(a) for a in p.authors if a.strip()]
    year = str(p.year) if p.year else "n.d."
    doi = f"https://doi.org/{p.doi}" if p.doi else p.url
    if style == "apa":
        fmt = [f"{last}, {_initials(given)}".rstrip(", ") for last, given in names]
        if len(fmt) > 20:
            fmt = fmt[:19] + ["...", fmt[-1]]
            authors = ", ".join(fmt)
        elif len(fmt) > 1:
            authors = ", ".join(fmt[:-1]) + ", & " + fmt[-1]
        else:
            authors = fmt[0] if fmt else p.title
        out = f"{_ensure_period(authors)} ({year}). {_ensure_period(p.title)}"
        if p.venue:
            out += f" {p.venue}"
            if p.volume:
                out += f", {p.volume}" + (f"({p.issue})" if p.issue else "")
            if p.pages:
                out += f", {p.pages}"
            out += "."
        return out + (f" {doi}" if doi else "")
    if style == "mla":
        if not names:
            authors = ""
        else:
            last, given = names[0]
            authors = f"{last}, {' '.join(given)}".strip(", ")
            if len(names) == 2:
                authors += f", and {' '.join(names[1][1] + [names[1][0]])}"
            elif len(names) > 2:
                authors += ", et al"
            authors = _ensure_period(authors) + " "
        out = f'{authors}"{_ensure_period(p.title)}"'
        bits = [p.venue] if p.venue else []
        if p.volume:
            bits.append(f"vol. {p.volume}")
        if p.issue:
            bits.append(f"no. {p.issue}")
        bits.append(year)
        if p.pages:
            bits.append(f"pp. {p.pages}")
        out += " " + ", ".join(bits) + "."
        return out + (f" {doi}." if p.doi else "")
    if style == "nature":
        fmt = [f"{last}, {_initials(given)}".rstrip(", ") for last, given in names]
        if len(fmt) > 5:
            authors = fmt[0] + " et al."
        elif len(fmt) > 1:
            authors = ", ".join(fmt[:-1]) + " & " + fmt[-1]
        else:
            authors = fmt[0] if fmt else ""
        out = f"{authors} {_ensure_period(p.title)}".strip()
        if p.venue:
            out += f" {p.venue}"
            if p.volume:
                out += f" {p.volume}"
            if p.pages:
                out += f", {p.pages}"
        return out + f" ({year})." + (f" {doi}" if doi else "")
    raise ValueError(f"unknown style {style!r}; use apa, mla or nature")


def bibtex_key(p: Paper) -> str:
    last = _split_name(p.authors[0])[0] if p.authors else "anon"
    first_word = next((w for w in tokenize(p.title)), "paper")
    return re.sub(r"[^A-Za-z0-9]", "", f"{last}{p.year or ''}{first_word}").lower()


def to_bibtex(papers: Sequence[Paper]) -> str:
    entries = []
    for p in papers:
        entry_type = "misc" if p.source == "arxiv" and not p.doi else "article"
        fields = [("title", "{" + p.title + "}"), ("author", " and ".join(
            f"{last}, {' '.join(given)}".strip(", ") for last, given in map(_split_name, p.authors)))]
        for name, val in (("journal", p.venue), ("year", p.year), ("volume", p.volume),
                          ("number", p.issue), ("pages", p.pages.replace("-", "--") if p.pages else ""),
                          ("doi", p.doi), ("url", p.url)):
            if val:
                fields.append((name, str(val)))
        body = ",\n".join(f"  {k} = {{{v}}}" for k, v in fields)
        entries.append(f"@{entry_type}{{{bibtex_key(p)},\n{body}\n}}")
    return "\n\n".join(entries) + "\n"


def in_text(p: Paper, style: str, number: int) -> str:
    if style == "nature":
        return f"[{number}]"
    last = _split_name(p.authors[0])[0] if p.authors else p.title.split()[0]
    if style == "apa":
        if len(p.authors) == 2:
            last = f"{last} & {_split_name(p.authors[1])[0]}"
        elif len(p.authors) > 2:
            last += " et al."
        return f"({last}, {p.year or 'n.d.'})"
    return f"({last}{' et al.' if len(p.authors) > 2 else ''})"


class CitationManager:
    """Tracks a manuscript's reference list and inserts in-text citations (one-click insert)."""

    def __init__(self, style: str = "apa"):
        format_reference(Paper("x", "x", []), style)  # validates style
        self.style = style.lower()
        self.references: List[Paper] = []

    def number(self, p: Paper) -> int:
        for i, existing in enumerate(self.references, 1):
            if existing.key() == p.key():
                return i
        self.references.append(p)
        return len(self.references)

    def insert(self, text: str, position: int, paper: Paper) -> str:
        if not 0 <= position <= len(text):
            raise ValueError("position outside the manuscript")
        marker = in_text(paper, self.style, self.number(paper))
        before = text[:position].rstrip(" ")
        after = text[position:]
        return f"{before} {marker}{'' if not after or after[0] in '.,;:)' else ' '}{after.lstrip(' ')}"

    def bibliography(self) -> List[str]:
        if self.style == "nature":
            return [f"{i}. {format_reference(p, 'nature')}" for i, p in enumerate(self.references, 1)]
        return sorted(format_reference(p, self.style) for p in self.references)


def similar_papers_widget(target, papers: Sequence[Paper], k: int = 5, style: str = "apa") -> List[Dict[str, object]]:
    """Data for a 'similar papers' sidebar. ``target`` is a Paper or free text."""
    text = target.text if isinstance(target, Paper) else str(target)
    exclude = [target.id] if isinstance(target, Paper) else []
    index = TfIdfIndex({p.id: p.text for p in papers})
    by_id = {p.id: p for p in papers}
    out = []
    for pid, score in index.query(text, k, exclude=exclude):
        p = by_id[pid]
        authors = p.authors[0] + (" et al." if len(p.authors) > 1 else "") if p.authors else ""
        out.append({"id": p.id, "title": p.title, "authors": authors, "year": p.year,
                    "score": round(score, 3), "reference": format_reference(p, style),
                    "link": f"https://doi.org/{p.doi}" if p.doi else p.url})
    return out
