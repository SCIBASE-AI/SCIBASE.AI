"""Collaborative document workspace on top of the CRDT.

A ``Document`` holds the authoritative replica and the op log. Each browser
tab is a ``Session`` with its own replica; it edits locally, ``flush``es its
outbox to the document and ``pull``s ops from others. Transport is left to
the host app (WebSocket, SSE, long poll): the document only needs
``submit`` and ``ops_since``.

Covers presence and live cursors, inline comments and threads, suggestions
with accept/reject (track changes), per-edit attribution, section locks,
per-document and per-section chat, autosave, the full time-machine history,
named versions with diffs and restore, and tasks linked to sections or cells.
"""

from __future__ import annotations

import difflib
import itertools
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from crdt import ROOT, Op, Replica

ROLES = ("viewer", "commenter", "editor", "owner")


class AccessError(PermissionError):
    pass


class LockedError(PermissionError):
    pass


class SystemClock:
    def now(self):
        return datetime.now(timezone.utc)


class FixedClock:
    def __init__(self, start):
        self.t = start

    def now(self):
        return self.t

    def advance(self, **kw):
        self.t += timedelta(**kw)


def _can(role, need):
    return ROLES.index(role) >= ROLES.index(need)


@dataclass
class Presence:
    user: str
    session: str
    color: str
    cursor: tuple = ROOT          # caret sits right after this element id
    selection_end: tuple | None = None
    last_seen: datetime | None = None
    focus: str = ""               # section label or notebook cell id


@dataclass
class Comment:
    id: str
    author: str
    text: str
    start: tuple                   # first element id in the range
    end: tuple                     # last element id in the range
    created: datetime
    cell: str | None = None
    replies: list = field(default_factory=list)
    resolved: bool = False
    resolved_by: str | None = None


@dataclass
class Suggestion:
    id: str
    author: str
    kind: str                      # "insert" | "delete" | "replace"
    after: tuple                   # insert position anchor
    targets: tuple                 # element ids to delete
    text: str
    created: datetime
    status: str = "open"           # open | accepted | rejected
    decided_by: str | None = None


@dataclass
class Lock:
    id: str
    holder: str
    start: tuple
    end: tuple
    reason: str


@dataclass
class Version:
    id: str
    seq: int
    text: str
    created: datetime
    author: str
    name: str | None = None
    auto: bool = False


@dataclass
class Task:
    id: str
    title: str
    creator: str
    assignee: str
    due: datetime | None
    status: str = "todo"           # todo | in_progress | done
    section: str | None = None
    cell: str | None = None
    comment: str | None = None


@dataclass
class ChatMessage:
    author: str
    text: str
    at: datetime
    section: str | None = None


COLORS = ["#e6194b", "#3cb44b", "#4363d8", "#f58231", "#911eb4", "#42d4f4", "#f032e6", "#9a6324"]
TASK_STATUSES = ("todo", "in_progress", "done")


