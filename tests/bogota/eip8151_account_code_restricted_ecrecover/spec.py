"""Defines EIP-8151 specification constants."""

from dataclasses import dataclass

from execution_testing import Address


@dataclass(frozen=True)
class ReferenceSpec:
    """Defines the reference spec version and git path."""

    git_path: str
    version: str


ref_spec_8151 = ReferenceSpec(
    "EIPS/eip-8151.md", "bfcb2927fa556bcf39b460b6144994d5513f6d70"
)


class Spec:
    """
    Parameters from the EIP-8151 specifications.

    The gas is read from the fork.
    """

    ECRECOVER = Address(0x01)
    DELEGATION_MARKER = bytes.fromhex("ef0100")
    DELEGATED_CODE_LENGTH = 23

    # `keccak256(b"EIP-8151 vouch")`, written out as the EIP gives it so
    # that the tests do not derive it the way the spec does.
    VOUCH_PREFIX = bytes.fromhex(
        "0a49df071b52ad385cf3b868cfb9a22dcb15cf05316eb181a1c94a3b7ef68e19"
    )
