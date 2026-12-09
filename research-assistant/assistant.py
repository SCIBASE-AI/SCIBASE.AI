"""AI-powered research assistant suite for SCIBASE (issue #16).

Standard library only, no network calls. Three parts:
  1. Peer review reports: a deterministic rule engine that reviews a manuscript
     for clarity, statistics, missing citations and claim/evidence alignment,
     with domain templates and an optional pluggable LLM hook.
  2. Reproducibility checker: runs project scripts twice in a sandboxed temp
     copy, compares outputs with reported results, inspects dependencies, data,
     tests and README, and scores the project 0 to 100 with a history of attempts.
  3. Research gap finder: under-studied keyword intersections, unresolved
     questions, active but poorly replicated topics, negative results, and a
     per-user opportunities feed with reasons.
"""

from __future__ import annotations

import ast
import hashlib
import itertools
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple


class AssistantError(ValueError):
    pass


SENTENCE_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9(\[])")


def split_sentences(text: str) -> List[str]:
    text = re.sub(r"\s+", " ", text).strip()
    return [s.strip() for s in SENTENCE_RE.split(text) if s.strip()] if text else []


# ---------------------------------------------------------------------------
# 1. Peer review reports
# ---------------------------------------------------------------------------

@dataclass
class Finding:
    category: str  # clarity, statistics, citations, claims, domain, llm
    severity: str  # low, medium, high
    message: str
    section: Optional[str] = None
    excerpt: Optional[str] = None


SEVERITY_WEIGHT = {"low": 2, "medium": 5, "high": 10}

STANDARD_SECTIONS = {
    "abstract": ("abstract", "summary"),
    "introduction": ("introduction", "background"),
    "methods": ("methods", "materials and methods", "methodology", "experimental"),
    "results": ("results", "findings"),
    "discussion": ("discussion", "conclusion", "conclusions"),
    "references": ("references", "bibliography", "works cited"),
}

COMMON_ACRONYMS = {"DNA", "RNA", "USA", "UK", "EU", "PCR", "CI", "SD", "SE", "OR", "HR", "ID",
                   "NIH", "WHO", "AI", "II", "III", "IV", "PDF", "URL", "ANOVA", "NA", "AND", "THE"}

P_VALUE_RE = re.compile(r"\bp\s*(?:-value)?\s*(<|=|<=|\u2264)\s*(0?\.\d+)", re.I)
EFFECT_RE = re.compile(r"\b(CI|confidence interval|effect size|cohen'?s d|d\s*=|OR\s*=|HR\s*=|RR\s*=|r\s*=|"
                       r"eta|odds ratio|hazard ratio|mean difference|beta\s*=)", re.I)
SAMPLE_RE = re.compile(r"\b[nN]\s*=\s*(\d+)")
CORRECTION_RE = re.compile(r"bonferroni|holm|benjamini|false discovery|\bFDR\b|tukey|multiple comparison", re.I)
TEST_RE = re.compile(r"t-test|anova|chi-square|chi squared|regression|mann-whitney|wilcoxon|fisher|"
                     r"kruskal|log-rank|permutation test|\bp\s*[<=]", re.I)
SIGNIFICANT_RE = re.compile(r"\bsignificant(ly)?\b", re.I)
CLAIM_RE = re.compile(r"\b(studies (have )?show(n)?|it is (well )?known|research (suggests|shows)|"
                      r"has been (shown|demonstrated|reported)|it is widely accepted|previous (work|studies)|"
                      r"evidence suggests|literature (shows|suggests))\b", re.I)
CITATION_RE = re.compile(r"\[\d+(?:[,\u2013-]\s*\d+)*\]|\([A-Z][A-Za-z'-]+(?: et al\.?)?(?: and [A-Z][A-Za-z'-]+)?,? \d{4}[a-z]?\)"
                         r"|\[[A-Z][A-Za-z]+\d{4}\]|\^\d+")
