"""
Frame transactions, the transaction type introduced in [EIP-8141].

A frame transaction expresses validity conditions, gas payment, and
execution as an explicit list of [`Frame`]s, each a unit of execution
with its own mode, target, and gas limit. Signatures and other proofs
are carried by leading [`PROOF`][p] frames, each proving a claim with a
verifier before any other frame executes.

[EIP-8141]: https://eips.ethereum.org/EIPS/eip-8141
[`Frame`]: ref:ethereum.forks.bogota.transactions.frame_transaction.Frame
[p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
"""  # noqa: E501

from dataclasses import dataclass
from enum import STRICT
from typing import TYPE_CHECKING, Final, Tuple, final

from ethereum_types.bytes import Bytes, Bytes4, Bytes32
from ethereum_types.enum import UintEnum, UintFlag
from ethereum_types.frozen import slotted_freezable
from ethereum_types.numeric import U32, U64, U256, Uint, ulen

from ethereum.crypto.hash import Hash32, Hash40
from ethereum.exceptions import NonceOverflowError
from ethereum.state import Address
from ethereum.utils import ssz
from ethereum.utils.byte import left_pad_zero_bytes

from ..exceptions import (
    BlobCountExceededError,
    FeeOverflowError,
    FrameCountError,
    InvalidBlobVersionedHashError,
    InvalidFrameError,
    TransactionGasLimitExceededError,
)
from ..fork_types import ExecutionGas, VersionedHash

if TYPE_CHECKING:
    from . import IntrinsicGasCost

MAX_FRAMES_PER_TX: Final[Uint] = Uint(64)
"""
Maximum number of [`Frame`]s allowed per [`FrameTransaction`][ftx].

[`Frame`]: ref:ethereum.forks.bogota.transactions.frame_transaction.Frame
[ftx]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameTransaction
"""  # noqa: E501

EXPIRY_VERIFIER: Final[Address] = Address(
    bytes.fromhex("81413f0cf12e9b6a49b1d0439e081c577d57ffff")
)
"""
Address of the expiry verifier contract.

The verifier is an ordinary contract, deployed by the pre-signed creation
transaction that [EIP-8141] publishes, from a synthetic sender whose only
transaction it is. The protocol does not install it. The EIP gives its
canonical runtime code, which reverts unless called with exactly
[`EXPIRY_DATA_LENGTH`][edl] bytes of calldata.

A [`VERIFY`][v] frame targeting this address is an _expiry verifier frame_:
its data holds an unsigned big-endian expiry timestamp, and the frame
reverts unless the block timestamp is at or before that expiry. Such frames
are subject to additional validity constraints, checked in
[`validate_frame_transaction`][vft].

[EIP-8141]: https://eips.ethereum.org/EIPS/eip-8141
[edl]: ref:ethereum.forks.bogota.transactions.frame_transaction.EXPIRY_DATA_LENGTH
[v]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.VERIFY
[vft]: ref:ethereum.forks.bogota.transactions.frame_transaction.validate_frame_transaction
"""  # noqa: E501

EXPIRY_DATA_LENGTH: Final[int] = 8
"""
Exact length, in bytes, of an expiry verifier frame's data: an unsigned
big-endian expiry timestamp.
"""

MIN_CLAIM_FIELD_LENGTH: Final[int] = 32
"""
Minimum length, in bytes, of the `key` and of the `msg` of a claim (see
[`claim_length`][cl]).

[cl]: ref:ethereum.forks.bogota.transactions.frame_transaction.claim_length
"""  # noqa: E501

MAX_CLAIM_FIELD_LENGTH: Final[int] = 64
"""
Maximum length, in bytes, of the `key` and of the `msg` of a claim (see
[`claim_length`][cl]).

[cl]: ref:ethereum.forks.bogota.transactions.frame_transaction.claim_length
"""  # noqa: E501

FRAME_FIXED_LENGTH: Final[Uint] = Uint(1 + 1 + 20 + 8 + 8 + 32)
"""
Number of bytes the calldata floor counts for the fields of a [`Frame`]
other than its data: the widths of its mode, flags, target, execution and
state gas budgets, and value.

A width is the most a field can hold, so the count does not depend on how a
transaction is encoded.

[`Frame`]: ref:ethereum.forks.bogota.transactions.frame_transaction.Frame
"""  # noqa: E501

CLAIM_LENGTHS_SIZE: Final[int] = 2
"""
Number of bytes leading a claim that encode the lengths of its `key` and
its `msg`, one byte each (see [`claim_length`][cl]).

[cl]: ref:ethereum.forks.bogota.transactions.frame_transaction.claim_length
"""  # noqa: E501

