#!/usr/bin/env python3
"""orq entry shim: the implementation lives in orq_impl/ (cli.main)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from orq_impl.cli import main

if __name__ == "__main__":
    sys.exit(main())
