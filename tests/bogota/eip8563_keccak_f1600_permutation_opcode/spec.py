"""Defines EIP-8563 specification constants."""

from dataclasses import dataclass


@dataclass(frozen=True)
class ReferenceSpec:
    """Defines the reference spec version and git path."""

    git_path: str
    version: str


ref_spec_8563 = ReferenceSpec(
    "EIPS/eip-8563.md", "d430d06227f2f44f0a3f311a067bdbb8da232697"
)


class Spec:
    """Parameters from the EIP-8563 specification."""

    KECCAKF1600_OPCODE = 0x21

    # Written out as the EIP gives it, so that the gas tests do not read
    # the number they check from the fork.
    KECCAKF1600_GAS = 60

    STATE_SIZE = 200
