"""Reference spec for [EIP-8298: SETCODEFROM Code Reuse Instruction](https://eips.ethereum.org/EIPS/eip-8298)."""

from dataclasses import dataclass


@dataclass(frozen=True)
class ReferenceSpec:
    """Reference specification."""

    git_path: str
    version: str


ref_spec_8298 = ReferenceSpec(
    git_path="EIPS/eip-8298.md",
    version="4614b6e9d8e3e1082717c4f07971e7f1b6385cb8",
)
