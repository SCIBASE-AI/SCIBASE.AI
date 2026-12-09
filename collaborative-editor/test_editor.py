import html
import json
import random
import shutil
import unittest
from datetime import datetime, timedelta, timezone

from collab import AccessError, Document, FixedClock, LockedError
from crdt import Replica
from notebook import CommandKernel, KernelManager, KernelTimeout, KernelUnavailable, Notebook, PythonKernel
import scimd

START = datetime(2026, 3, 2, 9, tzinfo=timezone.utc)


def sync(*replicas, ops):
    for r in replicas:
        r.apply(ops)


class CrdtTests(unittest.TestCase):
    def test_concurrent_inserts_converge(self):
        a, b = Replica("a"), Replica("b")
        base = a.insert(0, "Hello")
        b.apply(base)
        oa = a.insert(5, " world")
        ob = b.insert(5, " there")
        a.apply(ob)
        b.apply(oa)
        self.assertEqual(a.text, b.text)
        self.assertEqual(sorted([a.text]), [a.text])
        self.assertIn(" world", a.text)
        self.assertIn(" there", a.text)

    def test_random_concurrent_edits_converge_in_any_order(self):
        rng = random.Random(7)
        for trial in range(25):
            sites = [Replica(s) for s in "abc"]
            seed = sites[0].insert(0, "abcdef")
            for r in sites[1:]:
                r.apply(seed)
            all_ops = list(seed)
            for r in sites:
                for _ in range(8):
                    if r.text and rng.random() < 0.4:
                        all_ops += r.delete(rng.randrange(len(r.text)))
                    else:
                        all_ops += r.insert(rng.randrange(len(r.text) + 1), rng.choice("xyz"))
            texts = set()
            for _ in range(3):
                fresh = Replica("z")
                shuffled = all_ops[:]
                rng.shuffle(shuffled)
                fresh.apply(shuffled)
                self.assertEqual(fresh.pending, [])
                texts.add(fresh.text)
            for r in sites:
                r.apply(all_ops)
                texts.add(r.text)
            self.assertEqual(len(texts), 1, trial)

    def test_out_of_order_ops_buffer_until_ready(self):
        a = Replica("a")
        ops = a.insert(0, "abc")
        b = Replica("b")
        self.assertEqual(b.apply(list(reversed(ops))), 3)
        self.assertEqual(b.text, "abc")
        c = Replica("c")
        c.apply(ops[2:])
        self.assertEqual(len(c.pending), 1)
        c.apply(ops[:2])
        self.assertEqual((c.text, c.pending), ("abc", []))

    def test_duplicate_delivery_is_idempotent(self):
        a = Replica("a")
        ops = a.insert(0, "hi") + a.delete(0)
        b = Replica("b")
        b.apply(ops)
        b.apply(ops)
        self.assertEqual(b.text, "i")

    def test_cursor_anchor_survives_remote_edit(self):
        a, b = Replica("a"), Replica("b")
        b.apply(a.insert(0, "world"))
        anchor = b.id_at(3)  # after "wor"
        a.apply(b.insert(0, "hello "))
        self.assertEqual(a.position_of(anchor), 9)

    def test_dump_and_load_round_trip(self):
        a = Replica("a")
        a.insert(0, "draft")
        a.delete(0)
        b = Replica.load(a.dump())
        self.assertEqual((b.text, b.clock, len(b.outbox)), ("raft", a.clock, len(a.outbox)))


class Fixture(unittest.TestCase):
    def setUp(self):
        self.clock = FixedClock(START)
        self.doc = Document("paper", "ann", self.clock)
        self.doc.share("ann", "ben", "editor")
        self.doc.share("ann", "cal", "commenter")
        self.doc.share("ann", "dee", "viewer")
        self.a = self.doc.connect("ann")
        self.b = self.doc.connect("ben")


