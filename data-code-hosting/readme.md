# Scientific Data and Code Hosting

Reference implementation for issue #14. Python 3.8+, standard library only, no network calls. Timestamps come from an injected clock, so tests are deterministic.

## What is in `hosting.py`

**Storage engine** (`BlobStore`, `Repository`)
- Content addressed blob store keyed by SHA-256; identical bytes are stored once
- Type detection by extension for datasets (.csv, .tsv, .xlsx, .json, .parquet), code (.py, .R, .jl), notebooks (.ipynb), images, figures, videos, models and raw instrument output (.fcs, .mzML, .raw)
- Folder based organization: `folders()`, `listdir()`, and `upload_many()` for a dropped folder; paths with `..` are rejected
- Every upload of a path creates a new version; re-uploading identical content does not
- `preview()`: column names, row and column counts and the first rows for CSV, TSV and JSON; cell counts, cell types, language and first lines for notebooks; width and height for PNG and GIF read from header bytes; line counts for code
- `diff()` between two versions of a CSV, TSV or JSON table: columns added and removed, rows added and removed, and changed cells when a key column is given

**Structured metadata**
- `validate_metadata()` checks required fields, types, DOI or UUID identifiers, ORCID format, SPDX license or URL, access level and unknown fields
- `to_jsonld()` exports schema.org `Dataset` or `SoftwareSourceCode` JSON-LD
- `to_datacite()` exports DataCite 4 attributes and refuses records missing a mandatory property or a DOI
- `fair_check()` reports Findable, Accessible, Interoperable and Reusable separately, with the failing checks named and an overall score
- `TagIndex` tags assets by keyword, instrument, organism and variable (case insensitive) and searches with AND or OR

**Executable environments**
- `EnvironmentSpec` with presets for Python, R, Julia, TensorFlow and PyTorch
- `parse_environment_yml()` (name, channels, conda and pip dependencies) and `parse_dockerfile()` (FROM, RUN, ENV, WORKDIR, CMD) for custom environments
- `to_dockerfile()` generates a Dockerfile that installs packages and drops to a non root user
- `SandboxRunner` with pluggable backends:
  - `LocalSubprocessBackend` runs in a fresh temp directory with a minimal environment and a timeout, and hashes declared output files
  - `DockerBackend` builds `docker build` and `docker run` command lines (no network, read only root, dropped capabilities, memory, CPU and optional GPU limits); the executor is injectable
- `notebook_job()` wraps `jupyter nbconvert --execute`
- `reproduce(run_id)` reruns a job and compares output hashes and stdout
- `CronSchedule` parses 5 field cron expressions (ranges, steps, lists, month and day names, `@daily` style macros, Vixie day of month OR day of week rule) and computes the next run; `Scheduler.tick()` runs due jobs

## Limits

- The Docker backend is only exercised with a fake executor in tests; it was not run against a real Docker daemon.
- The local backend is process level isolation only, meant for tests and trusted code.
- Previews and diffs do not parse .xlsx or .parquet; those files are stored, typed and versioned but get a binary preview.

## Tests

```
cd data-code-hosting
python3 -m unittest -v
```
