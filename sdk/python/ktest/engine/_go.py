"""What the engine needs to behave exactly like the Go engine it replaces: Go's JSON
encoding (struct field order, sorted map keys, float and HTML-escape rules), Go
durations, RFC 3339 times, cancellable contexts and text/tabwriter."""

import datetime
import decimal
import json
import math
import re
import subprocess
import threading
import time
from collections.abc import Callable
from typing import Any


class Struct(dict[str, Any]):
    """A dict encoded like a Go struct: keys in insertion order. Plain dicts are Go maps
    and are encoded with sorted keys."""


class Number(str):
    """json.Number: a JSON number kept as its text (RPC params are decoded with UseNumber)."""

    __slots__ = ()


def loads_numbers(text: str | bytes) -> Any:
    """json.Decoder with UseNumber: numbers stay Number."""
    return json.loads(text, parse_int=Number, parse_float=Number, parse_constant=_no_constant)


def _no_constant(name: str) -> Any:
    raise ValueError(f"invalid character '{name[0]}' looking for beginning of value")


def struct(**fields: Any) -> Struct:
    return Struct(fields)


def omit(**fields: Any) -> dict[str, Any]:
    """Fields for a Struct where None means omitempty (left out)."""
    return {k: v for k, v in fields.items() if v is not None}


def go_float(f: float) -> str:
    """strconv.FormatFloat as encoding/json writes a float64."""
    if math.isnan(f) or math.isinf(f):
        raise ValueError(f"json: unsupported value: {f}")
    if f == 0:
        return "0"
    a = abs(f)
    if a < 1e-6 or a >= 1e21:
        text = repr(f)
        if "e" not in text:
            text = format(f, "e")
        mantissa, exp = text.split("e")
        sign = exp[0] if exp[0] in "+-" else "+"
        digits = exp.lstrip("+-").lstrip("0") or "0"
        return f"{mantissa}e{sign}{digits}"
    if f.is_integer():
        return str(int(f))
    return format(decimal.Decimal(repr(f)), "f")


_ESCAPES = {'"': '\\"', "\\": "\\\\", "\n": "\\n", "\r": "\\r", "\t": "\\t", "<": "\\u003c", ">": "\\u003e", "&": "\\u0026",
            " ": "\\u2028", " ": "\\u2029", "\b": "\\b", "\f": "\\f"}
_NEEDS_ESCAPE = re.compile('["\\\\\x00-\x1f<>&  ]')


def _string(s: str) -> str:
    def esc(m: re.Match[str]) -> str:
        ch = m.group(0)
        return _ESCAPES.get(ch) or f"\\u{ord(ch):04x}"
    return '"' + _NEEDS_ESCAPE.sub(esc, s) + '"'


def dumps(v: Any, indent: str | None = None) -> str:
    """json.Marshal (indent None) or json.MarshalIndent(v, "", indent)."""
    out: list[str] = []
    _encode(v, out, indent, 0)
    return "".join(out)


def _encode(v: Any, out: list[str], indent: str | None, depth: int) -> None:
    if v is None:
        out.append("null")
    elif v is True:
        out.append("true")
    elif v is False:
        out.append("false")
    elif isinstance(v, int):
        out.append(str(v))
    elif isinstance(v, float):
        out.append(go_float(v))
    elif isinstance(v, Number):
        out.append(str.__str__(v))
    elif isinstance(v, str):
        out.append(_string(v))
    elif isinstance(v, dict):
        items = list(v.items()) if isinstance(v, Struct) else sorted(v.items())
        if not items:
            out.append("{}")
            return
        out.append("{")
        for i, (k, item) in enumerate(items):
            if i:
                out.append(",")
            if indent is not None:
                out.append("\n" + indent * (depth + 1))
            out.append(_string(str(k)))
            out.append(": " if indent is not None else ":")
            _encode(item, out, indent, depth + 1)
        if indent is not None:
            out.append("\n" + indent * depth)
        out.append("}")
    elif isinstance(v, (list, tuple)):
        if not v:
            out.append("[]")
            return
        out.append("[")
        for i, item in enumerate(v):
            if i:
                out.append(",")
            if indent is not None:
                out.append("\n" + indent * (depth + 1))
            _encode(item, out, indent, depth + 1)
        if indent is not None:
            out.append("\n" + indent * depth)
        out.append("]")
    elif isinstance(v, GoTime):
        out.append(_string(v.rfc3339nano()))
    else:
        raise TypeError(f"json: unsupported type: {type(v).__name__}")


