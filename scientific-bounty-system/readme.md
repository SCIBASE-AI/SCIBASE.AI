# Scientific Bounty System

Reference implementation for issue #18. Python 3.8+, standard library only, no network calls. All timestamps come from an injected clock, so tests are deterministic. Money is always integer cents.

## What is in `bounty.py`

**Challenge posting portal** (`ChallengePortal`, `Challenge`)
- Problem description, scientific context, deliverables, evaluation rubric (weights must sum to 1)
- Milestones with strictly increasing future deadlines; the payout schedule plus the honorable mention pool must equal the prize
- Public or private visibility, optional pre-qualification and NDA gates
- Templates for biotech, materials, climate, ml and chemistry
- IP terms: `solver_retains` (default), `sponsored` (optional license), `open` (license required)

**Submission engine** (`SubmissionEngine`, `ProjectSpace`, `AuditLog`)
- One private project space per team; only members can read or upload
- Append-only audit log where each entry stores the SHA-256 of the previous entry; `verify()` detects tampering
- Every artifact upload is a new version with its own content hash
- `submit()` builds a manifest of the latest hash per deliverable and lists anything missing
- Multi-phase challenges (proposal, prototype, final): a team advances only after the sponsor qualifies its submission
- Anonymous teams show up as `Team-<hash>` with no members or institution in the sponsor dashboard

**Arbitration and rewards**
- `deliverable_checklist()` per submission
- `ReviewBoard`: reviewers score each criterion 0 to 10, weighted by the rubric, averaged across reviewers, flagged when the spread is above a threshold
- `FeedbackThread`: sponsor and submitter messages; submitter names are masked for the sponsor on anonymous teams
- `Escrow`: fund, hold, release, cancel hold, refund, with a ledger. Funding cannot exceed the prize and holds or refunds cannot exceed the unheld balance
- Partial milestone payments and an evenly split honorable mention pool
- `split_cents()` routes a payout to individuals, teams or institutions by basis points; leftover cents go by largest remainder, ties to the earlier recipient
- `ip_status()`: solver retains IP until all milestones are paid; sponsored IP transfers on the first payout; open IP stays public under the chosen license

## Tests

```
cd scientific-bounty-system
python3 -m unittest -v
```
