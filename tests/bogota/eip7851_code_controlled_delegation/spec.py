"""Defines the EIP-7851 reference specification."""

from dataclasses import dataclass


@dataclass(frozen=True)
class ReferenceSpec:
    """Defines the reference spec version and git path."""

    git_path: str
    version: str


ref_spec_7851 = ReferenceSpec(
    "EIPS/eip-7851.md", "b0372fbc75d3335d4e1c53c4b74ce4e73cf64e6c"
)
