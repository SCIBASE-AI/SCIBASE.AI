import json
import struct
import sys
import unittest
import zlib
from datetime import datetime, timezone

from hosting import (
    BlobStore, CronSchedule, DockerBackend, FixedClock, Job, LocalSubprocessBackend, NotFoundError,
    Repository, SandboxRunner, Scheduler, TagIndex, ValidationError, detect_type, diff_tables,
    fair_check, image_size, notebook_job, parse_dockerfile, parse_environment_yml, preset, preview,
    sha256, to_datacite, to_jsonld, validate_metadata,
)

START = datetime(2026, 3, 2, 9, 30, tzinfo=timezone.utc)  # a Monday
PY = sys.executable


def png(width, height):
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    chunk = struct.pack(">I", len(ihdr)) + b"IHDR" + ihdr + struct.pack(">I", zlib.crc32(b"IHDR" + ihdr))
    return b"\x89PNG\r\n\x1a\n" + chunk


def meta(**over):
    m = dict(
        identifier="10.5555/scibase.1234", title="Soil microbiome 16S counts",
        creators=[{"name": "Ada Lovelace", "orcid": "0000-0002-1825-0097", "affiliation": "UCL"}],
        publisher="SCIBASE", publication_year=2026, resource_type="Dataset",
        description="Counts per sample", license="CC-BY-4.0", version="1.0.0",
        keywords=["microbiome", "soil"], url="https://scibase.ai/d/1234", access="open",
        formats=["text/csv"], related_identifiers=[{"relatedIdentifier": "10.5555/paper.9",
                                                    "relatedIdentifierType": "DOI",
                                                    "relationType": "IsSupplementTo"}],
    )
    m.update(over)
    return m


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.clock = FixedClock(START)
        self.repo = Repository(self.clock)

    def test_type_detection(self):
        self.assertEqual(detect_type("a/b.CSV")[0], "dataset")
        self.assertEqual(detect_type("x.parquet")[0], "dataset")
        self.assertEqual(detect_type("analysis.R")[0], "code")
        self.assertEqual(detect_type("m.jl")[0], "code")
        self.assertEqual(detect_type("nb.ipynb")[0], "notebook")
        self.assertEqual(detect_type("fig.png")[0], "image")
        self.assertEqual(detect_type("run.mp4")[0], "video")
        self.assertEqual(detect_type("w.onnx")[0], "model")
        self.assertEqual(detect_type("plate.fcs")[0], "raw")
        self.assertEqual(detect_type("mystery.zzz")[0], "other")

    def test_content_addressing_dedupes(self):
        store = BlobStore()
        a = store.put(b"same")
        b = store.put(b"same")
        self.assertEqual(a, b)
        self.assertEqual(a, sha256(b"same"))
        self.assertEqual(len(store), 1)
        with self.assertRaises(NotFoundError):
            store.get("0" * 64)

    def test_versioning_and_unchanged_upload(self):
        v1 = self.repo.upload("data/counts.csv", b"id,n\n1,5\n", "ada", "first")
        self.clock.advance(hours=1)
        v2 = self.repo.upload("data/counts.csv", b"id,n\n1,6\n", "ada", "fix")
        again = self.repo.upload("data/counts.csv", b"id,n\n1,6\n", "ada")
        self.assertEqual((v1.version, v2.version), (1, 2))
        self.assertIs(again, v2)
        self.assertEqual(self.repo.read("data/counts.csv", 1), b"id,n\n1,5\n")
        self.assertEqual(self.repo.read("data/counts.csv"), b"id,n\n1,6\n")
        self.assertEqual(v2.uploaded_at, datetime(2026, 3, 2, 10, 30, tzinfo=timezone.utc))
        with self.assertRaises(NotFoundError):
            self.repo.version("data/counts.csv", 3)

    def test_folders_and_bulk_upload(self):
        self.repo.upload_many({"raw/run1/a.fcs": b"x", "raw/run2/b.fcs": b"y", "code/fit.py": b"print(1)",
                               "README.md": b"# hi"}, "ada")
        self.assertEqual(self.repo.folders(), ["code", "raw", "raw/run1", "raw/run2"])
        self.assertEqual(self.repo.listdir(), {"folders": ["code", "raw"], "files": ["README.md"]})
        self.assertEqual(self.repo.listdir("raw"), {"folders": ["run1", "run2"], "files": []})
        with self.assertRaises(ValidationError):
            self.repo.upload("../etc/passwd", b"", "eve")
        with self.assertRaises(ValidationError):
            self.repo.upload("raw", b"", "eve")

    def test_csv_tsv_json_preview(self):
        rows = "\n".join(f"{i},{i * i}" for i in range(10))
        p = preview("sq.csv", ("x,y\n" + rows + "\n").encode(), rows=3)
        self.assertEqual(p["kind"], "table")
        self.assertEqual(p["columns"], ["x", "y"])
        self.assertEqual((p["row_count"], p["column_count"]), (10, 2))
        self.assertEqual(p["rows"], [["0", "0"], ["1", "1"], ["2", "4"]])
        t = preview("a.tsv", b"g\tv\nA\t1\n")
        self.assertEqual(t["rows"], [["A", "1"]])
        j = preview("a.json", json.dumps({"data": [{"a": 1}, {"a": 2, "b": 3}]}).encode())
        self.assertEqual(j["columns"], ["a", "b"])
        self.assertEqual(j["rows"], [[1, None], [2, 3]])

    def test_notebook_image_and_code_preview(self):
        nb = {"cells": [{"cell_type": "markdown", "source": ["# Title\n", "text"]},
                        {"cell_type": "code", "source": ["import numpy\n"], "outputs": [{"x": 1}]},
                        {"cell_type": "code", "source": "x = 1", "outputs": []}],
              "metadata": {"kernelspec": {"language": "python"}}}
        p = preview("a.ipynb", json.dumps(nb).encode())
        self.assertEqual(p["cell_count"], 3)
        self.assertEqual(p["cell_types"], {"markdown": 1, "code": 2})
        self.assertEqual(p["language"], "python")
        self.assertEqual(p["outputs"], 1)
        self.assertEqual(p["cells"][0]["first_line"], "# Title")
        img = preview("fig.png", png(640, 480))
        self.assertEqual((img["kind"], img["width"], img["height"]), ("image", 640, 480))
        self.assertEqual(image_size(b"GIF89a" + struct.pack("<HH", 3, 4)), (3, 4))
        self.assertEqual(preview("fit.py", b"a=1\nb=2\n")["line_count"], 2)
        self.assertEqual(preview("bad.json", b"{not json")["kind"], "unparsed")

    def test_diff_keyed(self):
        self.repo.upload("d.csv", b"id,temp,site\n1,20,A\n2,21,B\n3,22,C\n", "ada")
        self.repo.upload("d.csv", b"id,temp,ph\n1,20,7\n2,25,7\n4,19,6\n", "ada")
        d = self.repo.diff("d.csv", 1, 2, key="id")
        self.assertEqual(d["columns_added"], ["ph"])
        self.assertEqual(d["columns_removed"], ["site"])
        self.assertEqual([r["id"] for r in d["rows_added"]], ["4"])
        self.assertEqual([r["id"] for r in d["rows_removed"]], ["3"])
        self.assertEqual(d["rows_changed"], [{"key": "2", "cells": {"temp": ("21", "25")}}])
        with self.assertRaises(ValidationError):
            self.repo.diff("d.csv", 1, 2, key="nope")

    def test_diff_unkeyed_json_with_duplicates(self):
        old = json.dumps([{"a": 1}, {"a": 1}, {"a": 2}]).encode()
        new = json.dumps([{"a": 1}, {"a": 3}, {"a": 2}]).encode()
        d = diff_tables("x.json", old, new)
        self.assertEqual(d["rows_added"], [{"a": 3}])
        self.assertEqual(d["rows_removed"], [{"a": 1}])
        self.assertEqual(d["summary"]["rows_changed"], 0)


