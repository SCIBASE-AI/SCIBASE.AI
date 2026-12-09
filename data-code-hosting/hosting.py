"""Scientific data and code hosting for SCIBASE (issue #14).

Standard library only. Three parts:
  1. Storage engine: a content addressed blob store (SHA-256), folder based
     organization, versioned uploads, type detection by extension, metadata
     aware previews (tables, notebooks, image sizes) and dataset diffing.
  2. Structured metadata: schema validation, schema.org JSON-LD export,
     DataCite export with a required field check, a FAIR checker that reports
     each principle, and a tag index for keywords, instruments, organisms and
     variables.
  3. Executable environments: preset and custom environment specs (parsed
     from environment.yml or a Dockerfile), Dockerfile generation, a sandboxed
     runner with pluggable backends, "reproduce results" by comparing output
     hashes, and 5 field cron schedules.

Time always comes from an injected clock so tests are deterministic.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import shlex
import struct
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

Clock = Callable[[], datetime]


class HostingError(ValueError):
    pass


class ValidationError(HostingError):
    pass


class NotFoundError(HostingError):
    pass


def system_clock() -> datetime:
    return datetime.now(timezone.utc)


class FixedClock:
    """Manually advanced clock for tests."""

    def __init__(self, start: datetime):
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw) -> None:
        self.now = self.now + timedelta(**kw)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# 1. Storage engine
# ---------------------------------------------------------------------------

FILE_TYPES: Dict[str, Tuple[str, str]] = {
    ".csv": ("dataset", "text/csv"),
    ".tsv": ("dataset", "text/tab-separated-values"),
    ".xlsx": ("dataset", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    ".json": ("dataset", "application/json"),
    ".parquet": ("dataset", "application/vnd.apache.parquet"),
    ".py": ("code", "text/x-python"),
    ".r": ("code", "text/x-r"),
    ".jl": ("code", "text/x-julia"),
    ".ipynb": ("notebook", "application/x-ipynb+json"),
    ".png": ("image", "image/png"),
    ".jpg": ("image", "image/jpeg"),
    ".jpeg": ("image", "image/jpeg"),
    ".gif": ("image", "image/gif"),
    ".svg": ("figure", "image/svg+xml"),
    ".tif": ("image", "image/tiff"),
    ".tiff": ("image", "image/tiff"),
    ".pdf": ("figure", "application/pdf"),
    ".mp4": ("video", "video/mp4"),
    ".mov": ("video", "video/quicktime"),
    ".h5": ("model", "application/x-hdf5"),
    ".onnx": ("model", "application/onnx"),
    ".pt": ("model", "application/x-pytorch"),
    ".pkl": ("model", "application/x-pickle"),
    ".fcs": ("raw", "application/vnd.isac.fcs"),
    ".raw": ("raw", "application/octet-stream"),
    ".mzml": ("raw", "application/x-mzml"),
    ".txt": ("text", "text/plain"),
    ".md": ("text", "text/markdown"),
}

TABULAR = {".csv", ".tsv", ".json"}


def detect_type(path: str) -> Tuple[str, str]:
    """Return (category, mime type) for a path, judged by extension."""
    ext = os.path.splitext(path)[1].lower()
    return FILE_TYPES.get(ext, ("other", "application/octet-stream"))


def normalize_path(path: str) -> str:
    parts = [p for p in path.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise ValidationError(f"invalid path: {path!r}")
    return "/".join(parts)


class BlobStore:
    """Content addressed storage. Identical bytes are stored once."""

    def __init__(self):
        self._blobs: Dict[str, bytes] = {}

    def put(self, data: bytes) -> str:
        digest = sha256(data)
        self._blobs.setdefault(digest, bytes(data))
        return digest

    def get(self, digest: str) -> bytes:
        if digest not in self._blobs:
            raise NotFoundError(f"no blob {digest}")
        return self._blobs[digest]

    def __len__(self) -> int:
        return len(self._blobs)


@dataclass(frozen=True)
class FileVersion:
    path: str
    version: int
    sha256: str
    size: int
    category: str
    mime: str
    author: str
    message: str
    uploaded_at: datetime


class Repository:
    """A project's file tree. Every upload of a path is a new version."""

    def __init__(self, clock: Clock = system_clock, store: Optional[BlobStore] = None):
        self.clock = clock
        self.store = store or BlobStore()
        self._files: Dict[str, List[FileVersion]] = {}

    def upload(self, path: str, data: bytes, author: str, message: str = "") -> FileVersion:
        path = normalize_path(path)
        for folder in self.folders():
            if folder == path:
                raise ValidationError(f"{path} is a folder")
        history = self._files.setdefault(path, [])
        digest = self.store.put(data)
        if history and history[-1].sha256 == digest:
            return history[-1]  # unchanged content does not create a version
        cat, mime = detect_type(path)
        fv = FileVersion(path, len(history) + 1, digest, len(data), cat, mime, author, message, self.clock())
        history.append(fv)
        return fv

    def upload_many(self, files: Dict[str, bytes], author: str, message: str = "") -> List[FileVersion]:
        """Drag and drop of a folder: many paths in one call."""
        return [self.upload(p, d, author, message) for p, d in sorted(files.items())]

    def history(self, path: str) -> List[FileVersion]:
        path = normalize_path(path)
        if path not in self._files:
            raise NotFoundError(path)
        return list(self._files[path])

    def version(self, path: str, version: Optional[int] = None) -> FileVersion:
        hist = self.history(path)
        if version is None:
            return hist[-1]
        if not 1 <= version <= len(hist):
            raise NotFoundError(f"{path} has no version {version}")
        return hist[version - 1]

    def read(self, path: str, version: Optional[int] = None) -> bytes:
        return self.store.get(self.version(path, version).sha256)

    def folders(self) -> List[str]:
        out = set()
        for p in self._files:
            parts = p.split("/")[:-1]
            for i in range(1, len(parts) + 1):
                out.add("/".join(parts[:i]))
        return sorted(out)

    def listdir(self, folder: str = "") -> Dict[str, List[str]]:
        prefix = normalize_path(folder) + "/" if folder.strip("/") else ""
        files, dirs = set(), set()
        for p in self._files:
            if not p.startswith(prefix):
                continue
            rest = p[len(prefix):].split("/")
            (dirs if len(rest) > 1 else files).add(rest[0])
        return {"folders": sorted(dirs), "files": sorted(files)}

    def preview(self, path: str, version: Optional[int] = None, rows: int = 5) -> dict:
        fv = self.version(path, version)
        return preview(fv.path, self.store.get(fv.sha256), rows)

    def diff(self, path: str, old: int, new: int, key: Optional[str] = None) -> dict:
        return diff_tables(path, self.read(path, old), self.read(path, new), key)


