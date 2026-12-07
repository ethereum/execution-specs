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

from ethereum_rlp import Extended, rlp
from ethereum_types.bytes import Bytes, Bytes0, Bytes32
from ethereum_types.enum import UintEnum, UintFlag
from ethereum_types.frozen import slotted_freezable
from ethereum_types.numeric import U64, U256, Uint, ulen

from ethereum.crypto.hash import Hash32, keccak256
from ethereum.exceptions import NonceOverflowError
from ethereum.state import Address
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

NONCE_MANAGER: Final[Address] = Address(
    bytes.fromhex("8250968c12e01a19d6f667b9b2f3b3a4d0e51cb7")
)
"""
Address of the nonce manager contract, whose storage holds the
keyed nonce sequences of every sender (see [`nonce_slot`][ns]).

The nonce manager is an ordinary contract, deployed by the pre-signed
creation transaction that [EIP-8250] publishes, from a synthetic sender
whose only transaction it is. The protocol does not install it, and it
must already be in the state when the fork activates. On a chain
without it, every keyed transaction is invalid (see
[`NONCE_MANAGER_CODE`][nmc]).

[EIP-8250]: https://eips.ethereum.org/EIPS/eip-8250
[ns]: ref:ethereum.forks.bogota.keyed_nonces.nonce_slot
[nmc]: ref:ethereum.forks.bogota.transactions.frame_transaction.NONCE_MANAGER_CODE
"""  # noqa: E501

NONCE_MANAGER_CODE: Final[Bytes] = Bytes(bytes.fromhex("60006000fd"))
"""
Canonical runtime code of [`NONCE_MANAGER`][nm], which reverts on every
ordinary call: only the protocol writes keyed nonces.

A keyed transaction is valid only while the nonce manager holds this
code. Once deployed, the code can never be removed, so the check only
rejects keyed transactions on a chain that activated the fork without
the nonce manager.

[nm]: ref:ethereum.forks.bogota.transactions.frame_transaction.NONCE_MANAGER
"""  # noqa: E501

MAX_NONCE_KEYS: Final[Uint] = Uint(16)
"""
Maximum number of nonce keys a [`FrameTransaction`][ftx] may select.

[ftx]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameTransaction
"""  # noqa: E501

MAX_NONCE_SEQ: Final[U64] = U64.MAX_VALUE
"""
The single-use nonce sequence. A keyed transaction at this sequence
requires every selected key to be unused and exhausts each of them; a
key holding this sequence can never be selected again.
"""

LEGACY_NONCE_KEYS: Final[Tuple[U256, ...]] = ()
"""
The empty nonce key set, selecting the sender's account nonce rather
than keyed nonce sequences held by the nonce manager.
"""

RECENT_ROOT_ADDRESS: Final[Address] = Address(
    bytes.fromhex("8272d9679689ea2f307140cdf9002d27dc00ffff")
)
"""
Address of the recent root contract of [EIP-8272].

[EIP-8272]: https://eips.ethereum.org/EIPS/eip-8272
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

    PROOF = Uint(3)
    """
    Prove a claim with the verifier at the frame's target.

    The frame's data holds the claim, `key || msg`, followed by the proof.
    A protocol verifier is evaluated natively and a contract verifier is
    called in the pure context; the transaction is invalid unless the
    claim holds. Proof frames lead the frame list.
    """

    ASSERT = Uint(4)
    """
    Assert the transaction's outcome, as defined by [EIP-7906].

    `ASSERT` frames execute read-only as a trailing suffix of the
    transaction's frames, after the execution body, and are the only
    context in which the transaction-diff instructions are valid. A
    failing `ASSERT` frame reverts the execution body without
    invalidating the transaction.

    [EIP-7906]: https://eips.ethereum.org/EIPS/eip-7906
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