class MetadataTests(unittest.TestCase):
    def test_validation(self):
        self.assertEqual(validate_metadata(meta()), [])
        errs = validate_metadata({"title": "x", "creators": [], "bogus": 1})
        self.assertIn("identifier: required", errs)
        self.assertIn("creators: required", errs)
        self.assertIn("bogus: unknown field", errs)
        errs = validate_metadata(meta(identifier="abc", license="WTFPL-ish", resource_type="Poster",
                                      creators=[{"name": "A", "orcid": "123"}], access="public"))
        self.assertEqual(len(errs), 5)
        self.assertIn("publication_year: expected int", validate_metadata(meta(publication_year="2026")))

    def test_jsonld_dataset_and_software(self):
        doc = to_jsonld(meta())
        self.assertEqual(doc["@context"], "https://schema.org")
        self.assertEqual(doc["@type"], "Dataset")
        self.assertEqual(doc["@id"], "https://doi.org/10.5555/scibase.1234")
        self.assertEqual(doc["creator"][0]["@id"], "https://orcid.org/0000-0002-1825-0097")
        self.assertEqual(doc["license"], "https://spdx.org/licenses/CC-BY-4.0.html")
        self.assertEqual(doc["distribution"][0]["encodingFormat"], "text/csv")
        sw = to_jsonld(meta(resource_type="Software", identifier="123e4567-e89b-12d3-a456-426614174000",
                            programming_language="Python", formats=[]))
        self.assertEqual(sw["@type"], "SoftwareSourceCode")
        self.assertEqual(sw["@id"], "urn:uuid:123e4567-e89b-12d3-a456-426614174000")
        self.assertEqual(sw["programmingLanguage"], "Python")
        with self.assertRaises(ValidationError):
            to_jsonld(meta(title=""))

    def test_datacite(self):
        dc = to_datacite(meta())
        for k in ("doi", "creators", "titles", "publisher", "publicationYear", "types"):
            self.assertIn(k, dc)
        self.assertEqual(dc["types"]["resourceTypeGeneral"], "Dataset")
        self.assertEqual(dc["creators"][0]["nameIdentifiers"][0]["nameIdentifierScheme"], "ORCID")
        self.assertEqual(dc["subjects"], [{"subject": "microbiome"}, {"subject": "soil"}])
        with self.assertRaisesRegex(ValidationError, "publisher"):
            to_datacite(meta(publisher=""))
        with self.assertRaisesRegex(ValidationError, "DOI"):
            to_datacite(meta(identifier="123e4567-e89b-12d3-a456-426614174000"))

    def test_fair_full_and_partial(self):
        full = fair_check(meta(), indexed=True, api_url="https://api.scibase.ai/d/1234")
        self.assertTrue(full["compliant"])
        self.assertEqual(full["score"], 1.0)
        thin = fair_check(meta(license=None, url=None, identifier="local-7", formats=["application/x-pickle"],
                               related_identifiers=[], version=None))
        self.assertFalse(thin["compliant"])
        self.assertFalse(thin["findable"]["checks"]["persistent_identifier"])
        self.assertIn("license", thin["reusable"]["missing"])
        self.assertIn("versioned", thin["reusable"]["missing"])
        self.assertFalse(thin["interoperable"]["checks"]["machine_readable_formats"])
        self.assertFalse(thin["accessible"]["checks"]["persistent_link"])
        self.assertLess(thin["score"], 0.5)
        self.assertTrue(fair_check(meta(version=None), versions=2)["reusable"]["checks"]["versioned"])

    def test_tagging(self):
        t = TagIndex()
        t.tag("ds1", "organism", "E. coli", "Homo  sapiens")
        t.tag("ds1", "instrument", "Orbitrap Exploris")
        t.tag("ds2", "organism", "e. coli")
        t.tag("ds2", "variable", "temperature")
        self.assertEqual(t.search(organism="E. COLI"), ["ds1", "ds2"])
        self.assertEqual(t.search(organism="e. coli", instrument="orbitrap exploris"), ["ds1"])
        self.assertEqual(t.search(match_all=False, instrument="orbitrap exploris", variable="temperature"),
                         ["ds1", "ds2"])
        self.assertEqual(t.tags("ds1")["organism"], ["e. coli", "homo sapiens"])
        t.untag("ds1", "organism", "E. coli")
        self.assertEqual(t.search(organism="e. coli"), ["ds2"])
        with self.assertRaises(ValidationError):
            t.tag("ds1", "color", "blue")
        self.assertEqual(t.search(), [])


