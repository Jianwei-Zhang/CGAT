"""Entry points for user-backbone units in the persisted Server plan."""

import sys
from pathlib import Path

if __name__ == "__main__":
    root = Path(sys.argv[1]).resolve()
    if sys.argv[2] == "freeze":
        from user_backbone_prepare import prepare

        prepare(root)
    elif sys.argv[2] == "baseline":
        from backbone_baseline import direct

        direct(root)
    elif sys.argv[2] == "compare":
        from backbone_comparison import measure

        measure(root)
    else:
        raise ValueError("Unknown backbone operation")
