"""Community and user reputation system for SCIBASE (issue #15).

Standard library only. Three parts:
  1. Peer reviews and comments: discipline templates, optional scores on
     clarity, rigor, novelty and reproducibility, inline comments anchored to
     documents, datasets, code and notebooks, four review modes with the
     right visibility and identity masking, review history on profiles and
     project timelines.
  2. Contributor credits: a timestamped contribution log, CRediT role
     validation, git-style weekly contributor graphs and credits on profiles
     and citation pages.
  3. Reputation scoring: a transparent composite score with a per-component
     breakdown, anti-self-endorsement rules, leaderboards by domain, region
     and institution, badges and incentive tiers.

Time always comes from an injected clock so tests are deterministic.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Set, Tuple

Clock = Callable[[], datetime]


class ReputationError(ValueError):
    pass


class ValidationError(ReputationError):
    pass


class AccessError(ReputationError):
    pass


def system_clock() -> datetime:
    return datetime.now(timezone.utc)


class FixedClock:
    """Manually advanced clock for tests."""

    def __init__(self, start: datetime):
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs) -> None:
        self.now = self.now + timedelta(**kwargs)


def pseudonym(prefix: str, *parts: str) -> str:
    """Stable, non-reversible display name such as 'Reviewer-1a2b3c4d'."""
    digest = hashlib.sha256("|".join(parts).encode()).hexdigest()[:8]
    return f"{prefix}-{digest}"


# ---------------------------------------------------------------------------
# Users and projects
# ---------------------------------------------------------------------------

@dataclass
class User:
    id: str
    name: str
    domain: str = "general"
    region: str = "unknown"
    institution: str = "independent"


@dataclass
class Project:
    id: str
    title: str
    authors: Tuple[str, ...]
    domain: str = "general"
    public: bool = True
    citations: int = 0
    reproducible: bool = False
    verified_by: Optional[str] = None


class Registry:
    def __init__(self):
        self.users: Dict[str, User] = {}
        self.projects: Dict[str, Project] = {}

    def add_user(self, user: User) -> User:
        if not user.id or user.id in self.users:
            raise ValidationError(f"invalid or duplicate user id: {user.id!r}")
        self.users[user.id] = user
        return user

    def add_project(self, project: Project) -> Project:
        if not project.id or project.id in self.projects:
            raise ValidationError(f"invalid or duplicate project id: {project.id!r}")
        if not project.authors:
            raise ValidationError("a project needs at least one author")
        for author in project.authors:
            self.user(author)
        self.projects[project.id] = project
        return project

    def user(self, user_id: str) -> User:
        if user_id not in self.users:
            raise ValidationError(f"unknown user: {user_id}")
        return self.users[user_id]

    def project(self, project_id: str) -> Project:
        if project_id not in self.projects:
            raise ValidationError(f"unknown project: {project_id}")
        return self.projects[project_id]

    def projects_by(self, user_id: str) -> List[Project]:
        return [p for p in self.projects.values() if user_id in p.authors]


# ---------------------------------------------------------------------------
# 1. Peer reviews and comments
# ---------------------------------------------------------------------------

REVIEW_TEMPLATES: Dict[str, Tuple[str, ...]] = {
    "biology": ("summary", "experimental_design", "controls_and_replicates", "statistics", "ethics"),
    "physics": ("summary", "theoretical_framework", "methods_and_apparatus", "error_analysis", "conclusions"),
    "social_sciences": ("summary", "research_question", "sampling_and_data", "analysis", "ethics_and_consent"),
    "general": ("summary", "strengths", "weaknesses", "recommendation"),
}
SCORE_CRITERIA = ("clarity", "rigor", "novelty", "reproducibility")
SCORE_RANGE = (1, 5)
REVIEW_MODES = ("public", "semi_private", "single_blind", "double_blind")
BLIND_MODES = ("single_blind", "double_blind")

# Required locator keys for each kind of inline comment anchor.
ANCHOR_TARGETS: Dict[str, Tuple[str, ...]] = {
    "document": ("section", "line_start", "line_end"),
    "dataset": ("row", "column"),
    "code": ("path", "line_start", "line_end"),
    "notebook": ("cell",),
}


def review_template(discipline: str) -> Tuple[str, ...]:
    if discipline not in REVIEW_TEMPLATES:
        raise ValidationError(f"no template for discipline {discipline!r}")
    return REVIEW_TEMPLATES[discipline]


@dataclass
class Review:
    id: str
    project_id: str
    reviewer: str
    discipline: str
    mode: str
    sections: Dict[str, str]
    scores: Dict[str, int]
    created_at: datetime
    ratings: Dict[str, int] = field(default_factory=dict)  # author id -> helpfulness 1..5

    @property
    def quality(self) -> Optional[float]:
        if not self.ratings:
            return None
        return sum(self.ratings.values()) / len(self.ratings)


@dataclass(frozen=True)
class Anchor:
    target: str  # document, dataset, code, notebook
    target_id: str
    locator: Tuple[Tuple[str, object], ...]

    @classmethod
    def make(cls, target: str, target_id: str, **locator) -> "Anchor":
        if target not in ANCHOR_TARGETS:
            raise ValidationError(f"cannot anchor comments to {target!r}")
        missing = [k for k in ANCHOR_TARGETS[target] if k not in locator]
        if missing or not target_id:
            raise ValidationError(f"{target} anchor needs target_id and {', '.join(missing)}")
        if "line_start" in locator and not 1 <= locator["line_start"] <= locator["line_end"]:
            raise ValidationError("line range must satisfy 1 <= line_start <= line_end")
        return cls(target, target_id, tuple(sorted(locator.items())))


@dataclass
class Comment:
    id: str
    project_id: str
    author: str
    anchor: Anchor
    text: str
    created_at: datetime
    parent_id: Optional[str] = None
    resolved_by: Optional[str] = None


class ReviewBoard:
    """Structured peer reviews and inline comments on public projects."""

    def __init__(self, registry: Registry, clock: Clock = system_clock, credits: Optional["ContributionLog"] = None):
        self.registry = registry
        self.clock = clock
        self.credits = credits
        self.reviews: Dict[str, Review] = {}
        self.comments: Dict[str, Comment] = {}

    # -- reviews --

    def submit(self, project_id: str, reviewer: str, sections: Dict[str, str], *,
               discipline: str = "general", mode: str = "public",
               scores: Optional[Dict[str, int]] = None) -> Review:
        project = self.registry.project(project_id)
        self.registry.user(reviewer)
        if not project.public:
            raise AccessError("reviews can only be left on public projects")
        if reviewer in project.authors:
            raise ValidationError("authors cannot review their own project")
        if mode not in REVIEW_MODES:
            raise ValidationError(f"unknown review mode {mode!r}")
        required = review_template(discipline)
        empty = [s for s in required if not sections.get(s, "").strip()]
        if empty:
            raise ValidationError(f"missing template sections: {', '.join(empty)}")
        unknown = set(sections) - set(required)
        if unknown:
            raise ValidationError(f"sections not in the {discipline} template: {', '.join(sorted(unknown))}")
        scores = dict(scores or {})
        for name, value in scores.items():
            if name not in SCORE_CRITERIA:
                raise ValidationError(f"unknown score criterion {name!r}")
            if not isinstance(value, int) or not SCORE_RANGE[0] <= value <= SCORE_RANGE[1]:
                raise ValidationError(f"{name} score must be an integer from 1 to 5")
        review = Review(f"r{len(self.reviews) + 1}", project_id, reviewer, discipline, mode,
                        dict(sections), scores, self.clock())
        self.reviews[review.id] = review
        if self.credits is not None and mode == "public":
            # Only public reviews go on the project graph; logging a blind review there would unmask it.
            self.credits.record(project_id, reviewer, "peer_review", description=f"review {review.id}")
        return review

    def rate(self, review_id: str, rater: str, helpfulness: int) -> Review:
        review = self._review(review_id)
        if rater not in self.registry.project(review.project_id).authors:
            raise AccessError("only project authors rate review quality")
        if not isinstance(helpfulness, int) or not 1 <= helpfulness <= 5:
            raise ValidationError("helpfulness must be an integer from 1 to 5")
        review.ratings[rater] = helpfulness
        return review

    def can_see(self, review: Review, viewer: Optional[str]) -> bool:
        if review.mode == "public":
            return True
        return viewer is not None and viewer in self._circle(review.project_id)

    def view(self, review_id: str, viewer: Optional[str]) -> dict:
        """What `viewer` (None for logged-out visitors) sees of a review."""
        review = self._review(review_id)
        if not self.can_see(review, viewer):
            raise AccessError("this review is not visible to you")
        project = self.registry.project(review.project_id)
        is_reviewer = viewer == review.reviewer
        reviewer_name = review.reviewer
        if review.mode in BLIND_MODES and not is_reviewer:
            reviewer_name = pseudonym("Reviewer", review.id, review.reviewer)
        authors: List[str] = list(project.authors)
        if review.mode == "double_blind" and viewer not in project.authors:
            authors = [pseudonym("Author", project.id, a) for a in project.authors]
        return {
            "id": review.id, "project_id": review.project_id, "mode": review.mode,
            "discipline": review.discipline, "reviewer": reviewer_name, "authors": authors,
            "sections": dict(review.sections), "scores": dict(review.scores),
            "quality": review.quality, "created_at": review.created_at,
        }

    def reviews_for(self, project_id: str, viewer: Optional[str]) -> List[dict]:
        return [self.view(r.id, viewer) for r in self.reviews.values()
                if r.project_id == project_id and self.can_see(r, viewer)]

    def history(self, reviewer: str, viewer: Optional[str]) -> List[dict]:
        """Review history for a profile. Blind reviews are listed only to their
        author; the profile still shows the total count so the reviewer gets credit."""
        entries = []
        for r in self.reviews.values():
            if r.reviewer != reviewer:
                continue
            if r.mode in BLIND_MODES and viewer != reviewer:
                continue
            if not self.can_see(r, viewer):
                continue
            entries.append({"review_id": r.id, "project_id": r.project_id, "mode": r.mode,
                            "quality": r.quality, "created_at": r.created_at})
        return entries

    def reviews_by(self, reviewer: str) -> List[Review]:
        return [r for r in self.reviews.values() if r.reviewer == reviewer]

    # -- inline comments --

    def comment(self, project_id: str, author: str, anchor: Anchor, text: str,
                parent_id: Optional[str] = None) -> Comment:
        project = self.registry.project(project_id)
        self.registry.user(author)
        if not project.public and author not in project.authors:
            raise AccessError("only authors can comment on a private project")
        if not text.strip():
            raise ValidationError("comment text is empty")
        if parent_id is not None:
            parent = self.comments.get(parent_id)
            if parent is None or parent.project_id != project_id:
                raise ValidationError("reply must point at a comment on the same project")
            anchor = parent.anchor
        c = Comment(f"c{len(self.comments) + 1}", project_id, author, anchor, text, self.clock(), parent_id)
        self.comments[c.id] = c
        if self.credits is not None:
            self.credits.record(project_id, author, "comment", description=f"comment {c.id}")
        return c

    def resolve(self, comment_id: str, user: str) -> Comment:
        c = self.comments.get(comment_id)
        if c is None:
            raise ValidationError(f"unknown comment {comment_id}")
        if user not in self.registry.project(c.project_id).authors:
            raise AccessError("only project authors can resolve comments")
        if c.resolved_by is not None:
            raise ValidationError("comment already resolved")
        c.resolved_by = user
        if self.credits is not None:
            self.credits.record(c.project_id, user, "issue_resolution", description=f"resolved {c.id}")
        return c

    def thread(self, comment_id: str) -> List[Comment]:
        root = self.comments[comment_id]
        return [root] + [c for c in self.comments.values() if c.parent_id == root.id]

    def comments_on(self, project_id: str, target: str, target_id: str) -> List[Comment]:
        return [c for c in self.comments.values() if c.project_id == project_id
                and c.anchor.target == target and c.anchor.target_id == target_id]

    # -- helpers --

    def _circle(self, project_id: str) -> Set[str]:
        """Authors plus everyone who has reviewed the project."""
        circle = set(self.registry.project(project_id).authors)
        circle.update(r.reviewer for r in self.reviews.values() if r.project_id == project_id)
        return circle

    def _review(self, review_id: str) -> Review:
        if review_id not in self.reviews:
            raise ValidationError(f"unknown review {review_id}")
        return self.reviews[review_id]


# ---------------------------------------------------------------------------
# 2. Contributor credits
# ---------------------------------------------------------------------------

CREDIT_ROLES = (
    "conceptualization", "data_curation", "formal_analysis", "funding_acquisition",
    "investigation", "methodology", "project_administration", "resources", "software",
    "supervision", "validation", "visualization", "writing_original_draft",
    "writing_review_editing",
)

# Contribution kind -> default CRediT roles when the caller gives none.
CONTRIBUTION_KINDS: Dict[str, Tuple[str, ...]] = {
    "paper_authorship": ("writing_original_draft",),
    "protocol_authorship": ("methodology",),
    "dataset_upload": ("data_curation",),
    "dataset_curation": ("data_curation",),
    "code_commit": ("software",),
    "analysis_script": ("formal_analysis", "software"),
    "peer_review": ("writing_review_editing",),
    "comment": ("writing_review_editing",),
    "issue_resolution": ("project_administration",),
}


@dataclass(frozen=True)
class Contribution:
    id: str
    project_id: str
    user: str
    kind: str
    roles: Tuple[str, ...]
    timestamp: datetime
    description: str = ""


def week_start(ts: datetime) -> datetime:
    day = ts.replace(hour=0, minute=0, second=0, microsecond=0)
    return day - timedelta(days=day.weekday())


class ContributionLog:
    """Append-only, timestamped record of who did what on each project."""

    def __init__(self, registry: Registry, clock: Clock = system_clock):
        self.registry = registry
        self.clock = clock
        self.entries: List[Contribution] = []

    def record(self, project_id: str, user: str, kind: str, roles: Tuple[str, ...] = (),
               description: str = "") -> Contribution:
        self.registry.project(project_id)
        self.registry.user(user)
        if kind not in CONTRIBUTION_KINDS:
            raise ValidationError(f"unknown contribution kind {kind!r}")
        roles = tuple(roles) or CONTRIBUTION_KINDS[kind]
        bad = [r for r in roles if r not in CREDIT_ROLES]
        if bad:
            raise ValidationError(f"not CRediT roles: {', '.join(bad)}")
        entry = Contribution(f"k{len(self.entries) + 1}", project_id, user, kind,
                             tuple(dict.fromkeys(roles)), self.clock(), description)
        self.entries.append(entry)
        return entry

    def for_project(self, project_id: str) -> List[Contribution]:
        return [e for e in self.entries if e.project_id == project_id]

    def contributor_graph(self, project_id: str) -> Dict[str, List[Tuple[datetime, int]]]:
        """Weekly contribution counts per user, like a git contributors chart."""
        buckets: Dict[str, Dict[datetime, int]] = {}
        for e in self.for_project(project_id):
            weeks = buckets.setdefault(e.user, {})
            key = week_start(e.timestamp)
            weeks[key] = weeks.get(key, 0) + 1
        return {u: sorted(w.items()) for u, w in buckets.items()}

    def top_contributors(self, project_id: str) -> List[Tuple[str, int]]:
        counts: Dict[str, int] = {}
        for e in self.for_project(project_id):
            counts[e.user] = counts.get(e.user, 0) + 1
        return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))

    def credits_for(self, user: str) -> Dict[str, List[str]]:
        """Project id -> CRediT roles, for a researcher profile."""
        out: Dict[str, Set[str]] = {}
        for e in self.entries:
            if e.user == user:
                out.setdefault(e.project_id, set()).update(e.roles)
        return {p: sorted(r, key=CREDIT_ROLES.index) for p, r in sorted(out.items())}

    def citation_credits(self, project_id: str) -> List[str]:
        """Lines for a citation page, e.g. 'Ann Lee: Methodology, Software'."""
        roles: Dict[str, Set[str]] = {}
        for e in self.for_project(project_id):
            roles.setdefault(e.user, set()).update(e.roles)
        lines = []
        for user, rs in sorted(roles.items(), key=lambda kv: self.registry.user(kv[0]).name):
            pretty = ", ".join(r.replace("_", " ").capitalize()
                               for r in sorted(rs, key=CREDIT_ROLES.index))
            lines.append(f"{self.registry.user(user).name}: {pretty}")
        return lines


# ---------------------------------------------------------------------------
# 3. Reputation scoring
# ---------------------------------------------------------------------------

# Every number that feeds a score lives here so the formula is public.
WEIGHTS = {
    "citations": 10.0,           # x log2(1 + citations across authored projects)
    "forks": 8.0,                # x log2(1 + forks by non-authors)
    "endorsements": 5.0,         # per independent endorsement, 2.5 from co-authors
    "reviews": 3.0,              # per review x quality factor (avg helpfulness / 3)
    "reproducibility": 25.0,     # per authored project independently verified
    "bounties": 20.0,            # per completed bounty, plus winner bonus
}
COAUTHOR_ENDORSEMENT_FACTOR = 0.5
BOUNTY_WINNER_BONUS = 10.0
TIERS = ((250.0, "Distinguished"), (100.0, "Established"), (25.0, "Contributor"), (0.0, "Newcomer"))


@dataclass(frozen=True)
class Endorsement:
    endorser: str
    endorsee: str
    skill: str
    timestamp: datetime


class ReputationEngine:
    def __init__(self, registry: Registry, reviews: ReviewBoard, clock: Clock = system_clock):
        self.registry = registry
        self.reviews = reviews
        self.clock = clock
        self.forks: List[Tuple[str, str]] = []  # (project_id, forked_by)
        self.endorsements: List[Endorsement] = []
        self.bounties: Dict[str, List[Tuple[str, bool]]] = {}  # user -> [(bounty_id, won)]

    # -- signals --

    def cite(self, project_id: str, count: int = 1) -> None:
        if count < 1:
            raise ValidationError("citation count must be positive")
        self.registry.project(project_id).citations += count

    def fork(self, project_id: str, by: str) -> None:
        self.registry.project(project_id)
        self.registry.user(by)
        self.forks.append((project_id, by))

    def endorse(self, endorser: str, endorsee: str, skill: str) -> Endorsement:
        self.registry.user(endorser)
        self.registry.user(endorsee)
        if endorser == endorsee:
            raise ValidationError("users cannot endorse themselves")
        if not skill.strip():
            raise ValidationError("an endorsement needs a skill")
        if any(e.endorser == endorser and e.endorsee == endorsee and e.skill == skill
               for e in self.endorsements):
            raise ValidationError("already endorsed for this skill")
        e = Endorsement(endorser, endorsee, skill, self.clock())
        self.endorsements.append(e)
        return e

    def verify_reproduction(self, project_id: str, verifier: str) -> Project:
        project = self.registry.project(project_id)
        self.registry.user(verifier)
        if verifier in project.authors:
            raise ValidationError("reproduction must be verified by someone outside the author list")
        project.reproducible = True
        project.verified_by = verifier
        return project

    def complete_bounty(self, user: str, bounty_id: str, won: bool = False) -> None:
        self.registry.user(user)
        done = self.bounties.setdefault(user, [])
        if any(b == bounty_id for b, _ in done):
            raise ValidationError("bounty already recorded for this user")
        done.append((bounty_id, won))

    # -- scoring --

    def _coauthors(self, a: str, b: str) -> bool:
        return any(a in p.authors and b in p.authors for p in self.registry.projects.values())

    def breakdown(self, user: str) -> Dict[str, dict]:
        """Per-component counts and points. The total is just the sum of points."""
        self.registry.user(user)
        authored = self.registry.projects_by(user)
        authored_ids = {p.id for p in authored}

        citations = sum(p.citations for p in authored)
        forks = sum(1 for pid, by in self.forks
                    if pid in authored_ids and by not in self.registry.project(pid).authors)
        independent = [e for e in self.endorsements if e.endorsee == user and not self._coauthors(e.endorser, user)]
        coauthor = [e for e in self.endorsements if e.endorsee == user and self._coauthors(e.endorser, user)]
        endorsement_units = len(independent) + COAUTHOR_ENDORSEMENT_FACTOR * len(coauthor)
        reviews = self.reviews.reviews_by(user)
        review_units = sum((r.quality / 3.0) if r.quality is not None else 1.0 for r in reviews)
        reproducible = sum(1 for p in authored if p.reproducible)
        bounties = self.bounties.get(user, [])
        wins = sum(1 for _, won in bounties if won)

        def entry(count, points, **extra):
            return dict(count=count, points=round(points, 2), **extra)

        return {
            "citations": entry(citations, WEIGHTS["citations"] * math.log2(1 + citations)),
            "forks": entry(forks, WEIGHTS["forks"] * math.log2(1 + forks)),
            "endorsements": entry(len(independent) + len(coauthor), WEIGHTS["endorsements"] * endorsement_units,
                                  coauthor=len(coauthor)),
            "reviews": entry(len(reviews), WEIGHTS["reviews"] * review_units,
                             avg_quality=self.average_review_quality(user)),
            "reproducibility": entry(reproducible, WEIGHTS["reproducibility"] * reproducible),
            "bounties": entry(len(bounties), WEIGHTS["bounties"] * len(bounties) + BOUNTY_WINNER_BONUS * wins,
                              wins=wins),
        }

    def score(self, user: str) -> float:
        return round(sum(c["points"] for c in self.breakdown(user).values()), 2)

    def average_review_quality(self, user: str) -> Optional[float]:
        rated = [r.quality for r in self.reviews.reviews_by(user) if r.quality is not None]
        return round(sum(rated) / len(rated), 2) if rated else None

    def tier(self, user: str) -> str:
        s = self.score(user)
        return next(name for floor, name in TIERS if s >= floor)

    def badges(self, user: str) -> List[str]:
        b = self.breakdown(user)
        authored = self.registry.projects_by(user)
        out = []
        quality = b["reviews"]["avg_quality"]
        if b["reviews"]["count"] >= 5 and quality is not None and quality >= 4.0:
            out.append("Trusted Reviewer")
        public = [p for p in authored if p.public]
        if len(public) >= 3 and sum(p.reproducible for p in public) >= 2:
            out.append("Open Science Champion")
        if b["reproducibility"]["count"] >= 1:
            out.append("Reproducibility Verified")
        if b["bounties"]["wins"] >= 1:
            out.append("Bounty Winner")
        if b["endorsements"]["count"] - b["endorsements"]["coauthor"] >= 10:
            out.append("Community Endorsed")
        return out

    def leaderboard(self, by: Optional[str] = None, value: Optional[str] = None,
                    limit: int = 10) -> List[Tuple[str, float]]:
        """Top users overall, or filtered by domain, region or institution."""
        if by not in (None, "domain", "region", "institution"):
            raise ValidationError(f"cannot rank by {by!r}")
        users = [u for u in self.registry.users.values() if by is None or getattr(u, by) == value]
        ranked = sorted(((u.id, self.score(u.id)) for u in users), key=lambda kv: (-kv[1], kv[0]))
        return ranked[:limit]


# ---------------------------------------------------------------------------
# Profiles and timelines
# ---------------------------------------------------------------------------

class Community:
    """Wires the three parts together around one registry and clock."""

    def __init__(self, clock: Clock = system_clock):
        self.clock = clock
        self.registry = Registry()
        self.credits = ContributionLog(self.registry, clock)
        self.reviews = ReviewBoard(self.registry, clock, self.credits)
        self.reputation = ReputationEngine(self.registry, self.reviews, clock)

    def profile(self, user: str, viewer: Optional[str] = None) -> dict:
        u = self.registry.user(user)
        rep = self.reputation
        return {
            "user": u.id, "name": u.name, "domain": u.domain, "region": u.region,
            "institution": u.institution, "score": rep.score(user), "tier": rep.tier(user),
            "breakdown": rep.breakdown(user), "badges": rep.badges(user),
            "credits": self.credits.credits_for(user),
            "reviews": self.reviews.history(user, viewer),
            "reviews_total": len(self.reviews.reviews_by(user)),
        }

    def timeline(self, project_id: str, viewer: Optional[str] = None) -> List[dict]:
        """Contributions, visible reviews and comments in time order."""
        events = [{"at": e.timestamp, "type": e.kind, "who": e.user, "ref": e.id}
                  for e in self.credits.for_project(project_id)
                  if e.kind not in ("peer_review", "comment")]
        for r in self.reviews.reviews.values():
            if r.project_id == project_id and self.reviews.can_see(r, viewer):
                v = self.reviews.view(r.id, viewer)
                events.append({"at": r.created_at, "type": "review", "who": v["reviewer"], "ref": r.id})
        for c in self.reviews.comments.values():
            if c.project_id == project_id:
                events.append({"at": c.created_at, "type": "comment", "who": c.author, "ref": c.id})
        return sorted(events, key=lambda ev: (ev["at"], ev["ref"]))
