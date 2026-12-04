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

from dataclasses import dataclass, replace
from enum import STRICT
from typing import TYPE_CHECKING, Final, Tuple, final

from ethereum_rlp import Extended, rlp
from ethereum_types.bytes import Bytes, Bytes0, Bytes32
from ethereum_types.enum import UintEnum, UintFlag
from ethereum_types.frozen import slotted_freezable
from ethereum_types.numeric import U64, U256, Uint, ulen

from ethereum.crypto import lean_sphincs
from ethereum.crypto.hash import Hash32, keccak256
from ethereum.exceptions import NonceOverflowError
from ethereum.state import Address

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

PROOF_CLAIM_LENGTH: Final[int] = 64
"""
Length, in bytes, of the claim leading a [`PROOF`][p] frame's data: the
32-byte `key` followed by the 32-byte `msg`.

[p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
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

    PROOF = Uint(4)
    """
    Prove a claim with the verifier at the frame's target.

    The frame's data holds the claim, `key || msg`, followed by the proof.
    Its verifier executes in the pure context, and the transaction is
    invalid unless the call succeeds. Proof frames lead the frame list.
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

    PROOF_COMMIT = Uint(8)
    """
    The canonical signature hash commits to the [`PROOF`][p] frame's proof
    through its keccak256 digest.

    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    """  # noqa: E501

    PROOF_READ = Uint(16)
    """
    [`VERIFY`][v] frames may read the [`PROOF`][p] frame's data through
    `FRAMEDATALOAD` and `FRAMEDATACOPY`.

    [v]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.VERIFY
    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    """  # noqa: E501


APPROVE_SCOPE_MASK: Final[FrameFlag] = (
    FrameFlag.APPROVE_PAYMENT | FrameFlag.APPROVE_EXECUTION
)
"""
The flag bits holding a frame's allowed approval scope.
"""