SIGNATURE_HASH_LENGTHS: Final[Tuple[int, ...]] = (
    Hash32.LENGTH,
    Hash40.LENGTH,
)
"""
Lengths, in bytes, of the signature hashes: the canonical signature hash
and the [40-byte signature hash][sh] it is the start of. A claim's `msg`
of one of these lengths, all zero, stands for the signature hash of that
length (see [`resolve_claim`][rc]).

[sh]: ref:ethereum.forks.bogota.transactions.frame_transaction.compute_frame_signature_hash_40
[rc]: ref:ethereum.forks.bogota.transactions.frame_transaction.resolve_claim
"""  # noqa: E501


@final
class FrameMode(UintEnum, boundary=STRICT):
    """
    Indicates the purpose of a [`Frame`].

    The members below are the only valid modes. The strict boundary rejects
    any other value as the enum is constructed — notably while decoding a
    transaction — so a frame with an undefined mode never decodes and no
    separate validity check is required. An EIP that extends frame
    transactions with a new mode adds a member here; it does not change how
    the existing members are checked.

    [`Frame`]: ref:ethereum.forks.bogota.transactions.frame_transaction.Frame
    """  # noqa: E501

    DEFAULT = Uint(0)
    """
    Execute frame as [`FRAME_ENTRY_POINT`][fep].

    [fep]: ref:ethereum.forks.bogota.vm.FRAME_ENTRY_POINT
    """

    VERIFY = Uint(1)
    """
    Identify frame as transaction validation.
    """

    SENDER = Uint(2)
    """
    Execute frame as [`sender`][s].

    [s]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameTransaction.sender
    """  # noqa: E501

    PROOF = Uint(3)
    """
    Prove a claim with the verifier at the frame's target.

    The frame's data holds the claim, `k || m || key || msg`, followed by
    the proof.
    A protocol verifier is evaluated natively and a contract verifier is
    called in the pure context; the transaction is invalid unless the
    claim holds. Proof frames lead the frame list.
    """


@final
class FrameFlag(UintFlag, boundary=STRICT):
    """
    Frame or mode features.

    Each member represents a single bit. The strict boundary rejects values
    with any other bit set as the flag is constructed — notably while
    decoding a transaction — so a frame carrying a reserved flag bit never
    decodes. Which of the defined bits a frame may set depends on its mode,
    and is checked in [`validate_frame_transaction`][vft].

    [vft]: ref:ethereum.forks.bogota.transactions.frame_transaction.validate_frame_transaction
    """  # noqa: E501

    APPROVE_PAYMENT = Uint(1)
    """
    [`Frame`] has permission to approve payment.

    [`Frame`]: ref:ethereum.forks.bogota.transactions.frame_transaction.Frame
    """  # noqa: E501

    APPROVE_EXECUTION = Uint(2)
    """
    [`Frame`] has permission to approve execution.

    [`Frame`]: ref:ethereum.forks.bogota.transactions.frame_transaction.Frame
    """  # noqa: E501

    ATOMIC_BATCH = Uint(4)
    """
    [`Frame`] belongs to an atomic batch.

    All frames within an atomic batch either all succeed or are all reverted.

    [`Frame`]: ref:ethereum.forks.bogota.transactions.frame_transaction.Frame
    """  # noqa: E501


APPROVE_SCOPE_MASK: Final[FrameFlag] = (
    FrameFlag.APPROVE_PAYMENT | FrameFlag.APPROVE_EXECUTION
)
"""
The flag bits holding a frame's allowed approval scope.
"""

DOMAIN_FRAME_TX: Final[Bytes4] = Bytes4(bytes.fromhex("06000008"))
"""
Domain type of the [signature hash][sh], which keeps a signature over a
frame transaction apart from one over any other SSZ object.

[sh]: ref:ethereum.forks.bogota.transactions.frame_transaction.compute_frame_signature_hash_40
"""  # noqa: E501


@final
class FrameStatus(UintEnum):
    """
    Outcome of a completed frame, as reported in the frame
    transaction's receipt and exposed by the `FRAMEPARAM` opcode.

    Statuses exist only for completed frames — reading the status of
    the current or a future frame is an exceptional halt — so there is
    no pending member. A frame that executed inside a later-unrolled
    atomic batch keeps its execution status; `SKIPPED` marks only
    frames that never ran.
    """

    FAILURE = Uint(0)
    """
    The frame executed and reverted or exceptionally halted.
    """

    SUCCESS = Uint(1)
    """
    The frame executed and completed successfully.
    """

    SKIPPED = Uint(2)
    """
    The frame never executed because an earlier frame of its atomic
    batch failed.
    """


