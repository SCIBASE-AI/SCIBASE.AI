"""Scientific bounty system for SCIBASE (issue #18).

Standard library only. Three parts:
  1. Challenge posting portal: validated challenges with rubric, milestones,
     prize and payout schedule, visibility, pre-qualification, NDA, and
     templates per research vertical.
  2. Submission engine: private per-team project spaces, hash chained audit
     log, versioned artifacts, submission manifests, anonymous participation,
     multi-phase advancement and a sponsor dashboard.
  3. Arbitration and rewards: deliverable checklists, weighted reviewer
     scoring with disagreement flags, feedback threads, an escrow ledger in
     integer cents, payout routing with deterministic remainders, IP terms.

Time always comes from an injected clock so tests are deterministic.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Tuple

Clock = Callable[[], datetime]


class BountyError(ValueError):
    pass


class ValidationError(BountyError):
    pass


class AccessError(BountyError):
    pass


class PhaseError(BountyError):
    pass


class EscrowError(BountyError):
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


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# 1. Challenge posting portal
# ---------------------------------------------------------------------------

DEFAULT_PHASES = ("proposal", "prototype", "final")
VISIBILITIES = ("public", "private")
IP_MODES = ("solver_retains", "sponsored", "open")
OPEN_LICENSES = ("MIT", "Apache-2.0", "BSD-3-Clause", "GPL-3.0", "CC-BY-4.0", "CC0-1.0")


@dataclass(frozen=True)
class Criterion:
    name: str
    weight: float
    description: str = ""


@dataclass(frozen=True)
class Milestone:
    name: str
    deadline: date
    payout_cents: int
    phase: Optional[str] = None  # phase whose qualification unlocks this payment


@dataclass(frozen=True)
class IPTerms:
    mode: str = "solver_retains"
    license: Optional[str] = None  # open: required; sponsored: optional license back to solver


@dataclass
class Challenge:
    id: str
    sponsor: str
    title: str
    problem: str
    context: str
    deliverables: List[str]
    rubric: List[Criterion]
    milestones: List[Milestone]
    prize_cents: int
    vertical: str = "general"
    visibility: str = "public"
    phases: Tuple[str, ...] = DEFAULT_PHASES
    prequalification: bool = False
    nda_required: bool = False
    honorable_mention_cents: int = 0
    ip: IPTerms = field(default_factory=IPTerms)
    created_at: Optional[datetime] = None

    def payout_schedule(self) -> List[Tuple[str, date, int]]:
        return [(m.name, m.deadline, m.payout_cents) for m in self.milestones]


TEMPLATES: Dict[str, dict] = {
    "biotech": {
        "deliverables": ["protocol", "raw_data", "analysis_notebook", "report"],
        "rubric": [("efficacy", 0.4), ("reproducibility", 0.3), ("safety", 0.2), ("cost", 0.1)],
    },
    "materials": {
        "deliverables": ["synthesis_procedure", "characterization_data", "report"],
        "rubric": [("performance", 0.5), ("scalability", 0.3), ("reproducibility", 0.2)],
    },
    "climate": {
        "deliverables": ["model_code", "dataset", "validation_report"],
        "rubric": [("accuracy", 0.4), ("impact", 0.4), ("transparency", 0.2)],
    },
    "ml": {
        "deliverables": ["model_weights", "training_code", "eval_results", "model_card"],
        "rubric": [("benchmark_score", 0.5), ("efficiency", 0.2), ("reproducibility", 0.3)],
    },
    "chemistry": {
        "deliverables": ["reaction_scheme", "spectra", "yield_data", "report"],
        "rubric": [("yield", 0.4), ("selectivity", 0.3), ("green_metrics", 0.3)],
    },
}


def validate_challenge(c: Challenge) -> None:
    for name in ("id", "sponsor", "title", "problem", "context"):
        if not isinstance(getattr(c, name), str) or not getattr(c, name).strip():
            raise ValidationError(f"{name} is required")
    if not c.deliverables or any(not isinstance(d, str) or not d.strip() for d in c.deliverables):
        raise ValidationError("deliverables must be a non-empty list of names")
    if len(set(c.deliverables)) != len(c.deliverables):
        raise ValidationError("deliverables must be unique")
    if not c.rubric:
        raise ValidationError("rubric needs at least one criterion")
    if len({cr.name for cr in c.rubric}) != len(c.rubric):
        raise ValidationError("rubric criterion names must be unique")
    for cr in c.rubric:
        if not 0 < cr.weight <= 1:
            raise ValidationError(f"weight for {cr.name} must be in (0, 1]")
    if abs(sum(cr.weight for cr in c.rubric) - 1.0) > 1e-9:
        raise ValidationError("rubric weights must sum to 1")
    if not isinstance(c.prize_cents, int) or isinstance(c.prize_cents, bool) or c.prize_cents <= 0:
        raise ValidationError("prize_cents must be a positive integer")
    if not isinstance(c.honorable_mention_cents, int) or c.honorable_mention_cents < 0:
        raise ValidationError("honorable_mention_cents must be a non-negative integer")
    if not c.milestones:
        raise ValidationError("at least one milestone is required")
    last = None
    for m in c.milestones:
        if not isinstance(m.payout_cents, int) or m.payout_cents < 0:
            raise ValidationError(f"milestone {m.name} payout must be non-negative integer cents")
        if last is not None and m.deadline <= last:
            raise ValidationError("milestone deadlines must be strictly increasing")
        if m.phase is not None and m.phase not in c.phases:
            raise ValidationError(f"milestone {m.name} references unknown phase {m.phase}")
        last = m.deadline
    if c.created_at is not None and c.milestones[0].deadline <= c.created_at.date():
        raise ValidationError("first milestone deadline must be in the future")
    total = sum(m.payout_cents for m in c.milestones) + c.honorable_mention_cents
    if total != c.prize_cents:
        raise ValidationError(f"payout schedule ({total}) must equal prize ({c.prize_cents})")
    if c.visibility not in VISIBILITIES:
        raise ValidationError("visibility must be public or private")
    if not c.phases or len(set(c.phases)) != len(c.phases):
        raise ValidationError("phases must be a non-empty unique sequence")
    if c.ip.mode not in IP_MODES:
        raise ValidationError(f"ip mode must be one of {IP_MODES}")
    if c.ip.mode == "open" and c.ip.license not in OPEN_LICENSES:
        raise ValidationError("open IP requires an OSI or Creative Commons license")


class ChallengePortal:
    def __init__(self, clock: Clock = system_clock):
        self.clock = clock
        self.challenges: Dict[str, Challenge] = {}

    def post(self, challenge: Challenge) -> Challenge:
        if challenge.id in self.challenges:
            raise ValidationError(f"challenge {challenge.id} already exists")
        challenge.created_at = self.clock()
        validate_challenge(challenge)
        self.challenges[challenge.id] = challenge
        return challenge

    def from_template(self, vertical: str, **kwargs) -> Challenge:
        if vertical not in TEMPLATES:
            raise ValidationError(f"unknown vertical {vertical}")
        t = TEMPLATES[vertical]
        kwargs.setdefault("deliverables", list(t["deliverables"]))
        kwargs.setdefault("rubric", [Criterion(n, w) for n, w in t["rubric"]])
        return self.post(Challenge(vertical=vertical, **kwargs))

    def get(self, challenge_id: str) -> Challenge:
        if challenge_id not in self.challenges:
            raise BountyError(f"unknown challenge {challenge_id}")
        return self.challenges[challenge_id]

    def listing(self, viewer: Optional[str] = None, invited: Tuple[str, ...] = ()) -> List[str]:
        """Public challenges for everyone; private ones only for the sponsor or invitees."""
        out = []
        for c in self.challenges.values():
            if c.visibility == "public" or viewer == c.sponsor or viewer in invited:
                out.append(c.id)
        return sorted(out)


# ---------------------------------------------------------------------------
# 2. Submission engine
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Team:
    id: str
    name: str
    members: Tuple[str, ...]
    institution: Optional[str] = None
    anonymous: bool = False


@dataclass(frozen=True)
class AuditEntry:
    seq: int
    at: str
    actor: str
    action: str
    detail: str
    prev_hash: str
    hash: str


class AuditLog:
    """Append-only log; each entry hashes the previous entry's hash."""

    GENESIS = "0" * 64

    def __init__(self, clock: Clock):
        self.clock = clock
        self._entries: List[AuditEntry] = []

    @staticmethod
    def _digest(seq, at, actor, action, detail, prev) -> str:
        body = json.dumps([seq, at, actor, action, detail, prev], separators=(",", ":"))
        return sha256_hex(body.encode())

    def append(self, actor: str, action: str, detail: str = "") -> AuditEntry:
        prev = self._entries[-1].hash if self._entries else self.GENESIS
        seq = len(self._entries)
        at = self.clock().isoformat()
        e = AuditEntry(seq, at, actor, action, detail, prev,
                       self._digest(seq, at, actor, action, detail, prev))
        self._entries.append(e)
        return e

    @property
    def entries(self) -> Tuple[AuditEntry, ...]:
        return tuple(self._entries)

    def verify(self) -> bool:
        prev = self.GENESIS
        for i, e in enumerate(self._entries):
            if e.seq != i or e.prev_hash != prev:
                return False
            if e.hash != self._digest(e.seq, e.at, e.actor, e.action, e.detail, e.prev_hash):
                return False
            prev = e.hash
        return True