def parse_table(path: str, data: bytes) -> Tuple[List[str], List[dict]]:
    """Parse CSV, TSV or a JSON list of objects into (columns, rows)."""
    ext = os.path.splitext(path)[1].lower()
    text = data.decode("utf-8-sig")
    if ext in (".csv", ".tsv"):
        reader = csv.DictReader(io.StringIO(text), delimiter="\t" if ext == ".tsv" else ",")
        rows = [dict(r) for r in reader]
        return list(reader.fieldnames or []), rows
    if ext == ".json":
        obj = json.loads(text)
        if isinstance(obj, dict):
            for v in obj.values():  # {"data": [...]} style
                if isinstance(v, list) and all(isinstance(x, dict) for x in v):
                    obj = v
                    break
        if not (isinstance(obj, list) and all(isinstance(x, dict) for x in obj)):
            raise ValidationError("JSON is not a list of records")
        cols: List[str] = []
        for r in obj:
            for k in r:
                if k not in cols:
                    cols.append(k)
        return cols, obj
    raise ValidationError(f"{path} is not tabular")


def image_size(data: bytes) -> Optional[Tuple[int, int]]:
    """Width and height from PNG or GIF header bytes."""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR" and len(data) >= 24:
        return struct.unpack(">II", data[16:24])
    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        return struct.unpack("<HH", data[6:10])
    return None


def preview(path: str, data: bytes, rows: int = 5) -> dict:
    cat, mime = detect_type(path)
    ext = os.path.splitext(path)[1].lower()
    out = {"path": path, "category": cat, "mime": mime, "size": len(data), "sha256": sha256(data)}
    try:
        if ext in TABULAR:
            cols, recs = parse_table(path, data)
            out.update(kind="table", columns=cols, row_count=len(recs), column_count=len(cols),
                       rows=[[r.get(c) for c in cols] for r in recs[:rows]])
        elif ext == ".ipynb":
            nb = json.loads(data.decode("utf-8"))
            cells = nb.get("cells", [])
            counts: Dict[str, int] = {}
            for c in cells:
                counts[c.get("cell_type", "unknown")] = counts.get(c.get("cell_type", "unknown"), 0) + 1
            kernel = nb.get("metadata", {}).get("kernelspec", {})
            out.update(kind="notebook", cell_count=len(cells), cell_types=counts,
                       language=kernel.get("language") or nb.get("metadata", {}).get("language_info", {}).get("name"),
                       outputs=sum(len(c.get("outputs", [])) for c in cells),
                       cells=[{"type": c.get("cell_type"),
                               "first_line": "".join(c.get("source", [])).splitlines()[0] if c.get("source") else ""}
                              for c in cells[:rows]])
        elif cat == "image" and image_size(data) is not None:
            w, h = image_size(data)  # type: ignore[misc]
            out.update(kind="image", width=w, height=h)
        elif cat in ("code", "text"):
            lines = data.decode("utf-8", errors="replace").splitlines()
            out.update(kind="text", line_count=len(lines), head=lines[:rows])
        else:
            out.update(kind="binary")
    except (ValueError, UnicodeDecodeError) as e:
        out.update(kind="unparsed", error=str(e))
    return out