@final
@slotted_freezable
@dataclass
class GasLimits:
    """
    The gas budgets of a [`Frame`], one per gas dimension.

    The two budgets are independent: neither dimension can fund charges
    of the other, and unused gas in one is not available to the other.

    Corresponds to the `limits` list of the frame object in [EIP-8141].

    [EIP-8141]: https://eips.ethereum.org/EIPS/eip-8141
    [`Frame`]: ref:ethereum.forks.bogota.transactions.frame_transaction.Frame
    """  # noqa: E501

    execution: U64
    """
    Maximum execution gas that can be expended in pursuit of the frame.
    """

    state: U64
    """
    Maximum state gas that can be expended in pursuit of the frame.
    """


@final
@slotted_freezable
@dataclass
class Frame:
    """
    Unit of execution defined in a [`FrameTransaction`][ft].

    [ft]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameTransaction
    """  # noqa: E501

    mode: FrameMode
    """
    Purpose of this frame.

    Specifies the specific execution semantics this frame will execute with.
    """

    flags: FrameFlag
    """
    Enable optional frame or mode features.
    """

    target: Address
    """
    The account the frame executes at.
    """

    gas_limits: GasLimits
    """
    The frame's gas budgets, one per gas dimension.
    """

    value: U256
    """
    Amount of ether (in wei) to transfer from the [`sender`][s] as part of the
    frame execution.

    [s]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameTransaction.sender
    """  # noqa: E501

    data: Bytes
    """
    The data payload of the frame, which can be used to call functions on
    contracts.
    """


@final
@slotted_freezable
@dataclass
class TransactionFees:
    """
    The fee parameters of a [`FrameTransaction`][ftx].

    Corresponds to the `fees` list of the transaction payload in
    [EIP-8141].

    [EIP-8141]: https://eips.ethereum.org/EIPS/eip-8141
    [ftx]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameTransaction
    """  # noqa: E501

    max_fee: Uint
    """
    The maximum total fee, in wei, that the sender is willing to pay for
    all of the transaction's execution, state, and blob gas.
    """

    max_priority_fee_per_gas: Uint
    """
    The priority fee per gas that the sender is willing to pay.
    """


@final
@slotted_freezable
@dataclass
class FrameTransaction:
    """
    Transaction type constructed from a series of frames, abstractly defining
    validity conditions and gas payment. Introduced in [EIP-8141].

    [EIP-8141]: https://eips.ethereum.org/EIPS/eip-8141
    """

    chain_id: U64
    """
    The ID of the chain on which this transaction is executed.
    """

    nonce_keys: Tuple[U256, ...]
    """
    Reserved list of nonce keys, which must be empty.

    A later fork may let a transaction take its replay protection from
    keyed nonce sequences of its [`sender`][s] instead of the account
    nonce ([EIP-8250]). Reserving the list now keeps the encoding and
    canonical signature hash of a frame transaction unchanged when keys
    are allowed. Since any key is rejected, the element type does not
    affect validity; `U256` is used for forward compatibility with the
    keys [EIP-8250] defines.

    [s]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameTransaction.sender
    [EIP-8250]: https://eips.ethereum.org/EIPS/eip-8250
    """  # noqa: E501

    nonce: U256
    """
    A scalar value equal to the number of transactions sent by the
    [`sender`][s].

    [s]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameTransaction.sender
    """  # noqa: E501

    sender: Address
    """
    Address of the account intended to be the sender of the transaction.
    """

    frames: Tuple[Frame, ...]
    """
    List of frames to execute.
    """

    fees: TransactionFees
    """
    The transaction's fee parameters.
    """

    blob_versioned_hashes: Tuple[VersionedHash, ...]
    """
    A tuple of objects that represent the versioned hashes of the blobs
    included in the transaction.
    """