@dataclass(frozen=True)
class ArtifactVersion:
    version: int
    sha256: str
    size: int
    author: str
    at: str


class ProjectSpace:
    """Private workspace for one team in one challenge."""

    def __init__(self, team: Team, clock: Clock):
        self.team = team
        self.clock = clock
        self.log = AuditLog(clock)
        self.artifacts: Dict[str, List[ArtifactVersion]] = {}
        self._blobs: Dict[str, bytes] = {}

    def _check(self, actor: str) -> None:
        if actor not in self.team.members:
            raise AccessError(f"{actor} is not a member of team {self.team.id}")

    def upload(self, actor: str, name: str, content: bytes) -> ArtifactVersion:
        self._check(actor)
        if not name or not isinstance(content, (bytes, bytearray)):
            raise ValidationError("artifact needs a name and bytes content")
        digest = sha256_hex(bytes(content))
        versions = self.artifacts.setdefault(name, [])
        v = ArtifactVersion(len(versions) + 1, digest, len(content), actor, self.clock().isoformat())
        versions.append(v)
        self._blobs[digest] = bytes(content)
        self.log.append(actor, "upload", f"{name}@v{v.version}:{digest}")
        return v

    def read(self, actor: str, name: str, version: Optional[int] = None) -> bytes:
        self._check(actor)
        versions = self.artifacts.get(name)
        if not versions:
            raise BountyError(f"no artifact {name}")
        v = versions[-1] if version is None else versions[version - 1]
        return self._blobs[v.sha256]

    def latest(self) -> Dict[str, ArtifactVersion]:
        return {n: vs[-1] for n, vs in self.artifacts.items()}


