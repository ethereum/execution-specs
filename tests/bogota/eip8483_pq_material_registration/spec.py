"""
Reference spec and constants for [EIP-8483: Post-Quantum Material
Registration][8483].

The parameters of the two predeploys, the fixed fee among them, live on the
framework's `ValidatorPQRegistrationRequest` and
`BuilderPQRegistrationRequest`.

[8483]: https://eips.ethereum.org/EIPS/eip-8483
"""

from dataclasses import dataclass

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
    version="9a910673473b5c7b7d64eca01af6a2bb3a453dab",
)


class Spec:
    """Constants from EIP-8483 that the framework's request classes lack."""

    # While the inhibitor slot holds `INHIBITOR`, registrations revert. A
    # system call with calldata stores it, and the next one without clears it.
    INHIBITOR = 2**256 - 1
    # The caller of the system calls. The addresses next to it are ordinary.
    SYSTEM_ADDRESS = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFE
