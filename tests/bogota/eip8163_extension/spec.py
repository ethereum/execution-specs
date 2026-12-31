"""Reference spec for [EIP-8163: Reserve EXTENSION (0xae) opcode](https://eips.ethereum.org/EIPS/eip-8163)."""

from dataclasses import dataclass


@dataclass(frozen=True)
class ReferenceSpec:
    """Reference specification."""

    git_path: str
    version: str


ref_spec_8163 = ReferenceSpec(
    git_path="EIPS/eip-8163.md",
    version="e2aa6f1a4b2c80400d1ff5d638882489cee635f3",
)