class Document:
    def __init__(self, doc_id, owner, clock=None, autosave_every=timedelta(seconds=30)):
        self.id = doc_id
        self.clock = clock or SystemClock()
        self.members = {owner: "owner"}
        self.server = Replica("~server")
        self.log: list[tuple[int, str, Op]] = []      # (seq, user, op)
        self.seq = itertools.count(1)
        self.author_of: dict[tuple, str] = {}
        self.changes: list[dict] = []
        self.sessions: dict[str, Session] = {}
        self.presence: dict[str, Presence] = {}
        self.comments: dict[str, Comment] = {}
        self.suggestions: dict[str, Suggestion] = {}
        self.locks: dict[str, Lock] = {}
        self.chat: list[ChatMessage] = []
        self.tasks: dict[str, Task] = {}
        self.versions: list[Version] = []
        self.autosave_every = autosave_every
        self._last_save_seq = 0
        self._last_save_at = self.clock.now()

    # ---------------------------------------------------------------- members
    def role(self, user):
        if user not in self.members:
            raise AccessError(f"{user} is not a member of {self.id}")
        return self.members[user]

    def require(self, user, need):
        if not _can(self.role(user), need):
            raise AccessError(f"{user} needs {need} access")

    def share(self, by, user, role):
        self.require(by, "owner")
        if role not in ROLES:
            raise ValueError(role)
        self.members[user] = role

    @property
    def text(self):
        return self.server.text

    # ---------------------------------------------------------------- sessions
    def connect(self, user) -> "Session":
        self.role(user)
        sid = f"{user}#{uuid.uuid4().hex[:6]}"
        s = Session(self, user, sid)
        self.sessions[sid] = s
        color = COLORS[len(self.presence) % len(COLORS)]
        self.presence[sid] = Presence(user, sid, color, last_seen=self.clock.now())
        return s

    def disconnect(self, sid):
        self.sessions.pop(sid, None)
        self.presence.pop(sid, None)

    def ops_since(self, seq):
        return [(s, op) for s, _, op in self.log if s > seq]

    # ---------------------------------------------------------------- locks
    def _range_ids(self, start, end):
        ids = [e.id for e in self.server.elems]
        i, j = ids.index(start), ids.index(end)
        return set(ids[i:j + 1])

    def _blocked(self, user, op):
        for lk in self.locks.values():
            if lk.holder == user:
                continue
            inside = self._range_ids(lk.start, lk.end)
            if op.kind == "del" and op.id in inside:
                return lk
            if op.kind == "ins" and op.after in inside and op.after != lk.end:
                return lk
        return None

    def lock(self, user, start_pos, length, reason=""):
        self.require(user, "editor")
        ids = self.server.visible_ids()[start_pos:start_pos + length]
        if not ids:
            raise ValueError("empty range")
        new = self._range_ids(ids[0], ids[-1])
        for lk in self.locks.values():
            if new & self._range_ids(lk.start, lk.end):
                raise LockedError(f"overlaps lock held by {lk.holder}")
        lk = Lock(uuid.uuid4().hex[:8], user, ids[0], ids[-1], reason)
        self.locks[lk.id] = lk
        return lk

    def lock_section(self, user, label, reason=""):
        start, length = self.section_span(label)
        return self.lock(user, start, length, reason)

    def unlock(self, user, lock_id):
        lk = self.locks[lock_id]
        if lk.holder != user and self.role(user) != "owner":
            raise AccessError("only the holder or an owner can unlock")
        del self.locks[lock_id]

    def section_span(self, label):
        """(start, length) of a Markdown section, from its heading to the next same-or-higher heading."""
        text = self.text
        m = re.search(rf"^(#+)[^\n]*\{{#{re.escape(label)}\}}[^\n]*$", text, re.M)
        if not m:
            raise KeyError(label)
        level = len(m.group(1))
        nxt = re.compile(rf"^#{{1,{level}}}\s", re.M).search(text, m.end())
        end = nxt.start() if nxt else len(text)
        return m.start(), end - m.start()

    # ---------------------------------------------------------------- edits
    def submit(self, user, ops):
        """Apply ops from a client. Returns (accepted, rejected)."""
        self.require(user, "editor")
        accepted, rejected = [], []
        for op in ops:
            if op.kind == "ins" and not self.server.has(op.after):
                rejected.append(op)
                continue
            if op.kind == "del" and op.id not in self.server.index:
                rejected.append(op)
                continue
            if self._blocked(user, op):
                rejected.append(op)
                continue
            if self.server.apply([op]):
                seq = next(self.seq)
                self.log.append((seq, user, op))
                if op.kind == "ins":
                    self.author_of[op.id] = user
                self._record(user, op)
                accepted.append(op)
        return accepted, rejected

    def _record(self, user, op):
        now = self.clock.now()
        last = self.changes[-1] if self.changes else None
        kind = "insert" if op.kind == "ins" else "delete"
        char = op.char if op.kind == "ins" else self.server.index[op.id].char
        if last and last["user"] == user and last["kind"] == kind and now - last["at"] < timedelta(seconds=5):
            last["text"] += char
            last["at"] = now
            last["ops"] += 1
        else:
            self.changes.append({"user": user, "kind": kind, "text": char, "at": now, "ops": 1})

    def blame(self):
        """[(user, run_of_text)] for the visible text."""
        runs = []
        for e in self.server.elems:
            if e.deleted:
                continue
            who = self.author_of.get(e.id, "?")
            if runs and runs[-1][0] == who:
                runs[-1][1] += e.char
            else:
                runs.append([who, e.char])
        return [tuple(r) for r in runs]

    def _server_edit(self, user, fn):
        """Run an edit on the server replica as ``user`` and log it."""
        before = len(self.server.outbox)
        fn(self.server)
        ops = self.server.outbox[before:]
        self.server.outbox = self.server.outbox[:before]
        for op in ops:
            seq = next(self.seq)
            self.log.append((seq, user, op))
            if op.kind == "ins":
                self.author_of[op.id] = user
            self._record(user, op)
        return ops

    # ---------------------------------------------------------------- presence
    def heartbeat(self, sid, cursor_pos=None, selection=0, focus=None):
        p = self.presence[sid]
        s = self.sessions[sid]
        if cursor_pos is not None:
            p.cursor = s.replica.id_at(cursor_pos)
            p.selection_end = s.replica.id_at(cursor_pos + selection) if selection else None
        if focus is not None:
            p.focus = focus
        p.last_seen = self.clock.now()

    def who_is_here(self):
        now = self.clock.now()
        out = []
        for p in self.presence.values():
            idle = now - p.last_seen
            status = "active" if idle < timedelta(minutes=1) else "idle" if idle < timedelta(minutes=10) else "away"
            out.append({"user": p.user, "session": p.session, "color": p.color, "status": status,
                        "cursor": self.server.position_of(p.cursor) if self.server.has(p.cursor) else 0,
                        "focus": p.focus})
        return out

    # ---------------------------------------------------------------- comments
    def comment(self, user, pos, length, text, cell=None):
        self.require(user, "commenter")
        ids = self.server.visible_ids()[pos:pos + max(length, 1)]
        if not ids:
            raise ValueError("comment needs some text to anchor to")
        c = Comment(uuid.uuid4().hex[:8], user, text, ids[0], ids[-1], self.clock.now(), cell)
        self.comments[c.id] = c
        return c

    def reply(self, user, comment_id, text):
        self.require(user, "commenter")
        self.comments[comment_id].replies.append({"author": user, "text": text, "at": self.clock.now()})

    def resolve(self, user, comment_id):
        self.require(user, "editor")
        c = self.comments[comment_id]
        c.resolved, c.resolved_by = True, user

    def comment_range(self, comment_id):
        """Current (start, end) visible positions; shrinks or vanishes as text is deleted."""
        c = self.comments[comment_id]
        live = [e.id for e in self.server.elems if not e.deleted]
        inside = self._range_ids(c.start, c.end)
        pos = [i for i, eid in enumerate(live) if eid in inside]
        return (pos[0], pos[-1] + 1) if pos else None

    def open_comments(self, cell=None):
        return [c for c in self.comments.values() if not c.resolved and (cell is None or c.cell == cell)]

    # ---------------------------------------------------------------- suggestions
    def suggest(self, user, pos, delete_len=0, insert_text=""):
        self.require(user, "commenter")
        if not delete_len and not insert_text:
            raise ValueError("empty suggestion")
        targets = tuple(self.server.visible_ids()[pos:pos + delete_len])
        if len(targets) != delete_len:
            raise IndexError("suggestion range out of bounds")
        kind = "replace" if delete_len and insert_text else "delete" if delete_len else "insert"
        s = Suggestion(uuid.uuid4().hex[:8], user, kind, self.server.id_at(pos), targets,
                       insert_text, self.clock.now())
        self.suggestions[s.id] = s
        return s

    def accept(self, user, suggestion_id):
        self.require(user, "editor")
        s = self.suggestions[suggestion_id]
        if s.status != "open":
            raise ValueError(f"suggestion already {s.status}")
        for t in s.targets:
            lk = self._blocked(user, Op("del", t))
            if lk:
                raise LockedError(f"locked by {lk.holder}")

        def edit(r: Replica):
            for t in s.targets:
                if not r.index[t].deleted:
                    r._apply(Op("del", t))
                    r.outbox.append(Op("del", t))
            if s.text:
                r.insert(r.position_of(s.after), s.text)

        ops = self._server_edit(s.author, edit)
        s.status, s.decided_by = "accepted", user
        return ops

    def reject(self, user, suggestion_id):
        self.require(user, "editor")
        s = self.suggestions[suggestion_id]
        s.status, s.decided_by = "rejected", user

    # ---------------------------------------------------------------- chat
    def say(self, user, text, section=None):
        self.require(user, "commenter")
        msg = ChatMessage(user, text, self.clock.now(), section)
        self.chat.append(msg)
        return msg

    def chat_for(self, section=None):
        return [m for m in self.chat if m.section == section]

    # ---------------------------------------------------------------- versions
    def text_at(self, seq):
        """Time machine: the document exactly as it was after op ``seq``."""
        r = Replica("~replay")
        r.apply([op for s, _, op in self.log if s <= seq])
        return r.text

    @property
    def head_seq(self):
        return self.log[-1][0] if self.log else 0

    def autosave(self, force=False):
        now = self.clock.now()
        if self.head_seq == self._last_save_seq:
            return None
        if not force and now - self._last_save_at < self.autosave_every:
            return None
        return self._snapshot("~autosave", None, auto=True)

    def name_version(self, user, name):
        self.require(user, "editor")
        if any(v.name == name for v in self.versions):
            raise ValueError(f"version name {name!r} already used")
        return self._snapshot(user, name)

    def _snapshot(self, user, name, auto=False):
        v = Version(uuid.uuid4().hex[:8], self.head_seq, self.text, self.clock.now(), user, name, auto)
        self.versions.append(v)
        self._last_save_seq, self._last_save_at = v.seq, v.created
        return v

    def version(self, ref):
        for v in self.versions:
            if ref in (v.id, v.name):
                return v
        raise KeyError(ref)

    def diff(self, a, b=None):
        """Unified diff between two versions (by id or name); b defaults to the live text."""
        va = self.version(a)
        tb = self.version(b).text if b else self.text
        return "".join(difflib.unified_diff(va.text.splitlines(True), tb.splitlines(True),
                                            fromfile=va.name or va.id, tofile=b or "current"))

    def restore(self, user, ref):
        """Bring an old version back as new edits, so history stays intact and peers sync."""
        self.require(user, "editor")
        target = self.version(ref).text

        def edit(r: Replica):
            cur = r.text
            sm = difflib.SequenceMatcher(a=cur, b=target, autojunk=False)
            for tag, i1, i2, j1, j2 in reversed(sm.get_opcodes()):
                if tag in ("delete", "replace"):
                    r.delete(i1, i2 - i1)
                if tag in ("insert", "replace"):
                    r.insert(i1, target[j1:j2])

        ops = self._server_edit(user, edit)
        self._snapshot(user, None, auto=True)
        return ops

    # ---------------------------------------------------------------- tasks
    def add_task(self, user, title, assignee, due=None, section=None, cell=None, comment=None):
        self.require(user, "commenter")
        self.role(assignee)
        if section:
            self.section_span(section)
        if comment and comment not in self.comments:
            raise KeyError(comment)
        t = Task(uuid.uuid4().hex[:8], title, user, assignee, due, section=section, cell=cell, comment=comment)
        self.tasks[t.id] = t
        return t

    def set_task_status(self, user, task_id, status):
        t = self.tasks[task_id]
        if status not in TASK_STATUSES:
            raise ValueError(status)
        if user not in (t.assignee, t.creator) and self.role(user) != "owner":
            raise AccessError("only the assignee, creator or an owner can update a task")
        t.status = status

    def tasks_for(self, assignee=None, overdue=False):
        now = self.clock.now()
        out = [t for t in self.tasks.values() if assignee in (None, t.assignee)]
        if overdue:
            out = [t for t in out if t.status != "done" and t.due and t.due < now]
        return sorted(out, key=lambda t: (t.due is None, t.due or now))