class CollaborationTests(Fixture):
    def test_two_users_live_edit(self):
        self.a.insert(0, "Results here.")
        self.b.pull()
        self.b.insert(0, "# ")
        self.a.pull()
        self.assertEqual(self.a.text, "# Results here.")
        self.assertEqual(self.b.text, self.doc.text)

    def test_permissions(self):
        c = self.doc.connect("cal")
        with self.assertRaises(AccessError):
            c.insert(0, "x")
        with self.assertRaises(AccessError):
            self.doc.connect("zed")
        self.a.insert(0, "text")
        with self.assertRaises(AccessError):
            self.doc.comment("dee", 0, 2, "hi")
        self.doc.comment("cal", 0, 2, "hi")
        with self.assertRaises(AccessError):
            self.doc.share("ben", "zed", "owner")

    def test_presence_cursors_and_status(self):
        self.a.insert(0, "abcdef")
        self.b.pull()
        self.doc.heartbeat(self.b.id, cursor_pos=4, focus="sec:intro")
        self.a.insert(0, "XYZ")
        here = {p["user"]: p for p in self.doc.who_is_here()}
        self.assertEqual(here["ben"]["cursor"], 7)
        self.assertEqual(here["ben"]["focus"], "sec:intro")
        self.assertNotEqual(here["ann"]["color"], here["ben"]["color"])
        self.clock.advance(minutes=5)
        self.doc.heartbeat(self.a.id)
        here = {p["user"]: p["status"] for p in self.doc.who_is_here()}
        self.assertEqual(here, {"ann": "active", "ben": "idle"})
        self.clock.advance(minutes=20)
        self.assertEqual({p["status"] for p in self.doc.who_is_here()}, {"away"})
        self.doc.disconnect(self.b.id)
        self.assertEqual([p["user"] for p in self.doc.who_is_here()], ["ann"])

    def test_comments_follow_text_and_thread(self):
        self.a.insert(0, "The p value is 0.04.")
        c = self.doc.comment("cal", 4, 7, "Which test?")
        self.b.pull()
        self.b.insert(0, "Note: ")
        self.assertEqual(self.doc.comment_range(c.id), (10, 17))
        self.doc.reply("ann", c.id, "Welch t-test")
        self.assertEqual(c.replies[0]["author"], "ann")
        with self.assertRaises(AccessError):
            self.doc.resolve("cal", c.id)
        self.doc.resolve("ben", c.id)
        self.assertEqual(self.doc.open_comments(), [])
        self.a.pull()
        self.a.delete(0, len(self.a.text))
        self.assertIsNone(self.doc.comment_range(c.id))

    def test_cell_comments(self):
        self.a.insert(0, "notebook text")
        self.doc.comment("cal", 0, 3, "rerun this", cell="c1")
        self.doc.comment("cal", 4, 3, "general")
        self.assertEqual([c.text for c in self.doc.open_comments(cell="c1")], ["rerun this"])

    def test_suggestions_accept_and_reject(self):
        self.a.insert(0, "We saw a big effect.")
        s1 = self.doc.suggest("cal", 9, 3, "large")
        s2 = self.doc.suggest("cal", 0, 0, "Overall, ")
        with self.assertRaises(AccessError):
            self.doc.accept("cal", s1.id)
        self.doc.accept("ann", s1.id)
        self.doc.reject("ann", s2.id)
        self.assertEqual(self.doc.text, "We saw a large effect.")
        self.assertEqual((s1.status, s2.status), ("accepted", "rejected"))
        with self.assertRaises(ValueError):
            self.doc.accept("ann", s1.id)
        self.b.pull()
        self.assertEqual(self.b.text, self.doc.text)
        self.assertIn(("cal", "large"), self.doc.blame())

    def test_change_tracking_and_blame(self):
        self.a.insert(0, "abc")
        self.b.pull()
        self.b.insert(3, "def")
        self.b.delete(0)
        self.assertEqual(self.doc.blame(), [("ann", "bc"), ("ben", "def")])
        kinds = [(c["user"], c["kind"], c["text"]) for c in self.doc.changes]
        self.assertEqual(kinds, [("ann", "insert", "abc"), ("ben", "insert", "def"), ("ben", "delete", "a")])

    def test_section_lock(self):
        self.a.insert(0, "# Intro {#sec:intro}\nhello\n# Figures {#sec:figs}\nfig 1 final\n")
        self.b.pull()
        lk = self.doc.lock_section("ann", "sec:figs", "final figures")
        pos = self.b.text.index("fig 1")
        with self.assertRaises(LockedError):
            self.b.insert(pos + 3, "X")
        with self.assertRaises(LockedError):
            self.b.delete(pos)
        self.b.insert(self.b.text.index("hello") + 5, "!")
        self.a.pull()
        self.a.insert(self.a.text.index("final"), "very ")
        self.assertIn("fig 1 very final", self.doc.text)
        with self.assertRaises(LockedError):
            self.doc.lock("ben", pos, 3)
        with self.assertRaises(AccessError):
            self.doc.unlock("ben", lk.id)
        self.doc.unlock("ann", lk.id)
        self.b.pull()
        self.b.delete(self.b.text.index("very "), 5)
        self.assertIn("fig 1 final", self.doc.text)

    def test_offline_edits_sync_and_locked_ones_are_rejected(self):
        self.a.insert(0, "# A {#sec:a}\none\n# B {#sec:b}\ntwo\n")
        self.b.pull()
        self.b.go_offline()
        self.b.insert(len(self.b.text), "three\n")
        cache = self.b.cache()
        self.b.restore_cache(cache)  # survives a reload
        self.a.insert(0, "Title\n")
        acc, rej = self.b.go_online()
        self.assertEqual(rej, [])
        self.assertEqual(self.b.text, self.doc.text)
        self.assertTrue(self.doc.text.startswith("Title\n") and self.doc.text.endswith("three\n"))
        # an offline edit inside a section locked meanwhile is refused
        self.b.go_offline()
        self.b.insert(self.b.text.index("one") + 3, " and a half")
        self.doc.lock_section("ann", "sec:a")
        acc, rej = self.b.go_online()
        self.assertEqual(len(rej), len(" and a half"))
        self.assertNotIn("half", self.doc.text)
        self.assertEqual(self.b.text, self.doc.text)

    def test_chat(self):
        self.a.insert(0, "# M {#sec:methods}\nx\n")
        self.doc.say("cal", "looks good")
        self.doc.say("ben", "check n", section="sec:methods")
        with self.assertRaises(AccessError):
            self.doc.say("dee", "hi")
        self.assertEqual([m.text for m in self.doc.chat_for()], ["looks good"])
        self.assertEqual([m.author for m in self.doc.chat_for("sec:methods")], ["ben"])


