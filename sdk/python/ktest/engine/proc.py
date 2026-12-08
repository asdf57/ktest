"""Cancellation and child processes: a Context ends when cancelled (SIGINT, the end of a run)
or at its deadline, and the commands started under it are killed then."""

import subprocess
import threading
import time
from collections.abc import Callable
from typing import Any


class Canceled(Exception):

    def __init__(self, message: str = "cancelled") -> None:
        super().__init__(message)


class DeadlineExceeded(Exception):

    def __init__(self, message: str = "timed out") -> None:
        super().__init__(message)


class Context:
    """Cancelled with its parent or by cancel(); a deadline (time.monotonic) ends it too."""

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
        # pylint: disable=protected-access  # the parent and children are Contexts too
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


def run_command(ctx: Context,
                args: list[str],
                *,
                stdin: bytes | None = None,
                cwd: str | None = None,
                env: dict[str, str] | None = None,
                on_line: Callable[[str], None] | None = None,
                merge_stderr: bool = False) -> Completed:
    """Run a command to completion; it is killed when ctx ends. With on_line, every stdout/stderr
    line is passed on as it arrives (and still collected)."""
    start = time.monotonic()
    proc = subprocess.Popen(args,
                            stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE,
                            cwd=cwd,
                            env=env)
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
    poll = 0.001  # short commands return in milliseconds: poll fast first, then every 50 ms
    try:
        while True:
            try:
                proc.wait(timeout=poll)
                break
            except subprocess.TimeoutExpired:
                poll = min(poll * 2, 0.05)
                if ctx.err() is not None:
                    proc.kill()
                    killed = True
                    proc.wait()
                    break
    except BaseException:
        # An exception (for example Cancelled from a signal) stops the wait: the command must stop too.
        proc.kill()
        proc.wait()
        raise
    for th in threads:
        th.join()
    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            stream.close()
    return Completed(proc.returncode, b"".join(out_chunks), b"".join(err_chunks), time.monotonic() - start, killed)