def claim_length(data: Bytes) -> int:
    """
    Return the length of the claim leading a [`PROOF`][p] frame's `data`,
    which holds the claim followed by the proof.

    A claim is `k || m || key || msg`: one byte `k` giving the length of
    `key`, one byte `m` giving the length of `msg`, then the two fields.
    Both lengths lie between [`MIN_CLAIM_FIELD_LENGTH`][min] and
    [`MAX_CLAIM_FIELD_LENGTH`][max], and the two length bytes keep
    different splits of the same bytes apart. The key cannot be all zero
    bytes. A frame whose data holds no such claim is invalid.

    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    [min]: ref:ethereum.forks.bogota.transactions.frame_transaction.MIN_CLAIM_FIELD_LENGTH
    [max]: ref:ethereum.forks.bogota.transactions.frame_transaction.MAX_CLAIM_FIELD_LENGTH
    """  # noqa: E501
    if len(data) < CLAIM_LENGTHS_SIZE:
        raise InvalidFrameError("proof frame data must hold a claim")
    key_length = data[0]
    msg_length = data[1]
    for field_length in (key_length, msg_length):
        if not (
            MIN_CLAIM_FIELD_LENGTH <= field_length <= MAX_CLAIM_FIELD_LENGTH
        ):
            raise InvalidFrameError("claim field length out of range")
    key_end = CLAIM_LENGTHS_SIZE + key_length
    end = key_end + msg_length
    if len(data) < end:
        raise InvalidFrameError("proof frame data must hold a claim")
    if data[CLAIM_LENGTHS_SIZE:key_end] == bytes(key_length):
        raise InvalidFrameError("proof frame key cannot be zero")
    return end


def encode_claim(key: Bytes, msg: Bytes) -> Bytes:
    """
    Encode the claim of `key` and `msg`, each preceded in turn by its
    length (see [`claim_length`][cl]).

    [cl]: ref:ethereum.forks.bogota.transactions.frame_transaction.claim_length
    """  # noqa: E501
    return Bytes(bytes([len(key), len(msg)])) + key + msg


def resolve_claim(data: Bytes, signature_hash_40: Hash40) -> Bytes:
    """
    Return the claim leading a [`PROOF`][p] frame's `data`, with the
    signature hash in place of a zero `msg` of a signature hash's length.

    A `msg` of zero bytes whose length is one of the
    [`SIGNATURE_HASH_LENGTHS`][shl] stands for the signature hash of the
    same length: that many leading bytes of the 40-byte hash (see
    [`compute_frame_signature_hash_40`][sh]). Every other `msg` is
    literal, including an all-zero `msg` of another length. Both length
    bytes stay in the claim, which is what the verifier receives and what
    `HASCLAIM` compares.

    The resolved claim is exactly as long as the encoded one, so the
    proof still starts where the resolved claim ends.

    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    [shl]: ref:ethereum.forks.bogota.transactions.frame_transaction.SIGNATURE_HASH_LENGTHS
    [sh]: ref:ethereum.forks.bogota.transactions.frame_transaction.compute_frame_signature_hash_40
    """  # noqa: E501
    end = claim_length(data)
    msg_start = CLAIM_LENGTHS_SIZE + data[0]
    msg_length = data[1]
    is_signature_hash_length = msg_length in SIGNATURE_HASH_LENGTHS
    if is_signature_hash_length and data[msg_start:end] == bytes(msg_length):
        return data[:msg_start] + signature_hash_40[:msg_length]
    return data[:end]


def proves_claim(
    tx: FrameTransaction,
    signature_hash_40: Hash40,
    verifier: Bytes32,
    claim: Bytes,
) -> bool:
    """
    Check whether some [`PROOF`][p] frame of the transaction proves
    `claim` under `verifier`.

    No frame proves a `claim` that is not exactly one claim, with no
    bytes after it (see [`claim_length`][cl]). `verifier` is compared as a
    whole word with a proof frame's target, left-padded. `claim` and the
    proof frame's claim are both resolved by [`resolve_claim`][rc] and
    compared byte for byte, both length bytes included. A claim over a
    signature hash is thus matched by a zero message of that hash's length
    and by the hash itself. The result depends on the set of claims the
    proof frames prove, not on their order, on how many prove the same
    claim, or on their proofs.

    A transaction is valid only if every claim holds, and the proof frames
    run before any other frame, so code testing for a claim can treat it
    as verified.

    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    [cl]: ref:ethereum.forks.bogota.transactions.frame_transaction.claim_length
    [rc]: ref:ethereum.forks.bogota.transactions.frame_transaction.resolve_claim
    """  # noqa: E501
    try:
        if claim_length(claim) != len(claim):
            return False
    except InvalidFrameError:
        return False
    resolved_claim = resolve_claim(claim, signature_hash_40)

    for frame in tx.frames:
        if frame.mode != FrameMode.PROOF:
            continue
        if verifier != left_pad_zero_bytes(frame.target, 32):
            continue
        if resolved_claim == resolve_claim(frame.data, signature_hash_40):
            return True
    return False