PROOF_FLAGS_MASK: Final[FrameFlag] = (
    FrameFlag.PROOF_COMMIT | FrameFlag.PROOF_READ
)
"""
The flag bits valid on a [`PROOF`][p] frame.

[p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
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
class StrippedProof:
    """
    The `data` of a stripped [`PROOF`][p] frame: the frame's claim and the
    length of the proof the block's [EIP-8288] dependency proof stands in
    for.

    It is the form [`compute_frame_signature_hash`][cfsh] elides the frame
    to, an RLP list where an unstripped frame carries a byte string, so the
    signature hash, the intrinsic gas and the frame's execution do not
    depend on whether its proof is inline.

    [EIP-8288]: https://eips.ethereum.org/EIPS/eip-8288
    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    [cfsh]: ref:ethereum.forks.bogota.transactions.frame_transaction.compute_frame_signature_hash
    """  # noqa: E501

    claim: Bytes
    """
    The frame's claim, `key || msg`.
    """

    proof_length: Uint
    """
    Length, in bytes, of the stripped proof.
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

    to: Bytes0 | Address
    """
    Destination or target account for the frame.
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

    data: Bytes | StrippedProof
    """
    The data payload of the frame, which can be used to call functions on
    contracts.

    Only a [`PROOF`][p] frame an [EIP-8288] dependency proof covers carries
    a [`StrippedProof`][sp] instead.

    [EIP-8288]: https://eips.ethereum.org/EIPS/eip-8288
    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    [sp]: ref:ethereum.forks.bogota.transactions.frame_transaction.StrippedProof
    """  # noqa: E501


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


def resolve_frame_target(tx: FrameTransaction, frame: Frame) -> Address:
    """
    Resolve the account a frame executes at: an empty `to` resolves to
    the transaction's sender in every mode.
    """
    if isinstance(frame.to, Bytes0):
        return tx.sender
    return frame.to


def count_proof_frames(tx: FrameTransaction) -> Uint:
    """
    Count the transaction's [`PROOF`][p] frames, which are its first
    frames.

    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    """  # noqa: E501
    count = Uint(0)
    for frame in tx.frames:
        if frame.mode != FrameMode.PROOF:
            break
        count += Uint(1)
    return count


def is_stripped(frame: Frame) -> bool:
    """
    Check whether a frame's proof is stripped, leaving a
    [`StrippedProof`][sp] in its `data`.

    [sp]: ref:ethereum.forks.bogota.transactions.frame_transaction.StrippedProof
    """  # noqa: E501
    return isinstance(frame.data, StrippedProof)


def is_aggregatable(frame: Frame) -> bool:
    """
    Check whether [EIP-8288] aggregates a frame's claim: whether the frame
    is a [`PROOF`][p] frame verified by the leanSPHINCS verifier
    precompile, with neither [`PROOF_READ`][pr] nor [`PROOF_COMMIT`][pc]
    set.

    Code can read a readable proof, and the aggregate does not show that a
    committed proof hashes to its committed digest, so either flag keeps
    the proof in the transaction.

    [EIP-8288]: https://eips.ethereum.org/EIPS/eip-8288
    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    [pr]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameFlag.PROOF_READ
    [pc]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameFlag.PROOF_COMMIT
    """  # noqa: E501
    from ..vm.precompiled_contracts import LEANSPHINCS_VERIFIER_ADDRESS

    return (
        frame.mode == FrameMode.PROOF
        and frame.to == LEANSPHINCS_VERIFIER_ADDRESS
        and frame.flags & PROOF_FLAGS_MASK == FrameFlag(0)
    )


def frame_claim(frame: Frame) -> Bytes:
    """
    Return the claim leading a [`PROOF`][p] frame's data, `key || msg`,
    whether or not its proof is stripped.

    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    """  # noqa: E501
    if isinstance(frame.data, StrippedProof):
        return frame.data.claim
    return frame.data[0:PROOF_CLAIM_LENGTH]


def frame_data_length(frame: Frame) -> Uint:
    """
    Return the length of a frame's data, counting a stripped proof at the
    length its [`StrippedProof`][sp] declares.

    [sp]: ref:ethereum.forks.bogota.transactions.frame_transaction.StrippedProof
    """  # noqa: E501
    if isinstance(frame.data, StrippedProof):
        return ulen(frame.data.claim) + frame.data.proof_length
    return ulen(frame.data)


def frame_bytes(frame: Frame) -> Bytes:
    """
    Return the data of a frame whose proof is not stripped.
    """
    assert isinstance(frame.data, Bytes)
    return frame.data


def compute_frame_transaction_id(tx: FrameTransaction) -> Hash32:
    """
    Compute the consensus hash of a frame transaction, its `tx-id`: the
    hash of its encoding with every aggregatable proof stripped.

    The `tx-id` identifies the transaction whichever of its aggregatable
    proofs a block or a peer carries inline. Defined by [EIP-8288].

    [EIP-8288]: https://eips.ethereum.org/EIPS/eip-8288
    """
    frames = []
    for frame in tx.frames:
        if is_aggregatable(frame) and isinstance(frame.data, Bytes):
            stripped = StrippedProof(
                claim=frame.data[0:PROOF_CLAIM_LENGTH],
                proof_length=ulen(frame.data[PROOF_CLAIM_LENGTH:]),
            )
            frame = replace(frame, data=stripped)
        frames.append(frame)
    return keccak256(b"\x06" + rlp.encode(replace(tx, frames=tuple(frames))))


def resolve_claim(
    frame: Frame, signature_hash: Hash32
) -> Tuple[Bytes32, Bytes32, Bytes]:
    """
    Split a [`PROOF`][p] frame's data into its `key`, `msg` and proof,
    substituting the canonical signature hash for a zero `msg`.

    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    """  # noqa: E501
    data = frame_bytes(frame)
    key = Bytes32(data[0:32])
    msg = Bytes32(data[32:PROOF_CLAIM_LENGTH])
    proof = data[PROOF_CLAIM_LENGTH:]
    if msg == Bytes32(b"\x00" * 32):
        msg = signature_hash
    return key, msg, proof


def compute_frame_signature_hash(tx: FrameTransaction) -> Hash32:
    """
    Compute the canonical signature hash of a frame transaction.

    The proof of every [`PROOF`][p] frame is elided: the frame's `data`
    is replaced by the list of its 64-byte claim and its proof's length,
    an unsigned integer, followed, for a frame with
    [`PROOF_COMMIT`][pc], by the proof's keccak256 digest. A proof over
    the canonical hash cannot commit to its own bytes, but committing to
    their length fixes what the payer is charged for them. A frame
    stripped under [EIP-8288] already carries this elided form.

    [EIP-8288]: https://eips.ethereum.org/EIPS/eip-8288
    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    [pc]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameFlag.PROOF_COMMIT
    """  # noqa: E501
    frames = []
    for frame in tx.frames:
        data: Extended = frame.data
        if frame.mode == FrameMode.PROOF and isinstance(frame.data, Bytes):
            claim = frame.data[0:PROOF_CLAIM_LENGTH]
            proof = frame.data[PROOF_CLAIM_LENGTH:]
            if FrameFlag.PROOF_COMMIT in frame.flags:
                data = (claim, ulen(proof), keccak256(proof))
            else:
                data = (claim, ulen(proof))
        frames.append(
            (
                frame.mode,
                frame.flags,
                frame.to,
                frame.gas_limits,
                frame.value,
                data,
            )
        )

    elided_tx = (
        tx.chain_id,
        tx.nonce,
        tx.sender,
        tuple(frames),
        tx.fees,
        tx.blob_versioned_hashes,
    )
    return keccak256(b"\x06" + rlp.encode(elided_tx))


@final
@dataclass
class FrameTransactionValidation:
    """
    Everything the static validation of a frame transaction
    establishes: its intrinsic gas cost, its two gas anchors, and its
    canonical signature hash.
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

    signature_hash: Hash32
    """
    The transaction's canonical signature hash.
    """