class VersionTests(Fixture):
    def test_autosave_interval(self):
        self.assertIsNone(self.doc.autosave())
        self.a.insert(0, "v1")
        self.assertIsNone(self.doc.autosave())
        self.clock.advance(seconds=31)
        v = self.doc.autosave()
        self.assertTrue(v.auto)
        self.assertEqual(v.text, "v1")
        self.clock.advance(seconds=31)
        self.assertIsNone(self.doc.autosave())  # nothing changed

    def test_time_machine_every_edit(self):
        self.a.insert(0, "ab")
        self.a.delete(0)
        self.assertEqual([self.doc.text_at(s) for s in range(4)], ["", "a", "ab", "b"])

    def test_named_versions_diff_restore(self):
        self.a.insert(0, "line one\nline two\n")
        self.doc.name_version("ann", "Manuscript v1 Draft")
        with self.assertRaises(ValueError):
            self.doc.name_version("ben", "Manuscript v1 Draft")
        self.b.pull()
        self.b.delete(0, 9)
        self.b.insert(len(self.b.text), "line three\n")
        self.doc.name_version("ben", "Final Submission")
        d = self.doc.diff("Manuscript v1 Draft", "Final Submission")
        self.assertIn("-line one", d)
        self.assertIn("+line three", d)
        self.doc.restore("ann", "Manuscript v1 Draft")
        self.assertEqual(self.doc.text, "line one\nline two\n")
        self.a.pull()
        self.b.pull()
        self.assertEqual(self.a.text, self.doc.text)
        self.assertEqual(self.b.text, self.doc.text)
        self.assertEqual(self.doc.text_at(self.doc.version("Final Submission").seq), "line two\nline three\n")


