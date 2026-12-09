"""Embedded notebooks: cells, kernels and .ipynb import/export.

Python kernels are real subprocesses that keep state between cells, so a
variable defined in one cell is visible in the next. R and Julia kernels run
through ``Rscript``/``julia`` when installed; otherwise starting one raises
KernelUnavailable. Kernels are scoped per project (shared) or per user
session (private), and the manager can interrupt, restart and shut them down.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import uuid
from dataclasses import dataclass, field
from typing import Any

_WORKER = r'''
import ast, io, json, sys, traceback, contextlib
ns = {"__name__": "__main__"}
def table(v):
    if isinstance(v, list) and v and all(isinstance(r, dict) for r in v):
        cols = list(dict.fromkeys(k for r in v for k in r))
        return {"columns": cols, "rows": [[r.get(c) for c in cols] for r in v]}
    if hasattr(v, "to_dict") and hasattr(v, "columns"):
        return {"columns": [str(c) for c in v.columns], "rows": v.astype(object).values.tolist()}
    return None
for line in sys.stdin:
    req = json.loads(line)
    out, err = io.StringIO(), io.StringIO()
    res = {"id": req["id"], "outputs": [], "status": "ok"}
    try:
        tree = ast.parse(req["code"], mode="exec")
        last = None
        if tree.body and isinstance(tree.body[-1], ast.Expr):
            last = ast.Expression(tree.body.pop().value)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            exec(compile(tree, "<cell>", "exec"), ns)
            val = eval(compile(last, "<cell>", "eval"), ns) if last else None
        if out.getvalue():
            res["outputs"].append({"type": "stream", "name": "stdout", "text": out.getvalue()})
        if err.getvalue():
            res["outputs"].append({"type": "stream", "name": "stderr", "text": err.getvalue()})
        if val is not None:
            t = table(val)
            if t:
                res["outputs"].append({"type": "table", **t})
            elif hasattr(val, "_repr_png_"):
                import base64
                res["outputs"].append({"type": "image", "mime": "image/png",
                                       "data": base64.b64encode(val._repr_png_()).decode()})
            else:
                res["outputs"].append({"type": "result", "text": repr(val)})
    except Exception as e:
        if out.getvalue():
            res["outputs"].append({"type": "stream", "name": "stdout", "text": out.getvalue()})
        res["status"] = "error"
        res["outputs"].append({"type": "error", "ename": type(e).__name__, "evalue": str(e),
                               "traceback": traceback.format_exc().splitlines()[-3:]})
    sys.stdout.write(json.dumps(res, default=str) + "\n")
    sys.stdout.flush()
'''

LANGS = ("python", "r", "julia")


class KernelUnavailable(RuntimeError):
    pass


class KernelTimeout(RuntimeError):
    pass


class PythonKernel:
    language = "python"

    def __init__(self, python: str | None = None, timeout: float = 30.0):
        self.timeout = timeout
        self._python = python or sys.executable
        self.execution_count = 0
        self._start()

    def _start(self):
        self.proc = subprocess.Popen(
            [self._python, "-u", "-c", _WORKER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, env={**os.environ, "MPLBACKEND": "Agg"})
        self.execution_count = 0

    @property
    def alive(self):
        return self.proc.poll() is None

    def execute(self, code: str) -> dict:
        if not self.alive:
            raise KernelUnavailable("kernel is not running")
        req = {"id": uuid.uuid4().hex, "code": code}
        self.proc.stdin.write(json.dumps(req) + "\n")
        self.proc.stdin.flush()
        box: list = []
        t = threading.Thread(target=lambda: box.append(self.proc.stdout.readline()), daemon=True)
        t.start()
        t.join(self.timeout)
        if not box:
            self.restart()
            raise KernelTimeout(f"cell exceeded {self.timeout}s; kernel restarted")
        if not box[0]:
            raise KernelUnavailable("kernel died")
        self.execution_count += 1
        res = json.loads(box[0])
        res["execution_count"] = self.execution_count
        return res

    def restart(self):
        self.shutdown()
        self._start()

    def shutdown(self):
        if self.alive:
            self.proc.kill()
        self.proc.wait()
        for f in (self.proc.stdin, self.proc.stdout):
            if f:
                f.close()


class CommandKernel:
    """R / Julia. Cells are replayed in one process so earlier state carries over."""

    COMMANDS = {"r": ("Rscript", "-e"), "julia": ("julia", "-e")}

    def __init__(self, language: str, timeout: float = 60.0, which=shutil.which):
        if language not in self.COMMANDS:
            raise KernelUnavailable(language)
        exe, flag = self.COMMANDS[language]
        path = which(exe)
        if not path:
            raise KernelUnavailable(f"{exe} not installed")
        self.language, self.exe, self.flag, self.timeout = language, path, flag, timeout
        self.history: list[str] = []
        self.execution_count = 0
        self.alive = True

    def execute(self, code: str) -> dict:
        marker = f"__CELL_{uuid.uuid4().hex}__"
        sep = f'cat("{marker}\\n")' if self.language == "r" else f'println("{marker}")'
        script = "\n".join(self.history + [sep, code])
        try:
            p = subprocess.run([self.exe, self.flag, script], capture_output=True, text=True, timeout=self.timeout)
        except subprocess.TimeoutExpired:
            raise KernelTimeout(f"cell exceeded {self.timeout}s")
        out = p.stdout.split(marker + "\n", 1)[-1]
        self.execution_count += 1
        res = {"status": "ok" if p.returncode == 0 else "error", "outputs": [],
               "execution_count": self.execution_count}
        if out:
            res["outputs"].append({"type": "stream", "name": "stdout", "text": out})
        if p.returncode != 0:
            res["outputs"].append({"type": "error", "ename": "Error", "evalue": p.stderr.strip()[-500:],
                                   "traceback": []})
        else:
            self.history.append(code)
        return res

    def restart(self):
        self.history.clear()
        self.execution_count = 0

    def shutdown(self):
        self.alive = False


class KernelManager:
    """Kernels keyed by (scope, owner, language). scope is 'project' or 'session'."""

    def __init__(self, factory=None):
        self.kernels: dict[tuple, Any] = {}
        self.factory = factory or self._default_factory

    @staticmethod
    def _default_factory(language):
        if language == "python":
            return PythonKernel()
        return CommandKernel(language)

    def get(self, language: str, project: str, user: str | None = None, scope: str = "project"):
        if language not in LANGS:
            raise KernelUnavailable(f"unsupported language {language}")
        if scope not in ("project", "session"):
            raise ValueError(scope)
        if scope == "session" and not user:
            raise ValueError("session kernels need a user")
        key = (project, scope, user if scope == "session" else None, language)
        k = self.kernels.get(key)
        if k is None or not k.alive:
            k = self.kernels[key] = self.factory(language)
        return k

    def running(self):
        return [k for k, v in self.kernels.items() if v.alive]

    def shutdown_all(self):
        for k in self.kernels.values():
            k.shutdown()
        self.kernels.clear()


@dataclass
class Cell:
    id: str
    kind: str  # "code" or "markdown"
    source: str
    language: str = "python"
    outputs: list = field(default_factory=list)
    execution_count: int | None = None


class Notebook:
    def __init__(self, nb_id: str, project: str, language: str = "python"):
        self.id, self.project, self.language = nb_id, project, language
        self.cells: list[Cell] = []

    def add_cell(self, kind: str, source: str, index: int | None = None, language: str | None = None) -> Cell:
        if kind not in ("code", "markdown"):
            raise ValueError(kind)
        c = Cell(uuid.uuid4().hex[:8], kind, source, language or self.language)
        self.cells.insert(len(self.cells) if index is None else index, c)
        return c

    def cell(self, cell_id) -> Cell:
        for c in self.cells:
            if c.id == cell_id:
                return c
        raise KeyError(cell_id)

    def run(self, cell_id, manager: KernelManager, user=None, scope="project") -> Cell:
        c = self.cell(cell_id)
        if c.kind != "code":
            return c
        k = manager.get(c.language, self.project, user, scope)
        res = k.execute(c.source)
        c.outputs, c.execution_count = res["outputs"], res["execution_count"]
        return c

    def run_all(self, manager, user=None, scope="project"):
        return [self.run(c.id, manager, user, scope) for c in self.cells if c.kind == "code"]

    # ---- nbformat v4 ----
    def to_ipynb(self) -> dict:
        cells = []
        for c in self.cells:
            d = {"cell_type": c.kind, "id": c.id, "metadata": {}, "source": c.source}
            if c.kind == "code":
                d["execution_count"] = c.execution_count
                d["outputs"] = [_to_nb_output(o) for o in c.outputs]
            cells.append(d)
        return {"nbformat": 4, "nbformat_minor": 5, "cells": cells,
                "metadata": {"kernelspec": {"name": self.language, "language": self.language,
                                            "display_name": self.language.title()}}}

    @classmethod
    def from_ipynb(cls, data: dict, nb_id: str, project: str) -> "Notebook":
        lang = data.get("metadata", {}).get("kernelspec", {}).get("language", "python")
        nb = cls(nb_id, project, lang if lang in LANGS else "python")
        for d in data.get("cells", []):
            if d["cell_type"] not in ("code", "markdown"):
                continue
            src = d["source"]
            c = nb.add_cell(d["cell_type"], "".join(src) if isinstance(src, list) else src)
            if d.get("id"):
                c.id = d["id"]
        return nb


def _to_nb_output(o):
    if o["type"] == "stream":
        return {"output_type": "stream", "name": o["name"], "text": o["text"]}
    if o["type"] == "error":
        return {"output_type": "error", "ename": o["ename"], "evalue": o["evalue"], "traceback": o["traceback"]}
    if o["type"] == "image":
        return {"output_type": "display_data", "data": {o["mime"]: o["data"]}, "metadata": {}}
    if o["type"] == "table":
        head = "".join(f"<th>{c}</th>" for c in o["columns"])
        rows = "".join("<tr>" + "".join(f"<td>{v}</td>" for v in r) + "</tr>" for r in o["rows"])
        return {"output_type": "execute_result", "execution_count": None, "metadata": {},
                "data": {"text/html": f"<table><tr>{head}</tr>{rows}</table>", "text/plain": str(o["rows"])}}
    return {"output_type": "execute_result", "execution_count": None, "metadata": {},
            "data": {"text/plain": o["text"]}}
