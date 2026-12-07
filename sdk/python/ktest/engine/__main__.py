"""python -m ktest.engine: the ktest command line."""

import sys

from .cli import main

sys.exit(main(sys.argv[1:]))