class EnvironmentTests(unittest.TestCase):
    def test_presets_and_dockerfile(self):
        for name in ("python", "r", "julia", "tensorflow", "pytorch"):
            df = preset(name).to_dockerfile()
            self.assertTrue(df.startswith("FROM "))
            self.assertIn("USER runner", df)
        self.assertIn("install.packages", preset("r").to_dockerfile())
        self.assertIn("Pkg.add", preset("julia").to_dockerfile())
        self.assertIn("pytorch/pytorch", preset("pytorch").to_dockerfile())
        p = preset("python")
        p.packages.append("polars")
        self.assertNotIn("polars", preset("python").packages)  # presets are copied
        with self.assertRaises(NotFoundError):
            preset("cobol")

    def test_environment_yml(self):
        spec = parse_environment_yml(
            "name: qc-env\nchannels:\n  - conda-forge\n  - bioconda\ndependencies:\n"
            "  - python=3.11\n  - numpy  # arrays\n  - pip:\n      - scanpy==1.10\n      - anndata\n  - samtools\n")
        self.assertEqual(spec.name, "qc-env")
        self.assertEqual(spec.packages, ["python=3.11", "numpy", "samtools"])
        self.assertEqual(spec.pip, ["scanpy==1.10", "anndata"])
        df = spec.to_dockerfile()
        self.assertIn("conda install -y -c conda-forge -c bioconda python=3.11 numpy samtools", df)
        self.assertIn("pip install --no-cache-dir scanpy==1.10 anndata", df)
        with self.assertRaises(ValidationError):
            parse_environment_yml("name: empty\n")

    def test_dockerfile_parse_roundtrip(self):
        spec = parse_dockerfile("# base\nFROM python:3.12-slim AS base\nENV A=1 B=\"two words\"\nENV C 3\n"
                                "RUN pip install \\\n    numpy\nWORKDIR /lab\nCMD [\"python\", \"run.py\"]\n")
        self.assertEqual(spec.base_image, "python:3.12-slim")
        self.assertEqual(spec.env, {"A": "1", "B": "two words", "C": "3"})
        self.assertEqual(spec.run, ["pip install numpy"])
        self.assertEqual(spec.workdir, "/lab")
        self.assertEqual(spec.command, ["python", "run.py"])
        again = parse_dockerfile(spec.to_dockerfile())
        self.assertEqual((again.base_image, again.env, again.command), (spec.base_image, spec.env, spec.command))
        with self.assertRaises(ValidationError):
            parse_dockerfile("RUN echo hi\n")


