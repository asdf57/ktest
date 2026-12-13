"""ktest-agent: the Go program that runs the samplers on a node. This module gives the binary for
an architecture and copies it to a node."""

import hashlib
import os
import shutil
import subprocess
import threading
from collections.abc import Callable

from ktest_api import KtestError, Node

from .._paths import bundle_path, ktest_home

ARCHS = {"x86_64": "amd64", "aarch64": "arm64", "arm64": "arm64"}


def install(node: Node, directory: str, undo: bool, log: Callable[[str], None]) -> str:
    """Copy ktest-agent to directory/ktest-agent on the node, if it is not there. Returns its path.
    The directory is on a private tmpfs, /run/ktest, because /run is often mounted noexec. With undo,
    the undo stops the agents of the directory and removes the directory.

    Raises KtestError if the architecture is not supported, or if the copy fails."""
    path = directory + "/ktest-agent"
    res = node.run(f"uname -m; sha256sum {path} 2>/dev/null | cut -d' ' -f1", timeout=30, check=False)
    lines = res.stdout.strip().split("\n")
    arch = ARCHS.get(lines[0].strip())
    if arch is None:
        raise KtestError(f'{node.name}: unsupported architecture "{lines[0]}"')
    binary = agent_binary(arch)
    if len(lines) > 1 and lines[1].strip() == hashlib.sha256(binary).hexdigest():
        return path
    cleanup = f"""systemctl stop 'ktest-agent-{os.path.basename(directory)}-*' 2>/dev/null
rm -rf {directory}
if mountpoint -q /run/ktest && [ -z "$(ls -A /run/ktest)" ]; then
  umount /run/ktest
fi
true"""
    upload = f"""set -e
if ! mountpoint -q /run/ktest; then
  mkdir -p /run/ktest
  mount -t tmpfs -o mode=0700,size=256m tmpfs /run/ktest
fi
d={directory}
mkdir -p "$d"
chmod 700 "$d"
cat > "$d/ktest-agent.tmp"
chmod 700 "$d/ktest-agent.tmp"
mv "$d/ktest-agent.tmp" "$d/ktest-agent"
"""
    res = node.run(upload, timeout=300, stdin=binary, check=False, undo=cleanup if undo else None)
    if not res.ok:
        raise KtestError(f"cannot copy ktest-agent to {node.name}: rc={res.rc} {res.stderr.strip()}")
    log(f"ktest-agent ({arch}, {len(binary) // 1024} KiB) copied to {node.name}")
    return path


def agent_binary(arch: str) -> bytes:
    """The ktest-agent binary for a node architecture. In a checkout, the binary is in .cache. If Go is
    installed, ktest builds it there when it is missing or older than its sources. In an installed
    package, the binary is in the bundle.

    Raises KtestError if the binary is not available and ktest cannot build it."""
    name = "ktest-agent-linux-" + arch
    home = ktest_home()
    if not home:
        try:
            with open(os.path.join(bundle_path(), name), "rb") as f:
                return f.read()
        except OSError:
            raise KtestError(f"no {name} in the package: install a release wheel (make wheel)") from None
    out = os.path.join(home, ".cache", name)
    if shutil.which("go") is None or not _agent_stale(home, out):
        try:
            with open(out, "rb") as f:
                return f.read()
        except OSError:
            raise KtestError(f"no {name} in {home}/.cache, and no Go toolchain to build it") from None
    env = dict(os.environ, CGO_ENABLED="0", GOOS="linux", GOARCH=arch)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    tmp = f"{out}.{os.getpid()}.{threading.get_ident()}.tmp"  # more than one node can start a build at the same time
    proc = subprocess.run(["go", "build", "-trimpath", "-buildvcs=false", "-ldflags", "-s -w", "-o", tmp, "."],
                          cwd=os.path.join(home, "agent"),
                          env=env,
                          capture_output=True,
                          check=False)
    if proc.returncode != 0:
        raise KtestError(
            f"cannot build {name}: exit status {proc.returncode}: {proc.stdout.decode() + proc.stderr.decode()}")
    os.replace(tmp, out)  # .cache never contains a partly written binary
    with open(out, "rb") as f:
        return f.read()


def _agent_stale(home: str, binary: str) -> bool:
    """True if the binary is missing, or if a Go source of the agent is newer."""
    try:
        built = os.path.getmtime(binary)
    except OSError:
        return True
    sources = []  # agent/ has the Go module: go.mod, go.sum and the sources
    for d, _, files in os.walk(os.path.join(home, "agent")):
        sources += [os.path.join(d, f) for f in files]
    return any(os.path.getmtime(p) > built for p in sources if os.path.exists(p))
