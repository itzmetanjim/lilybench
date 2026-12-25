"""Starts the Slack bot, the same as ``lilybench bot``."""

import sys

from lilybench.cli import main

if __name__ == "__main__":
    sys.exit(main(["bot", *sys.argv[1:]]))
