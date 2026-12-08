"""
Reference spec for [EIP-8483: Post-Quantum Material Registration][8483].

The parameters of the two predeploys, the fixed fee before the fork among
them, live on the framework's `PQValidatorRegistrationRequest` and
`PQBuilderRegistrationRequest`.

[8483]: https://eips.ethereum.org/EIPS/eip-8483
"""

from dataclasses import dataclass

from execution_testing import PROOFS_OF_POSSESSION

__all__ = [
    "PROOFS_OF_POSSESSION",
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