def validate_proof_frame(tx: FrameTransaction, index: int) -> None:
    """
    Check the static constraints of the [`PROOF`][p] frame at `index`.

    Proof frames lead the frame list, so every claim is verified before
    any other frame executes. A proof frame's state gas budget is zero,
    its data starts with a claim whose `key` is not zero, and a
    committed proof names an explicit `msg`: a proof over the canonical
    signature hash cannot commit to itself.

    A frame stripped under [EIP-8288] must be aggregatable, its claim
    exactly 64 bytes long, its declared proof length that of a leanSPHINCS
    signature, and its execution budget must cover the verifier call the
    dependency proof stands in for.

    [EIP-8288]: https://eips.ethereum.org/EIPS/eip-8288
    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    """  # noqa: E501
    from ..vm.gas import GasCosts

    frame = tx.frames[index]
    if index > 0 and tx.frames[index - 1].mode != FrameMode.PROOF:
        raise InvalidFrameError("proof frames must lead the frame list")
    if frame.flags & ~PROOF_FLAGS_MASK != FrameFlag(0):
        raise InvalidFrameError("invalid flags for a proof frame")
    if frame.gas_limits.state != U64(0):
        raise InvalidFrameError("proof frame with state gas")
    if isinstance(frame.data, StrippedProof):
        if not is_aggregatable(frame):
            raise InvalidFrameError("stripped proof frame not aggregatable")
        if len(frame.data.claim) != PROOF_CLAIM_LENGTH:
            raise InvalidFrameError("stripped proof frame claim length")
        if frame.data.proof_length != Uint(lean_sphincs.SIGNATURE_LENGTH):
            raise InvalidFrameError("stripped proof frame proof length")
        verifier_cost = (
            GasCosts.WARM_ACCESS + GasCosts.PRECOMPILE_LEANSPHINCS_VERIFIER
        )
        if Uint(frame.gas_limits.execution) < verifier_cost:
            raise InvalidFrameError("stripped proof frame below verifier cost")
    claim = frame_claim(frame)
    if len(claim) < PROOF_CLAIM_LENGTH:
        raise InvalidFrameError("proof frame data must hold a claim")
    if claim[0:32] == b"\x00" * 32:
        raise InvalidFrameError("proof frame key cannot be zero")
    if (
        FrameFlag.PROOF_COMMIT in frame.flags
        and claim[32:PROOF_CLAIM_LENGTH] == b"\x00" * 32
    ):
        raise InvalidFrameError(
            "committed proof frame must name an explicit msg"
        )