def diff_tables(path: str, old: bytes, new: bytes, key: Optional[str] = None) -> dict:
    """Row and column diff between two versions of a CSV, TSV or JSON table.

    With a key column rows are matched by key and changed cells are reported.
    Without one rows are compared as whole records (multiset), so an edit
    shows up as one removed and one added row.
    """
    ocols, orows = parse_table(path, old)
    ncols, nrows = parse_table(path, new)
    result = {
        "columns_added": [c for c in ncols if c not in ocols],
        "columns_removed": [c for c in ocols if c not in ncols],
        "rows_added": [], "rows_removed": [], "rows_changed": [],
    }
    shared = [c for c in ncols if c in ocols]
    if key:
        if key not in ocols or key not in ncols:
            raise ValidationError(f"key column {key!r} missing")
        o = {str(r.get(key)): r for r in orows}
        n = {str(r.get(key)): r for r in nrows}
        result["rows_added"] = [n[k] for k in n if k not in o]
        result["rows_removed"] = [o[k] for k in o if k not in n]
        for k in n:
            if k in o:
                cells = {c: (o[k].get(c), n[k].get(c)) for c in shared if o[k].get(c) != n[k].get(c)}
                if cells:
                    result["rows_changed"].append({"key": k, "cells": cells})
    else:
        def sig(r):
            return json.dumps([r.get(c) for c in shared], sort_keys=True, default=str)
        pool: Dict[str, List[dict]] = {}
        for r in orows:
            pool.setdefault(sig(r), []).append(r)
        for r in nrows:
            bucket = pool.get(sig(r))
            if bucket:
                bucket.pop()
            else:
                result["rows_added"].append(r)
        result["rows_removed"] = [r for b in pool.values() for r in b]
    result["summary"] = {k: len(result[k]) for k in
                         ("columns_added", "columns_removed", "rows_added", "rows_removed", "rows_changed")}
    return result


# ---------------------------------------------------------------------------
# 2. Structured metadata
# ---------------------------------------------------------------------------

DOI_RE = re.compile(r"^10\.\d{4,9}/\S+$")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
ORCID_RE = re.compile(r"^\d{4}-\d{4}-\d{4}-\d{3}[\dX]$")
KNOWN_LICENSES = {"CC0-1.0", "CC-BY-4.0", "CC-BY-SA-4.0", "CC-BY-NC-4.0", "MIT", "Apache-2.0",
                  "BSD-3-Clause", "GPL-3.0-only", "ODbL-1.0"}
OPEN_FORMATS = {"text/csv", "text/tab-separated-values", "application/json", "application/vnd.apache.parquet",
                "application/x-ipynb+json", "text/x-python", "text/x-r", "text/x-julia", "image/png",
                "image/svg+xml", "application/x-hdf5", "application/onnx", "text/plain", "text/markdown",
                "application/x-mzml"}
RESOURCE_TYPES = {"Dataset": "Dataset", "Software": "SoftwareSourceCode"}
ACCESS_LEVELS = {"open", "restricted", "embargoed"}
TAG_CATEGORIES = ("keyword", "instrument", "organism", "variable")

# field: (type, required)
METADATA_SCHEMA: Dict[str, Tuple[type, bool]] = {
    "identifier": (str, True),
    "title": (str, True),
    "creators": (list, True),
    "publisher": (str, True),
    "publication_year": (int, True),
    "resource_type": (str, True),
    "description": (str, False),
    "license": (str, False),
    "version": (str, False),
    "keywords": (list, False),
    "url": (str, False),
    "access": (str, False),
    "formats": (list, False),
    "related_identifiers": (list, False),
    "programming_language": (str, False),
}


def identifier_kind(identifier: str) -> Optional[str]:
    if DOI_RE.match(identifier):
        return "DOI"
    if UUID_RE.match(identifier):
        return "UUID"
    return None


def validate_metadata(meta: dict, now_year: int = 9999) -> List[str]:
    """Return a list of problems; an empty list means the record is valid."""
    errors = []
    for name, (typ, required) in METADATA_SCHEMA.items():
        if name not in meta or meta[name] in (None, "", []):
            if required:
                errors.append(f"{name}: required")
            continue
        if not isinstance(meta[name], typ) or (typ is int and isinstance(meta[name], bool)):
            errors.append(f"{name}: expected {typ.__name__}")
    for name in meta:
        if name not in METADATA_SCHEMA:
            errors.append(f"{name}: unknown field")
    if errors:
        return errors
    if identifier_kind(meta["identifier"]) is None:
        errors.append("identifier: must be a DOI (10.xxxx/...) or UUID")
    for i, c in enumerate(meta["creators"]):
        if not isinstance(c, dict) or not c.get("name"):
            errors.append(f"creators[{i}]: name required")
        elif c.get("orcid") and not ORCID_RE.match(c["orcid"]):
            errors.append(f"creators[{i}]: bad ORCID")
    if not 1900 <= meta["publication_year"] <= now_year:
        errors.append("publication_year: out of range")
    if meta["resource_type"] not in RESOURCE_TYPES:
        errors.append(f"resource_type: one of {sorted(RESOURCE_TYPES)}")
    lic = meta.get("license")
    if lic and lic not in KNOWN_LICENSES and not lic.startswith("http"):
        errors.append("license: SPDX id or URL required")
    if meta.get("access") and meta["access"] not in ACCESS_LEVELS:
        errors.append(f"access: one of {sorted(ACCESS_LEVELS)}")
    return errors


