"""
Reference spec for [EIP-8483: Post-Quantum Material Registration][8483].

The parameters of the two predeploys, the fixed fee before the fork among
them, live on the framework's `ValidatorPQRegistrationRequest` and
`BuilderPQRegistrationRequest`.

[8483]: https://eips.ethereum.org/EIPS/eip-8483
"""

from dataclasses import dataclass

__all__ = [
    "ref_spec_8483",
]


@dataclass(frozen=True)
class ReferenceSpec:
    """Reference specification."""

    git_path: str
    version: str


ref_spec_8483 = ReferenceSpec(
    git_path="EIPS/eip-8483.md",
    version="f28a35ef8e9ba81d7c70cf918e4cc56d64b1e25a",
)
