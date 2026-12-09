"""Sequence CRDT (RGA) for real-time multi-user text editing.

Every character gets a unique id ``(lamport, site)``. An insert names the id
it goes after; a delete leaves a tombstone. Replicas that receive the same
set of operations, in any order, end with the same text. Operations that
arrive before their dependencies are buffered until they can apply.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Iterable

ROOT = (0, "")


def _key(elem_id):
    return (elem_id[0], elem_id[1])


@dataclass
class Element:
    id: tuple
    char: str
    deleted: bool = False


@dataclass(frozen=True)
class Op:
    kind: str            # "ins" or "del"
    id: tuple            # id of the inserted element, or the element deleted
    after: tuple = ROOT  # ins only: element this one follows
    char: str = ""       # ins only

    def to_dict(self):
        return {"kind": self.kind, "id": list(self.id), "after": list(self.after), "char": self.char}

    @staticmethod
    def from_dict(d):
        return Op(d["kind"], tuple(d["id"]), tuple(d.get("after", ROOT)), d.get("char", ""))


class Replica:
    """One copy of a document. Local edits return ops to broadcast."""

    def __init__(self, site: str):
        if not site:
            raise ValueError("site id must be non-empty")
        self.site = site
        self.clock = 0
        self.elems: list[Element] = []
        self.index: dict[tuple, Element] = {}
        self.pending: list[Op] = []
        self.outbox: list[Op] = []  # local ops not yet acknowledged by the server

    # ----- reading -------------------------------------------------------
    @property
    def text(self) -> str:
        return "".join(e.char for e in self.elems if not e.deleted)

    def visible_ids(self) -> list[tuple]:
        return [e.id for e in self.elems if not e.deleted]

    def id_at(self, pos: int) -> tuple:
        """Id of the visible character just before position ``pos`` (ROOT for 0)."""
        if pos < 0:
            raise IndexError(pos)
        if pos == 0:
            return ROOT
        ids = self.visible_ids()
        if pos > len(ids):
            raise IndexError(pos)
        return ids[pos - 1]

    def position_of(self, anchor: tuple) -> int:
        """Caret position right after ``anchor``. Works for deleted anchors too."""
        if anchor == ROOT:
            return 0
        count = 0
        for e in self.elems:
            if not e.deleted:
                count += 1
            if e.id == anchor:
                return count
        raise KeyError(anchor)

    def has(self, elem_id) -> bool:
        return elem_id == ROOT or elem_id in self.index

    # ----- local edits ---------------------------------------------------
    def insert(self, pos: int, text: str) -> list[Op]:
        after = self.id_at(pos)
        ops = []
        for ch in text:
            self.clock += 1
            op = Op("ins", (self.clock, self.site), after, ch)
            self._apply(op)
            ops.append(op)
            after = op.id
        self.outbox.extend(ops)
        return ops

    def delete(self, pos: int, length: int = 1) -> list[Op]:
        ids = self.visible_ids()
        if pos < 0 or length < 0 or pos + length > len(ids):
            raise IndexError((pos, length))
        ops = [Op("del", i) for i in ids[pos:pos + length]]
        for op in ops:
            self._apply(op)
        self.outbox.extend(ops)
        return ops

    # ----- remote edits --------------------------------------------------
    def apply(self, ops: Iterable[Op]) -> int:
        """Integrate remote ops. Returns how many applied now (rest buffered)."""
        self.pending.extend(ops)
        applied = 0
        progress = True
        while progress and self.pending:
            progress = False
            still = []
            for op in self.pending:
                if self._ready(op):
                    if self._apply(op):
                        applied += 1
                    progress = True
                else:
                    still.append(op)
            self.pending = still
        return applied

    def ack(self, ops: Iterable[Op]):
        done = {(o.kind, o.id) for o in ops}
        self.outbox = [o for o in self.outbox if (o.kind, o.id) not in done]

    def _ready(self, op: Op) -> bool:
        if op.kind == "ins":
            return self.has(op.after)
        return op.id in self.index

    def _apply(self, op: Op) -> bool:
        if op.kind == "del":
            e = self.index[op.id]
            if e.deleted:
                return False
            e.deleted = True
            return True
        if op.kind != "ins":
            raise ValueError(op.kind)
        if op.id in self.index:
            return False  # duplicate delivery
        self.clock = max(self.clock, op.id[0])
        i = 0 if op.after == ROOT else self.elems.index(self.index[op.after]) + 1
        # RGA rule: skip concurrent siblings (and their subtrees) with larger ids
        while i < len(self.elems) and _key(self.elems[i].id) > _key(op.id):
            i += 1
        e = Element(op.id, op.char)
        self.elems.insert(i, e)
        self.index[op.id] = e
        return True

    # ----- local cache ---------------------------------------------------
    def dump(self) -> str:
        return json.dumps({
            "site": self.site,
            "clock": self.clock,
            "elems": [[list(e.id), e.char, e.deleted] for e in self.elems],
            "pending": [o.to_dict() for o in self.pending],
            "outbox": [o.to_dict() for o in self.outbox],
        })

    @classmethod
    def load(cls, data: str) -> "Replica":
        d = json.loads(data)
        r = cls(d["site"])
        r.clock = d["clock"]
        for eid, ch, dead in d["elems"]:
            e = Element(tuple(eid), ch, dead)
            r.elems.append(e)
            r.index[e.id] = e
        r.pending = [Op.from_dict(o) for o in d["pending"]]
        r.outbox = [Op.from_dict(o) for o in d["outbox"]]
        return r
