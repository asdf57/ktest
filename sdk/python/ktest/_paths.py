"""The directories of ktest: the checkout, or the files of an installed package."""

import os


def sdk_path() -> str:
    """The directory that contains the ktest package (sdk/python in a checkout). Tests import ktest from there."""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def ktest_home() -> str:
    """The ktest checkout that contains this engine. Empty if ktest is not a checkout."""
    here = os.path.dirname(os.path.dirname(sdk_path()))
    return here if os.path.exists(os.path.join(here, "pyproject.toml")) else ""


def bundle_path() -> str:
    """The files that the wheel adds to an installed package: cmd/, scenarios/ and the agents."""
    return os.path.join(sdk_path(), "ktest", "_bundle")


def shipped(name: str) -> str:
    """A directory of ktest (cmd, scenarios): in the checkout, or the copy in an installed package."""
    home = ktest_home()
    return os.path.join(home or bundle_path(), name)