def _require_valid(meta: dict) -> None:
    errs = validate_metadata(meta)
    if errs:
        raise ValidationError("; ".join(errs))


def license_url(lic: str) -> str:
    return lic if lic.startswith("http") else f"https://spdx.org/licenses/{lic}.html"


def to_jsonld(meta: dict) -> dict:
    """schema.org JSON-LD for Dataset or SoftwareSourceCode records."""
    _require_valid(meta)
    ident = meta["identifier"]
    doc = {
        "@context": "https://schema.org",
        "@type": RESOURCE_TYPES[meta["resource_type"]],
        "@id": f"https://doi.org/{ident}" if identifier_kind(ident) == "DOI" else f"urn:uuid:{ident}",
        "identifier": ident,
        "name": meta["title"],
        "creator": [{"@type": "Person", "name": c["name"],
                     **({"@id": f"https://orcid.org/{c['orcid']}"} if c.get("orcid") else {}),
                     **({"affiliation": {"@type": "Organization", "name": c["affiliation"]}}
                        if c.get("affiliation") else {})} for c in meta["creators"]],
        "publisher": {"@type": "Organization", "name": meta["publisher"]},
        "datePublished": str(meta["publication_year"]),
    }
    if meta.get("description"):
        doc["description"] = meta["description"]
    if meta.get("license"):
        doc["license"] = license_url(meta["license"])
    if meta.get("version"):
        doc["version"] = meta["version"]
    if meta.get("keywords"):
        doc["keywords"] = list(meta["keywords"])
    if meta.get("url"):
        doc["url"] = meta["url"]
    if meta["resource_type"] == "Dataset" and meta.get("formats"):
        doc["distribution"] = [{"@type": "DataDownload", "encodingFormat": f} for f in meta["formats"]]
    if meta["resource_type"] == "Software" and meta.get("programming_language"):
        doc["programmingLanguage"] = meta["programming_language"]
    doc["isAccessibleForFree"] = meta.get("access", "open") == "open"
    return doc


DATACITE_REQUIRED = ("doi", "creators", "titles", "publisher", "publicationYear", "types")


def to_datacite(meta: dict) -> dict:
    """DataCite 4.x JSON attributes. Raises ValidationError if a mandatory property is missing."""
    missing = [f for f in ("identifier", "creators", "title", "publisher", "publication_year", "resource_type")
               if not meta.get(f)]
    if missing:
        raise ValidationError("DataCite mandatory fields missing: " + ", ".join(missing))
    _require_valid(meta)
    if identifier_kind(meta["identifier"]) != "DOI":
        raise ValidationError("DataCite registration needs a DOI identifier")
    attrs = {
        "doi": meta["identifier"],
        "identifiers": [{"identifier": meta["identifier"], "identifierType": "DOI"}],
        "creators": [{"name": c["name"], "nameType": "Personal",
                      "affiliation": [c["affiliation"]] if c.get("affiliation") else [],
                      "nameIdentifiers": [{"nameIdentifier": f"https://orcid.org/{c['orcid']}",
                                           "nameIdentifierScheme": "ORCID"}] if c.get("orcid") else []}
                     for c in meta["creators"]],
        "titles": [{"title": meta["title"]}],
        "publisher": meta["publisher"],
        "publicationYear": meta["publication_year"],
        "types": {"resourceTypeGeneral": meta["resource_type"], "resourceType": meta["resource_type"]},
        "schemaVersion": "http://datacite.org/schema/kernel-4",
    }
    if meta.get("description"):
        attrs["descriptions"] = [{"description": meta["description"], "descriptionType": "Abstract"}]
    if meta.get("keywords"):
        attrs["subjects"] = [{"subject": k} for k in meta["keywords"]]
    if meta.get("license"):
        attrs["rightsList"] = [{"rights": meta["license"], "rightsUri": license_url(meta["license"])}]
    if meta.get("version"):
        attrs["version"] = meta["version"]
    if meta.get("formats"):
        attrs["formats"] = list(meta["formats"])
    if meta.get("url"):
        attrs["url"] = meta["url"]
    if meta.get("related_identifiers"):
        attrs["relatedIdentifiers"] = list(meta["related_identifiers"])
    absent = [k for k in DATACITE_REQUIRED if not attrs.get(k)]
    if absent:
        raise ValidationError("DataCite export incomplete: " + ", ".join(absent))
    return attrs