def validate_frame_transaction(
    tx: FrameTransaction,
) -> FrameTransactionValidation:
    """
    Check the statically determinable validity constraints of a frame
    transaction and derive its gas anchors.

    Constraints on individual fields — frame modes, reserved flag bits,
    and field lengths — are mostly enforced by their types while the
    transaction is decoded. Checked here instead are the nonce and
    fee-cap upper bounds, which are tighter than the decoded types
    enforce, the flags each mode may set, and the constraints that span
    several fields.

    A frame transaction has no gas limit field; its two gas anchors are
    derived instead. The per-transaction gas cap of [EIP-7825] bounds
    the transaction's execution dimension — the larger of its intrinsic
    cost plus the frames' execution gas budgets and its calldata floor —
    while state gas budgets are exempt from the cap.

    [EIP-7825]: https://eips.ethereum.org/EIPS/eip-7825
    """
    from ..vm.gas import GasCosts
    from . import BLOB_COUNT_LIMIT, VERSIONED_HASH_VERSION_KZG

    if tx.nonce >= U256(U64.MAX_VALUE):
        raise NonceOverflowError("Nonce too high")

    if tx.fees.max_fee > Uint(U256.MAX_VALUE):
        raise FeeOverflowError("Max fee too high")
    if tx.fees.max_priority_fee_per_gas > Uint(U256.MAX_VALUE):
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
    total_frame_gas = Uint(0)
    total_frame_execution_gas = Uint(0)
    total_frame_state_gas = Uint(0)
    for index, frame in enumerate(tx.frames):
        total_frame_execution_gas += Uint(frame.gas_limits.execution)
        total_frame_state_gas += Uint(frame.gas_limits.state)
        total_frame_gas += Uint(frame.gas_limits.execution) + Uint(
            frame.gas_limits.state
        )
        if total_frame_gas > Uint(U64.MAX_VALUE):
            raise InvalidFrameError("total frame gas overflows")

        if frame.mode != FrameMode.SENDER and frame.value != U256(0):
            raise InvalidFrameError("only sender frames can transfer value")

        if frame.mode == FrameMode.PROOF:
            validate_proof_frame(tx, index)
        elif isinstance(frame.data, StrippedProof):
            raise InvalidFrameError("stripped data on a non-proof frame")
        elif frame.flags & ~(
            APPROVE_SCOPE_MASK | FrameFlag.ATOMIC_BATCH
        ) != FrameFlag(0):
            raise InvalidFrameError("proof flags on a non-proof frame")

        if FrameFlag.APPROVE_EXECUTION in frame.flags:
            if isinstance(frame.to, Address) and frame.to != tx.sender:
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

        if frame.mode == FrameMode.VERIFY and frame.to == EXPIRY_VERIFIER:
            if has_expiry_verifier_frame:
                raise InvalidFrameError("multiple expiry verifier frames")
            has_expiry_verifier_frame = True
            if frame.flags != FrameFlag(0):
                raise InvalidFrameError("expiry verifier frame with flags")
            if frame.value != U256(0):
                raise InvalidFrameError("expiry verifier frame with value")
            if frame.gas_limits.state != U64(0):
                raise InvalidFrameError("expiry verifier frame with state gas")
            if len(frame_bytes(frame)) != EXPIRY_DATA_LENGTH:
                raise InvalidFrameError(
                    "expiry verifier frame data must be an expiry timestamp"
                )

    intrinsic = calculate_frame_transaction_intrinsic_cost(tx)
    standard_gas_limit = Uint(intrinsic.execution) + total_frame_gas
    max_gas = max(
        standard_gas_limit,
        Uint(intrinsic.calldata_floor) + total_frame_state_gas,
    )

    # The per-transaction gas cap of EIP-7825 bounds the execution
    # dimension alone: the intrinsic cost plus the frames' execution
    # budgets, with the calldata floor checked against the same cap.
    # State gas is bounded only by the encoding limit and the block's
    # state gas capacity.
    execution_gas_cap_usage = max(
        Uint(intrinsic.execution) + total_frame_execution_gas,
        Uint(intrinsic.calldata_floor),
    )
    if execution_gas_cap_usage > GasCosts.TX_MAX_GAS_LIMIT:
        raise TransactionGasLimitExceededError(
            "Derived execution gas limit exceeds TX_MAX_GAS_LIMIT"
        )

    return FrameTransactionValidation(
        intrinsic=intrinsic,
        standard_gas_limit=standard_gas_limit,
        max_gas=max_gas,
        signature_hash=compute_frame_signature_hash(tx),
    )