def frame_root(frame: Frame) -> Hash40:
    """
    Compute the SSZ root of a frame.

    The `data` of a [`PROOF`][p] frame enters the tree without its proof: it
    is the frame's claim, as encoded and before any message is resolved,
    followed by the proof's length in four big-endian bytes. The proof has
    its own place in the transaction (see [`frame_transaction_root`][ftr]).

    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    [ftr]: ref:ethereum.forks.bogota.transactions.frame_transaction.frame_transaction_root
    """  # noqa: E501
    data = frame.data
    if frame.mode == FrameMode.PROOF:
        end = claim_length(frame.data)
        proof_length = U32(ulen(frame.data) - Uint(end))
        data = frame.data[:end] + proof_length.to_be_bytes4()

    limits_root = ssz.progressive_container_root(
        [
            ssz.uint_root(frame.gas_limits.execution, 8),
            ssz.uint_root(frame.gas_limits.state, 8),
        ]
    )
    basic_frame_root = ssz.progressive_container_root(
        [
            ssz.uint_root(frame.mode, 1),
            ssz.uint_root(frame.flags, 1),
            ssz.to_chunk(frame.target),
            limits_root,
            ssz.uint_root(frame.value, 32),
            ssz.progressive_byte_list_root(data),
        ]
    )
    return ssz.compatible_union_root(1, basic_frame_root)


def frame_transaction_payload_root(tx: FrameTransaction) -> Hash40:
    """
    Compute the SSZ root of a frame transaction's payload: every field of
    the transaction, but no proof, only each proof's length (see
    [`frame_root`][fr]).

    [fr]: ref:ethereum.forks.bogota.transactions.frame_transaction.frame_root
    """  # noqa: E501
    fees_root = ssz.progressive_container_root(
        [
            ssz.uint_root(tx.fees.max_fee, 16),
            ssz.uint_root(tx.fees.max_priority_fee_per_gas, 16),
        ]
    )
    basic_payload_root = ssz.progressive_container_root(
        [
            ssz.uint_root(tx.chain_id, 32),
            ssz.progressive_list_root(
                [ssz.uint_root(key, 32) for key in tx.nonce_keys]
            ),
            ssz.uint_root(tx.nonce, 8),
            ssz.to_chunk(tx.sender),
            ssz.progressive_list_root(
                [frame_root(frame) for frame in tx.frames]
            ),
            fees_root,
            ssz.progressive_list_root(
                [ssz.to_chunk(h) for h in tx.blob_versioned_hashes]
            ),
        ]
    )
    return ssz.compatible_union_root(1, basic_payload_root)


def frame_transaction_root(tx: FrameTransaction) -> Hash40:
    """
    Compute the SSZ root of a frame transaction, over its
    [payload][ftpr] and the list of its proofs, one for each [`PROOF`][p]
    frame.

    The transactions trie holds this root, so a block commits to the bytes
    of every proof, although the transaction's hash does not.

    [ftpr]: ref:ethereum.forks.bogota.transactions.frame_transaction.frame_transaction_payload_root
    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    """  # noqa: E501
    proofs_root = ssz.progressive_list_root(
        [
            ssz.progressive_byte_list_root(
                frame.data[claim_length(frame.data) :]
            )
            for frame in tx.frames
            if frame.mode == FrameMode.PROOF
        ]
    )
    return ssz.container_root(
        [frame_transaction_payload_root(tx), proofs_root]
    )


def compute_frame_signature_hash_40(tx: FrameTransaction) -> Hash40:
    """
    Compute the 40-byte signature hash of a frame transaction, whose first
    32 bytes are its canonical signature hash.

    It is the [`signing_hash`] of the transaction's [payload][ftpr], which
    holds each proof's length but not its bytes. A proof over the signature
    hash cannot commit to its own bytes, but committing to their length
    fixes what the payer is charged for them. The proof bytes themselves
    are left unsigned, so code relies on the claims a transaction proves,
    never on which proof it carries.

    [`signing_hash`]: ref:ethereum.utils.ssz.signing_hash
    [ftpr]: ref:ethereum.forks.bogota.transactions.frame_transaction.frame_transaction_payload_root
    """  # noqa: E501
    return ssz.signing_hash(
        frame_transaction_payload_root(tx), DOMAIN_FRAME_TX
    )