def fair_check(meta: dict, indexed: bool = False, api_url: Optional[str] = None,
               versions: int = 0) -> dict:
    """Score a record against the four FAIR principles.

    Returns {principle: {"passed": bool, "checks": {name: bool}}} plus an
    overall "score" (fraction of checks passed) and "compliant" flag.
    """
    ident = meta.get("identifier") or ""
    formats = meta.get("formats") or []
    principles = {
        "findable": {
            "persistent_identifier": identifier_kind(ident) is not None,
            "rich_metadata": bool(meta.get("title") and meta.get("description") and meta.get("keywords")),
            "indexed": indexed,
        },
        "accessible": {
            "persistent_link": bool(meta.get("url")) or identifier_kind(ident) == "DOI",
            "access_policy_declared": meta.get("access") in ACCESS_LEVELS,
            "standard_protocol": bool(api_url and api_url.startswith("https://")),
        },
        "interoperable": {
            "machine_readable_formats": bool(formats) and all(f in OPEN_FORMATS for f in formats),
            "schema_valid": not validate_metadata(meta),
            "linked_references": bool(meta.get("related_identifiers")),
        },
        "reusable": {
            "license": bool(meta.get("license")),
            "provenance": bool(meta.get("creators")) and all(isinstance(c, dict) and c.get("name")
                                                             for c in meta.get("creators", [])),
            "versioned": bool(meta.get("version")) or versions > 0,
        },
    }
    report: dict = {}
    total = passed = 0
    for name, checks in principles.items():
        report[name] = {"passed": all(checks.values()), "checks": checks,
                        "missing": [c for c, ok in checks.items() if not ok]}
        total += len(checks)
        passed += sum(checks.values())
    report["score"] = round(passed / total, 3)
    report["compliant"] = all(report[p]["passed"] for p in principles)
    return report


class TagIndex:
    """Tags in four categories; values are case insensitive."""

    def __init__(self):
        self._by_asset: Dict[str, Dict[str, set]] = {}
        self._index: Dict[Tuple[str, str], set] = {}

    @staticmethod
    def _norm(category: str, value: str) -> Tuple[str, str]:
        if category not in TAG_CATEGORIES:
            raise ValidationError(f"tag category must be one of {TAG_CATEGORIES}")
        v = " ".join(value.strip().lower().split())
        if not v:
            raise ValidationError("empty tag")
        return category, v

    def tag(self, asset: str, category: str, *values: str) -> None:
        for value in values:
            key = self._norm(category, value)
            self._by_asset.setdefault(asset, {}).setdefault(key[0], set()).add(key[1])
            self._index.setdefault(key, set()).add(asset)

    def untag(self, asset: str, category: str, value: str) -> None:
        key = self._norm(category, value)
        self._by_asset.get(asset, {}).get(key[0], set()).discard(key[1])
        self._index.get(key, set()).discard(asset)

    def tags(self, asset: str) -> Dict[str, List[str]]:
        return {c: sorted(v) for c, v in self._by_asset.get(asset, {}).items() if v}

    def search(self, match_all: bool = True, **criteria: str) -> List[str]:
        """search(organism="E. coli", instrument="Orbitrap") returns matching asset ids."""
        sets = [self._index.get(self._norm(c, v), set()) for c, v in criteria.items()]
        if not sets:
            return []
        result = set.intersection(*sets) if match_all else set.union(*sets)
        return sorted(result)


# ---------------------------------------------------------------------------
# 3. Executable environments
# ---------------------------------------------------------------------------

@dataclass
class EnvironmentSpec:
    name: str
    base_image: str
    language: str
    packages: List[str] = field(default_factory=list)       # language level packages
    pip: List[str] = field(default_factory=list)
    system: List[str] = field(default_factory=list)         # apt packages
    env: Dict[str, str] = field(default_factory=dict)
    run: List[str] = field(default_factory=list)            # extra RUN lines
    workdir: str = "/work"
    command: List[str] = field(default_factory=list)
    channels: List[str] = field(default_factory=list)       # conda channels

    def to_dockerfile(self) -> str:
        lines = [f"FROM {self.base_image}"]
        if self.system:
            lines.append("RUN apt-get update && apt-get install -y --no-install-recommends "
                         + " ".join(sorted(self.system)) + " && rm -rf /var/lib/apt/lists/*")
        if self.packages:
            if self.language == "r":
                pkgs = ", ".join(f'"{p}"' for p in self.packages)
                lines.append(f"RUN Rscript -e 'install.packages(c({pkgs}), repos=\"https://cloud.r-project.org\")'")
            elif self.language == "julia":
                pkgs = ", ".join(f'"{p}"' for p in self.packages)
                lines.append(f"RUN julia -e 'using Pkg; Pkg.add([{pkgs}])'")
            elif self.language == "conda":
                chans = "".join(f"-c {shlex.quote(c)} " for c in self.channels)
                lines.append(f"RUN conda install -y {chans}" + " ".join(shlex.quote(p) for p in self.packages))
            else:
                lines.append("RUN pip install --no-cache-dir " + " ".join(shlex.quote(p) for p in self.packages))
        if self.pip:
            lines.append("RUN pip install --no-cache-dir " + " ".join(shlex.quote(p) for p in self.pip))
        lines.extend(f"RUN {r}" for r in self.run)
        lines.extend(f"ENV {k}={shlex.quote(v)}" for k, v in sorted(self.env.items()))
        lines.append(f"WORKDIR {self.workdir}")
        lines.append("RUN useradd -m runner || true")
        lines.append("USER runner")
        if self.command:
            lines.append("CMD " + json.dumps(self.command))
        return "\n".join(lines) + "\n"


