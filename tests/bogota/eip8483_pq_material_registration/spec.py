"""
Reference spec and constants for [EIP-8483: Post-Quantum Material
Registration][8483].

The parameters of the two predeploys, the fixed fee among them, live on the
framework's `ValidatorPQRegistrationRequest` and
`BuilderPQRegistrationRequest`.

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


# Historical EIP baseline; this devnet-1 branch targets sys-asm#62 (31048c87)
# and ethereum/lean-xmss (58a2b864) until the EIP converges on the standalone
# verifier and 80/40-byte PQ data layout.
ref_spec_8483 = ReferenceSpec(
    git_path="EIPS/eip-8483.md",
    version="9a910673473b5c7b7d64eca01af6a2bb3a453dab",
)


class Spec:
    """Constants from EIP-8483 that the framework's request classes lack."""

    # While the inhibitor slot holds `INHIBITOR`, registrations revert. A
    # system call with calldata stores it, and the next one without clears it.
    INHIBITOR = 2**256 - 1
    # Standalone leanXMSS verifier called via STATICCALL by both queues.
    LEANXMSS_VERIFIER = Address(
        LEANXMSS_VERIFIER_PREDEPLOY_ADDRESS,
        label="LEANXMSS_VERIFIER_PREDEPLOY_ADDRESS",
    )
    # The caller of the system calls. The addresses next to it are ordinary.
    SYSTEM_ADDRESS = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFE
