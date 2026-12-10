"""The directories of ktest: the checkout, or the files of an installed package."""

import os


def sdk_path() -> str:
    """The directory the ktest package is in (sdk/python in a checkout): scenarios import it from there."""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def ktest_home() -> str:
    """The ktest checkout this engine is in (empty if it was installed some other way)."""
    here = os.path.dirname(os.path.dirname(sdk_path()))
    return here if os.path.exists(os.path.join(here, "pyproject.toml")) else ""


def bundle_path() -> str:
    """The files that the wheel adds to an installed package: cmd/, scenarios/ and the agents."""
    return os.path.join(sdk_path(), "ktest", "_bundle")


def shipped(name: str) -> str:
    """A directory of ktest (cmd, scenarios): in the checkout, or the copy in an installed package."""
    home = ktest_home()
    return os.path.join(home or bundle_path(), name)
