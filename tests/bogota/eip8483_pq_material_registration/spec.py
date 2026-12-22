"""
Reference spec and constants for [EIP-8483: Post-Quantum Material
Registration][8483].

The parameters of the two predeploys live on the framework's
`ValidatorPQRegistrationRequest` and `BuilderPQRegistrationRequest`.

[8483]: https://eips.ethereum.org/EIPS/eip-8483
"""

from dataclasses import dataclass

from execution_testing import LEANXMSS_VERIFIER_PREDEPLOY_ADDRESS, Address

__all__ = [
    "Spec",
    "ref_spec_8483",
]


@dataclass(frozen=True)
class ReferenceSpec:
    """Reference specification."""

    git_path: str
    version: str


ref_spec_8483 = ReferenceSpec(
    git_path="EIPS/eip-8483.md",
    version="aedf25ab54d39ff0f56585c439bc41af2349b4ec",
)


class Spec:
    """Constants from EIP-8483 that the framework's request classes lack."""

    # While the inhibitor slot holds `INHIBITOR`, registrations revert. A
    # system call with non-empty calldata stores it without dequeuing, and
    # the next empty system call clears it and resumes dequeuing.
    INHIBITOR = 2**256 - 1
    # Standalone leanXMSS verifier called via STATICCALL by both queues.
    LEANXMSS_VERIFIER = Address(
        LEANXMSS_VERIFIER_PREDEPLOY_ADDRESS,
        label="LEANXMSS_VERIFIER_PREDEPLOY_ADDRESS",
    )
    # The caller of the system calls. The addresses next to it are ordinary.
    SYSTEM_ADDRESS = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFE
