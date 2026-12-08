"""
SSZ types of an [EIP-8141](https://eips.ethereum.org/EIPS/eip-8141) frame
transaction, written as the EIP gives them, and its two hashes.

Every type is Merkleized with SHA-256 where the EIP says Keccak-256.
`Frame`, `TransactionPayload`,
`FrameReceipt` and `Receipt` are compatible unions ([EIP-8016](https://eips.ethereum.org/EIPS/eip-8016)),
which the framework's `SSZModel` engine does not model, so the types are
written directly on remerkleable.
"""

from hashlib import sha256

from remerkleable.basic import uint8, uint32, uint64, uint256
from remerkleable.byte_arrays import Bytes32, ByteVector
from remerkleable.complex import Container, List
from remerkleable.progressive import (
    CompatibleUnion,
    ProgressiveByteList,
    ProgressiveContainer,
    ProgressiveList,
)

from execution_testing.base_types import Bytes, Hash

FRAME_TX_TYPE = 0x06
DOMAIN_FRAME_TX = bytes.fromhex("06000008")

BASIC_FRAME = 0x01
IMPLICIT_TARGET_FRAME = 0x02
PROOF_FRAME = 0x03
"""The selectors of the `Frame` options."""

MAX_TOPICS_PER_LOG = 4


class FrameGasAmounts(ProgressiveContainer(active_fields=[1] * 2)):  # type: ignore[misc]
    """Gas amounts, one per gas dimension."""

    execution: uint64
    state: uint64


class ProofClaim(Container):
    """The claim of a proof frame."""

    key: Bytes32
    msg: Bytes32


class BasicFrame(ProgressiveContainer(active_fields=[1] * 6)):  # type: ignore[misc]
    """A frame that names its target."""

    mode: uint8
    flags: uint8
    target: ByteVector[20]
    limits: FrameGasAmounts
    value: uint256
    data: ProgressiveByteList


class ImplicitTargetFrame(
    ProgressiveContainer(active_fields=[1, 1, 0, 1, 1, 1])  # type: ignore[misc]
):
    """A frame without a target, which executes at the sender."""

    mode: uint8
    flags: uint8
    limits: FrameGasAmounts
    value: uint256
    data: ProgressiveByteList


class ProofFrame(ProgressiveContainer(active_fields=[1, 1, 1, 1, 0, 0, 1, 1])):  # type: ignore[misc]
    """A proof frame, whose proof lies in the transaction's proofs."""

    mode: uint8
    flags: uint8
    target: ByteVector[20]
    limits: FrameGasAmounts
    claim: ProofClaim
    proof_length: uint32


class Frame(
    CompatibleUnion(  # type: ignore[misc]
        {
            BASIC_FRAME: BasicFrame,
            IMPLICIT_TARGET_FRAME: ImplicitTargetFrame,
            PROOF_FRAME: ProofFrame,
        }
    )
):
    """One of the frame options."""


class FrameTxFees(ProgressiveContainer(active_fields=[1] * 2)):  # type: ignore[misc]
    """The fee parameters of a frame transaction."""

    max_fee: uint256
    max_priority_fee_per_gas: uint256


class BasicFrameTransactionPayload(
    ProgressiveContainer(active_fields=[1] * 7)  # type: ignore[misc]
):
    """Everything the canonical signature hash covers."""

    chain_id: uint256
    nonce_keys: ProgressiveList[uint256]
    nonce: uint64
    sender: ByteVector[20]
    frames: ProgressiveList[Frame]
    fees: FrameTxFees
    blob_versioned_hashes: ProgressiveList[Bytes32]


class TransactionPayload(
    CompatibleUnion({0x01: BasicFrameTransactionPayload})  # type: ignore[misc]
):
    """One of the payload options."""


class Transaction(Container):
    """A frame transaction: its payload and the proofs of its proof frames."""

    payload: TransactionPayload
    proofs: ProgressiveList[ProgressiveByteList]


class Log(Container):
    """A log of a frame receipt."""

    address: ByteVector[20]
    topics: List[Bytes32, MAX_TOPICS_PER_LOG]
    data: ProgressiveByteList


class BasicFrameReceipt(ProgressiveContainer(active_fields=[1] * 3)):  # type: ignore[misc]
    """The outcome of one frame."""

    status: uint8
    gas_used: FrameGasAmounts
    logs: ProgressiveList[Log]


class FrameReceipt(CompatibleUnion({0x01: BasicFrameReceipt})):  # type: ignore[misc]
    """One of the frame receipt options."""


class FrameTransactionReceipt(ProgressiveContainer(active_fields=[1] * 3)):  # type: ignore[misc]
    """The receipt of a frame transaction."""

    cumulative_gas_used: uint64
    payer: ByteVector[20]
    frame_receipts: ProgressiveList[FrameReceipt]


class Receipt(CompatibleUnion({0x01: FrameTransactionReceipt})):  # type: ignore[misc]
    """One of the receipt options."""


class SigningData(Container):
    """The signing data of EIP-6493: an object's root bound to a domain."""

    object_root: Bytes32
    domain: Bytes32


def signature_hash(tx: Transaction) -> Hash:
    """
    Return the canonical signature hash: the SHA-256 signing hash of
    EIP-6493 over the payload, in the frame transaction domain.
    """
    signing_data = SigningData(
        object_root=tx.payload.hash_tree_root(),
        domain=DOMAIN_FRAME_TX + bytes(28),
    )
    return Hash(sha256(signing_data.encode_bytes()).digest())


def transaction_hash(tx: Transaction) -> Hash:
    """
    Return the transaction hash: the Keccak-256 hash of the transaction
    type followed by the transaction's root.
    """
    return Bytes(bytes([FRAME_TX_TYPE]) + tx.hash_tree_root()).keccak256()
