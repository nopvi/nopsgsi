#!/usr/bin/env python3
"""Run nopsgsi in URL mode."""

from __future__ import annotations

import argparse

import nopsgsi


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="urltogsi", description="Download a URL and build a GSI")
    parser.add_argument("url", help="firmware or GSI URL")
    parser.add_argument("options", nargs=argparse.REMAINDER, help="options passed to nopsgsi")
    args = parser.parse_args(argv)
    return nopsgsi.main(["--url", args.url, *args.options])


if __name__ == "__main__":
    raise SystemExit(main())