PRESETS: Dict[str, EnvironmentSpec] = {
    "python": EnvironmentSpec("python", "python:3.12-slim", "python",
                              ["numpy", "pandas", "scipy", "matplotlib", "jupyter", "nbconvert"]),
    "r": EnvironmentSpec("r", "rocker/r-ver:4.4", "r", ["tidyverse", "data.table", "rmarkdown"]),
    "julia": EnvironmentSpec("julia", "julia:1.10", "julia", ["DataFrames", "CSV", "Plots"]),
    "tensorflow": EnvironmentSpec("tensorflow", "tensorflow/tensorflow:2.16.1", "python",
                                  ["pandas", "scikit-learn", "jupyter", "nbconvert"]),
    "pytorch": EnvironmentSpec("pytorch", "pytorch/pytorch:2.3.0-cuda12.1-cudnn8-runtime", "python",
                               ["pandas", "torchvision", "jupyter", "nbconvert"]),
}


def preset(name: str) -> EnvironmentSpec:
    if name not in PRESETS:
        raise NotFoundError(f"no preset {name!r}; choose from {sorted(PRESETS)}")
    p = PRESETS[name]
    return EnvironmentSpec(p.name, p.base_image, p.language, list(p.packages), list(p.pip),
                           list(p.system), dict(p.env), list(p.run), p.workdir, list(p.command),
                           list(p.channels))


def parse_environment_yml(text: str) -> EnvironmentSpec:
    """Minimal parser for conda environment.yml (name, channels, dependencies, pip)."""
    name, channels, deps, pip = "custom", [], [], []
    section = None
    in_pip, pip_indent = False, 0
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        s = line.strip()
        if indent == 0:
            in_pip = False
            if s.startswith("name:"):
                name = s.split(":", 1)[1].strip().strip("'\"") or name
                section = None
            elif s.startswith("channels:"):
                section = "channels"
            elif s.startswith("dependencies:"):
                section = "deps"
            else:
                section = None
            continue
        if not s.startswith("- "):
            continue
        item = s[2:].strip().strip("'\"")
        if section == "channels":
            channels.append(item)
        elif section == "deps":
            if item.rstrip(":") == "pip" and item.endswith(":"):
                in_pip, pip_indent = True, indent
            elif in_pip and indent > pip_indent:
                pip.append(item)
            else:
                in_pip = False
                deps.append(item)
    if not deps and not pip:
        raise ValidationError("environment.yml has no dependencies")
    return EnvironmentSpec(name, "continuumio/miniconda3:latest", "conda", deps, pip, channels=channels)


def parse_dockerfile(text: str) -> EnvironmentSpec:
    """Minimal Dockerfile reader: FROM, RUN, ENV, WORKDIR, CMD (with line continuations)."""
    joined = re.sub(r"\\\r?\n", " ", text)
    spec: Optional[EnvironmentSpec] = None
    for raw in joined.splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        instr, _, arg = s.partition(" ")
        instr, arg = instr.upper(), " ".join(arg.split())
        if instr == "FROM":
            image = arg.split(" AS ")[0].split(" as ")[0].strip()
            spec = EnvironmentSpec("custom", image, "custom")
            continue
        if spec is None:
            raise ValidationError("Dockerfile must start with FROM")
        if instr == "RUN":
            spec.run.append(arg)
        elif instr == "ENV":
            if "=" in arg.split(" ")[0]:
                for tok in shlex.split(arg):
                    k, _, v = tok.partition("=")
                    spec.env[k] = v
            else:
                k, _, v = arg.partition(" ")
                spec.env[k] = v
        elif instr == "WORKDIR":
            spec.workdir = arg
        elif instr in ("CMD", "ENTRYPOINT"):
            try:
                spec.command = json.loads(arg)
            except ValueError:
                spec.command = shlex.split(arg)
    if spec is None:
        raise ValidationError("no FROM instruction")
    return spec


@dataclass
class Job:
    """What to run: input files, a command, and which output files to keep."""
    name: str
    command: List[str]
    files: Dict[str, bytes] = field(default_factory=dict)
    outputs: List[str] = field(default_factory=list)
    timeout: float = 60.0
    kind: str = "script"  # script, notebook or training


def notebook_job(name: str, notebook_path: str, notebook: bytes, outputs: Sequence[str] = (),
                 timeout: float = 600.0) -> Job:
    cmd = ["jupyter", "nbconvert", "--to", "notebook", "--execute", "--output", "executed.ipynb", notebook_path]
    return Job(name, cmd, {notebook_path: notebook}, ["executed.ipynb", *outputs], timeout, "notebook")


@dataclass
class RunResult:
    returncode: int
    stdout: str
    stderr: str
    outputs: Dict[str, Optional[str]]  # path -> sha256, None if not produced
    timed_out: bool = False
    duration: float = 0.0


class Backend:
    name = "abstract"

    def run(self, spec: EnvironmentSpec, job: Job) -> RunResult:  # pragma: no cover
        raise NotImplementedError


def _materialize(job: Job, root: str) -> None:
    for rel, data in job.files.items():
        dest = os.path.join(root, normalize_path(rel))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as f:
            f.write(data)


def _collect(job: Job, root: str) -> Dict[str, Optional[str]]:
    out = {}
    for rel in job.outputs:
        p = os.path.join(root, normalize_path(rel))
        if os.path.isfile(p):
            with open(p, "rb") as f:
                out[rel] = sha256(f.read())
        else:
            out[rel] = None
    return out


