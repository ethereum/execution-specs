"""Reference spec for [EIP-8360](https://eips.ethereum.org/EIPS/eip-8360)."""

from dataclasses import dataclass


@dataclass(frozen=True)
class ReferenceSpec:
    """Reference specification."""

    git_path: str
    version: str


# Tracked against the live EIP-8360 text (ethereum/EIPs#12370 merged).
ref_spec_8360 = ReferenceSpec(
    git_path="EIPS/eip-8360.md",
    version="8360-tcreate-current",
)