class TaskTests(Fixture):
    def test_tasks_linked_and_overdue(self):
        self.a.insert(0, "# Methods {#sec:methods}\ntext\n")
        c = self.doc.comment("cal", 0, 3, "add n")
        t1 = self.doc.add_task("ann", "Add sample size", "ben", due=START + timedelta(days=1),
                               section="sec:methods", comment=c.id)
        t2 = self.doc.add_task("cal", "Rerun fit", "ann", due=START + timedelta(days=3), cell="c9")
        with self.assertRaises(KeyError):
            self.doc.add_task("ann", "x", "ben", section="sec:nope")
        with self.assertRaises(AccessError):
            self.doc.add_task("ann", "x", "zed")
        self.clock.advance(days=2)
        self.assertEqual(self.doc.tasks_for(overdue=True), [t1])
        with self.assertRaises(AccessError):
            self.doc.set_task_status("cal", t1.id, "done")
        self.doc.set_task_status("ben", t1.id, "done")
        self.assertEqual(self.doc.tasks_for(overdue=True), [])
        self.assertEqual(self.doc.tasks_for("ann"), [t2])


BIB = r"""
@article{smith2020,
  author = {Smith, Jane and Doe, John},
  title = {{Gut} microbes and mood},
  journal = {Nature},
  year = {2020}, volume = {580}, pages = {10-15}, doi = {10.1038/x1}
}
@book{lee2019, author={Lee, Ann}, title={Stats}, journal={Wiley}, year=2019}
"""

DOC = r"""# Results {#sec:results}

Growth follows $y = e^{kt}$ as shown in @fig:growth and @eq:model [@smith2020].

$$
\frac{dy}{dt} = ky \label{eq:model}
$$

![Growth over time](growth.png){#fig:growth}

| n | mean |
|---|------|
| 3 | 1.2 |
Table: Summary {#tbl:sum}

See @tbl:sum and \ref{sec:results} [@lee2019; @smith2020].

```python
x = "$not math$ @fig:none"
```
"""


class ScientificFormatTests(unittest.TestCase):
    def setUp(self):
        self.bib = scimd.parse_bibtex(BIB)

    def test_labels_numbered(self):
        self.assertEqual(scimd.labels(DOC), {"sec:results": 1, "eq:model": 1, "fig:growth": 1, "tbl:sum": 1})
        with self.assertRaises(scimd.FormatError):
            scimd.labels("![a](a.png){#fig:x}\n\n![b](b.png){#fig:x}")

    def test_render(self):
        out = scimd.render_html(DOC, self.bib, style="ieee")
        self.assertIn(r'<span class="math inline">\(y = e^{kt}\)</span>', out)
        self.assertIn('<a class="ref" href="#fig:growth">Figure 1</a>', out)
        self.assertIn('<a class="ref" href="#eq:model">(1)</a>', out)
        self.assertIn('<span class="eqno">(1)</span>', out)
        self.assertIn("<caption>Table 1: Summary</caption>", out)
        self.assertIn('<code class="language-python">', out)
        self.assertIn("[1]", out)
        self.assertIn("[2, 1]", out)
        self.assertIn('[1] J. Smith and J. Doe, "Gut microbes and mood," Nature, vol. 580', html.unescape(out))
        self.assertNotIn("??fig:none", out)  # code blocks are left alone

    def test_lint(self):
        bad = "See @fig:missing and [@ghost]. $\\frac{a}{b$ and\n\n$$\\begin{align} x \\end{aligned}$$"
        kinds = sorted(i.kind for i in scimd.lint(bad, self.bib))
        self.assertEqual(kinds, ["broken_ref", "latex", "latex", "missing_citation"])
        self.assertEqual(scimd.lint(DOC, self.bib), [])

    def test_reference_imports(self):
        self.assertEqual(self.bib["smith2020"]["title"], "Gut microbes and mood")
        self.assertEqual(self.bib["smith2020"]["authors"], ["Smith, Jane", "Doe, John"])
        csl = json.dumps([{"id": "k1", "title": "T", "author": [{"family": "Ng", "given": "Al"}],
                           "container-title": "Cell", "issued": {"date-parts": [[2021, 5]]}, "DOI": "10.1/c"}])
        z = scimd.parse_csl_json(csl)
        self.assertEqual((z["k1"]["authors"], z["k1"]["year"]), (["Ng, Al"], "2021"))
        ris = "TY  - JOUR\nAU  - Kim, Bo\nTI  - Sleep\nJO  - Science\nPY  - 2018\nSP  - 4\nEP  - 9\nER  - \n"
        e = scimd.parse_ris(ris)
        self.assertEqual(e["kim2018"]["pages"], "4-9")

    def test_styles(self):
        e = self.bib["smith2020"]
        self.assertEqual(scimd.format_reference(e, "apa"),
                         "Smith, J., & Doe, J. (2020). Gut microbes and mood. Nature, 580, 10-15. "
                         "https://doi.org/10.1038/x1")
        self.assertTrue(scimd.format_reference(e, "nature", 1).startswith("1. Smith, J. & Doe, J. Gut"))
        with self.assertRaises(scimd.FormatError):
            scimd.format_reference(e, "mla")

    def test_wysiwyg_round_trip(self):
        md = "## Intro\n\nSome **bold** and *em* with $x^2$ and `code`.\n"
        back = scimd.html_to_markdown(scimd.render_html(md))
        self.assertEqual(back.strip(), md.strip())

    def test_templates(self):
        t = scimd.apply_template("imrad", "My paper")
        self.assertIn("## Methods {#sec:methods}", t)
        self.assertIn("sec:references", scimd.labels(t))


