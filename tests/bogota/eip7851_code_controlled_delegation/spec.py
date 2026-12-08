"""Defines EIP-7851 specification constants."""

from dataclasses import dataclass


@dataclass(frozen=True)
class ReferenceSpec:
    """Defines the reference spec version and git path."""

    git_path: str
    version: str


ref_spec_7851 = ReferenceSpec(
    "EIPS/eip-7851.md", "51325b10abbaeec54e6e3516cab8a119419b7ca5"
)


@dataclass(frozen=True)
class Spec:
    """Parameters from the EIP-7851 specification."""

    ECDSA_ENABLED = b"\xef\x01\x00"
    """The EIP-7702 delegation marker."""
    ECDSA_DISABLED = b"\xef\x01\x01"
    """The marker of a delegation whose ECDSA key is disabled."""
    SET_DELEGATE_SELECTOR = bytes.fromhex("ca5eb5e1")
    """The selector of `setDelegate(address)` in the EIP-8141 default code."""