def calculate_frame_transaction_intrinsic_cost(
    tx: FrameTransaction,
) -> "IntrinsicGasCost":
    """
    Calculate the gas that is charged to the payer of a frame transaction
    before execution is started.

    The intrinsic cost is the base cost, the per-frame cost, the calldata
    cost of each frame's `data`, and the value transfer cost of each
    value-bearing frame with an explicit target other than the sender,
    covering the recipient balance write and transfer log. The proof in a
    [`PROOF`][p] frame's `data` is priced as if all non-zero, since the
    canonical signature hash commits only to its length, so a proof
    stripped under [EIP-8288] is charged as if inline.
    Unlike other transaction types, there is no recipient component:
    target access is paid during frame execution from each frame's own
    execution gas budget, and verifying a proof is paid from its proof
    frame's.

    The calldata floor of [EIP-7976] counts every charged byte uniformly
    and is anchored on the costs the transaction always pays regardless
    of execution — the base cost, the per-frame cost, and the value
    transfer cost — so it never undercuts the transaction's own
    intrinsic base.

    [EIP-7976]: https://eips.ethereum.org/EIPS/eip-7976
    [EIP-8288]: https://eips.ethereum.org/EIPS/eip-8288
    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    """  # noqa: E501
    from ..vm.gas import GasCosts
    from . import IntrinsicGasCost, count_tokens_in_data

    tokens = Uint(0)
    data_length = Uint(0)
    value_transfer_gas = Uint(0)
    for frame in tx.frames:
        data_length += frame_data_length(frame)
        if frame.mode == FrameMode.PROOF:
            claim = frame_claim(frame)
            tokens += count_tokens_in_data(claim)
            tokens += (frame_data_length(frame) - ulen(claim)) * Uint(4)
        else:
            tokens += count_tokens_in_data(frame_bytes(frame))
        if (
            frame.value > U256(0)
            and isinstance(frame.to, Address)
            and frame.to != tx.sender
        ):
            value_transfer_gas += GasCosts.TX_VALUE_COST

    # EIP-7976 floor tokens: all charged bytes count uniformly.
    floor_tokens = data_length * Uint(4)

    base_execution_gas = (
        GasCosts.TX_FRAME_INTRINSIC
        + ulen(tx.frames) * GasCosts.TX_PER_FRAME
        + value_transfer_gas
    )

    return IntrinsicGasCost(
        execution=ExecutionGas(
            base_execution_gas + tokens * GasCosts.TX_DATA_TOKEN_STANDARD
        ),
        calldata_floor=ExecutionGas(
            base_execution_gas + floor_tokens * GasCosts.TX_DATA_TOKEN_FLOOR
        ),
    )
