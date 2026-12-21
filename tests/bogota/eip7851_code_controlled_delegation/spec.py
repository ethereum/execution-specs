"""Defines the EIP-7851 reference specification."""

from dataclasses import dataclass


@dataclass(frozen=True)
class ReferenceSpec:
    """Defines the reference spec version and git path."""

    git_path: str
    version: str


ref_spec_7851 = ReferenceSpec(
    "EIPS/eip-7851.md", "e267720a388ec68bc79d3fbde9f8b187cdc078a2"
)
