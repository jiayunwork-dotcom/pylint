"""Shared application reviewed under every deployment context."""

import depmod

from shared import util


def main() -> int:
    """Print a greeting and the value provided by the deployment dependency."""
    print(util.greeting("context-matrix"))
    print(depmod.VALUE)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
