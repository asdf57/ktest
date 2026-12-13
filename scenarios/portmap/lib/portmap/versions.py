"""The portmap versions under test, and the download of their portmap binary."""

import hashlib
import io
import pathlib
import tarfile
import urllib.request
from dataclasses import dataclass


@dataclass(frozen=True)
class Version:
    tag: str
    archive_sha256: str
    portmap_sha256: str
    cni_versions: tuple[str, ...] = ("0.1.0", "0.2.0", "0.3.0", "0.3.1", "0.4.0")  # from CNI_COMMAND=VERSION

    @property
    def url(self) -> str:
        return (
            f"https://github.com/containernetworking/plugins/releases/download/{self.tag}/"
            f"cni-plugins-linux-amd64-{self.tag}.tgz"
        )


V086 = Version(
    "v0.8.6",
    "994fbfcdbb2eedcfa87e48d8edb9bb365f4e2747a7e47658482556c12fd9b2f5",
    "3ed19248914b652331c5356ffc048465afd38d8b37f80a11ff1433a8076192e1",
)
V087 = Version(
    "v0.8.7",
    "977824932d5667c7a37aa6a3cbba40100a6873e7bd97e83e8be837e3e7afd0a8",
    "b9ef08b24776baf5db13cf3ea488b79180290510bb255e24c6280dba421dd67b",
)


def portmap_binary(version: Version) -> bytes:
    """Get portmap from the release archive. The archive stays in ~/.cache/ktest/cni-plugins."""
    cache = pathlib.Path.home() / ".cache" / "ktest" / "cni-plugins"
    archive = cache / version.url.rsplit("/", 1)[1]
    if not archive.exists():
        cache.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(version.url, timeout=300) as response:
            partial = archive.with_suffix(".part")
            partial.write_bytes(response.read())
        partial.rename(archive)
    data = archive.read_bytes()
    if hashlib.sha256(data).hexdigest() != version.archive_sha256:
        archive.unlink()
        raise RuntimeError(f"{version.url}: the sha256 is not {version.archive_sha256}")
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        member = tar.extractfile("./portmap")
        binary = member.read() if member else b""
    if hashlib.sha256(binary).hexdigest() != version.portmap_sha256:
        raise RuntimeError(f"{version.url}: the sha256 of portmap is not {version.portmap_sha256}")
    return binary
