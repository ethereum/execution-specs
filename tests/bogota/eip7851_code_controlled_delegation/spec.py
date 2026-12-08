"""Defines the EIP-7851 reference specification."""

from dataclasses import dataclass


@dataclass(frozen=True)
class ReferenceSpec:
    """Defines the reference spec version and git path."""

    git_path: str
    version: str


ref_spec_7851 = ReferenceSpec(
    "EIPS/eip-7851.md", "51325b10abbaeec54e6e3516cab8a119419b7ca5"
)