STRONG_RE = re.compile(r"\b(prove[sd]?|proven|cause[sd]?|causal(ly)?|definitive(ly)?|conclusively|"
                       r"establishes|undeniabl[ey])\b", re.I)
OBSERVATIONAL_RE = re.compile(r"observational|cross-sectional|retrospective|case-control|cohort study|survey|"
                              r"correlational|registry data", re.I)
RANDOMIZED_RE = re.compile(r"randomi[sz]ed|randomly assigned", re.I)


@dataclass
class DomainCheck:
    label: str
    pattern: str
    message: str
    severity: str = "medium"


@dataclass
class DomainTemplate:
    name: str
    checks: List[DomainCheck]


DOMAIN_TEMPLATES: Dict[str, DomainTemplate] = {
    "clinical_trials": DomainTemplate("clinical_trials", [
        DomainCheck("registration", r"NCT\d{8}|ISRCTN\d+|EudraCT|\bCTRI/", "No trial registration ID found (e.g. NCT number).", "high"),
        DomainCheck("consort", r"CONSORT", "No mention of CONSORT reporting guideline or flow diagram."),
        DomainCheck("randomization", r"randomi[sz]", "Randomization procedure is not described.", "high"),
        DomainCheck("blinding", r"blind|mask(ed|ing)", "Blinding or masking is not described."),
        DomainCheck("primary_endpoint", r"primary (end ?point|outcome)", "Primary endpoint is not stated."),
        DomainCheck("adverse_events", r"adverse event|safety|side effect", "Adverse events are not reported."),
    ]),
    "molecular_biology": DomainTemplate("molecular_biology", [
        DomainCheck("replicates", r"biological replicate|technical replicate|independent experiments", "Replicate structure is not stated."),
        DomainCheck("cell_lines", r"STR profil|mycoplasma|authenticat", "Cell line authentication or mycoplasma testing not reported.", "low"),
        DomainCheck("antibodies", r"RRID|catalog(ue)? (no|number)|validated antibod", "Antibody identifiers or validation not given.", "low"),
        DomainCheck("data_deposition", r"GEO|SRA|ArrayExpress|PRIDE|accession", "No data deposition accession (GEO, SRA, PRIDE)."),
        DomainCheck("controls", r"negative control|positive control|vehicle control", "Positive or negative controls are not described."),
    ]),
    "quantum_physics": DomainTemplate("quantum_physics", [
        DomainCheck("uncertainty", r"uncertaint|error bar|standard error|\u00b1|\+/-", "Measurement uncertainties are not reported.", "high"),
        DomainCheck("noise_model", r"decoherence|noise model|T1|T2|dephasing", "No noise or decoherence characterization."),
        DomainCheck("calibration", r"calibrat", "Calibration procedure is not described."),
        DomainCheck("fidelity", r"fidelity|benchmark", "No fidelity or benchmarking figure of merit."),
        DomainCheck("simulation_vs_experiment", r"simulat|numerical|theor", "No comparison between theory/simulation and experiment.", "low"),
    ]),
}


def register_template(template: DomainTemplate) -> None:
    DOMAIN_TEMPLATES[template.name] = template


def parse_sections(text: str) -> Dict[str, str]:
    """Split on markdown headings, or on short lines that are exactly a section name."""
    known = {alias for aliases in STANDARD_SECTIONS.values() for alias in aliases}
    sections: Dict[str, List[str]] = {"_preamble": []}
    current = "_preamble"
    for line in text.splitlines():
        stripped = line.strip()
        heading = re.match(r"^#{1,6}\s+(.+?)\s*#*$", stripped)
        name = None
        if heading:
            name = heading.group(1)
        elif stripped and stripped.lower().rstrip(":") in known:
            name = stripped.rstrip(":")
        if name:
            current = re.sub(r"^\d+(\.\d+)*\.?\s*", "", name).strip().lower()
            sections.setdefault(current, [])
        else:
            sections[current].append(line)
    return {k: "\n".join(v).strip() for k, v in sections.items() if k != "_preamble" or "".join(v).strip()}


