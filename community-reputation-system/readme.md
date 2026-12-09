# Community and User Reputation System

Reference implementation for issue #15. Python 3.8+, standard library only, no network calls. All timestamps come from an injected clock, so tests are deterministic. `Community` wires the three parts together around one registry of users and projects.

## What is in `reputation.py`

**Peer reviews and comments** (`ReviewBoard`, `Review`, `Anchor`, `Comment`)
- Structured reviews on public projects; authors cannot review their own work
- Templates per discipline: `biology`, `physics`, `social_sciences`, `general`. Every template section is required and unknown sections are rejected
- Optional integer scores from 1 to 5 on clarity, rigor, novelty and reproducibility
- Project authors rate each review's helpfulness (1 to 5); the average is the review's quality
- Inline comments anchored to a document (section and line range), dataset (row and column), code (path and line range) or notebook (cell). Replies inherit the root anchor; only authors can resolve a comment
- Review modes:
  - `public`: anyone, including logged out visitors
  - `semi_private`: project authors plus anyone who reviewed the project
  - `single_blind`: same audience as semi-private, reviewer shown as `Reviewer-<hash>` to everyone but the reviewer
  - `double_blind`: reviewer masked as above, and authors shown as `Author-<hash>` to anyone who is not an author
- Review history on profiles (blind reviews are listed only to the reviewer, the total count is always shown) and on project timelines, with masking applied

**Contributor credits** (`ContributionLog`)
- Append-only, timestamped log of paper and protocol authorship, dataset uploads and curation, code commits, analysis scripts, peer reviews, comments and issue resolutions
- All 14 CRediT roles; each contribution kind has default roles and custom roles are validated against the taxonomy
- Reviews, comments and resolutions are logged automatically. Blind reviews are not, since a project graph entry would unmask the reviewer
- `contributor_graph()` gives weekly counts per user (weeks start Monday), `top_contributors()` ranks them
- `credits_for()` lists roles per project for a profile; `citation_credits()` gives lines such as `Ann Lee: Methodology, Software`

**Reputation scoring** (`ReputationEngine`)
- `breakdown()` returns count and points for each component, and `score()` is the plain sum. All weights are in the `WEIGHTS` table:

| Component | Points |
| --- | --- |
| citations | 10 x log2(1 + citations on authored projects) |
| forks | 8 x log2(1 + forks by non-authors) |
| endorsements | 5 each, 2.5 from a co-author |
| reviews | 3 each x (average helpfulness / 3); unrated reviews count as 1 |
| reproducibility | 25 per authored project verified by a non-author |
| bounties | 20 per completion, plus 10 for a win |

- Anti-gaming: no self-endorsement, no duplicate endorsement per skill, co-author endorsements count half, self-forks earn nothing, authors cannot verify their own reproduction, each bounty counts once
- `leaderboard()` overall or by `domain`, `region` or `institution`; ties break by user id
- Tiers: Newcomer (0), Contributor (25), Established (100), Distinguished (250)
- Badges: Trusted Reviewer (5+ reviews, average quality 4+), Open Science Champion (3+ public projects, 2+ reproduced), Reproducibility Verified, Bounty Winner, Community Endorsed (10+ independent endorsements)

## Tests

```
cd community-reputation-system
python3 -m unittest -v
```
