# Enterprise Tooling

Reference implementation for issue #19. Python 3.8+, standard library only, no network calls (the webhook transport is injected).

## What is in `enterprise.py`

**Admin dashboard** (`AdminDashboard`, scoped to one org so data never leaks across institutions)
- Project overview: public vs private, projects per lab
- Contributor analytics: weekday activity heatmap per user, top researchers, cross-lab collaboration pairs
- Usage: logins, submissions, storage, compute
- Productivity per lab: projects, AI reviews, peer reviews
- Compliance: funder mandates without open access, published work missing a DOI, low reproducibility scores
- Custom tags such as `GRANT-TRACKED` or `DOCTORAL WORK` (validated, uppercase)

**API and webhooks**
- `ApiKeyStore`: scoped keys, only SHA-256 hashes stored, revocation
- `WebhookDispatcher`: https only, per-event subscriptions, HMAC-SHA256 signature header `t=<unix>,v1=<hex>`, exponential backoff on 5xx/429/network errors, no retry on other 4xx, idempotent per event id
- `verify_signature()` for receivers, rejects stale timestamps to block replays

**Export pipelines**
- JATS 1.3 XML (journals, PubMed Central), LaTeX, BibTeX, Zenodo deposition metadata
- DOI, ORCID (checksum validated) and version history carried into every format
- `export()` requires an `exports:write` key from the owning org for private projects

## Tests

```
cd enterprise-tooling
python3 -m unittest -v
```
