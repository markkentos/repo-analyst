"""Emit the contract used by the TypeScript client without a running database."""

import argparse
import json
from pathlib import Path

from repomind.api.app import create_app


def document() -> str:
    return json.dumps(create_app().openapi(), ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check", action="store_true", help="fail if the published contract differs"
    )
    parser.add_argument("--output", type=Path, default=Path("docs/openapi.json"))
    args = parser.parse_args()
    rendered = document()
    if args.check:
        if not args.output.is_file() or args.output.read_text(encoding="utf-8") != rendered:
            parser.error("Stale API contract. Run python -m repomind.api.spec")
        return
    args.output.parent.mkdir(exist_ok=True, parents=True)
    args.output.write_text(rendered, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
