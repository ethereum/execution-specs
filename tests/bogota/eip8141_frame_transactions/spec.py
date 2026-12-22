"""Defines EIP-8141 specification constants and types."""

from dataclasses import dataclass

from execution_testing import (
    LEANSPHINCS_VERIFIER,
    SECP256K1_VERIFIER,
    Address,
    FrameFlag,
    FrameMode,
    FrameStatus,
    TransactionType,
)
from execution_testing.forks.forks.eips.bogota.eip_8141 import (
    ENTRY_POINT_ADDRESS,
    EXPIRY_VERIFIER_ADDRESS,
)


@dataclass(frozen=True)
class ReferenceSpec:
    """Defines the reference spec version and git path."""

    git_path: str
    version: str


ref_spec_8141 = ReferenceSpec(
    "EIPS/eip-8141.md", "ae109e3840b60bd184e7386d4646a82d859287dc"
)


@dataclass(frozen=True)
class Spec:
    """
    Parameters from the EIP-8141 specification as defined at
    https://eips.ethereum.org/EIPS/eip-8141.
    """

    FRAME_TX_TYPE = TransactionType.FRAME
    ENTRY_POINT = Address(ENTRY_POINT_ADDRESS)
    EXPIRY_VERIFIER = Address(EXPIRY_VERIFIER_ADDRESS)
    EXPIRY_DATA_LENGTH = 8
    MAX_FRAMES = 64

    # Frame modes, flags and receipt statuses are the framework's enums,
    # named here as the EIP names them.
    MODE_DEFAULT = FrameMode.DEFAULT
    MODE_VERIFY = FrameMode.VERIFY
    MODE_SENDER = FrameMode.SENDER
    MODE_PROOF = FrameMode.PROOF
    # The mode just past the highest defined one.
    UNDEFINED_MODE = max(FrameMode) + 1

    APPROVE_NONE = FrameFlag(0)
    APPROVE_PAYMENT = FrameFlag.APPROVE_PAYMENT
    APPROVE_EXECUTION = FrameFlag.APPROVE_EXECUTION
    APPROVE_EXECUTION_AND_PAYMENT = (
        FrameFlag.APPROVE_EXECUTION | FrameFlag.APPROVE_PAYMENT
    )
    ATOMIC_BATCH_FLAG = FrameFlag.ATOMIC_BATCH
    # Flag bit 3, the lowest reserved bit: no frame of any mode may set
    # it. It is no `FrameFlag` member, since it has no meaning.
    RESERVED_FLAG = 0x08
    # Flag bit 6 marks a proof frame elided in a signature hash preimage.
    # Valid with no mode, so no frame of a transaction may set it.
    ELIDED_FLAG = FrameFlag.ELIDED

    # Protocol verifiers, at the EIP's provisional devnet addresses,
    # and their fixed costs.
    SECP256K1_VERIFIER = SECP256K1_VERIFIER
    LEANSPHINCS_VERIFIER = LEANSPHINCS_VERIFIER
    SECP256K1_VERIFIER_GAS = 3_000
    LEANSPHINCS_VERIFIER_GAS = 23_500
    # The address of the P-256 protocol verifier the EIP removed: an
    # ordinary address again.
    REMOVED_P256_VERIFIER = Address(0x81A2)
    LEANSPHINCS_PUBLIC_KEY_LENGTH = 40
    LEANSPHINCS_MESSAGE_LENGTH = 40
    LEANSPHINCS_SIGNATURE_LENGTH = 6_772
    # A claim is `k || m || key || msg`, with both lengths from 32 to 64
    # bytes; a zero `msg` of 32 or 40 bytes stands for the signature hash
    # of that length.
    CLAIM_LENGTHS_SIZE = 2
    MIN_CLAIM_FIELD_LENGTH = 32
    MAX_CLAIM_FIELD_LENGTH = 64
    MIN_CLAIM_LENGTH = 66
    MAX_CLAIM_LENGTH = 130
    WIDE_SIG_HASH_LENGTH = 40

    STATUS_FAILURE = FrameStatus.FAILURE
    STATUS_SUCCESS = FrameStatus.SUCCESS
    STATUS_SKIPPED = FrameStatus.SKIPPED

    # TXPARAM selectors
    TXPARAM_TYPE = 0x00
    TXPARAM_NONCE = 0x01
    TXPARAM_SENDER = 0x02
    TXPARAM_MAX_PRIORITY_FEE_PER_GAS = 0x03
    TXPARAM_MAX_FEE = 0x04
    TXPARAM_BLOB_COUNT = 0x07
    TXPARAM_FRAME_COUNT = 0x09
    TXPARAM_CURRENT_FRAME_INDEX = 0x0A
    TXPARAM_STATE_GAS_LEFT = 0x0B

    # Default code
    SET_DELEGATE_SELECTOR = b"\x00"
    """The byte leading the data of the set-delegate operation."""
    VOUCH_SELECTOR = b"\x02"
    """The byte leading the data of the vouch operation."""
    DEFAULT_ACCOUNT = Address(0x8141)
    """The address an account delegates to, to run the default code."""
    KEYSTORE = Address(0x8142)
    """
    The contract whose storage holds the keys of accounts. The EIP does not
    assign its address yet, so this one is a placeholder.
    """
    ERC1271_SELECTOR = bytes.fromhex("1626ba7e")
    """The selector of `isValidSignature`, and its answer if valid."""
    ERC1271_INVALID = b"\xff" * 4
    """The answer of `isValidSignature` for a signature that is not valid."""

    # FRAMEPARAM selectors
    FRAMEPARAM_RESOLVED_TARGET = 0x00
    FRAMEPARAM_EXECUTION_GAS_LIMIT = 0x01
    FRAMEPARAM_MODE = 0x02
    FRAMEPARAM_FLAGS = 0x03
    FRAMEPARAM_DATA_LENGTH = 0x04
    FRAMEPARAM_STATUS = 0x05
    FRAMEPARAM_ALLOWED_SCOPE = 0x06
    FRAMEPARAM_ATOMIC_BATCH = 0x07
    FRAMEPARAM_VALUE = 0x08
    FRAMEPARAM_STATE_GAS_LIMIT = 0x09
    FRAMEPARAM_EXECUTION_GAS_USED = 0x0A
    FRAMEPARAM_STATE_GAS_USED = 0x0B

    # Public mempool
    MAX_VERIFY_GAS = 100_000