def _canonical(section: str) -> Optional[str]:
    for canon, aliases in STANDARD_SECTIONS.items():
        if any(section == a or section.startswith(a) for a in aliases):
            return canon
    return None


@dataclass
class ReviewReport:
    title: str
    domain: Optional[str]
    sections: List[str]
    findings: List[Finding]
    llm_error: Optional[str] = None

    @property
    def score(self) -> int:
        return max(0, 100 - sum(SEVERITY_WEIGHT.get(f.severity, 0) for f in self.findings))

    @property
    def recommendation(self) -> str:
        if any(f.severity == "high" for f in self.findings) and self.score < 50:
            return "major revision"
        return "accept" if self.score >= 90 else "minor revision" if self.score >= 70 else "major revision"

    def by_category(self) -> Dict[str, List[Finding]]:
        out: Dict[str, List[Finding]] = defaultdict(list)
        for f in self.findings:
            out[f.category].append(f)
        return dict(out)

    def to_dict(self) -> dict:
        return {"title": self.title, "domain": self.domain, "score": self.score,
                "recommendation": self.recommendation, "sections": self.sections,
                "counts": {k: len(v) for k, v in self.by_category().items()},
                "findings": [asdict(f) for f in self.findings], "llm_error": self.llm_error}

    def to_markdown(self) -> str:
        lines = [f"# Review report: {self.title}", "",
                 f"- Domain: {self.domain or 'general'}", f"- Score: {self.score}/100",
                 f"- Recommendation: {self.recommendation}", ""]
        if not self.findings:
            lines.append("No issues found by the rule engine.")
        for cat, items in sorted(self.by_category().items()):
            lines += [f"## {cat.capitalize()} ({len(items)})", ""]
            for f in items:
                where = f" [{f.section}]" if f.section else ""
                lines.append(f"- **{f.severity}**{where}: {f.message}")
                if f.excerpt:
                    lines.append(f"  > {f.excerpt}")
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"


LLMHook = Callable[[str, dict], Iterable[dict]]


def _excerpt(sentence: str, limit: int = 160) -> str:
    return sentence if len(sentence) <= limit else sentence[:limit - 3] + "..."


