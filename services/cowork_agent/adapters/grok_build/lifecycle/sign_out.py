"""XO sign-out removes only the grants this adapter installed."""

import sys

from utils.commands import run_sync
from .. import grants


def main(binary):
    path = grants.config({})
    try:
        with grants.removing_on_success(path):
            if not run_sync([binary, "logout"], timeout=30, log_output=False).ok:
                raise SystemExit("Grok logout failed. XO grants were kept.")
    except (OSError, ValueError) as exc:
        raise SystemExit(f"Could not remove XO grants safely. Check {path}.") from exc


if __name__ == "__main__":
    main(sys.argv[1])