SCRIPT = b"import sys\nopen('out.txt','w').write(str(sum(int(x) for x in open('in.txt'))))\nprint('done')\n"


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.clock = FixedClock(START)
        self.runner = SandboxRunner(LocalSubprocessBackend(), self.clock)
        self.spec = preset("python")

    def job(self, script=SCRIPT, timeout=30.0):
        return Job("sum", [PY, "run.py"], {"run.py": script, "in.txt": b"1\n2\n3\n"}, ["out.txt"], timeout)

    def test_run_collects_output_hashes(self):
        rec = self.runner.run(self.spec, self.job())
        self.assertTrue(rec.succeeded, rec.result.stderr)
        self.assertEqual(rec.result.outputs["out.txt"], sha256(b"6"))
        self.assertEqual(rec.result.stdout.strip(), "done")
        self.assertEqual(rec.started_at, START)

    def test_reproduce_deterministic(self):
        rec = self.runner.run(self.spec, self.job())
        rep = self.runner.reproduce(rec.run_id)
        self.assertTrue(rep["reproduced"])
        self.assertEqual(rep["mismatched"], [])

    def test_reproduce_detects_drift(self):
        script = b"import random\nopen('out.txt','w').write(repr(random.SystemRandom().random()))\n"
        rec = self.runner.run(self.spec, self.job(script))
        rep = self.runner.reproduce(rec.run_id)
        self.assertFalse(rep["reproduced"])
        self.assertEqual(rep["mismatched"], ["out.txt"])
        with self.assertRaises(NotFoundError):
            self.runner.reproduce("run-9999")

    def test_timeout_and_missing_output(self):
        rec = self.runner.run(self.spec, self.job(b"import time\ntime.sleep(5)\n", timeout=0.5))
        self.assertTrue(rec.result.timed_out)
        self.assertFalse(rec.succeeded)
        self.assertIsNone(rec.result.outputs["out.txt"])

    def test_sandbox_isolated_env(self):
        script = b"import os\nopen('out.txt','w').write(os.environ.get('SECRET_TOKEN','none'))\n"
        import os
        os.environ["SECRET_TOKEN"] = "leak"
        try:
            rec = self.runner.run(self.spec, self.job(script))
        finally:
            del os.environ["SECRET_TOKEN"]
        self.assertEqual(rec.result.outputs["out.txt"], sha256(b"none"))

    def test_docker_backend_builds_commands(self):
        calls = []

        def fake(cmd, timeout):
            calls.append(cmd)
            return 0, "ok", ""

        be = DockerBackend(memory="8g", cpus="4", gpus="all", executor=fake)
        spec = preset("pytorch")
        spec.env["SEED"] = "42"
        job = Job("train", ["python", "train.py"], {"train.py": b"pass"}, ["model.pt"], 3600, "training")
        rec = SandboxRunner(be, self.clock).run(spec, job)
        self.assertEqual(rec.backend, "docker")
        build, run = calls
        self.assertEqual(build[:4], ["docker", "build", "-t", DockerBackend.image_tag(spec)])
        for flag in ("--network=none", "--memory=8g", "--cpus=4", "--read-only", "--cap-drop=ALL"):
            self.assertIn(flag, run)
        self.assertEqual(run[run.index("--gpus") + 1], "all")
        self.assertIn("SEED=42", run)
        self.assertEqual(run[-3:], [DockerBackend.image_tag(spec), "python", "train.py"])
        self.assertIsNone(rec.result.outputs["model.pt"])

    def test_docker_build_failure_and_notebook_job(self):
        be = DockerBackend(executor=lambda cmd, t: (1, "", "build failed"))
        nb = notebook_job("nb", "analysis.ipynb", b"{}", ["fig.png"])
        self.assertEqual(nb.kind, "notebook")
        self.assertIn("--execute", nb.command)
        rec = SandboxRunner(be, self.clock).run(preset("python"), nb)
        self.assertFalse(rec.succeeded)
        self.assertEqual(rec.result.outputs, {"executed.ipynb": None, "fig.png": None})