class Session:
    """One connected editor. Works offline; ``flush`` + ``pull`` sync it."""

    def __init__(self, doc: Document, user: str, sid: str):
        self.doc, self.user, self.id = doc, user, sid
        self.replica = Replica(sid)
        self.replica.apply(op for _, op in doc.ops_since(0))
        self.seen = doc.head_seq
        self.online = True
        self.rejected: list[Op] = []

    @property
    def text(self):
        return self.replica.text

    def insert(self, pos, text):
        self._precheck(Op("ins", ROOT, self.replica.id_at(pos)))
        ops = self.replica.insert(pos, text)
        if self.online:
            self.flush()
        return ops

    def delete(self, pos, length=1):
        for eid in self.replica.visible_ids()[pos:pos + length]:
            self._precheck(Op("del", eid))
        ops = self.replica.delete(pos, length)
        if self.online:
            self.flush()
        return ops

    def _precheck(self, op):
        if not self.online:
            return
        self.doc.require(self.user, "editor")
        lk = self.doc._blocked(self.user, op) if (op.kind == "ins" and self.doc.server.has(op.after)) or \
            (op.kind == "del" and op.id in self.doc.server.index) else None
        if lk:
            raise LockedError(f"section locked by {lk.holder}: {lk.reason}")

    def flush(self):
        if not self.replica.outbox:
            return [], []
        acc, rej = self.doc.submit(self.user, list(self.replica.outbox))
        self.replica.ack(self.replica.outbox)
        if rej:
            self.rejected.extend(rej)
            self._resync()
        return acc, rej

    def pull(self):
        new = self.doc.ops_since(self.seen)
        self.replica.apply(op for _, op in new)
        if new:
            self.seen = new[-1][0]
        return len(new)

    def _resync(self):
        """Drop local state the server refused and rebuild from the authoritative log."""
        clock = self.replica.clock
        self.replica = Replica(self.id)
        self.replica.apply(op for _, op in self.doc.ops_since(0))
        self.replica.clock = max(clock, self.replica.clock)
        self.seen = self.doc.head_seq

    def go_offline(self):
        self.online = False

    def go_online(self):
        self.online = True
        acc, rej = self.flush()
        self.pull()
        return acc, rej

    # local cache so an offline tab survives a reload
    def cache(self) -> str:
        return self.replica.dump()

    def restore_cache(self, data: str):
        self.replica = Replica.load(data)
