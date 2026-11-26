"""JSON-RPC 2.0 client for the ktest engine: one JSON object per line over the
unix socket in $KTEST_SOCKET. Each thread gets its own connection, so a
background thread can work while another waits on a reboot."""

import itertools
import json
import os
import socket
import threading
from typing import Any

CODE_GUARD = 2
CODE_CANCELLED = 3

type JSON = dict[str, Any]


class KtestError(Exception):
    """An engine call failed."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data


class GuardRefused(KtestError):
    """A guard refused the call (not disruptable, max_disrupted, not confirmed)."""


class Cancelled(BaseException):
    """The run is being stopped. Derives from BaseException so `except Exception`
    in a scenario does not swallow it."""


class _Connection:
    def __init__(self, path: str) -> None:
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.connect(path)
        self._file = self._sock.makefile("rwb")
        self._ids = itertools.count(1)

    def call(self, method: str, params: JSON) -> Any:
        request_id = next(self._ids)
        line = json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        self._file.write(line.encode() + b"\n")
        self._file.flush()
        reply = self._file.readline()
        if not reply:
            raise Cancelled("the engine closed the connection")
        response = json.loads(reply)
        error = response.get("error")
        if error is None:
            return response.get("result")
        code = int(error.get("code", 0))
        message = str(error.get("message", ""))
        if code == CODE_CANCELLED:
            raise Cancelled(message)
        if code == CODE_GUARD:
            raise GuardRefused(code, message, error.get("data"))
        raise KtestError(code, message, error.get("data"))


_local = threading.local()


def call(method: str, **params: Any) -> Any:
    """Call an engine method. Params set to None are left out (engine defaults apply)."""
    conn: _Connection | None = getattr(_local, "conn", None)
    if conn is None:
        path = os.environ.get("KTEST_SOCKET")
        if not path:
            raise RuntimeError("KTEST_SOCKET is not set: run scenarios with `ktest run`")
        conn = _Connection(path)
        _local.conn = conn
    return conn.call(method, {k: v for k, v in params.items() if v is not None})
