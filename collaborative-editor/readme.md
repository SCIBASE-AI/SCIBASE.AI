# Real-time collaborative research editor

Backend for issue #12: a shared workspace where manuscripts, code and notebooks are co-authored live. Python standard library only. The transport (WebSocket, SSE, long poll) and the browser UI plug in on top: a client only needs to send its ops and fetch `ops_since(seq)`.

## Modules

- `crdt.py`: sequence CRDT (RGA). Every character has a unique id, deletes leave tombstones, and replicas that receive the same ops in any order end with the same text. Early ops are buffered, duplicates are ignored, and a replica can be dumped to JSON for local caching.
- `collab.py`: `Document` (authoritative state and op log) and `Session` (one open tab).
- `scimd.py`: scientific Markdown and LaTeX rendering, linting, reference import and publication styles.
- `notebook.py`: notebook cells, Python/R/Julia kernels and `.ipynb` import/export.

## Feature map

1. Rich scientific formatting (`scimd.py`)
   - Inline `$...$` and display `$$...$$` math, emitted with `\( \)` and `\[ \]` delimiters so KaTeX or MathJax can typeset it
   - Labels `{#fig:x}`, `{#tbl:x}`, `{#sec:x}`, `\label{eq:x}`; references `@fig:x` or `\ref{fig:x}` become numbered links
   - Citations `[@key]` and `[@a; @b]` numbered by first use, with a reference list
   - Fenced code blocks keep their language class for syntax highlighting
   - `lint()` flags broken references, missing citations, duplicate labels and unbalanced LaTeX
   - WYSIWYG toggle: `render_html()` and `html_to_markdown()` round trip the basic markup
   - Reference import: BibTeX, Zotero/Mendeley CSL-JSON, EndNote RIS
   - Styles: APA, IEEE, Nature. Templates: IMRaD, Nature letter, IEEE conference
2. Jupyter notebooks (`notebook.py`)
   - Python kernels are long-lived subprocesses, so state carries across cells; outputs are stdout/stderr, values, tables (list of dicts or DataFrames), PNG images and errors
   - R and Julia run through `Rscript` / `julia` when installed
   - `KernelManager` scopes kernels per project (shared) or per user session (private), with restart, timeout (kills and restarts the kernel) and shutdown
   - Comments can be pinned to a cell id; `.ipynb` (nbformat 4) import and export
3. Real-time collaboration (`collab.py`)
   - Multi-user editing; offline edits sync on reconnect
   - Presence with colors, live cursors anchored to character ids (they move with remote edits), focus, and active/idle/away status
   - Inline comments with reply threads and resolve; the anchored range shrinks as text is deleted
   - Suggestions (insert, delete, replace) with accept/reject, change log and per-character blame
   - Section locks: other users' edits inside a locked range are refused, including offline edits that arrive later
   - Chat per document and per section
   - Roles: viewer, commenter, editor, owner
4. Version history and autosave
   - Autosave on an interval when something changed; `Session.cache()` keeps a tab's state locally
   - `text_at(seq)` shows the document after any single edit
   - Named versions (`Manuscript v1 Draft`), unified diffs between versions, and restore applied as new edits so history stays intact and peers stay in sync
5. Tasks
   - Tasks with assignee, due date and status, linked to a section, a notebook cell or a comment; overdue view

## Example

```python
from collab import Document

doc = Document("paper", owner="ann")
doc.share("ann", "ben", "editor")
a, b = doc.connect("ann"), doc.connect("ben")
a.insert(0, "# Results {#sec:results}\nGrowth was fast.\n")
b.pull()
b.insert(len(b.text), "See @fig:growth.\n")
a.pull()
assert a.text == b.text == doc.text
doc.name_version("ann", "Manuscript v1 Draft")
```

## Tests

```
cd collaborative-editor
python3 -m unittest -v
```

32 tests. They cover convergence of random concurrent edits delivered in shuffled orders, out-of-order and duplicate delivery, cursors, comments, suggestions, locks (live and offline), chat, autosave, the time machine, restore, tasks, the formatter and the Python kernel. The R kernel test runs only when `Rscript` is installed.