@dataclass
class Submission:
    team_id: str
    phase: str
    manifest: Dict[str, str]  # deliverable -> sha256
    missing: List[str]
    complete: bool
    at: str


class SubmissionEngine:
    def __init__(self, portal: ChallengePortal, clock: Clock = system_clock):
        self.portal = portal
        self.clock = clock
        self.spaces: Dict[Tuple[str, str], ProjectSpace] = {}
        self.phase_of: Dict[Tuple[str, str], int] = {}
        self.prequalified: Dict[str, set] = {}
        self.nda_signed: Dict[str, set] = {}
        self.qualified: Dict[Tuple[str, str, str], bool] = {}
        self.submissions: Dict[Tuple[str, str, str], Submission] = {}

    def prequalify(self, sponsor: str, challenge_id: str, team_id: str) -> None:
        c = self.portal.get(challenge_id)
        if sponsor != c.sponsor:
            raise AccessError("only the sponsor can prequalify teams")
        self.prequalified.setdefault(challenge_id, set()).add(team_id)

    def sign_nda(self, challenge_id: str, team_id: str) -> None:
        self.nda_signed.setdefault(challenge_id, set()).add(team_id)

    def register(self, challenge_id: str, team: Team) -> ProjectSpace:
        c = self.portal.get(challenge_id)
        key = (challenge_id, team.id)
        if key in self.spaces:
            raise ValidationError(f"team {team.id} already registered")
        if not team.members:
            raise ValidationError("team needs at least one member")
        if c.prequalification and team.id not in self.prequalified.get(challenge_id, set()):
            raise AccessError("team has not passed pre-qualification")
        if c.nda_required and team.id not in self.nda_signed.get(challenge_id, set()):
            raise AccessError("NDA must be signed before registering")
        space = ProjectSpace(team, self.clock)
        space.log.append(team.members[0], "register", challenge_id)
        self.spaces[key] = space
        self.phase_of[key] = 0
        return space

    def space(self, challenge_id: str, team_id: str) -> ProjectSpace:
        key = (challenge_id, team_id)
        if key not in self.spaces:
            raise BountyError(f"team {team_id} not registered for {challenge_id}")
        return self.spaces[key]

    def current_phase(self, challenge_id: str, team_id: str) -> str:
        self.space(challenge_id, team_id)
        return self.portal.get(challenge_id).phases[self.phase_of[(challenge_id, team_id)]]

    def submit(self, challenge_id: str, team_id: str, actor: str) -> Submission:
        c = self.portal.get(challenge_id)
        sp = self.space(challenge_id, team_id)
        sp._check(actor)
        phase = self.current_phase(challenge_id, team_id)
        latest = sp.latest()
        manifest = {d: latest[d].sha256 for d in c.deliverables if d in latest}
        missing = [d for d in c.deliverables if d not in latest]
        sub = Submission(team_id, phase, manifest, missing, not missing, self.clock().isoformat())
        self.submissions[(challenge_id, team_id, phase)] = sub
        sp.log.append(actor, "submit", f"{phase}:{sha256_hex(json.dumps(manifest, sort_keys=True).encode())}")
        return sub

    def qualify(self, sponsor: str, challenge_id: str, team_id: str, passed: bool) -> None:
        c = self.portal.get(challenge_id)
        if sponsor != c.sponsor:
            raise AccessError("only the sponsor can qualify teams")
        phase = self.current_phase(challenge_id, team_id)
        if (challenge_id, team_id, phase) not in self.submissions:
            raise PhaseError(f"team {team_id} has not submitted for {phase}")
        self.qualified[(challenge_id, team_id, phase)] = passed
        self.space(challenge_id, team_id).log.append(sponsor, "qualify", f"{phase}:{passed}")

    def advance(self, challenge_id: str, team_id: str) -> str:
        c = self.portal.get(challenge_id)
        phase = self.current_phase(challenge_id, team_id)
        if not self.qualified.get((challenge_id, team_id, phase)):
            raise PhaseError(f"team {team_id} is not qualified in {phase}")
        idx = self.phase_of[(challenge_id, team_id)]
        if idx + 1 >= len(c.phases):
            raise PhaseError("already in final phase")
        self.phase_of[(challenge_id, team_id)] = idx + 1
        self.space(challenge_id, team_id).log.append("system", "advance", c.phases[idx + 1])
        return c.phases[idx + 1]

    def display_name(self, challenge_id: str, team_id: str) -> str:
        team = self.space(challenge_id, team_id).team
        if team.anonymous:
            return "Team-" + sha256_hex(f"{challenge_id}:{team_id}".encode())[:8]
        return team.name

    def sponsor_dashboard(self, sponsor: str, challenge_id: str) -> List[dict]:
        c = self.portal.get(challenge_id)
        if sponsor != c.sponsor:
            raise AccessError("dashboard is sponsor only")
        rows = []
        for (cid, tid), sp in sorted(self.spaces.items()):
            if cid != challenge_id:
                continue
            phase = self.current_phase(cid, tid)
            sub = self.submissions.get((cid, tid, phase))
            row = {
                "team": self.display_name(cid, tid),
                "phase": phase,
                "submitted": sub is not None,
                "complete": bool(sub and sub.complete),
                "missing": list(sub.missing) if sub else list(c.deliverables),
                "qualified": self.qualified.get((cid, tid, phase)),
                "audit_ok": sp.log.verify(),
            }
            if not sp.team.anonymous:
                row["members"] = list(sp.team.members)
                row["institution"] = sp.team.institution
            rows.append(row)
        return rows