class LocalSubprocessBackend(Backend):
    """Runs the command in a fresh temp directory with a minimal environment
    and a hard timeout. Isolation is process level only; use DockerBackend
    for real containment."""
    name = "local"

    def __init__(self, timer: Callable[[], float] = time.monotonic):
        self.timer = timer

    def run(self, spec: EnvironmentSpec, job: Job) -> RunResult:
        with tempfile.TemporaryDirectory(prefix="scibase-run-") as root:
            _materialize(job, root)
            env = {"PATH": os.environ.get("PATH", ""), "HOME": root, "LC_ALL": "C",
                   "PYTHONHASHSEED": "0", **spec.env}
            start = self.timer()
            try:
                p = subprocess.run(job.command, cwd=root, env=env, capture_output=True,
                                   timeout=job.timeout, stdin=subprocess.DEVNULL)
                rc, so, se, to = p.returncode, p.stdout, p.stderr, False
            except subprocess.TimeoutExpired as e:
                rc, so, se, to = -9, e.stdout or b"", e.stderr or b"", True
            dur = self.timer() - start
            return RunResult(rc, so.decode("utf-8", "replace"), se.decode("utf-8", "replace"),
                             _collect(job, root), to, dur)


class DockerBackend(Backend):
    """Builds `docker build` / `docker run` command lines with no network, a
    read only root, dropped capabilities and resource limits. The executor is
    injectable; by default it calls subprocess."""
    name = "docker"

    def __init__(self, memory: str = "4g", cpus: str = "2", network: str = "none",
                 gpus: Optional[str] = None,
                 executor: Optional[Callable[[List[str], float], Tuple[int, str, str]]] = None):
        self.memory, self.cpus, self.network, self.gpus = memory, cpus, network, gpus
        self.executor = executor or self._subprocess

    @staticmethod
    def _subprocess(cmd: List[str], timeout: float) -> Tuple[int, str, str]:  # pragma: no cover
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr

    @staticmethod
    def image_tag(spec: EnvironmentSpec) -> str:
        return f"scibase-env/{spec.name}:{sha256(spec.to_dockerfile().encode())[:12]}"

    def build_command(self, spec: EnvironmentSpec, context_dir: str) -> List[str]:
        return ["docker", "build", "-t", self.image_tag(spec), "-f", os.path.join(context_dir, "Dockerfile"),
                context_dir]

    def run_command(self, spec: EnvironmentSpec, job: Job, host_dir: str) -> List[str]:
        cmd = ["docker", "run", "--rm", f"--network={self.network}", f"--memory={self.memory}",
               f"--cpus={self.cpus}", "--pids-limit=512", "--read-only", "--cap-drop=ALL",
               "--security-opt=no-new-privileges", "--tmpfs", "/tmp:rw,size=512m",
               "-v", f"{host_dir}:{spec.workdir}:rw", "-w", spec.workdir]
        if self.gpus:
            cmd += ["--gpus", self.gpus]
        for k, v in sorted(spec.env.items()):
            cmd += ["-e", f"{k}={v}"]
        cmd += [self.image_tag(spec), *job.command]
        return cmd

    def run(self, spec: EnvironmentSpec, job: Job) -> RunResult:
        with tempfile.TemporaryDirectory(prefix="scibase-docker-") as root:
            with open(os.path.join(root, "Dockerfile"), "w") as f:
                f.write(spec.to_dockerfile())
            rc, so, se = self.executor(self.build_command(spec, root), 1800)
            if rc != 0:
                return RunResult(rc, so, se, {o: None for o in job.outputs})
            work = os.path.join(root, "work")
            os.makedirs(work)
            _materialize(job, work)
            rc, so, se = self.executor(self.run_command(spec, job, work), job.timeout)
            return RunResult(rc, so, se, _collect(job, work))


@dataclass
class RunRecord:
    run_id: str
    job: Job
    spec: EnvironmentSpec
    backend: str
    started_at: datetime
    result: RunResult
    stdout_sha256: str

    @property
    def succeeded(self) -> bool:
        return self.result.returncode == 0 and not self.result.timed_out


class SandboxRunner:
    """'Run analysis' and 'reproduce results' on top of a backend."""

    def __init__(self, backend: Backend, clock: Clock = system_clock):
        self.backend = backend
        self.clock = clock
        self.runs: Dict[str, RunRecord] = {}

    def run(self, spec: EnvironmentSpec, job: Job) -> RunRecord:
        started = self.clock()
        result = self.backend.run(spec, job)
        run_id = f"run-{len(self.runs) + 1:04d}"
        rec = RunRecord(run_id, job, spec, self.backend.name, started, result,
                        sha256(result.stdout.encode()))
        self.runs[run_id] = rec
        return rec

    def reproduce(self, run_id: str, compare_stdout: bool = True) -> dict:
        if run_id not in self.runs:
            raise NotFoundError(run_id)
        orig = self.runs[run_id]
        again = self.run(orig.spec, orig.job)
        mismatched, missing = [], []
        for path, h in orig.result.outputs.items():
            h2 = again.result.outputs.get(path)
            if h2 is None and h is not None:
                missing.append(path)
            elif h != h2:
                mismatched.append(path)
        stdout_ok = (not compare_stdout) or orig.stdout_sha256 == again.stdout_sha256
        ok = again.succeeded and orig.succeeded and not mismatched and not missing and stdout_ok
        return {"original": run_id, "rerun": again.run_id, "reproduced": ok,
                "mismatched": mismatched, "missing": missing, "stdout_match": stdout_ok,
                "returncode": again.result.returncode}