class NotebookTests(unittest.TestCase):
    def setUp(self):
        self.km = KernelManager()

    def tearDown(self):
        self.km.shutdown_all()

    def test_cells_share_state_and_outputs(self):
        nb = Notebook("nb1", "proj")
        c1 = nb.add_cell("code", "x = 21\nprint('hi')")
        c2 = nb.add_cell("code", "x * 2")
        c3 = nb.add_cell("code", "[{'gene': 'A', 'p': 0.01}, {'gene': 'B', 'p': 0.2}]")
        c4 = nb.add_cell("code", "1/0")
        nb.add_cell("markdown", "# notes")
        nb.run_all(self.km)
        self.assertEqual(c1.outputs[0], {"type": "stream", "name": "stdout", "text": "hi\n"})
        self.assertEqual(c2.outputs[0]["text"], "42")
        self.assertEqual(c3.outputs[0]["columns"], ["gene", "p"])
        self.assertEqual(c4.outputs[-1]["ename"], "ZeroDivisionError")
        self.assertEqual([c.execution_count for c in (c1, c2, c3, c4)], [1, 2, 3, 4])

    def test_kernel_scopes(self):
        p = self.km.get("python", "proj")
        self.assertIs(self.km.get("python", "proj"), p)
        s1 = self.km.get("python", "proj", "ann", scope="session")
        s2 = self.km.get("python", "proj", "ben", scope="session")
        self.assertIsNot(s1, s2)
        s1.execute("secret = 1")
        self.assertEqual(s2.execute("'secret' in dir()")["outputs"][0]["text"], "False")
        with self.assertRaises(ValueError):
            self.km.get("python", "proj", scope="session")
        with self.assertRaises(KernelUnavailable):
            self.km.get("cobol", "proj")
        self.assertEqual(len(self.km.running()), 3)

    def test_restart_and_timeout(self):
        k = PythonKernel(timeout=1)
        try:
            k.execute("y = 5")
            k.restart()
            self.assertEqual(k.execute("y")["status"], "error")
            with self.assertRaises(KernelTimeout):
                k.execute("import time; time.sleep(5)")
            self.assertEqual(k.execute("2+2")["outputs"][0]["text"], "4")
        finally:
            k.shutdown()

    def test_r_julia_kernels(self):
        with self.assertRaises(KernelUnavailable):
            CommandKernel("r", which=lambda exe: None)
        if shutil.which("Rscript"):
            k = CommandKernel("r")
            k.execute("a <- 2")
            self.assertIn("4", k.execute("cat(a * 2)")["outputs"][0]["text"])

    def test_ipynb_round_trip(self):
        nb = Notebook("nb", "proj")
        nb.add_cell("markdown", "# Title")
        c = nb.add_cell("code", "print(1)")
        nb.run(c.id, self.km)
        data = nb.to_ipynb()
        self.assertEqual(data["nbformat"], 4)
        self.assertEqual(data["cells"][1]["outputs"][0]["output_type"], "stream")
        back = Notebook.from_ipynb(json.loads(json.dumps(data)), "nb2", "proj")
        self.assertEqual([(x.kind, x.source, x.id) for x in back.cells],
                         [(x.kind, x.source, x.id) for x in nb.cells])


if __name__ == "__main__":
    unittest.main()