def plain(v: Any) -> Any:
    """What a Go value looks like after a JSON round trip (as the SDK received it over RPC)."""
    return loads_numbers(dumps(v))


def loads(text: str | bytes) -> Any:
    return json.loads(text)


# --- time ---------------------------------------------------------------------------------

class GoTime:
    """A UTC time.Time with nanoseconds; JSON-encodes as RFC 3339 with trimmed fraction."""

    __slots__ = ("ns",)

    def __init__(self, ns: int) -> None:
        self.ns = ns

    @classmethod
    def now(cls) -> "GoTime":
        return cls(time.time_ns())

    def rfc3339nano(self) -> str:
        secs, frac = divmod(self.ns, 1_000_000_000)
        base = datetime.datetime.fromtimestamp(secs, datetime.UTC).strftime("%Y-%m-%dT%H:%M:%S")
        if frac:
            base += "." + f"{frac:09d}".rstrip("0")
        return base + "Z"

    def rfc3339(self) -> str:
        secs = self.ns // 1_000_000_000
        return datetime.datetime.fromtimestamp(secs, datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def seconds(self) -> float:
        return self.ns / 1e9


def stamp() -> str:
    """time.Now().UTC().Format("20060102T150405Z")"""
    return datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%SZ")


# --- durations ----------------------------------------------------------------------------

_UNITS = {"ns": 1, "us": 1_000, "µs": 1_000, "μs": 1_000, "ms": 1_000_000, "s": 1_000_000_000, "m": 60_000_000_000, "h": 3_600_000_000_000}


class DurationError(ValueError):
    pass


def parse_go_duration(s: str) -> int:
    """time.ParseDuration, in nanoseconds (same errors)."""
    orig = s
    quoted = f'"{orig}"'
    neg = False
    if s and s[0] in "+-":
        neg = s[0] == "-"
        s = s[1:]
    if s == "0":
        return 0
    if not s:
        raise DurationError("time: invalid duration " + quoted)
    total = decimal.Decimal(0)
    while s:
        if not (s[0] == "." or s[0].isdigit()):
            raise DurationError("time: invalid duration " + quoted)
        m = re.match(r"[0-9]*", s)
        assert m is not None
        whole, s = m.group(0), s[m.end():]
        frac = ""
        post = False
        if s and s[0] == ".":
            s = s[1:]
            m = re.match(r"[0-9]*", s)
            assert m is not None
            frac, s = m.group(0), s[m.end():]
            post = frac != ""
        if not whole and not post:
            raise DurationError("time: invalid duration " + quoted)
        i = 0
        while i < len(s) and not (s[i] == "." or s[i].isdigit()):
            i += 1
        if i == 0:
            raise DurationError("time: missing unit in duration " + quoted)
        unit, s = s[:i], s[i:]
        if unit not in _UNITS:
            raise DurationError(f'time: unknown unit "{unit}" in duration ' + quoted)
        total += decimal.Decimal((whole or "0") + "." + (frac or "0")) * _UNITS[unit]
    ns = int(total)
    return -ns if neg else ns


def format_go_duration(ns: int) -> str:
    """time.Duration.String()."""
    if ns == 0:
        return "0s"
    neg = ns < 0
    u = abs(ns)
    if u < 1_000:
        text = f"{u}ns"
    elif u < 1_000_000:
        text = _frac(u, 1_000) + "µs"
    elif u < 1_000_000_000:
        text = _frac(u, 1_000_000) + "ms"
    else:
        h, rem = divmod(u, 3_600_000_000_000)
        m, rem = divmod(rem, 60_000_000_000)
        text = _frac(rem, 1_000_000_000) + "s"
        if h or m:
            text = f"{m}m" + text
        if h:
            text = f"{h}h" + text
    return ("-" if neg else "") + text


def _frac(v: int, size: int) -> str:
    whole, frac = divmod(v, size)
    if not frac:
        return str(whole)
    digits = len(str(size)) - 1
    return f"{whole}." + f"{frac:0{digits}d}".rstrip("0")


def parse_duration(v: Any) -> int:
    """engine.ParseDuration: a Go duration string or a number of seconds; nanoseconds."""
    if v is None:
        return 0
    if isinstance(v, bool):
        raise DurationError(f"not a duration: {str(v).lower()}")
    if isinstance(v, (int, float)):
        return int(v * 1_000_000_000) if isinstance(v, float) else v * 1_000_000_000
    if isinstance(v, str):
        try:
            return int(float(v) * 1_000_000_000)
        except ValueError:
            return parse_go_duration(v)
    raise DurationError(f"not a duration: {v}")


# --- contexts -------------------------------------------------------------------------------

class Canceled(Exception):
    def __init__(self, message: str = "context canceled") -> None:
        super().__init__(message)


class DeadlineExceeded(Exception):
    def __init__(self, message: str = "context deadline exceeded") -> None:
        super().__init__(message)


class Context:
    """context.Context: cancelled with its parent or by cancel(); a deadline ends it too."""

    def __init__(self, parent: "Context | None" = None, deadline: float | None = None) -> None:
        self._event = threading.Event()
        self._reason: Exception | None = None
        self._children: list[Context] = []
        self._lock = threading.Lock()
        self.parent = parent
        self.deadline = deadline
        if parent is not None:
            if parent.deadline is not None and (deadline is None or parent.deadline < deadline):
                self.deadline = parent.deadline
            with parent._lock:
                if parent._reason is not None:
                    self._cancel(parent._reason)
                else:
                    parent._children.append(self)

    def with_timeout(self, seconds: float) -> "Context":
        return Context(self, time.monotonic() + seconds)

    def with_deadline(self, monotonic_deadline: float) -> "Context":
        return Context(self, monotonic_deadline)

    def child(self) -> "Context":
        return Context(self)

    def cancel(self) -> None:
        self._cancel(Canceled())

    def _cancel(self, reason: Exception) -> None:
        with self._lock:
            if self._reason is not None:
                return
            self._reason = reason
            children = list(self._children)
            self._children.clear()
        self._event.set()
        for c in children:
            c._cancel(reason)
        if self.parent is not None:
            with self.parent._lock:
                if self in self.parent._children:
                    self.parent._children.remove(self)

    def err(self) -> Exception | None:
        if self._reason is not None:
            return self._reason
        if self.deadline is not None and time.monotonic() >= self.deadline:
            self._cancel(DeadlineExceeded())
            return self._reason
        return None

    def remaining(self) -> float | None:
        if self.deadline is None:
            return None
        return max(0.0, self.deadline - time.monotonic())

    def sleep(self, seconds: float) -> Exception | None:
        """Wait up to seconds; returns the context's error if it ended first."""
        rem = self.remaining()
        wait = seconds if rem is None else min(seconds, rem)
        self._event.wait(wait)
        return self.err()

    def raise_if_done(self) -> None:
        e = self.err()
        if e is not None:
            raise type(e)(str(e))


def background() -> Context:
    return Context()


class Completed:
    def __init__(self, rc: int, stdout: bytes, stderr: bytes, duration: float, killed: bool) -> None:
        self.rc = rc
        self.stdout = stdout
        self.stderr = stderr
        self.duration = duration
        self.killed = killed


def run_command(ctx: Context, args: list[str], *, stdin: bytes | None = None, cwd: str | None = None,
                env: dict[str, str] | None = None, on_line: Callable[[str], None] | None = None,
                start_new_session: bool = False, merge_stderr: bool = False) -> Completed:
    """exec.CommandContext(...).Run(): the process is killed when ctx ends. With on_line, every
    stdout/stderr line is passed on as it arrives (and still collected)."""
    start = time.monotonic()
    proc = subprocess.Popen(args, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE, cwd=cwd, env=env,
                            start_new_session=start_new_session)
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []

    def pump(stream: Any, sink: list[bytes]) -> None:
        if on_line is None:
            sink.append(stream.read())
            return
        partial = b""
        while True:
            chunk = stream.read1(65536) if hasattr(stream, "read1") else stream.read(65536)
            if not chunk:
                break
            sink.append(chunk)
            partial += chunk
            *lines, partial = partial.split(b"\n")
            for line in lines:
                on_line(line.decode(errors="replace"))
        if partial:
            on_line(partial.decode(errors="replace"))

    threads = [threading.Thread(target=pump, args=(proc.stdout, out_chunks), daemon=True)]
    if not merge_stderr:
        threads.append(threading.Thread(target=pump, args=(proc.stderr, err_chunks), daemon=True))
    for th in threads:
        th.start()
    if stdin is not None:
        def feed() -> None:
            try:
                assert proc.stdin is not None
                proc.stdin.write(stdin)
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass
        threading.Thread(target=feed, daemon=True).start()
    killed = False
    while True:
        try:
            proc.wait(timeout=0.05)
            break
        except subprocess.TimeoutExpired:
            if ctx.err() is not None:
                proc.kill()
                killed = True
                proc.wait()
                break
    for th in threads:
        th.join()
    return Completed(proc.returncode, b"".join(out_chunks), b"".join(err_chunks), time.monotonic() - start, killed)


# --- text/tabwriter ---------------------------------------------------------------------------

class TabWriter:
    """text/tabwriter.NewWriter(out, minwidth, tabwidth, padding, ' ', 0): cells end at a tab;
    a column block is a run of consecutive lines that have that cell; Flush writes it all."""

    def __init__(self, write: Callable[[str], Any], minwidth: int = 0, tabwidth: int = 4, padding: int = 2) -> None:
        self._write = write
        self.minwidth = minwidth
        self.padding = padding
        self._buf = ""

    def write(self, text: str) -> None:
        self._buf += text

    def flush(self) -> None:
        text, self._buf = self._buf, ""
        if not text:
            return
        lines = text.split("\n")
        trailing = lines[-1]
        lines = lines[:-1]
        cells = [line.split("\t") for line in lines]
        if trailing:
            cells.append(trailing.split("\t"))
        widths: list[list[int]] = [[0] * max(len(c) - 1, 0) for c in cells]
        self._format(cells, widths, 0, 0, len(cells))
        out = []
        for i, row in enumerate(cells):
            parts = []
            for j, cell in enumerate(row):
                if j < len(row) - 1:
                    parts.append(cell.ljust(widths[i][j]))
                else:
                    parts.append(cell)
            line = "".join(parts)
            if i < len(lines):
                line += "\n"
            out.append(line)
        self._write("".join(out))

    def _format(self, cells: list[list[str]], widths: list[list[int]], col: int, line0: int, line1: int) -> None:
        i = line0
        while i < line1:
            if col >= len(cells[i]) - 1:
                i += 1
                continue
            # a block: consecutive lines with a terminated cell in this column
            j = i
            width = self.minwidth
            while j < line1 and col < len(cells[j]) - 1:
                w = len(cells[j][col]) + self.padding
                if w > width:
                    width = w
                j += 1
            for k in range(i, j):
                widths[k][col] = width
            self._format(cells, widths, col + 1, i, j)
            i = j