# --- cron ---

_CRON_RANGES = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]
_MONTHS = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}
_DAYS = {d: i for i, d in enumerate("sun mon tue wed thu fri sat".split())}
_MACROS = {"@hourly": "0 * * * *", "@daily": "0 0 * * *", "@midnight": "0 0 * * *",
           "@weekly": "0 0 * * 0", "@monthly": "0 0 1 * *", "@yearly": "0 0 1 1 *", "@annually": "0 0 1 1 *"}


def _parse_field(text: str, lo: int, hi: int, names: Dict[str, int]) -> set:
    values = set()
    for part in text.lower().split(","):
        step = 1
        if "/" in part:
            part, s = part.split("/", 1)
            if not s.isdigit() or int(s) < 1:
                raise ValidationError(f"bad step in {text!r}")
            step = int(s)
        if part == "*":
            a, b = lo, hi
        else:
            ends = [names.get(x, x) for x in part.split("-", 1)]
            try:
                nums = [int(x) for x in ends]
            except ValueError:
                raise ValidationError(f"bad cron value {part!r}")
            a = nums[0]
            b = nums[1] if len(nums) == 2 else (hi if step > 1 else a)
        if not (lo <= a <= hi and lo <= b <= hi and a <= b):
            raise ValidationError(f"cron value out of range in {text!r}")
        values.update(range(a, b + 1, step))
    return values


class CronSchedule:
    """Standard 5 field cron: minute hour day-of-month month day-of-week.

    When both day fields are restricted a day matches if either matches,
    as in Vixie cron. Day of week 0 and 7 are both Sunday.
    """

    def __init__(self, expr: str):
        self.expr = expr
        fields = _MACROS.get(expr.strip().lower(), expr).split()
        if len(fields) != 5:
            raise ValidationError("cron expression needs 5 fields")
        name_maps = [{}, {}, {}, _MONTHS, _DAYS]
        sets = [_parse_field(f, lo, hi, n) for f, (lo, hi), n in zip(fields, _CRON_RANGES, name_maps)]
        self.minutes, self.hours, self.days, self.months, dows = sets
        self.dows = {d % 7 for d in dows}
        self.dom_any = fields[2] == "*"
        self.dow_any = fields[4] == "*"

    def _day_ok(self, d: datetime) -> bool:
        dom = d.day in self.days
        dow = (d.weekday() + 1) % 7 in self.dows
        if self.dom_any and self.dow_any:
            return True
        if self.dom_any:
            return dow
        if self.dow_any:
            return dom
        return dom or dow

    def matches(self, dt: datetime) -> bool:
        return (dt.minute in self.minutes and dt.hour in self.hours and dt.month in self.months
                and self._day_ok(dt))

    def next_after(self, dt: datetime) -> datetime:
        """First matching minute strictly after dt (seconds dropped)."""
        t = dt.replace(second=0, microsecond=0) + timedelta(minutes=1)
        limit = t + timedelta(days=366 * 8)  # covers Feb 29 schedules
        while t < limit:
            if t.month not in self.months:
                t = (t.replace(day=1, hour=0, minute=0) + timedelta(days=32)).replace(day=1)
                continue
            if not self._day_ok(t):
                t = t.replace(hour=0, minute=0) + timedelta(days=1)
                continue
            if t.hour not in self.hours:
                t = t.replace(minute=0) + timedelta(hours=1)
                continue
            if t.minute not in self.minutes:
                t += timedelta(minutes=1)
                continue
            return t
        raise ValidationError(f"{self.expr!r} never fires")


class Scheduler:
    """Cron style scheduled re-runs, e.g. for periodically updated datasets."""

    def __init__(self, runner: SandboxRunner, clock: Clock = system_clock):
        self.runner = runner
        self.clock = clock
        self.entries: Dict[str, dict] = {}

    def add(self, entry_id: str, expr: str, spec: EnvironmentSpec, job: Job) -> datetime:
        sched = CronSchedule(expr)
        nxt = sched.next_after(self.clock())
        self.entries[entry_id] = {"schedule": sched, "spec": spec, "job": job, "next": nxt, "runs": []}
        return nxt

    def tick(self) -> List[RunRecord]:
        """Run every entry that is due, then move its next run forward."""
        now = self.clock()
        done = []
        for eid in sorted(self.entries):
            e = self.entries[eid]
            if e["next"] <= now:
                rec = self.runner.run(e["spec"], e["job"])
                e["runs"].append(rec.run_id)
                e["next"] = e["schedule"].next_after(now)
                done.append(rec)
        return done

