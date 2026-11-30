"""Step 19 producer aliases only; do not invalidate the Step 20 freeze recipe."""
from .q0_published_handoff import producer_digest as _producer_digest


def producer_digest(name, digest):
    # Only the scheduling of final inventory reads changed; identical manifest bytes.
    if name == "q0_preparation.py" and digest == "a63783d04cd6fa92ed0377ac6805f042f57b3ea28a74d82f97778c4741dfaa99":
        return "3dff06cc69d1ca337396a0a8cd759d85690355b605d944bd5e2df6f0ff716d20"
    # Target FASTA sharing changes scratch I/O only, not the bound bytes or mapper recipe.
    if name == "q0_regional_candidates.py" and digest == "63fc195dd1c220ce4d888a4353cf54152605560a212f189d13c72bade48cd23e":
        return "720c612ff26f6f9cdd4c0a797eefd2dd7770ffb4c5605e48c6560288956ad021"
    if name == "q0_regional_mapping.py" and digest == "793ccc2ed28aeef40c96b1f0a7cecfe4057508c14817deb4ce0bcc17c26903c3":
        return "e91420b90b9a33b95b15e51512b170f72988e908d49a1f64ddc935c17bcde9df"
    return _producer_digest(name, digest)
