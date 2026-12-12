"""Minimal stdio entrypoint for the Thief: The Dark Project Remastered AMM plugin."""

import sys


def main() -> int:
    print(
        "Thief: The Dark Project Remastered Handler is a passive plugin providing "
        "a Python game handler via games/thief_remastered.py."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