class PeerReviewer:
    def __init__(self, long_sentence_words: int = 40, small_n: int = 30, many_tests: int = 5,
                 llm_hook: Optional[LLMHook] = None):
        self.long_sentence_words = long_sentence_words
        self.small_n = small_n
        self.many_tests = many_tests
        self.llm_hook = llm_hook

    def review(self, text: str, title: str = "Untitled manuscript", domain: Optional[str] = None) -> ReviewReport:
        if domain is not None and domain not in DOMAIN_TEMPLATES:
            raise AssistantError(f"unknown domain template: {domain}")
        sections = parse_sections(text)
        findings: List[Finding] = []
        findings += self._structure(sections)
        findings += self._acronyms(text)
        sentences = [(name, s) for name, body in sections.items() if _canonical(name) != "references"
                     for s in split_sentences(body)]
        findings += self._sentences(sentences)
        findings += self._statistics(text, sentences)
        if domain:
            for check in DOMAIN_TEMPLATES[domain].checks:
                if not re.search(check.pattern, text, re.I):
                    findings.append(Finding("domain", check.severity, check.message, check.label))
        report = ReviewReport(title, domain, [s for s in sections if s != "_preamble"], findings)
        if self.llm_hook is not None:
            try:
                for item in self.llm_hook(text, report.to_dict()) or []:
                    sev = item.get("severity", "low")
                    report.findings.append(Finding("llm", sev if sev in SEVERITY_WEIGHT else "low",
                                                   str(item.get("message", "")), item.get("section")))
            except Exception as exc:  # the hook is optional; never break the deterministic report
                report.llm_error = f"{type(exc).__name__}: {exc}"
        return report

    def _structure(self, sections: Dict[str, str]) -> List[Finding]:
        present = {_canonical(s) for s in sections}
        return [Finding("clarity", "high" if canon in ("methods", "results") else "medium",
                        f"Missing standard section: {canon}.") for canon in STANDARD_SECTIONS if canon not in present]

    def _acronyms(self, text: str) -> List[Finding]:
        defined = set(re.findall(r"\(([A-Z][A-Za-z0-9]*[A-Z][A-Za-z0-9]*)s?\)", text))
        seen, out = set(), []
        body = re.split(r"^#{1,6}\s*references\s*$", text, flags=re.I | re.M)[0]
        for acr in re.findall(r"\b([A-Z][A-Z0-9]{1,6})s?\b", body):
            if acr in defined or acr in COMMON_ACRONYMS or acr in seen or acr.isdigit():
                continue
            if re.fullmatch(r"NCT\d+|[A-Z]\d+", acr):
                continue
            seen.add(acr)
            out.append(Finding("clarity", "low", f"Acronym '{acr}' is used but never defined."))
        return out

    def _sentences(self, sentences: List[Tuple[str, str]]) -> List[Finding]:
        out = []
        for section, s in sentences:
            words = len(s.split())
            if words > self.long_sentence_words:
                out.append(Finding("clarity", "low", f"Long sentence ({words} words); consider splitting.", section, _excerpt(s)))
            if CLAIM_RE.search(s) and not CITATION_RE.search(s):
                out.append(Finding("citations", "medium", "Claim refers to prior work but has no citation.", section, _excerpt(s)))
        return out

    def _statistics(self, text: str, sentences: List[Tuple[str, str]]) -> List[Finding]:
        out = []
        observational = bool(OBSERVATIONAL_RE.search(text)) and not RANDOMIZED_RE.search(text)
        p_count = 0
        for section, s in sentences:
            pvals = P_VALUE_RE.findall(s)
            p_count += len(pvals)
            if pvals and not EFFECT_RE.search(s):
                out.append(Finding("statistics", "medium", "p-value reported without effect size or confidence interval.", section, _excerpt(s)))
            for op, val in pvals:
                if 0.04 <= float(val) < 0.05:
                    out.append(Finding("statistics", "medium", f"p = {val} is just under 0.05; check robustness and analytic flexibility.", section, _excerpt(s)))
            for n in SAMPLE_RE.findall(s):
                if int(n) < self.small_n:
                    out.append(Finding("statistics", "medium", f"Small sample size (n = {n}); power may be inadequate.", section, _excerpt(s)))
            if SIGNIFICANT_RE.search(s) and not TEST_RE.search(s) and not pvals:
                out.append(Finding("statistics", "low", "'Significant' used without naming a statistical test or p-value.", section, _excerpt(s)))
            strong = STRONG_RE.search(s)
            if strong:
                sev = "high" if observational else "low"
                why = "an observational design cannot support causal or proof language" if observational else "check the evidence supports this strength of claim"
                out.append(Finding("claims", sev, f"Strong claim word '{strong.group(0)}': {why}.", section, _excerpt(s)))
        if p_count >= self.many_tests and not CORRECTION_RE.search(text):
            out.append(Finding("statistics", "high", f"{p_count} p-values reported with no multiple comparison correction (e.g. Holm, FDR)."))
        return out


def review_manuscript(text: str, title: str = "Untitled manuscript", domain: Optional[str] = None,
                      llm_hook: Optional[LLMHook] = None) -> ReviewReport:
    return PeerReviewer(llm_hook=llm_hook).review(text, title, domain)


# ---------------------------------------------------------------------------
# 2. Reproducibility checker
# ---------------------------------------------------------------------------

@dataclass
class RunResult:
    script: str
    returncode: Optional[int]
    stdout: str
    stderr: str
    duration: float
    timed_out: bool
    output_hashes: Dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out