def compute_frame_signature_hash(tx: FrameTransaction) -> Hash32:
    """
    Compute the canonical signature hash of a frame transaction: the first
    32 bytes of its [40-byte signature hash][sh].

    [sh]: ref:ethereum.forks.bogota.transactions.frame_transaction.compute_frame_signature_hash_40
    """  # noqa: E501
    return Hash32(compute_frame_signature_hash_40(tx)[: Hash32.LENGTH])


def compute_frame_transaction_hash(tx: FrameTransaction) -> Hash32:
    """
    Compute the identifying hash of a frame transaction: its canonical
    [signature hash][sh].

    Transactions that differ only in proofs of the same length share this
    hash, so a proof can be replaced, or stripped by aggregation, without
    changing it. This hash identifies the transaction outside of
    consensus. The transactions trie holds the transaction's
    [root][ftr], which commits to its proofs.

    [sh]: ref:ethereum.forks.bogota.transactions.frame_transaction.compute_frame_signature_hash
    [ftr]: ref:ethereum.forks.bogota.transactions.frame_transaction.frame_transaction_root
    """  # noqa: E501
    return compute_frame_signature_hash(tx)


@final
@dataclass
class FrameTransactionValidation:
    """
    Everything the static validation of a frame transaction
    establishes: its intrinsic gas cost, its two gas anchors, and its
    signature hash.
    """

    intrinsic: "IntrinsicGasCost"
    """
    The transaction's intrinsic gas cost.
    """

    standard_gas_limit: Uint
    """
    Settlement anchor: the intrinsic execution gas cost plus the sum
    of the frames' gas budgets in both dimensions.
    """

    max_gas: Uint
    """
    Inclusion anchor: the larger of `standard_gas_limit` and the
    calldata floor plus the frames' total state gas budget.
    """

    signature_hash_40: Hash40
    """
    The transaction's 40-byte signature hash, whose first 32 bytes are its
    canonical signature hash.
    """


def validate_proof_frame(tx: FrameTransaction, index: int) -> None:
    """
    Check the static constraints of the [`PROOF`][p] frame at `index`.

    Proof frames lead the frame list, so every claim is verified before
    any other frame executes. A proof frame sets no flags, its state gas
    budget is zero, and its data starts with a claim (see
    [`claim_length`][cl]).

    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    [cl]: ref:ethereum.forks.bogota.transactions.frame_transaction.claim_length
    """  # noqa: E501
    frame = tx.frames[index]
    if index > 0 and tx.frames[index - 1].mode != FrameMode.PROOF:
        raise InvalidFrameError("proof frames must lead the frame list")
    if frame.flags != FrameFlag(0):
        raise InvalidFrameError("invalid flags for a proof frame")
    if frame.gas_limits.state != U64(0):
        raise InvalidFrameError("proof frame with state gas")
    claim_length(frame.data)


