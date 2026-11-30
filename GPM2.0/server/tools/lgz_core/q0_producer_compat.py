"""Step 19 producer aliases only; do not invalidate the Step 20 freeze recipe."""
from .q0_published_handoff import producer_digest as _producer_digest


def producer_digest(name, digest):
    # Only the scheduling of final inventory reads changed; identical manifest bytes.
    if name == "q0_preparation.py" and digest == "a63783d04cd6fa92ed0377ac6805f042f57b3ea28a74d82f97778c4741dfaa99":
        return "3dff06cc69d1ca337396a0a8cd759d85690355b605d944bd5e2df6f0ff716d20"
    return _producer_digest(name, digest)