# ---------------------------------------------------------------------------
# 3. Arbitration and reward distribution
# ---------------------------------------------------------------------------

def deliverable_checklist(challenge: Challenge, submission: Submission) -> List[Tuple[str, bool]]:
    return [(d, d in submission.manifest) for d in challenge.deliverables]


class ReviewBoard:
    """Reviewers score each criterion 0 to 10; scores combine by rubric weight."""

    def __init__(self, challenge: Challenge, disagreement_threshold: float = 3.0):
        self.challenge = challenge
        self.threshold = disagreement_threshold
        self.reviewers: set = set()
        self.scores: Dict[Tuple[str, str], Dict[str, float]] = {}

    def add_reviewer(self, reviewer: str) -> None:
        self.reviewers.add(reviewer)

    def score(self, reviewer: str, team_id: str, scores: Dict[str, float]) -> float:
        if reviewer not in self.reviewers:
            raise AccessError(f"{reviewer} is not an assigned reviewer")
        names = {c.name for c in self.challenge.rubric}
        if set(scores) != names:
            raise ValidationError(f"scores must cover exactly {sorted(names)}")
        for k, v in scores.items():
            if not 0 <= v <= 10:
                raise ValidationError(f"score for {k} must be between 0 and 10")
        self.scores[(team_id, reviewer)] = dict(scores)
        return self.weighted(scores)

    def weighted(self, scores: Dict[str, float]) -> float:
        return round(sum(c.weight * scores[c.name] for c in self.challenge.rubric), 4)

    def aggregate(self, team_id: str) -> dict:
        per = {r: self.weighted(s) for (t, r), s in sorted(self.scores.items()) if t == team_id}
        if not per:
            return {"mean": None, "reviews": 0, "spread": 0.0, "flagged": False, "per_reviewer": {}}
        vals = list(per.values())
        spread = round(max(vals) - min(vals), 4)
        return {"mean": round(sum(vals) / len(vals), 4), "reviews": len(vals), "spread": spread,
                "flagged": spread > self.threshold, "per_reviewer": per}

    def ranking(self, team_ids: List[str]) -> List[Tuple[str, float]]:
        rows = [(t, self.aggregate(t)["mean"]) for t in team_ids]
        rows = [(t, m) for t, m in rows if m is not None]
        return sorted(rows, key=lambda x: (-x[1], x[0]))


