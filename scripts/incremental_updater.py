"""Compatibility entry point for python cli.py update-file."""
from pathlib import Path
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cli import main as run_cli


def main():
    return run_cli(["update-file", *sys.argv[1:]])


if __name__ == "__main__":
    main()
