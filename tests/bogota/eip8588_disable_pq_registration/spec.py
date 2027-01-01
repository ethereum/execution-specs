"""
Reference spec and constants for [EIP-8588: Disable Post-Quantum Material
Registration][8588].

[8588]: https://eips.ethereum.org/EIPS/eip-8588
"""

from dataclasses import dataclass

__all__ = [
    "Spec",
    "ref_spec_8588",
]


@dataclass(frozen=True)
class ReferenceSpec:
    """Reference specification."""

    git_path: str
    version: str


ref_spec_8588 = ReferenceSpec(
    git_path="EIPS/eip-8588.md",
    version="da04e3ca15772953722e5548ae49e3be6c432688",
)


class Spec:
    """Constants from EIP-8588."""

    # The EIP has not set a value yet. This is the placeholder of the
    # execution spec, far from the timestamps of other tests.
    PQ_REGISTRATION_DISABLE_TIMESTAMP = 2**63
    DISABLE_CALLDATA = b"\x01"
