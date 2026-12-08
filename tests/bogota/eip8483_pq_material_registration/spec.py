"""
Reference spec and constants for
[EIP-8483: Post-Quantum Material Registration][8483].

[8483]: https://eips.ethereum.org/EIPS/eip-8483
"""

from dataclasses import dataclass

from execution_testing import (
    PROOFS_OF_POSSESSION,
    ProofOfPossession,
)

__all__ = [
    "PROOFS_OF_POSSESSION",
    "ProofOfPossession",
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
    version="fbb54198739f86f680d5b06141924b4c45423828",
)


class Spec:
    """
    Constants and parameters from EIP-8483 and its contracts in sys-asm.

    The request queue parameters live on the framework's
    `PQValidatorRegistrationRequest` and `PQBuilderRegistrationRequest`.
    """

    # The excess slot holds one of these two values when it isn't an excess.
    # While it holds `EXCESS_INHIBITOR`, requests revert. While it holds
    # `EXCESS_PRE_FORK`, which the constructor stores, requests pay the fixed
    # `PRE_FORK_FEE`. The next system call replaces either with a zero
    # excess.
    EXCESS_INHIBITOR = 2**256 - 1
    EXCESS_PRE_FORK = 2**256 - 2
    PRE_FORK_FEE = 500_000_000_000_000
