# Scientific Knowledge Graph

Reference implementation for issue #17. Python 3.8+, standard library only, no network calls.

## What is in `graph.py`

**Entity extraction** (`ExtractionPipeline`, made of `Extractor` subclasses)
- `LexiconExtractor`: concepts such as genes, diseases, materials and algorithms from pluggable `Lexicon` dictionaries. Small sample lexicons ship with UniProt, MeSH and PubChem style ids. Synonyms map to one id (p53 and TP53 both become `uniprot:P04637`).
- `AuthorExtractor`: authors and affiliations
- `ToolExtractor`: software from notebook `import` lines, R `library()` calls and a known tool list
- `CitationExtractor`: DOIs (lowercased, `https://doi.org/` and trailing punctuation stripped) and arXiv ids
- Any extractor can be replaced, for example by a wrapper around a fine tuned NLP model, as long as it returns `Mention` records
- `to_jsonld()` writes schema.org JSON-LD: `ScholarlyArticle`, `Dataset`, `SoftwareSourceCode`, `HowTo`, with `Person`, `DefinedTerm`, `SoftwareApplication` and citations inside

**Knowledge navigation** (`KnowledgeGraph`)
- Typed property graph. Node types: author, concept, tool, dataset, protocol, funder, project, paper, notebook. Edge types: cites, uses, reuses, authored_by, funded_by, mentions, part_of.
- `ingest()` extracts entities from a `Document` and links them. A cited DOI becomes a placeholder node that is merged into the real document when it is ingested.
- Queries: `projects_citing()`, `using(target, domain=...)`, `reused_by()`, `citing()`
- `filter_nodes()` by type, domain, institution, year range, citation count and reproducibility score
- `shortest_path()` (BFS), `explore()` for concept to datasets to collaborators, `collaboration_graph()`
- `entity_page()` collects mentions, citations, usage and text contexts for one entity

**Recommendations** (`Recommender`)
- `recommend()` scores items by co-citation with what the user cites, cosine similarity of concepts with the user's interests, and use by other papers in the user's field. Every result has a reason string, for example "Researchers in your field are using this method".
- `trends()` compares mention counts between two year windows
- `emerging_clusters()` finds concept pairs that started appearing together recently
- `weekly_digest()` returns a plain text summary

All outputs are sorted with fixed tie breaks, so repeated runs give the same result.

## Tests

```
cd knowledge-graph
python3 -m unittest -v
```
