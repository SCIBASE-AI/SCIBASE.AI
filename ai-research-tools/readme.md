# AI-Assisted Research Tools

Reference implementation for issue #13. Python 3.8+, standard library only. Tests make no network calls: the online retrievers take an injected `http_get` function and are tested against sample responses.

## What is in `ai_tools.py`

**Paper summarizer** (`PaperSummarizer`)
- Three modes: `abstract`, `executive` (overview, key findings, implications, next steps) and `layperson` (shorter sentences, parentheticals dropped, jargon swapped from a small glossary)
- Default engine is extractive: sentences are scored by term frequency, weighted by section (results and conclusions up, methods down, references ignored), with a boost for finding cues such as "we found"
- `LLMBackend` is a Protocol with `complete(prompt, max_words)`. Pass any model wrapper to `PaperSummarizer(backend)` to replace the extractive text; key points are still extracted
- `key_points()` returns key findings, implications and next steps
- Plain text input; `extract_pdf_text()` uses an injected reader, then pypdf if installed, then a small parser for uncompressed PDF text

**Peer review aid** (`PeerReviewAid`, `ReviewReport`)
- Similarity check: 5-word shingles compared against a supplied corpus, reporting Jaccard and containment (share of the manuscript found in the source)
- Readability: Flesch reading ease, long sentences, passive voice ratio; style: repeated words, vague wording, opinion phrasing
- Statistics: recomputes p from `t(df) = x` and `z = x` and flags mismatches, flags `p = 0.000`, p above 1, p-values without an effect size or confidence interval, and two or more p-values between 0.04 and 0.05
- Compliance: ethics, data availability, conflict of interest, funding, preregistration, code availability
- Templates: `general`, `biology` (ethics required), `physics` (no p-value checks, measurement uncertainty required), `social_science` (ethics required, preregistration recommended)
- Report has a 0 to 100 score, issues grouped by category and a JSON friendly `to_dict()`

**Citation tool**
- `CitationRecommender` merges results from any `Retriever`, removes duplicates by DOI or title and ranks by TF-IDF cosine against the document plus highlighted text (highlighted text counts three times)
- Retrievers: `LocalRetriever`, `SemanticScholarClient`, `ArxivClient`, `EuropePmcClient`. The online clients build request URLs and parse responses; a client without `http_get` is skipped
- `format_reference()` in APA, MLA and Nature style; `to_bibtex()` export
- `CitationManager.insert()` puts an in-text citation at a cursor position (numbered for Nature, author and year for APA, author for MLA), reuses numbers for repeat citations and builds the bibliography
- `similar_papers_widget()` returns ranked titles, scores, formatted references and links for a sidebar

## Example

```python
from ai_tools import PaperSummarizer, PeerReviewAid
print(PaperSummarizer().summarize(open("paper.txt").read(), "executive").text)
print(PeerReviewAid("biology").review(open("draft.txt").read()).to_dict())
```

## Tests

```
cd ai-research-tools
python3 -m unittest -v
```
