"""
Pull the flannel binary from the flannel CNI plugin image and compare it to the version that should be installed
"""

import os
import shlex
import tempfile

from ktest_api.registry import Image
from ktest import Test, param, scenario

FLANNEL_VERSION = "CNI Plugin flannel version v1.9.1 (linux/amd64) commit b380f201"

PARAMS = {
    "image": param(str, "ghcr.io/flannel-io/flannel-cni-plugin:v1.9.1-flannel3", doc="the image"),
    "path": param(str, "/flannel", doc="the path of the binary in the image"),
    "expected": param(str, FLANNEL_VERSION, doc="the first line of the output of the binary"),
}


@scenario(params=PARAMS, parallel=True)
def image_version(t: Test, image: str, path: str, expected: str) -> None:
    img = Image(image)
    with tempfile.TemporaryDirectory() as d:
        binary = os.path.join(d, os.path.basename(path))

        with t.step(f"get {path} from {image}"):
            t.log(f"{image} ({img.platform}): {img.digest}")
            img.extract(path, binary)  # raises RegistryError if the image does not have the file

        with t.step(f"run {path} and read its version"):
            res = t.shell(shlex.quote(binary), timeout=30, check=False)
            output = (res.stdout + res.stderr).strip()
            version = output.splitlines()[0] if output else ""
            t.log(f"version: {version}")
            t.check("the binary shows the correct version", version == expected, evidence=res)
            t.artifact("version.txt", output)