NUMBER_LINE_RE = re.compile(r"^\s*([A-Za-z_][\w .-]*?)\s*[:=]\s*(-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s*$")
DATA_EXTS = {".csv", ".tsv", ".json", ".jsonl", ".parquet", ".xlsx", ".h5", ".hdf5", ".npy", ".fasta", ".fastq", ".dat", ".txt"}
SCORE_WEIGHTS = {"executes": 25, "deterministic": 15, "results_match": 25, "dependencies": 15,
                 "raw_data": 8, "tests": 7, "readme": 5}


def parse_numeric_output(text: str) -> Dict[str, float]:
    out = {}
    for line in text.splitlines():
        m = NUMBER_LINE_RE.match(line)
        if m:
            out[m.group(1).strip().lower()] = float(m.group(2))
    return out


def _hash_tree(root: str, skip: Dict[str, str]) -> Dict[str, str]:
    hashes = {}
    for dirpath, _, files in os.walk(root):
        for name in files:
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, root)
            with open(path, "rb") as fh:
                digest = hashlib.sha256(fh.read()).hexdigest()
            if skip.get(rel) != digest and "__pycache__" not in rel:
                hashes[rel] = digest
    return hashes


def run_sandboxed(project_dir: str, script: str, timeout: float = 30.0) -> RunResult:
    """Run one script with `python -I` inside a throwaway copy of the project and a minimal env."""
    with tempfile.TemporaryDirectory(prefix="repro-") as tmp:
        work = os.path.join(tmp, "project")
        shutil.copytree(project_dir, work)
        before = _hash_tree(work, {})
        env = {"PATH": os.defpath, "HOME": tmp, "TMPDIR": tmp, "LANG": "C.UTF-8"}
        start = time.monotonic()
        try:
            proc = subprocess.run([sys.executable, "-I", script], cwd=work, env=env, capture_output=True,
                                  text=True, timeout=timeout, stdin=subprocess.DEVNULL)
            result = RunResult(script, proc.returncode, proc.stdout, proc.stderr, time.monotonic() - start, False)
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout.decode() if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            return RunResult(script, None, out, "timed out", time.monotonic() - start, True)
        result.output_hashes = _hash_tree(work, before)
        return result


def _is_stdlib(module: str) -> bool:
    if module in getattr(sys, "stdlib_module_names", ()) or module in sys.builtin_module_names:
        return True
    import importlib.util
    import sysconfig
    try:
        spec = importlib.util.find_spec(module)
    except (ImportError, ValueError):
        return False
    origin = (spec.origin or "") if spec else ""
    stdlib = os.path.realpath(sysconfig.get_paths()["stdlib"])
    return bool(origin) and os.path.realpath(origin).startswith(stdlib) and "site-packages" not in origin


def check_dependencies(project_dir: str) -> dict:
    req_path = os.path.join(project_dir, "requirements.txt")
    local = {os.path.splitext(f)[0] for f in os.listdir(project_dir) if f.endswith(".py")} | \
            {d for d in os.listdir(project_dir) if os.path.isdir(os.path.join(project_dir, d))}
    imports = set()
    for dirpath, _, files in os.walk(project_dir):
        for name in files:
            if name.endswith(".py"):
                with open(os.path.join(dirpath, name), encoding="utf-8", errors="replace") as fh:
                    try:
                        tree = ast.parse(fh.read())
                    except SyntaxError:
                        continue
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        imports.update(a.name.split(".")[0] for a in node.names)
                    elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                        imports.add(node.module.split(".")[0])
    third_party = sorted(i for i in imports if i not in local and not _is_stdlib(i))
    pinned, unpinned, declared = [], [], set()
    if os.path.exists(req_path):
        with open(req_path, encoding="utf-8") as fh:
            for line in fh:
                line = line.split("#")[0].strip()
                if not line or line.startswith("-"):
                    continue
                name = re.split(r"[<>=!~\[; ]", line, 1)[0].strip()
                declared.add(name.lower().replace("-", "_"))
                (pinned if re.search(r"==\s*[\w.]+", line) else unpinned).append(line)
    undeclared = [m for m in third_party if m.lower() not in declared]
    import importlib.util
    missing = sorted(d for d in declared if importlib.util.find_spec(d) is None)
    return {"has_requirements": os.path.exists(req_path), "pinned": pinned, "unpinned": unpinned,
            "undeclared_imports": undeclared, "not_installed": missing, "third_party_imports": third_party}


