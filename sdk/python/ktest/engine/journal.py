"""The undo journal (undo.jsonl): an entry is journalled as pending before its change
runs, so a runner that dies mid-change still leaves the undo to replay."""

import json
import os
import threading
from collections.abc import Callable
from typing import Any, TypeAlias

from .proc import Context
from .results import timestamp

PENDING = "pending"
DONE = "done"
FAILED = "failed"
RELEASED = "released"

# One undo action: exactly one of k8s_delete, k8s_patch, ansible, exec (as in undo.jsonl).
UndoAction: TypeAlias = dict[str, Any]


class JournalError(Exception):
    pass


class Entry:

    def __init__(self, id_: int, desc: str, action: UndoAction | None, state: str, error: str = "") -> None:
        self.id = id_
        self.desc = desc
        self.action = action
        self.state = state
        self.error = error


def k8s_delete(ref: dict[str, Any]) -> UndoAction:
    return {"k8s_delete": ref}


def k8s_patch(ref: dict[str, Any], patch_type: str, patch: Any) -> UndoAction:
    return {"k8s_patch": {"ref": ref, "type": patch_type, "patch": patch}}


def ansible(play: str, limit: str, vars_: dict[str, Any] | None, env: dict[str, str] | None) -> UndoAction:
    body: dict[str, Any] = {"play": play}
    if limit:
        body["limit"] = limit
    if vars_:
        body["vars"] = vars_
    if env:
        body["env"] = env
    return {"ansible": body}


def exec_(node: str, cmd: str, sudo: bool) -> UndoAction:
    return {"exec": {"node": node, "cmd": cmd, "sudo": sudo}}


class Journal:

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._entries: dict[int, Entry] = {}
        self._next = 1
        try:
            with open(path, encoding="utf-8") as f:
                lines = f.read().splitlines()
        except FileNotFoundError:
            return
        for line in lines:
            if not line.strip():
                continue
            try:
                raw = json.loads(line)
            except ValueError as e:
                raise JournalError(f"{path}: {e}") from None
            id_ = int(raw.get("id") or 0)
            cur = self._entries.get(id_)
            if cur is None:
                self._entries[id_] = Entry(id_, str(raw.get("desc") or ""), raw.get("action"),
                                           str(raw.get("state") or ""), str(raw.get("error") or ""))
            else:
                cur.state = str(raw.get("state") or "")
                cur.error = str(raw.get("error") or "")
            if id_ >= self._next:
                self._next = id_ + 1

    def _write(self, entry: dict[str, Any]) -> None:
        fd = os.open(self.path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        try:
            os.write(fd, (json.dumps(entry) + "\n").encode())
            os.fsync(fd)
        finally:
            os.close(fd)

    def push(self, desc: str, action: UndoAction) -> int:
        """Journal a pending undo and return its ID. Call it before the change."""
        with self._lock:
            id_ = self._next
            line: dict[str, Any] = {"id": id_}
            if desc:
                line["desc"] = desc
            line["action"] = action
            line["state"] = PENDING
            line["ts"] = timestamp()
            try:
                self._write(line)
            except OSError as e:
                raise JournalError(f"writing undo journal: {e}") from None
            self._next += 1
            self._entries[id_] = Entry(id_, desc, action, PENDING)
            return id_

    def _mark(self, id_: int, state: str, cause: BaseException | None) -> None:
        with self._lock:
            e = self._entries.get(id_)
            if e is None:
                raise JournalError(f"no undo entry {id_}")
            line: dict[str, Any] = {"id": id_, "state": state}
            error = str(cause) if cause is not None else ""
            if error:
                line["error"] = error
            line["ts"] = timestamp()
            self._write(line)
            e.state = state
            e.error = error

    def release(self, id_: int) -> None:
        """Drop an undo without running it (the change is meant to stay)."""
        self._mark(id_, RELEASED, None)

    def pending(self) -> list[Entry]:
        """The entries still to undo, newest first."""
        with self._lock:
            return sorted((e for e in self._entries.values() if e.state in (PENDING, FAILED)), key=lambda e: -e.id)

    def run_one(self, ctx: Context, id_: int, do: Callable[[Context, UndoAction], None]) -> None:
        with self._lock:
            e = self._entries.get(id_)
        if e is None:
            raise JournalError(f"no undo entry {id_}")
        if e.state not in (PENDING, FAILED):
            raise JournalError(f"undo {id_} is already {e.state}")
        try:
            do(ctx, e.action or {})
        except Exception as err:
            try:
                self._mark(id_, FAILED, err)
            except Exception as mark_err:
                raise JournalError(f"{err}\n{mark_err}") from None
            raise
        self._mark(id_, DONE, None)

    def run_all(self, ctx: Context, do: Callable[[Context, UndoAction], None], log: Callable[[str], None]) -> int:
        """Every pending undo newest first, past failures; returns the number left undone."""
        for e in self.pending():
            if ctx.err() is not None:
                log(f"undo aborted: {len(self.pending())} entries left (run `ktest recover`)")
                break
            log(f"undo {e.id}: {e.desc}")
            try:
                self.run_one(ctx, e.id, do)
            except Exception as err:
                log(f"undo {e.id} FAILED: {err}")
        return len(self.pending())
