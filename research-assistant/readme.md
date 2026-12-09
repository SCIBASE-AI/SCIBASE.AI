# Research Assistant Suite

Reference implementation for issue #16. Python 3.8+, standard library only, no network calls.

## What is in `assistant.py`

**Peer review reports** (`PeerReviewer`, `review_manuscript()`)
- Splits a plain text or markdown manuscript into sections
- Clarity: missing standard sections, undefined acronyms, long sentences
- Statistics: p-values without effect sizes or CIs, p just under 0.05, small n, many tests without correction, "significant" with no test named
- Citations: sentences like "studies show" with no citation marker
- Claims vs evidence: words like "proves" or "causes" are flagged high when the design is observational
- Domain templates: `clinical_trials` (registration ID, CONSORT, randomization, blinding, endpoints, adverse events), `molecular_biology`, `quantum_physics`; add your own with `register_template()`
- Optional `llm_hook(text, draft_report_dict)` returning extra findings; the rule engine is the default and a failing hook is recorded, not raised
- Output with `report.to_dict()` or `report.to_markdown()`, plus a 0 to 100 score and a recommendation

**Reproducibility checker** (`ReproducibilityChecker`)
- Copies the project to a temp dir and runs each script with `python -I`, a minimal environment and a timeout; the source dir is never modified
- Runs every script twice and compares stdout and written files to detect non-determinism
- Parses `name: value` lines from stdout and compares them with reported results using a relative tolerance
- Dependencies: pinned (`==`) vs unpinned requirements, imports missing from `requirements.txt`, declared packages not installed
- Checks for raw data, tests and a README
- Score out of 100 with an itemized breakdown (executes 25, deterministic 15, results match 25, dependencies 15, raw data 8, tests 7, README 5)
- Keeps a history per project (optionally saved to JSON); each attempt links to the previous one and records the score change

**Research gap finder** (`GapFinder`)
- Under-studied intersections: keyword pairs or triples that are each common but rarely appear together, ranked by expected minus observed co-occurrence
- Unresolved questions: sentences with "remains unclear", "future work", "open question" and similar, grouped by keyword
- Active topics with low replication rates
- Negative results and stated limitations that suggest follow-up work
- `opportunities_feed(interests, capabilities)`: a ranked feed for one user where every item carries a reason

## Tests

```
cd research-assistant
python3 -m unittest -v
```