@dataclass(frozen=True)
class Message:
    at: str
    sender: str
    role: str
    body: str


class FeedbackThread:
    def __init__(self, sponsor: str, team: Team, clock: Clock = system_clock):
        self.sponsor, self.team, self.clock = sponsor, team, clock
        self.messages: List[Message] = []

    def post(self, sender: str, body: str) -> Message:
        if not body.strip():
            raise ValidationError("message body is empty")
        if sender == self.sponsor:
            role = "sponsor"
        elif sender in self.team.members:
            role = "submitter"
        else:
            raise AccessError(f"{sender} is not part of this thread")
        m = Message(self.clock().isoformat(), sender, role, body)
        self.messages.append(m)
        return m

    def view(self, viewer: str) -> List[dict]:
        """Sponsor sees submitter names masked when the team is anonymous."""
        out = []
        for m in self.messages:
            who = m.sender
            if viewer == self.sponsor and m.role == "submitter" and self.team.anonymous:
                who = "anonymous"
            out.append({"at": m.at, "from": who, "role": m.role, "body": m.body})
        return out


@dataclass(frozen=True)
class Recipient:
    id: str
    kind: str  # individual | team | institution
    share_bps: int  # basis points, all recipients sum to 10000


def split_cents(amount: int, recipients: List[Recipient]) -> Dict[str, int]:
    """Largest remainder split; ties go to the earlier recipient in the list."""
    if not recipients:
        raise ValidationError("at least one recipient is required")
    if any(r.kind not in ("individual", "team", "institution") for r in recipients):
        raise ValidationError("recipient kind must be individual, team or institution")
    if any(r.share_bps <= 0 for r in recipients) or sum(r.share_bps for r in recipients) != 10000:
        raise ValidationError("recipient shares must be positive and sum to 10000 bps")
    if len({r.id for r in recipients}) != len(recipients):
        raise ValidationError("recipient ids must be unique")
    base = [(amount * r.share_bps) // 10000 for r in recipients]
    rema = [(amount * r.share_bps) % 10000 for r in recipients]
    left = amount - sum(base)
    order = sorted(range(len(recipients)), key=lambda i: (-rema[i], i))
    for i in order[:left]:
        base[i] += 1
    return {r.id: base[i] for i, r in enumerate(recipients)}


@dataclass(frozen=True)
class LedgerEntry:
    at: str
    kind: str  # fund | hold | release | refund | payout
    amount: int
    ref: str
    balance_after: int


class Escrow:
    """Per-challenge escrow. Available = funded - held - released - refunded."""

    def __init__(self, challenge: Challenge, clock: Clock = system_clock):
        self.challenge = challenge
        self.clock = clock
        self.available = 0
        self.holds: Dict[str, int] = {}
        self.ledger: List[LedgerEntry] = []
        self.paid_to: Dict[str, int] = {}  # team_id -> cents
        self.paid_out: Dict[str, int] = {}  # recipient id -> cents
        self.released_refs: set = set()

    @staticmethod
    def _amount(amount: int) -> None:
        if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
            raise EscrowError("amount must be a positive integer number of cents")

    def _log(self, kind: str, amount: int, ref: str) -> None:
        self.ledger.append(LedgerEntry(self.clock().isoformat(), kind, amount, ref, self.balance))

    @property
    def balance(self) -> int:
        return self.available + sum(self.holds.values())

    def fund(self, sponsor: str, amount: int) -> None:
        self._amount(amount)
        if sponsor != self.challenge.sponsor:
            raise AccessError("only the sponsor funds escrow")
        if self.balance + sum(self.paid_to.values()) + amount > self.challenge.prize_cents:
            raise EscrowError("funding would exceed the prize amount")
        self.available += amount
        self._log("fund", amount, sponsor)

    def hold(self, ref: str, amount: int) -> None:
        self._amount(amount)
        if ref in self.holds or ref in self.released_refs:
            raise EscrowError(f"hold {ref} already exists")
        if amount > self.available:
            raise EscrowError("insufficient escrowed balance")
        self.available -= amount
        self.holds[ref] = amount
        self._log("hold", amount, ref)

    def release(self, ref: str, team_id: str, recipients: List[Recipient]) -> Dict[str, int]:
        if ref not in self.holds:
            raise EscrowError(f"no hold {ref}")
        amount = self.holds[ref]
        split = split_cents(amount, recipients)
        del self.holds[ref]
        self.released_refs.add(ref)
        self.paid_to[team_id] = self.paid_to.get(team_id, 0) + amount
        for rid, cents in split.items():
            self.paid_out[rid] = self.paid_out.get(rid, 0) + cents
        self._log("release", amount, f"{ref}->{team_id}")
        return split

    def cancel_hold(self, ref: str) -> None:
        if ref not in self.holds:
            raise EscrowError(f"no hold {ref}")
        amount = self.holds.pop(ref)
        self.available += amount
        self._log("cancel_hold", amount, ref)

    def refund(self, amount: int) -> None:
        self._amount(amount)
        if amount > self.available:
            raise EscrowError("refund exceeds unheld escrow balance")
        self.available -= amount
        self._log("refund", amount, self.challenge.sponsor)

    def pay_milestone(self, milestone: str, team_id: str, recipients: List[Recipient],
                      qualified: bool = True) -> Dict[str, int]:
        m = next((x for x in self.challenge.milestones if x.name == milestone), None)
        if m is None:
            raise EscrowError(f"unknown milestone {milestone}")
        if not qualified:
            raise PhaseError(f"team {team_id} did not qualify for milestone {milestone}")
        ref = f"milestone:{milestone}:{team_id}"
        self.hold(ref, m.payout_cents)
        return self.release(ref, team_id, recipients)

    def honorable_mentions(self, team_recipients: Dict[str, List[Recipient]]) -> Dict[str, int]:
        """Split the honorable mention pool evenly across teams (earlier ids get the extra cents)."""
        pool = self.challenge.honorable_mention_cents
        if pool <= 0 or not team_recipients:
            raise EscrowError("no honorable mention pool or no teams")
        teams = sorted(team_recipients)
        base, extra = divmod(pool, len(teams))
        shares = {t: base + (1 if i < extra else 0) for i, t in enumerate(teams)}
        out = {}
        for t in teams:
            ref = f"honorable:{t}"
            self.hold(ref, shares[t])
            for rid, c in self.release(ref, t, team_recipients[t]).items():
                out[rid] = out.get(rid, 0) + c
        return out

    def ip_status(self, team_id: str) -> dict:
        ip = self.challenge.ip
        paid = self.paid_to.get(team_id, 0)
        full = sum(m.payout_cents for m in self.challenge.milestones)
        if ip.mode == "solver_retains":
            return {"mode": ip.mode, "transferred": paid >= full, "owner": "sponsor" if paid >= full else "solver",
                    "license": None}
        if ip.mode == "sponsored":
            return {"mode": ip.mode, "transferred": paid > 0, "owner": "sponsor" if paid > 0 else "solver",
                    "license": ip.license}
        return {"mode": ip.mode, "transferred": False, "owner": "public", "license": ip.license}
