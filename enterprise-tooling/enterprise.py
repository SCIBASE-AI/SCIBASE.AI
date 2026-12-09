"""Enterprise tooling for SCIBASE (issue #19).

Standard library only. Three parts:
  1. Admin dashboard aggregation (projects, contributor analytics, usage,
     productivity, compliance, custom tags) scoped to one organization.
  2. API keys with scopes and signed, retrying webhooks with replay protection.
  3. Export pipelines: JATS XML, LaTeX, BibTeX and Zenodo-style deposition
     metadata, all carrying DOI, ORCID and version history.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Callable, Dict, Iterable, List, Optional, Tuple
from xml.sax.saxutils import escape


class EnterpriseError(ValueError):
    pass


# ---------------------------------------------------------------------------
# Domain records
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Author:
    name: str
    orcid: Optional[str] = None
    affiliation: Optional[str] = None


ORCID_RE = re.compile(r"^\d{4}-\d{4}-\d{4}-\d{3}[\dX]$")


def valid_orcid(orcid: str) -> bool:
    """ORCID format plus ISO 7064 11,2 checksum."""
    if not ORCID_RE.match(orcid):
        return False
    digits = orcid.replace("-", "")
    total = 0
    for ch in digits[:-1]:
        total = (total + int(ch)) * 2
    check = (12 - total % 11) % 11
    expected = "X" if check == 10 else str(check)
    return digits[-1] == expected


@dataclass
class Project:
    id: str
    org_id: str
    lab: str
    title: str
    abstract: str
    authors: List[Author]
    visibility: str = "public"  # public | private
    doi: Optional[str] = None
    open_access: bool = True
    funder_mandates: List[str] = field(default_factory=list)  # e.g. ["NIH-PAP"]
    reproducibility_score: Optional[float] = None
    tags: List[str] = field(default_factory=list)
    versions: List[Tuple[str, str]] = field(default_factory=list)  # (version, iso date)
    published: Optional[date] = None


@dataclass(frozen=True)
class Activity:
    org_id: str
    user: str
    lab: str
    kind: str  # login | submission | ai_review | peer_review | commit
    project_id: Optional[str]
    at: datetime
    storage_bytes: int = 0
    compute_units: int = 0


# ---------------------------------------------------------------------------
# 1. Admin dashboard
# ---------------------------------------------------------------------------

ALLOWED_TAG = re.compile(r"^[A-Z0-9][A-Z0-9 _-]{1,39}$")


class AdminDashboard:
    def __init__(self, org_id: str, projects: Iterable[Project], activity: Iterable[Activity]):
        self.org_id = org_id
        # Never let one org see another org's data.
        self.projects = [p for p in projects if p.org_id == org_id]
        self.activity = [a for a in activity if a.org_id == org_id]

    def tag(self, project_id: str, tag: str) -> None:
        tag = tag.strip().upper()
        if not ALLOWED_TAG.match(tag):
            raise EnterpriseError(f"invalid tag: {tag!r}")
        for p in self.projects:
            if p.id == project_id:
                if tag not in p.tags:
                    p.tags.append(tag)
                return
        raise EnterpriseError(f"project {project_id} not in org {self.org_id}")

    def projects_overview(self) -> Dict[str, object]:
        vis = Counter(p.visibility for p in self.projects)
        per_lab = Counter(p.lab for p in self.projects)
        return {"total": len(self.projects), "public": vis.get("public", 0),
                "private": vis.get("private", 0), "per_lab": dict(sorted(per_lab.items()))}

    def heatmap(self) -> Dict[str, List[int]]:
        """Activity counts per user, 7 rows (Mon..Sun) flattened into one list per weekday."""
        grid: Dict[str, List[int]] = defaultdict(lambda: [0] * 7)
        for a in self.activity:
            grid[a.user][a.at.weekday()] += 1
        return dict(grid)

    def top_researchers(self, n: int = 5) -> List[Tuple[str, int]]:
        scored = Counter(a.user for a in self.activity if a.kind != "login")
        return sorted(scored.items(), key=lambda kv: (-kv[1], kv[0]))[:n]

    def cross_lab_collaborations(self) -> List[Tuple[str, str, int]]:
        labs_by_project: Dict[str, set] = defaultdict(set)
        for a in self.activity:
            if a.project_id:
                labs_by_project[a.project_id].add(a.lab)
        pairs: Counter = Counter()
        for labs in labs_by_project.values():
            ordered = sorted(labs)
            for i in range(len(ordered)):
                for j in range(i + 1, len(ordered)):
                    pairs[(ordered[i], ordered[j])] += 1
        return sorted(((a, b, c) for (a, b), c in pairs.items()), key=lambda t: (-t[2], t[0], t[1]))

    def usage(self) -> Dict[str, int]:
        kinds = Counter(a.kind for a in self.activity)
        return {
            "logins": kinds.get("login", 0),
            "submissions": kinds.get("submission", 0),
            "storage_bytes": sum(a.storage_bytes for a in self.activity),
            "compute_units": sum(a.compute_units for a in self.activity),
        }

    def productivity(self) -> Dict[str, Dict[str, int]]:
        out: Dict[str, Dict[str, int]] = defaultdict(lambda: {"projects": 0, "ai_reviews": 0, "peer_reviews": 0})
        for p in self.projects:
            out[p.lab]["projects"] += 1
        for a in self.activity:
            if a.kind == "ai_review":
                out[a.lab]["ai_reviews"] += 1
            elif a.kind == "peer_review":
                out[a.lab]["peer_reviews"] += 1
        return dict(sorted(out.items()))

    def compliance(self, min_repro: float = 0.7) -> List[Dict[str, object]]:
        """Projects that break a funder mandate or the reproducibility bar."""
        issues = []
        for p in self.projects:
            problems = []
            if p.funder_mandates and not p.open_access:
                problems.append("funder mandate requires open access")
            if p.published and not p.doi:
                problems.append("published without DOI")
            if p.reproducibility_score is not None and p.reproducibility_score < min_repro:
                problems.append(f"reproducibility {p.reproducibility_score:.2f} < {min_repro:.2f}")
            if problems:
                issues.append({"project": p.id, "lab": p.lab, "problems": problems})
        return issues

    def by_tag(self, tag: str) -> List[str]:
        tag = tag.upper()
        return [p.id for p in self.projects if tag in p.tags]

    def summary(self) -> Dict[str, object]:
        return {
            "org": self.org_id,
            "projects": self.projects_overview(),
            "usage": self.usage(),
            "top_researchers": self.top_researchers(),
            "collaborations": self.cross_lab_collaborations(),
            "productivity": self.productivity(),
            "compliance": self.compliance(),
        }


# ---------------------------------------------------------------------------
# 2. API keys and webhooks
# ---------------------------------------------------------------------------

API_SCOPES = {"projects:read", "projects:write", "analytics:read", "exports:write", "webhooks:manage"}


class ApiKeyStore:
    """Keys are shown once; only a SHA-256 hash is kept."""

    def __init__(self):
        self._keys: Dict[str, Tuple[str, frozenset, bool]] = {}  # hash -> (org, scopes, active)

    def issue(self, org_id: str, scopes: Iterable[str]) -> str:
        scopes = frozenset(scopes)
        unknown = scopes - API_SCOPES
        if unknown:
            raise EnterpriseError(f"unknown scopes: {sorted(unknown)}")
        key = "sk_" + secrets.token_urlsafe(24)
        self._keys[self._hash(key)] = (org_id, scopes, True)
        return key

    def revoke(self, key: str) -> None:
        h = self._hash(key)
        if h in self._keys:
            org, scopes, _ = self._keys[h]
            self._keys[h] = (org, scopes, False)

    def authorize(self, key: str, scope: str) -> str:
        rec = self._keys.get(self._hash(key))
        if not rec or not rec[2]:
            raise EnterpriseError("invalid or revoked API key")
        if scope not in rec[1]:
            raise EnterpriseError(f"key lacks scope {scope}")
        return rec[0]

    @staticmethod
    def _hash(key: str) -> str:
        return hashlib.sha256(key.encode()).hexdigest()


WEBHOOK_EVENTS = {"project.created", "project.published", "review.completed", "dataset.published"}


def sign_payload(secret: str, timestamp: int, body: bytes) -> str:
    msg = str(timestamp).encode() + b"." + body
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def verify_signature(secret: str, header: str, body: bytes, now: Optional[int] = None,
                     tolerance: int = 300) -> bool:
    """Header format: t=<unix>,v1=<hex>. Rejects stale timestamps (replay)."""
    try:
        parts = dict(item.split("=", 1) for item in header.split(","))
        ts = int(parts["t"])
        sig = parts["v1"]
    except (KeyError, ValueError):
        return False
    now = int(time.time()) if now is None else now
    if abs(now - ts) > tolerance:
        return False
    return hmac.compare_digest(sign_payload(secret, ts, body), sig)


@dataclass
class Subscription:
    id: str
    org_id: str
    url: str
    events: frozenset
    secret: str


@dataclass
class Delivery:
    subscription_id: str
    event_id: str
    attempts: int
    delivered: bool
    last_status: Optional[int]


class WebhookDispatcher:
    """Delivers events with HMAC signatures and bounded exponential backoff.

    `transport(url, headers, body) -> status_code` is injected so this works
    with requests, urllib or a test fake. `sleep` is injected for tests.
    """

    def __init__(self, transport: Callable[[str, Dict[str, str], bytes], int],
                 max_attempts: int = 5, base_delay: float = 1.0,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.time):
        self.transport = transport
        self.max_attempts = max_attempts
        self.base_delay = base_delay
        self.sleep = sleep
        self.clock = clock
        self.subs: Dict[str, Subscription] = {}
        self.log: List[Delivery] = []
        self._seen: set = set()  # (sub_id, event_id) already delivered

    def subscribe(self, org_id: str, url: str, events: Iterable[str]) -> Subscription:
        events = frozenset(events)
        if not url.startswith("https://"):
            raise EnterpriseError("webhook URL must use https")
        unknown = events - WEBHOOK_EVENTS
        if unknown:
            raise EnterpriseError(f"unknown events: {sorted(unknown)}")
        sub = Subscription("wh_" + secrets.token_hex(6), org_id, url, events, secrets.token_hex(16))
        self.subs[sub.id] = sub
        return sub

    def emit(self, org_id: str, event: str, data: Dict[str, object], event_id: str) -> List[Delivery]:
        if event not in WEBHOOK_EVENTS:
            raise EnterpriseError(f"unknown event: {event}")
        results = []
        for sub in self.subs.values():
            if sub.org_id != org_id or event not in sub.events:
                continue
            if (sub.id, event_id) in self._seen:
                continue  # idempotent: never deliver the same event twice
            body = json.dumps({"id": event_id, "type": event, "data": data}, sort_keys=True).encode()
            d = self._deliver(sub, event_id, body)
            results.append(d)
            self.log.append(d)
        return results

    def _deliver(self, sub: Subscription, event_id: str, body: bytes) -> Delivery:
        status = None
        attempt = 0
        for attempt in range(1, self.max_attempts + 1):
            ts = int(self.clock())
            headers = {
                "Content-Type": "application/json",
                "X-Scibase-Event-Id": event_id,
                "X-Scibase-Signature": f"t={ts},v1={sign_payload(sub.secret, ts, body)}",
            }
            try:
                status = self.transport(sub.url, headers, body)
            except Exception:
                status = None
            if status is not None and 200 <= status < 300:
                self._seen.add((sub.id, event_id))
                return Delivery(sub.id, event_id, attempt, True, status)
            if status is not None and 400 <= status < 500 and status != 429:
                break  # client error, retrying will not help
            if attempt < self.max_attempts:
                self.sleep(self.base_delay * (2 ** (attempt - 1)))
        return Delivery(sub.id, event_id, attempt, False, status)


# ---------------------------------------------------------------------------
# 3. Export pipelines
# ---------------------------------------------------------------------------

def _check_authors(p: Project) -> None:
    for a in p.authors:
        if a.orcid and not valid_orcid(a.orcid):
            raise EnterpriseError(f"invalid ORCID for {a.name}: {a.orcid}")


def to_jats(p: Project) -> str:
    """Minimal JATS 1.3 article front matter."""
    _check_authors(p)
    contribs = []
    for a in p.authors:
        parts = a.name.rsplit(" ", 1)
        given, surname = (parts[0], parts[1]) if len(parts) == 2 else ("", parts[0])
        orcid = (f'<contrib-id contrib-id-type="orcid">https://orcid.org/{escape(a.orcid)}</contrib-id>'
                 if a.orcid else "")
        aff = f"<aff>{escape(a.affiliation)}</aff>" if a.affiliation else ""
        contribs.append(
            f'<contrib contrib-type="author">{orcid}<name><surname>{escape(surname)}</surname>'
            f"<given-names>{escape(given)}</given-names></name>{aff}</contrib>")
    doi = f'<article-id pub-id-type="doi">{escape(p.doi)}</article-id>' if p.doi else ""
    history = "".join(
        f'<date date-type="rev-recd" specific-use="{escape(v)}"><string-date>{escape(d)}</string-date></date>'
        for v, d in p.versions)
    history = f"<history>{history}</history>" if history else ""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<article xmlns:xlink="http://www.w3.org/1999/xlink" dtd-version="1.3" article-type="research-article">'
        f"<front><article-meta>{doi}"
        f"<title-group><article-title>{escape(p.title)}</article-title></title-group>"
        f'<contrib-group>{"".join(contribs)}</contrib-group>{history}'
        f"<abstract><p>{escape(p.abstract)}</p></abstract>"
        "</article-meta></front></article>"
    )


_LATEX_SPECIAL = {"\\": r"\textbackslash{}", "&": r"\&", "%": r"\%", "$": r"\$", "#": r"\#",
                  "_": r"\_", "{": r"\{", "}": r"\}", "~": r"\textasciitilde{}", "^": r"\textasciicircum{}"}


def latex_escape(s: str) -> str:
    return "".join(_LATEX_SPECIAL.get(c, c) for c in s)


def to_latex(p: Project, documentclass: str = "article") -> str:
    _check_authors(p)
    authors = r" \and ".join(
        latex_escape(a.name) + (rf"\thanks{{ORCID: {a.orcid}}}" if a.orcid else "") for a in p.authors)
    lines = [
        rf"\documentclass{{{documentclass}}}",
        r"\usepackage[utf8]{inputenc}",
        rf"\title{{{latex_escape(p.title)}}}",
        rf"\author{{{authors}}}",
        r"\begin{document}",
        r"\maketitle",
        r"\begin{abstract}",
        latex_escape(p.abstract),
        r"\end{abstract}",
    ]
    if p.doi:
        lines.append(rf"\noindent DOI: \texttt{{{latex_escape(p.doi)}}}")
    if p.versions:
        lines.append(r"\paragraph{Version history} " + "; ".join(
            f"{latex_escape(v)} ({latex_escape(d)})" for v, d in p.versions))
    lines.append(r"\end{document}")
    return "\n".join(lines) + "\n"


def to_bibtex(p: Project) -> str:
    year = p.published.year if p.published else date.today().year
    first = p.authors[0].name.split()[-1].lower() if p.authors else "anon"
    key = re.sub(r"[^a-z0-9]", "", first) + str(year)
    fields = [("title", p.title), ("author", " and ".join(a.name for a in p.authors)), ("year", str(year))]
    if p.doi:
        fields.append(("doi", p.doi))
    body = ",\n".join(f"  {k} = {{{v}}}" for k, v in fields)
    return f"@article{{{key},\n{body}\n}}\n"


def to_zenodo(p: Project) -> Dict[str, object]:
    """Deposition metadata in the shape Zenodo's REST API expects."""
    _check_authors(p)
    creators = []
    for a in p.authors:
        c = {"name": a.name}
        if a.affiliation:
            c["affiliation"] = a.affiliation
        if a.orcid:
            c["orcid"] = a.orcid
        creators.append(c)
    meta = {
        "upload_type": "publication",
        "publication_type": "article",
        "title": p.title,
        "description": p.abstract,
        "creators": creators,
        "access_right": "open" if p.open_access else "closed",
        "keywords": list(p.tags),
    }
    if p.doi:
        meta["doi"] = p.doi
    if p.versions:
        meta["version"] = p.versions[-1][0]
    if p.published:
        meta["publication_date"] = p.published.isoformat()
    return {"metadata": meta}


EXPORTERS: Dict[str, Callable[[Project], object]] = {
    "jats": to_jats,
    "latex": to_latex,
    "bibtex": to_bibtex,
    "zenodo": to_zenodo,
}


def export(p: Project, fmt: str, api_key: Optional[str] = None, keys: Optional[ApiKeyStore] = None) -> object:
    """One-click export. Private projects need an exports:write key from the same org."""
    if fmt not in EXPORTERS:
        raise EnterpriseError(f"unknown export format: {fmt}")
    if p.visibility == "private":
        if not (api_key and keys):
            raise EnterpriseError("private project export needs an API key")
        if keys.authorize(api_key, "exports:write") != p.org_id:
            raise EnterpriseError("API key belongs to another organization")
    return EXPORTERS[fmt](p)
