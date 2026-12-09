"""Scientific Markdown + LaTeX support for the editor.

- Equations: inline ``$...$`` and display ``$$...$$`` (optional ``\\label{eq:x}``)
- Figures ``![caption](src){#fig:x}`` and tables (caption line ``Table: ... {#tbl:x}``)
- Cross references ``@fig:x``, ``@tbl:x``, ``@eq:x`` (or ``\\ref{...}``)
- Citations ``[@key]`` / ``[@a; @b]`` resolved against a bibliography
- Fenced code blocks with a language tag for syntax highlighting
- HTML output uses KaTeX/MathJax delimiters, so either renderer can typeset it
- Reference import: BibTeX, Zotero CSL-JSON, EndNote/RIS
- Publication styles: APA, IEEE, Nature, plus a WYSIWYG round trip for basic markup
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass, field

LABEL_RE = re.compile(r"\{#((?:fig|tbl|eq|sec):[\w.-]+)\}")
REF_RE = re.compile(r"(?<![\w@])@((?:fig|tbl|eq|sec):[\w.-]+)|\\ref\{((?:fig|tbl|eq|sec):[\w.-]+)\}")
CITE_RE = re.compile(r"\[(@[\w:.-]+(?:\s*;\s*@[\w:.-]+)*)\]")
DISPLAY_EQ_RE = re.compile(r"\$\$(.+?)\$\$", re.S)
INLINE_EQ_RE = re.compile(r"(?<![\\$])\$(?!\$)(.+?)(?<![\\$])\$(?!\$)")
EQ_LABEL_RE = re.compile(r"\\label\{(eq:[\w.-]+)\}")
FENCE_RE = re.compile(r"^```([\w+-]*)\n(.*?)^```\s*$", re.S | re.M)
PREFIX = {"fig": "Figure", "tbl": "Table", "eq": "Equation", "sec": "Section"}


class FormatError(ValueError):
    pass


@dataclass
class Issue:
    kind: str
    detail: str


# ----------------------------------------------------------------- analysis
def _strip_code(md: str) -> str:
    return FENCE_RE.sub(lambda m: "\n" * m.group(0).count("\n"), md)


def check_latex(expr: str) -> list[str]:
    """Cheap structural checks that catch the usual typing mistakes."""
    problems = []
    depth = 0
    for i, ch in enumerate(expr):
        if ch == "{" and (i == 0 or expr[i - 1] != "\\"):
            depth += 1
        elif ch == "}" and (i == 0 or expr[i - 1] != "\\"):
            depth -= 1
            if depth < 0:
                problems.append("unmatched '}'")
                depth = 0
    if depth > 0:
        problems.append("unclosed '{'")
    begins = re.findall(r"\\begin\{(\w+\*?)\}", expr)
    ends = re.findall(r"\\end\{(\w+\*?)\}", expr)
    if sorted(begins) != sorted(ends):
        problems.append("\\begin/\\end mismatch")
    if expr.count("\\left") != expr.count("\\right"):
        problems.append("\\left/\\right mismatch")
    return problems


def labels(md: str) -> dict[str, int]:
    """Number every label in document order, per kind."""
    body = _strip_code(md)
    found = []
    for m in LABEL_RE.finditer(body):
        found.append((m.start(), m.group(1)))
    for m in DISPLAY_EQ_RE.finditer(body):
        for lm in EQ_LABEL_RE.finditer(m.group(1)):
            found.append((m.start(), lm.group(1)))
    found.sort()
    counters: dict[str, int] = {}
    out: dict[str, int] = {}
    for _, lab in found:
        kind = lab.split(":", 1)[0]
        if lab in out:
            raise FormatError(f"duplicate label {lab}")
        counters[kind] = counters.get(kind, 0) + 1
        out[lab] = counters[kind]
    return out


def cite_keys(md: str) -> list[str]:
    keys = []
    for m in CITE_RE.finditer(_strip_code(md)):
        for k in m.group(1).split(";"):
            k = k.strip().lstrip("@")
            if k not in keys:
                keys.append(k)
    return keys


def lint(md: str, bibliography: dict | None = None) -> list[Issue]:
    issues = []
    body = _strip_code(md)
    try:
        labs = labels(md)
    except FormatError as e:
        return [Issue("duplicate_label", str(e))]
    for m in REF_RE.finditer(body):
        ref = m.group(1) or m.group(2)
        if ref not in labs:
            issues.append(Issue("broken_ref", ref))
    for m in DISPLAY_EQ_RE.finditer(body):
        for p in check_latex(m.group(1)):
            issues.append(Issue("latex", f"{p} in $${m.group(1).strip()[:40]}$$"))
    rest = DISPLAY_EQ_RE.sub("", body)
    for m in INLINE_EQ_RE.finditer(rest):
        for p in check_latex(m.group(1)):
            issues.append(Issue("latex", f"{p} in ${m.group(1)[:40]}$"))
    if bibliography is not None:
        for k in cite_keys(md):
            if k not in bibliography:
                issues.append(Issue("missing_citation", k))
    return issues


# ----------------------------------------------------------------- rendering
def _inline(text: str, labs, cite_num) -> str:
    stash: list[str] = []

    def keep(s):
        stash.append(s)
        return f"\x00{len(stash) - 1}\x00"

    text = re.sub(r"`([^`]+)`", lambda m: keep(f"<code>{html.escape(m.group(1))}</code>"), text)
    text = INLINE_EQ_RE.sub(lambda m: keep(f'<span class="math inline">\\({html.escape(m.group(1))}\\)</span>'), text)

    def ref(m):
        lab = m.group(1) or m.group(2)
        if lab not in labs:
            return keep(f'<span class="ref broken">??{html.escape(lab)}</span>')
        kind = lab.split(":")[0]
        n = labs[lab]
        shown = f"({n})" if kind == "eq" else f"{PREFIX[kind]} {n}"
        return keep(f'<a class="ref" href="#{html.escape(lab)}">{shown}</a>')

    text = REF_RE.sub(ref, text)

    def cite(m):
        keys = [k.strip().lstrip("@") for k in m.group(1).split(";")]
        return keep("[" + ", ".join(str(cite_num(k)) for k in keys) + "]")

    text = CITE_RE.sub(cite, text)
    text = re.sub(r"!\[([^\]]*)\]\(([^)]+)\)", lambda m: keep(
        f'<img alt="{html.escape(m.group(1))}" src="{html.escape(m.group(2))}">'), text)
    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", lambda m: keep(
        f'<a href="{html.escape(m.group(2))}">{html.escape(m.group(1))}</a>'), text)
    text = html.escape(text, quote=False)
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", r"<em>\1</em>", text)
    return re.sub(r"\x00(\d+)\x00", lambda m: stash[int(m.group(1))], text)


def render_html(md: str, bibliography: dict | None = None, style: str = "ieee") -> str:
    """Render scientific Markdown to HTML with numbered refs and a bibliography."""
    labs = labels(md)
    order: list[str] = []

    def cite_num(k):
        if k not in order:
            order.append(k)
        return order.index(k) + 1

    out = []
    blocks = re.split(r"(```[\w+-]*\n.*?^```\s*$|\$\$.+?\$\$)", md, flags=re.S | re.M)
    for block in blocks:
        if not block.strip():
            continue
        fm = re.match(r"```([\w+-]*)\n(.*?)```\s*$", block, re.S)
        if fm:
            lang = fm.group(1) or "text"
            out.append(f'<pre><code class="language-{html.escape(lang)}">'
                       f"{html.escape(fm.group(2))}</code></pre>")
            continue
        if block.startswith("$$"):
            body = block[2:-2].strip()
            lm = EQ_LABEL_RE.search(body)
            body_clean = EQ_LABEL_RE.sub("", body).strip()
            if lm:
                lab = lm.group(1)
                out.append(f'<div class="math display" id="{lab}">\\[{html.escape(body_clean)}\\]'
                           f'<span class="eqno">({labs[lab]})</span></div>')
            else:
                out.append(f'<div class="math display">\\[{html.escape(body_clean)}\\]</div>')
            continue
        for para in re.split(r"\n\s*\n", block):
            para = para.strip()
            if not para:
                continue
            h = re.match(r"(#{1,6})\s+(.*?)(?:\s*\{#(sec:[\w.-]+)\})?$", para)
            if h and "\n" not in para:
                lvl = len(h.group(1))
                idattr = f' id="{h.group(3)}"' if h.group(3) else ""
                out.append(f"<h{lvl}{idattr}>{_inline(h.group(2), labs, cite_num)}</h{lvl}>")
                continue
            fig = re.match(r"!\[([^\]]*)\]\(([^)]+)\)\s*\{#(fig:[\w.-]+)\}$", para)
            if fig:
                lab = fig.group(3)
                out.append(f'<figure id="{lab}"><img src="{html.escape(fig.group(2))}" '
                           f'alt="{html.escape(fig.group(1))}"><figcaption>Figure {labs[lab]}: '
                           f"{_inline(fig.group(1), labs, cite_num)}</figcaption></figure>")
                continue
            if para.startswith("|"):
                out.append(_table(para, labs, cite_num))
                continue
            out.append(f"<p>{_inline(para, labs, cite_num)}</p>")
    if order:
        bib = bibliography or {}
        items = []
        for i, k in enumerate(order, 1):
            entry = bib.get(k)
            text = format_reference(entry, style, i) if entry else f"[{i}] {k} (missing reference)"
            items.append(f'<li id="ref-{html.escape(k)}">{html.escape(text)}</li>')
        out.append('<section class="references"><h2>References</h2><ol>' + "".join(items) + "</ol></section>")
    return "\n".join(out)


def _table(para, labs, cite_num):
    lines = para.splitlines()
    caption = ""
    if lines and lines[-1].lower().startswith("table:"):
        caption = lines.pop()[6:].strip()
    rows = [[c.strip() for c in l.strip().strip("|").split("|")] for l in lines
            if not re.match(r"^\|?\s*:?-{2,}", l.strip())]
    lab = None
    m = LABEL_RE.search(caption)
    if m:
        lab = m.group(1)
        caption = LABEL_RE.sub("", caption).strip()
    head, body = rows[0], rows[1:]
    th = "".join(f"<th>{_inline(c, labs, cite_num)}</th>" for c in head)
    trs = "".join("<tr>" + "".join(f"<td>{_inline(c, labs, cite_num)}</td>" for c in r) + "</tr>" for r in body)
    cap = ""
    if caption:
        num = f"Table {labs[lab]}: " if lab else ""
        cap = f"<caption>{num}{_inline(caption, labs, cite_num)}</caption>"
    idattr = f' id="{lab}"' if lab else ""
    return f"<table{idattr}>{cap}<thead><tr>{th}</tr></thead><tbody>{trs}</tbody></table>"


def html_to_markdown(src: str) -> str:
    """WYSIWYG side: turn the editor's basic HTML back into Markdown."""
    s = src
    s = re.sub(r"<h([1-6])[^>]*>(.*?)</h\1>", lambda m: "#" * int(m.group(1)) + " " + m.group(2) + "\n\n", s, flags=re.S)
    s = re.sub(r"<(strong|b)>(.*?)</\1>", r"**\2**", s, flags=re.S)
    s = re.sub(r"<(em|i)>(.*?)</\1>", r"*\2*", s, flags=re.S)
    s = re.sub(r'<span class="math inline">\\\((.*?)\\\)</span>', r"$\1$", s, flags=re.S)
    s = re.sub(r'<pre><code class="language-([\w+-]+)">(.*?)</code></pre>',
               lambda m: f"```{m.group(1)}\n{m.group(2)}```\n\n", s, flags=re.S)
    s = re.sub(r"<code>(.*?)</code>", r"`\1`", s, flags=re.S)
    s = re.sub(r'<a href="([^"]+)">(.*?)</a>', r"[\2](\1)", s, flags=re.S)
    s = re.sub(r"<p>(.*?)</p>", r"\1\n\n", s, flags=re.S)
    s = re.sub(r"<br\s*/?>", "\n", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = re.sub(r"\n{3,}", "\n\n", html.unescape(s))
    return s.strip() + "\n"


# ----------------------------------------------------------------- references
def parse_bibtex(src: str) -> dict:
    entries = {}
    for m in re.finditer(r"@(\w+)\s*\{\s*([^,\s]+)\s*,", src):
        start = m.end()
        depth, i = 1, start
        while i < len(src) and depth:
            depth += {"{": 1, "}": -1}.get(src[i], 0)
            i += 1
        body = src[start:i - 1]
        fields = {"type": m.group(1).lower()}
        for fm in re.finditer(r"(\w+)\s*=\s*(\{(?:[^{}]|\{[^{}]*\})*\}|\"[^\"]*\"|\d+)", body):
            val = fm.group(2)
            if val[0] in "{\"":
                val = val[1:-1]
            fields[fm.group(1).lower()] = re.sub(r"[{}]", "", val).strip()
        if "author" in fields:
            fields["authors"] = [a.strip() for a in fields.pop("author").split(" and ")]
        entries[m.group(2)] = fields
    return entries


def parse_csl_json(src: str) -> dict:
    """Zotero / Mendeley CSL-JSON export."""
    out = {}
    for item in json.loads(src):
        authors = [f"{a.get('family', '')}, {a.get('given', '')}".strip(", ") for a in item.get("author", [])]
        year = ""
        parts = item.get("issued", {}).get("date-parts", [[]])
        if parts and parts[0]:
            year = str(parts[0][0])
        out[item["id"]] = {
            "type": item.get("type", "article"), "title": item.get("title", ""), "authors": authors,
            "journal": item.get("container-title", ""), "year": year, "volume": str(item.get("volume", "")),
            "pages": item.get("page", ""), "doi": item.get("DOI", ""),
        }
    return out


def parse_ris(src: str) -> dict:
    """EndNote / RIS export. Keys come from ID, or first author + year."""
    out = {}
    cur: dict = {}
    for line in src.splitlines():
        m = re.match(r"^([A-Z][A-Z0-9])  - ?(.*)$", line)
        if not m:
            continue
        tag, val = m.group(1), m.group(2).strip()
        if tag == "TY":
            cur = {"type": val.lower(), "authors": []}
        elif tag in ("AU", "A1"):
            cur["authors"].append(val)
        elif tag in ("TI", "T1"):
            cur["title"] = val
        elif tag in ("JO", "T2", "JF"):
            cur.setdefault("journal", val)
        elif tag in ("PY", "Y1"):
            cur["year"] = val[:4]
        elif tag == "VL":
            cur["volume"] = val
        elif tag == "SP":
            cur["pages"] = val
        elif tag == "EP":
            cur["pages"] = f"{cur.get('pages', '')}-{val}"
        elif tag == "DO":
            cur["doi"] = val
        elif tag == "ID":
            cur["id"] = val
        elif tag == "ER":
            first = (cur.get("authors") or ["anon"])[0].split(",")[0].strip().lower()
            key = cur.pop("id", None) or f"{first}{cur.get('year', '')}"
            out[key] = cur
            cur = {}
    return out


def _join(names, last_sep, serial):
    if not names:
        return ""
    if len(names) == 1:
        return names[0]
    if len(names) == 2:
        return names[0] + last_sep + names[1]
    return ", ".join(names[:-1]) + ("," if serial else "") + last_sep + names[-1]


def _surname(a):
    return a.split(",")[0].strip() if "," in a else a.split()[-1]


def _initials(a):
    given = a.split(",", 1)[1] if "," in a else " ".join(a.split()[:-1])
    return " ".join(p[0] + "." for p in given.split() if p)


STYLES = ("apa", "ieee", "nature")


def format_reference(e: dict, style: str = "ieee", n: int | None = None) -> str:
    if style not in STYLES:
        raise FormatError(f"unknown style {style}; choose from {STYLES}")
    authors = e.get("authors", [])
    title, journal, year = e.get("title", ""), e.get("journal", ""), e.get("year", "")
    vol, pages, doi = e.get("volume", ""), e.get("pages", ""), e.get("doi", "")
    if style == "apa":
        names = [f"{_surname(a)}, {_initials(a)}".strip(", ") for a in authors]
        who = _join(names, ", & " if len(names) == 2 else " & ", True)
        s = f"{who} ({year}). {title}. {journal}"
        s += f", {vol}" if vol else ""
        s += f", {pages}" if pages else ""
        s += "."
    elif style == "ieee":
        names = [f"{_initials(a)} {_surname(a)}".strip() for a in authors]
        who = _join(names, " and ", True)
        s = f'[{n}] {who}, "{title}," {journal}'
        s += f", vol. {vol}" if vol else ""
        s += f", pp. {pages}" if pages else ""
        s += f", {year}."
    else:  # nature
        names = [f"{_surname(a)}, {_initials(a)}".strip(", ") for a in authors]
        who = _join(names, " & ", False)
        s = f"{n}. {who} {title}. {journal} {vol}, {pages} ({year})."
    if doi:
        s += f" https://doi.org/{doi}"
    return re.sub(r"\s+", " ", s).replace(" ,", ",").strip()


TEMPLATES = {
    "imrad": ["Abstract", "Introduction", "Methods", "Results", "Discussion", "References"],
    "nature-letter": ["Abstract", "Main", "Methods", "Data availability", "References"],
    "ieee-conference": ["Abstract", "Index Terms", "Introduction", "Related Work", "Method",
                        "Experiments", "Conclusion", "References"],
}


def apply_template(name: str, title: str) -> str:
    if name not in TEMPLATES:
        raise FormatError(f"unknown template {name}")
    parts = [f"# {title}", ""]
    for sec in TEMPLATES[name]:
        slug = re.sub(r"[^a-z0-9]+", "-", sec.lower()).strip("-")
        parts += [f"## {sec} {{#sec:{slug}}}", ""]
    return "\n".join(parts)
