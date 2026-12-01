"""Defines EIP-8288 specification constants and types."""

from dataclasses import dataclass


@dataclass(frozen=True)
class ReferenceSpec:
    """Defines the reference spec version and git path."""

    git_path: str
    version: str


ref_spec_8288 = ReferenceSpec(
    "EIPS/eip-8288.md", "be8bee9222d645cc97dac8dba87818787e52fc43"
)


@dataclass(frozen=True)
class Spec:
    """
    Parameters from the EIP-8288 specification as defined at
    https://eips.ethereum.org/EIPS/eip-8288.
    """

    LEANSPHINCS_SCHEME = 0x10

    MAX_DEPENDENCY_PROOF_BYTES = 1048576

    EMPTY_HASH = bytes.fromhex(
        "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470"
    )
    """`keccak256(b"")`, both commitments of a block stripping nothing."""