def validate_frame_transaction(
    tx: FrameTransaction,
) -> FrameTransactionValidation:
    """
    Check the statically determinable validity constraints of a frame
    transaction and derive its gas anchors.

    Constraints on individual fields — frame modes, reserved flag bits,
    and field lengths — are mostly enforced by their types while the
    transaction is decoded. Checked here instead are the reserved nonce
    keys, which must be empty, the nonce and fee-cap upper bounds, which
    are tighter than the decoded types enforce, the flags each mode may
    set, and the constraints that span several fields.

    A frame transaction has no gas limit field; its two gas anchors are
    derived instead. The per-transaction gas cap of [EIP-7825] bounds
    the transaction's execution dimension — the larger of its intrinsic
    cost plus the frames' execution gas budgets and its calldata floor —
    while state gas budgets are exempt from the cap. That execution
    dimension plus the state gas budgets is the transaction's total gas
    limit, `max_gas`, which [`TX_MAX_TOTAL_GAS_LIMIT`] ([EIP-8037])
    bounds.

    [EIP-7825]: https://eips.ethereum.org/EIPS/eip-7825
    [EIP-8037]: https://eips.ethereum.org/EIPS/eip-8037
    [`TX_MAX_TOTAL_GAS_LIMIT`]: ref:ethereum.forks.bogota.vm.gas.GasCosts.TX_MAX_TOTAL_GAS_LIMIT
    """  # noqa: E501
    from ..vm.gas import GasCosts
    from . import BLOB_COUNT_LIMIT, VERSIONED_HASH_VERSION_KZG

    if len(tx.nonce_keys) != 0:
        raise InvalidFrameError("nonce keys must be empty")

    if tx.nonce >= U256(U64.MAX_VALUE):
        raise NonceOverflowError("Nonce too high")

    # Both fee fields fit 128 bits, so no fee product overflows 256.
    if tx.fees.max_fee >= Uint(2**128):
        raise FeeOverflowError("Max fee too high")
    if tx.fees.max_priority_fee_per_gas >= Uint(2**128):
        raise FeeOverflowError("Max priority fee per gas too high")

    blob_count = len(tx.blob_versioned_hashes)
    if blob_count > BLOB_COUNT_LIMIT:
        raise BlobCountExceededError(
            f"Tx has {blob_count} blobs. Max allowed: {BLOB_COUNT_LIMIT}"
        )
    for blob_versioned_hash in tx.blob_versioned_hashes:
        if blob_versioned_hash[0:1] != VERSIONED_HASH_VERSION_KZG:
            raise InvalidBlobVersionedHashError("invalid blob versioned hash")

    frame_count = ulen(tx.frames)
    if frame_count < Uint(1) or frame_count > MAX_FRAMES_PER_TX:
        raise FrameCountError(actual=frame_count, maximum=MAX_FRAMES_PER_TX)

    has_expiry_verifier_frame = False
    total_frame_execution_gas = Uint(0)
    total_frame_state_gas = Uint(0)
    for index, frame in enumerate(tx.frames):
        total_frame_execution_gas += Uint(frame.gas_limits.execution)
        total_frame_state_gas += Uint(frame.gas_limits.state)

        if frame.mode != FrameMode.SENDER and frame.value != U256(0):
            raise InvalidFrameError("only sender frames can transfer value")

        if frame.mode == FrameMode.PROOF:
            validate_proof_frame(tx, index)

        if FrameFlag.APPROVE_EXECUTION in frame.flags:
            if frame.target != tx.sender:
                raise InvalidFrameError(
                    "approve execution frame must target sender"
                )

        if FrameFlag.ATOMIC_BATCH in frame.flags:
            if frame.mode == FrameMode.VERIFY:
                raise InvalidFrameError(
                    "atomic batches cannot contain verify frames"
                )
            if index + 1 >= len(tx.frames):
                raise InvalidFrameError("last frame cannot have atomic flag")
            if tx.frames[index + 1].mode == FrameMode.VERIFY:
                raise InvalidFrameError(
                    "atomic batches cannot contain verify frames"
                )

        # Approval scope is disallowed on every frame of an atomic
        # batch, including its terminating frame. A frame belongs to a
        # batch when it or its predecessor carries the flag. Keeping the
        # approval context constant across a batch means unrolling one
        # can never withdraw an execution approval that later SENDER
        # frames rely on, and whether the transaction sets a payer never
        # depends on a batch outcome.
        in_batch = FrameFlag.ATOMIC_BATCH in frame.flags or (
            index > 0 and FrameFlag.ATOMIC_BATCH in tx.frames[index - 1].flags
        )
        if in_batch and frame.flags & APPROVE_SCOPE_MASK != FrameFlag(0):
            raise InvalidFrameError(
                "atomic batch frames cannot carry approval scope"
            )

        if frame.mode == FrameMode.VERIFY and frame.target == EXPIRY_VERIFIER:
            if has_expiry_verifier_frame:
                raise InvalidFrameError("multiple expiry verifier frames")
            has_expiry_verifier_frame = True
            if frame.flags != FrameFlag(0):
                raise InvalidFrameError("expiry verifier frame with flags")
            if frame.value != U256(0):
                raise InvalidFrameError("expiry verifier frame with value")
            if frame.gas_limits.state != U64(0):
                raise InvalidFrameError("expiry verifier frame with state gas")
            if len(frame.data) != EXPIRY_DATA_LENGTH:
                raise InvalidFrameError(
                    "expiry verifier frame data must be an expiry timestamp"
                )

    intrinsic = calculate_frame_transaction_intrinsic_cost(tx)
    standard_gas_limit = (
        Uint(intrinsic.execution)
        + total_frame_execution_gas
        + total_frame_state_gas
    )

    # The per-transaction gas cap of EIP-7825 bounds the execution
    # dimension alone: the intrinsic cost plus the frames' execution
    # budgets, with the calldata floor checked against the same cap.
    max_execution_gas = max(
        Uint(intrinsic.execution) + total_frame_execution_gas,
        Uint(intrinsic.calldata_floor),
    )
    if max_execution_gas > GasCosts.TX_MAX_GAS_LIMIT:
        raise TransactionGasLimitExceededError(
            "Derived execution gas limit exceeds TX_MAX_GAS_LIMIT"
        )

    # The total gas limit adds the state gas budgets, and must fit the
    # transaction cap of EIP-8037.
    max_gas = max_execution_gas + total_frame_state_gas
    if max_gas > GasCosts.TX_MAX_TOTAL_GAS_LIMIT:
        raise TransactionGasLimitExceededError(
            "Derived gas limit exceeds TX_MAX_TOTAL_GAS_LIMIT"
        )

    return FrameTransactionValidation(
        intrinsic=intrinsic,
        standard_gas_limit=standard_gas_limit,
        max_gas=max_gas,
        signature_hash_40=compute_frame_signature_hash_40(tx),
    )