APPROVE_SCOPE_MASK: Final[FrameFlag] = (
    FrameFlag.APPROVE_PAYMENT | FrameFlag.APPROVE_EXECUTION
)
"""
The flag bits holding a frame's allowed approval scope.
"""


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
    The nonce domains the transaction consumes, sharing one
    [`nonce_seq`][ns].

    [`LEGACY_NONCE_KEYS`][lnk] selects the [`sender`][s]'s account nonce;
    any other set selects independent sequences held by the nonce
    manager (see [`current_nonce_seq`][cns]).

    [ns]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameTransaction.nonce_seq
    [lnk]: ref:ethereum.forks.bogota.transactions.frame_transaction.LEGACY_NONCE_KEYS
    [s]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameTransaction.sender
    [cns]: ref:ethereum.forks.bogota.keyed_nonces.current_nonce_seq
    """  # noqa: E501

    nonce_seq: U64
    """
    The sequence number every selected nonce key must currently hold.
    """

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


def resolve_claim(
    frame: Frame, signature_hash: Hash32
) -> Tuple[Bytes32, Bytes32, Bytes]:
    """
    Split a [`PROOF`][p] frame's data into its `key`, `msg` and proof,
    substituting the canonical signature hash for a zero `msg`.

    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    """  # noqa: E501
    key = Bytes32(frame.data[0:32])
    msg = Bytes32(frame.data[32:PROOF_CLAIM_LENGTH])
    proof = frame.data[PROOF_CLAIM_LENGTH:]
    if msg == Bytes32(b"\x00" * 32):
        msg = signature_hash
    return key, msg, proof


def proves_claim(
    tx: FrameTransaction,
    signature_hash: Hash32,
    verifier: Bytes32,
    key: Bytes32,
    msg: Bytes32,
) -> bool:
    """
    Check whether some [`PROOF`][p] frame of the transaction proves the
    claim `(verifier, key, msg)`.

    The three are compared as whole words with a proof frame's resolved
    target, left-padded, and with the `key` and `msg` that
    [`resolve_claim`][rc] returns for it. `msg` is thus the message the
    verifier checked: a claim over the canonical signature hash is matched
    by that hash, and a zero `msg` only by a claim over the digest zero.
    The result depends on the set of claims the proof frames prove, not on
    their order, on how many prove the same claim, or on their proofs.

    A transaction is valid only if every claim holds, and the proof frames
    run before any other frame, so code testing for a claim can treat it
    as verified.

    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    [rc]: ref:ethereum.forks.bogota.transactions.frame_transaction.resolve_claim
    """  # noqa: E501
    for frame in tx.frames:
        if frame.mode != FrameMode.PROOF:
            continue
        frame_verifier = left_pad_zero_bytes(
            resolve_frame_target(tx, frame), 32
        )
        frame_key, frame_msg, _ = resolve_claim(frame, signature_hash)
        if (verifier, key, msg) == (frame_verifier, frame_key, frame_msg):
            return True
    return False


def compute_frame_signature_hash(tx: FrameTransaction) -> Hash32:
    """
    Compute the canonical signature hash of a frame transaction.

    The proof of every [`PROOF`][p] frame is elided: the frame's `data`
    is replaced by the list of its 64-byte claim and its proof's length,
    an unsigned integer, followed, for a frame with
    [`PROOF_COMMIT`][pc], by the proof's keccak256 digest. A proof over
    the canonical hash cannot commit to its own bytes, but committing to
    their length fixes what the payer is charged for them.

    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    [pc]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameFlag.PROOF_COMMIT
    """  # noqa: E501
    frames = []
    for frame in tx.frames:
        data: Extended = frame.data
        if frame.mode == FrameMode.PROOF:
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
        tx.nonce_keys,
        tx.nonce_seq,
        tx.sender,
        tuple(frames),
        tx.fees,
        tx.blob_versioned_hashes,
    )
    return keccak256(b"\x06" + rlp.encode(elided_tx))


def compute_frame_transaction_hash(tx: FrameTransaction) -> Hash32:
    """
    Compute the identifying hash of a frame transaction, which binds its
    canonical signature hash to the proofs of its [`PROOF`][p] frames.

    Each proof frame contributes the keccak256 digest of its proof, in
    frame order, whether or not the frame sets [`PROOF_COMMIT`][pc], and
    the digests are hashed together into the witness hash. Replacing a
    proof therefore changes this hash even where the canonical signature
    hash does not commit to it, while a proof known only by its digest
    still reproduces it.

    This hash identifies the transaction outside of consensus. The
    transactions trie stores the transaction's typed encoding, and
    `TXPARAM` returns the canonical signature hash.

    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    [pc]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameFlag.PROOF_COMMIT
    """  # noqa: E501
    proof_digests = b""
    for frame in tx.frames:
        if frame.mode == FrameMode.PROOF:
            proof_digests += keccak256(frame.data[PROOF_CLAIM_LENGTH:])
    witness_hash = keccak256(proof_digests)

    return keccak256(
        b"\x06" + rlp.encode((compute_frame_signature_hash(tx), witness_hash))
    )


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

    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    """  # noqa: E501
    frame = tx.frames[index]
    if index > 0 and tx.frames[index - 1].mode != FrameMode.PROOF:
        raise InvalidFrameError("proof frames must lead the frame list")
    if frame.flags & ~FrameFlag.PROOF_COMMIT != FrameFlag(0):
        raise InvalidFrameError("invalid flags for a proof frame")
    if frame.gas_limits.state != U64(0):
        raise InvalidFrameError("proof frame with state gas")
    if len(frame.data) < PROOF_CLAIM_LENGTH:
        raise InvalidFrameError("proof frame data must hold a claim")
    if frame.data[0:32] == b"\x00" * 32:
        raise InvalidFrameError("proof frame key cannot be zero")
    if (
        FrameFlag.PROOF_COMMIT in frame.flags
        and frame.data[32:PROOF_CLAIM_LENGTH] == b"\x00" * 32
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
    several fields, including [EIP-7906]'s rule that `ASSERT` frames
    form a trailing suffix of the frame list.

    [EIP-7906]: https://eips.ethereum.org/EIPS/eip-7906

    A frame transaction has no gas limit field; its two gas anchors are
    derived instead. The per-transaction gas cap of [EIP-7825] bounds
    the transaction's execution dimension — the larger of its intrinsic
    cost plus the frames' execution gas budgets and its calldata floor —
    while state gas budgets are exempt from the cap.

    [EIP-7825]: https://eips.ethereum.org/EIPS/eip-7825
    """
    from ..vm.gas import GasCosts
    from . import BLOB_COUNT_LIMIT, VERSIONED_HASH_VERSION_KZG

    if tx.nonce_keys == LEGACY_NONCE_KEYS and tx.nonce_seq == MAX_NONCE_SEQ:
        raise NonceOverflowError("Nonce too high")
    validate_nonce_keys(tx.nonce_keys)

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
    has_assert_frame = False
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
        elif frame.flags & ~(
            APPROVE_SCOPE_MASK | FrameFlag.ATOMIC_BATCH
        ) != FrameFlag(0):
            raise InvalidFrameError("proof flags on a non-proof frame")

        # EIP-7906: `ASSERT` frames form a contiguous trailing suffix
        # of the frame list, so the diff they observe is the
        # transaction's final outcome.
        if frame.mode == FrameMode.ASSERT:
            has_assert_frame = True
        elif has_assert_frame:
            raise InvalidFrameError(
                "frame after an ASSERT frame is not ASSERT"
            )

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
            # The flag is valid only on `DEFAULT` and `SENDER` frames, and
            # no batch may end on an `ASSERT` frame, so unrolling a failed
            # batch can never skip an assertion.
            if frame.mode == FrameMode.ASSERT:
                raise InvalidFrameError(
                    "ASSERT frames cannot have atomic flag"
                )
            if index + 1 >= len(tx.frames):
                raise InvalidFrameError("last frame cannot have atomic flag")
            if tx.frames[index + 1].mode == FrameMode.VERIFY:
                raise InvalidFrameError(
                    "atomic batches cannot contain verify frames"
                )
            if tx.frames[index + 1].mode == FrameMode.ASSERT:
                raise InvalidFrameError(
                    "atomic batches cannot contain ASSERT frames"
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
            if len(frame.data) != EXPIRY_DATA_LENGTH:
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


def validate_nonce_keys(nonce_keys: Tuple[U256, ...]) -> None:
    """
    Check that a transaction selects a well-formed set of nonce keys.

    The set holds at most [`MAX_NONCE_KEYS`][mnk] keys in strictly
    increasing order, so each set has one canonical encoding. The empty
    set, [`LEGACY_NONCE_KEYS`][lnk], selects the sender's account nonce;
    the zero key is an ordinary keyed nonce.

    [mnk]: ref:ethereum.forks.bogota.transactions.frame_transaction.MAX_NONCE_KEYS
    [lnk]: ref:ethereum.forks.bogota.transactions.frame_transaction.LEGACY_NONCE_KEYS
    """  # noqa: E501
    if ulen(nonce_keys) > MAX_NONCE_KEYS:
        raise InvalidFrameError("invalid nonce key count")
    for previous, key in zip(nonce_keys, nonce_keys[1:], strict=False):
        if key <= previous:
            raise InvalidFrameError("nonce keys not strictly increasing")


def nonce_keys_hash(tx: FrameTransaction) -> Hash32:
    """
    Return the commitment to the transaction's nonce key set exposed to
    the EVM: the hash of the key count followed by every key, each as a
    32-byte big-endian word.
    """
    words = [U256(len(tx.nonce_keys)).to_be_bytes32()]
    words.extend(nonce_key.to_be_bytes32() for nonce_key in tx.nonce_keys)
    return keccak256(b"".join(words))


def nonce_calldata(tx: FrameTransaction) -> Bytes:
    """
    Return the nonce-field bytes priced as transaction data.

    A keyed single-use sequence is encoded and signed but exempt from
    data pricing, so using it is not more expensive than a small
    sequential nonce.
    """
    priced_sequence = (
        b""
        if tx.nonce_keys and tx.nonce_seq == MAX_NONCE_SEQ
        else rlp.encode(tx.nonce_seq)
    )
    return rlp.encode(tx.nonce_keys) + priced_sequence


def calculate_frame_transaction_intrinsic_cost(
    tx: FrameTransaction,
) -> "IntrinsicGasCost":
    """
    Calculate the gas that is charged to the payer of a frame transaction
    before execution is started.

    The intrinsic cost is the base cost, the per-frame cost, the calldata
    cost of each frame's `data` and the encoding of the nonce fields
    (see [`nonce_calldata`][nc]), the value transfer cost of each
    value-bearing frame with an explicit target other than the sender,
    covering the recipient balance write and transfer log, and the
    keyed nonce access cost of each nonce key (see
    [`KEYED_NONCE_ACCESS`][kna]), covering the read and write of its
    slot. The proof in a [`PROOF`][p] frame's `data` is priced as if
    all non-zero, since the canonical signature hash commits only to
    its length.
    Unlike other transaction types, there is no recipient component:
    target access is paid during frame execution from each frame's own
    execution gas budget, and verifying a proof is paid from its proof
    frame's.

    The calldata floor of [EIP-7976] counts every charged byte uniformly
    and is anchored on the costs the transaction always pays regardless
    of execution — the base cost, the per-frame cost, the value
    transfer cost, and the keyed nonce access cost — so it never
    undercuts the transaction's own intrinsic base.

    [EIP-7976]: https://eips.ethereum.org/EIPS/eip-7976
    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    [nc]: ref:ethereum.forks.bogota.transactions.frame_transaction.nonce_calldata
    [kna]: ref:ethereum.forks.bogota.vm.gas.GasCosts.KEYED_NONCE_ACCESS
    """  # noqa: E501
    from ..vm.gas import GasCosts
    from . import IntrinsicGasCost, count_tokens_in_data

    nonce_data = nonce_calldata(tx)
    tokens = count_tokens_in_data(nonce_data)
    data_length = ulen(nonce_data)
    value_transfer_gas = Uint(0)
    for frame in tx.frames:
        if frame.mode == FrameMode.PROOF:
            proof_length = ulen(frame.data[PROOF_CLAIM_LENGTH:])
            tokens += count_tokens_in_data(frame.data[:PROOF_CLAIM_LENGTH])
            tokens += proof_length * Uint(4)
        else:
            tokens += count_tokens_in_data(frame.data)
        data_length += ulen(frame.data)
        if (
            frame.value > U256(0)
            and isinstance(frame.to, Address)
            and frame.to != tx.sender
        ):
            value_transfer_gas += GasCosts.TX_VALUE_COST

    # EIP-7976 floor tokens: all charged bytes count uniformly.
    floor_tokens = data_length * Uint(4)

    keyed_nonce_access_gas = ulen(tx.nonce_keys) * GasCosts.KEYED_NONCE_ACCESS

    base_execution_gas = (
        GasCosts.TX_FRAME_INTRINSIC
        + ulen(tx.frames) * GasCosts.TX_PER_FRAME
        + value_transfer_gas
        + keyed_nonce_access_gas
    )

    return IntrinsicGasCost(
        execution=ExecutionGas(
            base_execution_gas + tokens * GasCosts.TX_DATA_TOKEN_STANDARD
        ),
        calldata_floor=ExecutionGas(
            base_execution_gas + floor_tokens * GasCosts.TX_DATA_TOKEN_FLOOR
        ),
    )