def _project_inventory(project_dir: str) -> dict:
    files = []
    for dirpath, dirs, names in os.walk(project_dir):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d != "__pycache__"]
        files += [os.path.relpath(os.path.join(dirpath, n), project_dir) for n in names]
    lower = [f.lower() for f in files]
    data = [f for f in files if os.path.splitext(f)[1].lower() in DATA_EXTS and
            (f.split(os.sep)[0].lower() in ("data", "raw", "raw_data", "dataset", "datasets")
             or os.path.splitext(f)[1].lower() not in (".txt", ".json"))]
    tests = [f for f in files if os.path.basename(f).startswith("test_") or f.split(os.sep)[0] == "tests"]
    readme = [f for f, lo in zip(files, lower) if os.path.basename(lo).startswith("readme")]
    return {"raw_data": data, "tests": tests, "readme": readme}


@dataclass
class Attempt:
    attempt_id: str
    project_id: str
    timestamp: float
    score: int
    breakdown: List[dict]
    previous_attempt: Optional[str] = None
    score_delta: Optional[int] = None
    details: dict = field(default_factory=dict)


class ReproducibilityChecker:
    def __init__(self, history_path: Optional[str] = None, timeout: float = 30.0, rel_tol: float = 1e-3):
        self.history_path = history_path
        self.timeout = timeout
        self.rel_tol = rel_tol
        self.history: Dict[str, List[Attempt]] = defaultdict(list)
        if history_path and os.path.exists(history_path):
            with open(history_path, encoding="utf-8") as fh:
                for pid, items in json.load(fh).items():
                    self.history[pid] = [Attempt(**a) for a in items]

    def check(self, project_id: str, project_dir: str, scripts: Sequence[str],
              reported: Optional[Dict[str, float]] = None) -> Attempt:
        if not os.path.isdir(project_dir):
            raise AssistantError(f"project directory not found: {project_dir}")
        if not scripts:
            raise AssistantError("at least one script is required")
        runs = [(run_sandboxed(project_dir, s, self.timeout), run_sandboxed(project_dir, s, self.timeout)) for s in scripts]
        executed = sum(1 for a, b in runs if a.ok)
        nondet = [a.script for a, b in runs if a.ok and b.ok and (a.stdout != b.stdout or a.output_hashes != b.output_hashes)]
        observed: Dict[str, float] = {}
        for a, _ in runs:
            observed.update(parse_numeric_output(a.stdout))
        comparisons = []
        for key, value in (reported or {}).items():
            got = observed.get(key.lower())
            match = got is not None and math.isclose(got, value, rel_tol=self.rel_tol, abs_tol=1e-12)
            comparisons.append({"name": key, "reported": value, "observed": got, "match": match})
        deps = check_dependencies(project_dir)
        inv = _project_inventory(project_dir)

        breakdown = []

        def item(name: str, fraction: float, note: str) -> None:
            fraction = max(0.0, min(1.0, fraction))
            breakdown.append({"item": name, "points": round(SCORE_WEIGHTS[name] * fraction), "max": SCORE_WEIGHTS[name], "note": note})

        item("executes", executed / len(runs), f"{executed}/{len(runs)} scripts exited 0")
        ok_runs = [a for a, b in runs if a.ok and b.ok]
        item("deterministic", (len(ok_runs) - len(nondet)) / len(ok_runs) if ok_runs else 0,
             "identical output across two runs" if ok_runs and not nondet else f"non-deterministic: {nondet}" if nondet else "nothing ran")
        matched = sum(c["match"] for c in comparisons)
        item("results_match", matched / len(comparisons) if comparisons else 0.5 * (executed > 0),
             f"{matched}/{len(comparisons)} reported values reproduced" if comparisons else "no reported results to compare")
        dep_total = len(deps["pinned"]) + len(deps["unpinned"])
        dep_frac = (len(deps["pinned"]) / dep_total) if dep_total else (1.0 if not deps["third_party_imports"] else 0.0)
        if deps["undeclared_imports"]:
            dep_frac *= 0.5
        if deps["not_installed"]:
            dep_frac *= 0.5
        item("dependencies", dep_frac, f"pinned {len(deps['pinned'])}/{dep_total}, undeclared {deps['undeclared_imports']}, "
                                       f"not installed {deps['not_installed']}")
        item("raw_data", 1.0 if inv["raw_data"] else 0.0, f"{len(inv['raw_data'])} data files")
        item("tests", 1.0 if inv["tests"] else 0.0, f"{len(inv['tests'])} test files")
        item("readme", 1.0 if inv["readme"] else 0.0, "README present" if inv["readme"] else "no README")
        score = sum(b["points"] for b in breakdown)

        prior = self.history[project_id]
        prev = prior[-1] if prior else None
        attempt = Attempt(f"{project_id}#{len(prior) + 1}", project_id, time.time(), score, breakdown,
                          prev.attempt_id if prev else None, score - prev.score if prev else None,
                          {"comparisons": comparisons, "dependencies": deps, "inventory": inv,
                           "runs": [{"script": a.script, "returncode": a.returncode, "timed_out": a.timed_out,
                                     "stderr": a.stderr[-500:], "duration": round(a.duration, 3)} for a, _ in runs]})
        prior.append(attempt)
        self._save()
        return attempt

    def attempts(self, project_id: str) -> List[Attempt]:
        return list(self.history.get(project_id, []))

    def _save(self) -> None:
        if self.history_path:
            with open(self.history_path, "w", encoding="utf-8") as fh:
                json.dump({k: [asdict(a) for a in v] for k, v in self.history.items()}, fh, indent=2)