def calculate_frame_transaction_intrinsic_cost(
    tx: FrameTransaction,
) -> "IntrinsicGasCost":
    """
    Calculate the gas that is charged to the payer of a frame transaction
    before execution is started.

    The intrinsic cost is the base cost, the per-frame cost, the calldata
    cost of each frame's `data`, and the value transfer cost of each
    value-bearing frame with a target other than the sender, covering the
    recipient balance write and transfer log. The proof in a
    [`PROOF`][p] frame's `data` is priced as if all non-zero, since the
    canonical signature hash commits only to its length.
    Unlike other transaction types, there is no recipient component:
    target access is paid during frame execution from each frame's own
    execution gas budget, and verifying a proof is paid from its proof
    frame's.

    The calldata floor prices every byte of each frame's `data`, and
    [`FRAME_FIXED_LENGTH`][ffl] bytes for its other fields, at
    [`TX_FRAME_FLOOR_PER_BYTE`][fpb] on top of the base cost. The proof
    of a proof frame whose target is the secp256k1 or the leanSPHINCS
    protocol verifier is priced at
    [`TX_FRAME_PROOF_FLOOR_PER_BYTE`][pfpb] instead. Each accepts only a
    valid proof of one length, so its proof cannot carry arbitrary data.
    A protocol verifier added later is not priced this way unless the
    proposal adding it says so. The per-frame and value transfer costs
    price work, not bytes, and stay out of the floor.

    [ffl]: ref:ethereum.forks.bogota.transactions.frame_transaction.FRAME_FIXED_LENGTH
    [fpb]: ref:ethereum.forks.bogota.vm.gas.GasCosts.TX_FRAME_FLOOR_PER_BYTE
    [pfpb]: ref:ethereum.forks.bogota.vm.gas.GasCosts.TX_FRAME_PROOF_FLOOR_PER_BYTE
    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    """  # noqa: E501
    from ..vm.gas import GasCosts
    from ..vm.protocol_verifiers import (
        LEANSPHINCS_VERIFIER_ADDRESS,
        SECP256K1_VERIFIER_ADDRESS,
    )
    from . import IntrinsicGasCost, count_tokens_in_data

    proof_floor_verifiers = (
        SECP256K1_VERIFIER_ADDRESS,
        LEANSPHINCS_VERIFIER_ADDRESS,
    )

    tokens = Uint(0)
    content_bytes = Uint(0)
    protocol_proof_bytes = Uint(0)
    value_transfer_gas = Uint(0)
    for frame in tx.frames:
        if frame.mode == FrameMode.PROOF:
            end = claim_length(frame.data)
            proof_length = ulen(frame.data[end:])
            tokens += count_tokens_in_data(frame.data[:end])
            tokens += proof_length * Uint(4)
            if frame.target in proof_floor_verifiers:
                protocol_proof_bytes += proof_length
        else:
            tokens += count_tokens_in_data(frame.data)
        content_bytes += FRAME_FIXED_LENGTH + ulen(frame.data)
        if frame.value > U256(0) and frame.target != tx.sender:
            value_transfer_gas += GasCosts.TX_VALUE_COST

    execution_gas = (
        GasCosts.TX_FRAME_INTRINSIC
        + ulen(tx.frames) * GasCosts.TX_PER_FRAME
        + value_transfer_gas
        + tokens * GasCosts.TX_DATA_TOKEN_STANDARD
    )
    calldata_floor = (
        GasCosts.TX_FRAME_INTRINSIC
        + (content_bytes - protocol_proof_bytes)
        * GasCosts.TX_FRAME_FLOOR_PER_BYTE
        + protocol_proof_bytes * GasCosts.TX_FRAME_PROOF_FLOOR_PER_BYTE
    )

    return IntrinsicGasCost(
        execution=ExecutionGas(execution_gas),
        calldata_floor=ExecutionGas(calldata_floor),
    )
