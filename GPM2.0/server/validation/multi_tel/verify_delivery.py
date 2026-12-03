#!/usr/bin/env python3
"""Verify all member hashes and reconstruct all telomere genomes without the workspace."""

import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from telomere_delivery import verify

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    manifest = verify(parser.parse_args().bundle)
    print("verified variants:", ", ".join(manifest["variants"]) or "(none)")