# ---------------------------------------------------------------------------
# 3. Research gap finder
# ---------------------------------------------------------------------------

@dataclass
class Paper:
    id: str
    title: str
    abstract: str
    keywords: List[str]
    year: int
    citations: int = 0
    replicated: Optional[bool] = None
    limitations: str = ""

    @property
    def kw(self) -> set:
        return {k.strip().lower() for k in self.keywords if k.strip()}


QUESTION_RE = re.compile(r"remains? unclear|remains? unknown|future (work|research|studies)|open question|"
                         r"not yet (known|understood)|warrants? further|poorly understood|unresolved", re.I)
NEGATIVE_RE = re.compile(r"no significant|did not (find|observe|replicate|improve)|failed to|null result|"
                         r"no (effect|difference|association)|contrary to|could not (replicate|reproduce)", re.I)


@dataclass
class Opportunity:
    kind: str
    title: str
    keywords: List[str]
    score: float
    reason: str
    evidence: List[str] = field(default_factory=list)


class GapFinder:
    def __init__(self, papers: Sequence[Paper]):
        if not papers:
            raise AssistantError("corpus is empty")
        self.papers = list(papers)
        self.freq = Counter(k for p in self.papers for k in p.kw)

    def underexplored_intersections(self, size: int = 2, min_support: int = 3, top: int = 10) -> List[Opportunity]:
        n = len(self.papers)
        common = sorted(k for k, c in self.freq.items() if c >= min_support)
        out = []
        for combo in itertools.combinations(common, size):
            observed = sum(1 for p in self.papers if set(combo) <= p.kw)
            expected = n * math.prod(self.freq[k] / n for k in combo)
            gap = expected - observed
            if gap > 0:
                freqs = ", ".join(f"{k}={self.freq[k]}" for k in combo)
                out.append(Opportunity("intersection", " + ".join(combo), list(combo), round(gap, 3),
                                       f"Each topic is common ({freqs}) but they co-occur in {observed} papers "
                                       f"versus {expected:.1f} expected."))
        return sorted(out, key=lambda o: (-o.score, o.title))[:top]

    def unresolved_questions(self, top: int = 10) -> List[Opportunity]:
        clusters: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
        for p in self.papers:
            for s in split_sentences(p.abstract) + split_sentences(p.limitations):
                if QUESTION_RE.search(s):
                    hits = [k for k in p.kw if k in s.lower()] or sorted(p.kw)
                    for k in hits:
                        clusters[k].append((p.id, s))
        out = []
        for k, items in clusters.items():
            papers = sorted({pid for pid, _ in items})
            out.append(Opportunity("open_question", k, [k], float(len(papers)),
                                   f"{len(papers)} papers flag unresolved questions about '{k}'.",
                                   [f"{pid}: {s}" for pid, s in items]))
        return sorted(out, key=lambda o: (-o.score, o.title))[:top]

    def low_replication_topics(self, min_papers: int = 3, max_rate: float = 0.5, recent_years: int = 3) -> List[Opportunity]:
        latest = max(p.year for p in self.papers)
        out = []
        for k, count in self.freq.items():
            if count < min_papers:
                continue
            group = [p for p in self.papers if k in p.kw]
            known = [p for p in group if p.replicated is not None]
            rate = sum(1 for p in known if p.replicated) / len(known) if known else 0.0
            recent = sum(1 for p in group if p.year > latest - recent_years)
            if rate <= max_rate:
                activity = recent + math.log1p(sum(p.citations for p in group))
                out.append(Opportunity("low_replication", k, [k], round(activity * (1 - rate), 3),
                                       f"{len(group)} papers ({recent} recent) on '{k}' but replication rate is "
                                       f"{rate:.0%} ({len(known)} with known status).", [p.id for p in group]))
        return sorted(out, key=lambda o: (-o.score, o.title))

    def negative_results(self) -> List[Opportunity]:
        out = []
        for p in self.papers:
            hits = [s for s in split_sentences(p.abstract) if NEGATIVE_RE.search(s)]
            limits = split_sentences(p.limitations)
            if hits or limits:
                kws = sorted(p.kw)
                reason = ("Reports a negative or null result" if hits else "Lists limitations") + \
                         f" in '{p.title}'; a follow-up addressing it could be informative."
                out.append(Opportunity("negative_result", p.title, kws, float(len(hits) * 2 + len(limits)), reason, hits + limits))
        return sorted(out, key=lambda o: (-o.score, o.title))

    def opportunities_feed(self, interests: Iterable[str], capabilities: Iterable[str] = (), top: int = 10) -> List[Opportunity]:
        interests = {i.strip().lower() for i in interests if i.strip()}
        capabilities = {c.strip().lower() for c in capabilities if c.strip()}
        if not interests:
            raise AssistantError("at least one interest is required")
        candidates = (self.underexplored_intersections() + self.unresolved_questions()
                      + self.low_replication_topics() + self.negative_results())
        max_base = max((c.score for c in candidates), default=1.0) or 1.0
        feed = []
        for c in candidates:
            text = " ".join(c.keywords + [c.title] + c.evidence).lower()
            hit_i = sorted(i for i in interests if i in c.keywords or i in text)
            hit_c = sorted(cap for cap in capabilities if cap in text)
            if not hit_i:
                continue
            score = round(2 * len(hit_i) + len(hit_c) + c.score / max_base, 3)
            reason = f"Matches your interests {hit_i}" + (f" and lab capabilities {hit_c}" if hit_c else "") + f". {c.reason}"
            feed.append(Opportunity(c.kind, c.title, c.keywords, score, reason, c.evidence))
        return sorted(feed, key=lambda o: (-o.score, o.kind, o.title))[:top]