class CronTests(unittest.TestCase):
    def test_next_runs(self):
        t = datetime(2026, 3, 2, 9, 30, tzinfo=timezone.utc)
        self.assertEqual(CronSchedule("*/15 * * * *").next_after(t), t.replace(minute=45))
        self.assertEqual(CronSchedule("0 2 * * *").next_after(t), datetime(2026, 3, 3, 2, 0, tzinfo=timezone.utc))
        self.assertEqual(CronSchedule("30 6 * * mon-fri").next_after(datetime(2026, 3, 6, 7, 0)),
                         datetime(2026, 3, 9, 6, 30))  # Friday -> Monday
        self.assertEqual(CronSchedule("@monthly").next_after(t), datetime(2026, 4, 1, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(CronSchedule("0 0 29 feb *").next_after(t), datetime(2028, 2, 29, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(CronSchedule("0 12 * * 7").next_after(t), datetime(2026, 3, 8, 12, 0, tzinfo=timezone.utc))

    def test_dom_or_dow_and_ranges(self):
        s = CronSchedule("0 0 1 * 1")  # 1st of month OR any Monday
        self.assertEqual(s.next_after(datetime(2026, 3, 2, 1, 0)), datetime(2026, 3, 9, 0, 0))
        self.assertEqual(s.next_after(datetime(2026, 3, 30, 1, 0)), datetime(2026, 4, 1, 0, 0))
        self.assertEqual(CronSchedule("5-10/5,59 * * * *").minutes, {5, 10, 59})

    def test_invalid(self):
        for bad in ("* * * *", "60 * * * *", "* * 0 * *", "*/0 * * * *", "a * * * *", "0 0 31 feb *"):
            with self.assertRaises(ValidationError, msg=bad):
                CronSchedule(bad).next_after(START)

    def test_scheduler_reruns(self):
        clock = FixedClock(START)
        runner = SandboxRunner(LocalSubprocessBackend(), clock)
        sched = Scheduler(runner, clock)
        job = Job("hello", [PY, "-c", "print('hi')"])
        nxt = sched.add("daily", "0 3 * * *", preset("python"), job)
        self.assertEqual(nxt, datetime(2026, 3, 3, 3, 0, tzinfo=timezone.utc))
        self.assertEqual(sched.tick(), [])
        clock.now = datetime(2026, 3, 3, 3, 0, tzinfo=timezone.utc)
        recs = sched.tick()
        self.assertEqual(len(recs), 1)
        self.assertTrue(recs[0].succeeded)
        self.assertEqual(sched.entries["daily"]["next"], datetime(2026, 3, 4, 3, 0, tzinfo=timezone.utc))


if __name__ == "__main__":
    unittest.main()
