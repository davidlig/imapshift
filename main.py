"""Root CLI entrypoint allowing `python main.py <command>` invocations."""

from __future__ import annotations

import sys

from imapshift.cli import main

if __name__ == "__main__":
    sys.exit(main())
