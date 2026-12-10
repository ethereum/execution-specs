"""
Frame transactions, the transaction type introduced in [EIP-8141].

A frame transaction expresses validity conditions, gas payment, and
execution as an explicit list of [`Frame`]s, each a unit of execution
with its own mode, target, and gas limit. Signatures and other proofs
are claims that leading [`PROOF`][p] frames prove with a verifier
before any other frame executes, while the proofs themselves lie beside
the frames.

[EIP-8141]: https://eips.ethereum.org/EIPS/eip-8141
[`Frame`]: ref:ethereum.forks.bogota.transactions.frame_transaction.Frame
[p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
"""  # noqa: E501

from dataclasses import dataclass
from enum import STRICT
from hashlib import sha256
from typing import TYPE_CHECKING, Annotated, Final, Tuple, final

from ethereum_types.bytes import Bytes, Bytes4, Bytes32
from ethereum_types.enum import UintEnum, UintFlag
from ethereum_types.frozen import slotted_freezable
from ethereum_types.numeric import U32, U64, U256, Uint, ulen

from ethereum.crypto.hash import Hash32, keccak256
from ethereum.exceptions import NonceOverflowError
from ethereum.state import Address
from ethereum.utils import ssz
from ethereum.utils.byte import left_pad_zero_bytes, right_pad_zero_bytes
from ethereum.utils.ssz import (
    ProgressiveSszContainer,
    SszContainer,
    compatible_union,
    progressive_byte_list,
    progressive_list,
    uint,
)

from ..exceptions import (
    BlobCountExceededError,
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

DOMAIN_FRAME_TX: Final[Bytes4] = Bytes4(bytes.fromhex("06000008"))
"""
Signing domain of the canonical signature hash of a frame transaction.
"""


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

    The frame is a [`ProofFrame`][pf], which holds the claim, while the
    proof lies in the transaction's proofs. A protocol verifier is
    evaluated natively and a contract verifier is called in the pure
    context; the transaction is invalid unless the claim holds. Proof
    frames lead the frame list.

    [pf]: ref:ethereum.forks.bogota.transactions.frame_transaction.ProofFrame
    """  # noqa: E501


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
class FrameGasAmounts(ProgressiveSszContainer):
    """
    A gas amount for each gas dimension: the budgets of a frame, or the
    gas a frame used.

    The two budgets of a frame are independent: neither dimension can
    fund charges of the other, and unused gas in one is not available to
    the other.

    Corresponds to `FrameGasAmounts` in [EIP-8141].

    [EIP-8141]: https://eips.ethereum.org/EIPS/eip-8141
    """

    ACTIVE_FIELDS = (1, 1)

    execution: U64
    """
    Execution gas.
    """

    state: U64
    """
    State gas ([EIP-8037]).

    [EIP-8037]: https://eips.ethereum.org/EIPS/eip-8037
    """


@final
@slotted_freezable
@dataclass
class ProofClaim(SszContainer):
    """
    The claim of a [`ProofFrame`]: its verifier attests that `key`
    authorizes `msg`.

    [`ProofFrame`]: ref:ethereum.forks.bogota.transactions.frame_transaction.ProofFrame
    """  # noqa: E501

    key: Bytes32
    """
    What the verifier checks the proof against, such as the signer or the
    proven program. Never zero; an address is left-padded.
    """

    msg: Bytes32
    """
    The message the proof covers. A zero `msg` stands for the canonical
    signature hash.
    """


@final
@slotted_freezable
@dataclass
class BasicFrame(ProgressiveSszContainer):
    """
    A frame that names its [`target`][t].

    [t]: ref:ethereum.forks.bogota.transactions.frame_transaction.BasicFrame.target
    """  # noqa: E501

    ACTIVE_FIELDS = (1, 1, 1, 1, 1, 1)

    mode: Annotated[FrameMode, uint(8)]
    """
    Purpose of this frame.

    Specifies the specific execution semantics this frame will execute with.
    """

    flags: Annotated[FrameFlag, uint(8)]
    """
    Enable optional frame or mode features.
    """

    target: Address
    """
    Destination or target account for the frame.
    """

    limits: FrameGasAmounts
    """
    The frame's gas budgets, one per gas dimension.
    """

    value: U256
    """
    Amount of ether (in wei) to transfer from the [`sender`][s] as part of the
    frame execution.

    [s]: ref:ethereum.forks.bogota.transactions.frame_transaction.BasicFrameTransactionPayload.sender
    """  # noqa: E501

    data: Annotated[Bytes, progressive_byte_list()]
    """
    The data payload of the frame, which can be used to call functions on
    contracts.
    """


@final
@slotted_freezable
@dataclass
class ImplicitTargetFrame(ProgressiveSszContainer):
    """
    A frame without a `target`, which executes at the transaction's
    [`sender`][s].

    [s]: ref:ethereum.forks.bogota.transactions.frame_transaction.BasicFrameTransactionPayload.sender
    """  # noqa: E501

    ACTIVE_FIELDS = (1, 1, 0, 1, 1, 1)

    mode: Annotated[FrameMode, uint(8)]
    """
    Purpose of this frame.
    """

    flags: Annotated[FrameFlag, uint(8)]
    """
    Enable optional frame or mode features.
    """

    limits: FrameGasAmounts
    """
    The frame's gas budgets, one per gas dimension.
    """

    value: U256
    """
    Amount of ether (in wei) to transfer from the sender as part of the
    frame execution.
    """

    data: Annotated[Bytes, progressive_byte_list()]
    """
    The data payload of the frame.
    """


@final
@slotted_freezable
@dataclass
class ProofFrame(ProgressiveSszContainer):
    """
    A [`PROOF`][p] frame, which proves its [`claim`][c] with the verifier
    at its `target`.

    It transfers no value and holds no `data`: the proof itself lies in the
    transaction's [`proofs`][ps], at the index of the frame, and the frame
    holds the proof's length.

    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    [c]: ref:ethereum.forks.bogota.transactions.frame_transaction.ProofFrame.claim
    [ps]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameTransaction.proofs
    """  # noqa: E501

    ACTIVE_FIELDS = (1, 1, 1, 1, 0, 0, 1, 1)

    mode: Annotated[FrameMode, uint(8)]
    """
    Purpose of this frame, which is [`PROOF`][p] in a valid transaction.

    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    """  # noqa: E501

    flags: Annotated[FrameFlag, uint(8)]
    """
    Frame features, which are zero in a valid transaction.
    """

    target: Address
    """
    The verifier of the claim.
    """

    limits: FrameGasAmounts
    """
    The frame's gas budgets, one per gas dimension.
    """

    claim: ProofClaim
    """
    The claim the frame proves.
    """

    proof_length: U32
    """
    The byte length of the frame's proof.
    """


Frame = Annotated[
    BasicFrame | ImplicitTargetFrame | ProofFrame,
    compatible_union(
        {0x01: BasicFrame, 0x02: ImplicitTargetFrame, 0x03: ProofFrame}
    ),
]
"""
Unit of execution defined in a [`FrameTransaction`][ft]: one of the frame
options.

[ft]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameTransaction
"""  # noqa: E501


@final
@slotted_freezable
@dataclass
class FrameTxFees(ProgressiveSszContainer):
    """
    The fee parameters of a [`FrameTransaction`][ftx].

    [ftx]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameTransaction
    """  # noqa: E501

    ACTIVE_FIELDS = (1, 1)

    max_fee: U256
    """
    The maximum total fee, in wei, that the sender is willing to pay for
    all of the transaction's execution, state, and blob gas.
    """

    max_priority_fee_per_gas: U256
    """
    The priority fee per gas that the sender is willing to pay.
    """


@final
@slotted_freezable
@dataclass
class BasicFrameTransactionPayload(ProgressiveSszContainer):
    """
    The part of a [`FrameTransaction`][ftx] that its canonical signature
    hash covers: everything but its proofs.

    [ftx]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameTransaction
    """  # noqa: E501

    ACTIVE_FIELDS = (1, 1, 1, 1, 1, 1, 1)

    chain_id: U256
    """
    The ID of the chain on which this transaction is executed.
    """

    nonce_keys: Annotated[Tuple[U256, ...], progressive_list()]
    """
    Reserved list of nonce keys, which must be empty.

    A later fork may let a transaction take its replay protection from
    keyed nonce sequences of its [`sender`][s] instead of the account
    nonce ([EIP-8250]). Reserving the list now keeps the encoding and
    canonical signature hash of a frame transaction unchanged when keys
    are allowed.

    [s]: ref:ethereum.forks.bogota.transactions.frame_transaction.BasicFrameTransactionPayload.sender
    [EIP-8250]: https://eips.ethereum.org/EIPS/eip-8250
    """  # noqa: E501

    nonce: U64
    """
    A scalar value equal to the number of transactions sent by the
    [`sender`][s].

    [s]: ref:ethereum.forks.bogota.transactions.frame_transaction.BasicFrameTransactionPayload.sender
    """  # noqa: E501

    sender: Address
    """
    Address of the account intended to be the sender of the transaction.
    """

    frames: Annotated[Tuple[Frame, ...], progressive_list()]
    """
    List of frames to execute.
    """

    fees: FrameTxFees
    """
    The transaction's fee parameters.
    """

    blob_versioned_hashes: Annotated[
        Tuple[VersionedHash, ...], progressive_list()
    ]
    """
    A tuple of objects that represent the versioned hashes of the blobs
    included in the transaction.
    """


TransactionPayload = Annotated[
    BasicFrameTransactionPayload,
    compatible_union({0x01: BasicFrameTransactionPayload}),
]
"""
The payload of a [`FrameTransaction`][ftx]: one of the payload options.

[ftx]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameTransaction
"""  # noqa: E501


@final
@slotted_freezable
@dataclass
class FrameTransaction(SszContainer):
    """
    Transaction type constructed from a series of frames, abstractly defining
    validity conditions and gas payment. Introduced in [EIP-8141].

    Its EIP-2718 payload is its SSZ serialization. The fields of its
    [`payload`][p] are read as fields of the transaction, as in
    `tx.sender`.

    [EIP-8141]: https://eips.ethereum.org/EIPS/eip-8141
    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameTransaction.payload
    """  # noqa: E501

    payload: TransactionPayload
    """
    Everything the canonical signature hash covers.
    """

    proofs: Annotated[
        Tuple[Annotated[Bytes, progressive_byte_list()], ...],
        progressive_list(),
    ]
    """
    The proof of each [`ProofFrame`], at the index of its frame.

    [`ProofFrame`]: ref:ethereum.forks.bogota.transactions.frame_transaction.ProofFrame
    """  # noqa: E501

    @property
    def chain_id(self) -> U256:
        """
        The ID of the chain on which this transaction is executed.
        """
        return self.payload.chain_id

    @property
    def nonce_keys(self) -> Tuple[U256, ...]:
        """
        The reserved nonce keys.
        """
        return self.payload.nonce_keys

    @property
    def nonce(self) -> U64:
        """
        The nonce of the sender.
        """
        return self.payload.nonce

    @property
    def sender(self) -> Address:
        """
        The sender of the transaction.
        """
        return self.payload.sender

    @property
    def frames(self) -> Tuple[Frame, ...]:
        """
        The frames to execute.
        """
        return self.payload.frames

    @property
    def fees(self) -> FrameTxFees:
        """
        The fee parameters.
        """
        return self.payload.fees

    @property
    def blob_versioned_hashes(self) -> Tuple[VersionedHash, ...]:
        """
        The versioned hashes of the transaction's blobs.
        """
        return self.payload.blob_versioned_hashes


def frame_target(frame: Frame) -> Address | None:
    """
    Return the `target` a frame names, or `None` for an
    [`ImplicitTargetFrame`][itf].

    [itf]: ref:ethereum.forks.bogota.transactions.frame_transaction.ImplicitTargetFrame
    """  # noqa: E501
    if isinstance(frame, ImplicitTargetFrame):
        return None
    return frame.target


def resolve_frame_target(tx: FrameTransaction, frame: Frame) -> Address:
    """
    Resolve the account a frame executes at: a frame without a `target`
    resolves to the transaction's sender in every mode.
    """
    target = frame_target(frame)
    if target is None:
        return tx.sender
    return target


def frame_value(frame: Frame) -> U256:
    """
    Return the value a frame transfers, which is zero for a
    [`ProofFrame`][pf].

    [pf]: ref:ethereum.forks.bogota.transactions.frame_transaction.ProofFrame
    """  # noqa: E501
    if isinstance(frame, ProofFrame):
        return U256(0)
    return frame.value


def resolve_claim(
    frame: ProofFrame, signature_hash: Hash32
) -> Tuple[Bytes32, Bytes32]:
    """
    Return the `key` and `msg` of a [`ProofFrame`][pf]'s claim,
    substituting the canonical signature hash for a zero `msg`.

    [pf]: ref:ethereum.forks.bogota.transactions.frame_transaction.ProofFrame
    """  # noqa: E501
    key = frame.claim.key
    msg = frame.claim.msg
    if msg == Bytes32(b"\x00" * 32):
        msg = signature_hash
    return key, msg


def proof_frame_input(
    tx: FrameTransaction, index: int, signature_hash: Hash32
) -> Bytes:
    """
    Return the input of the [`ProofFrame`][pf] at `index`: its resolved
    claim followed by its proof, `key || msg || proof`.

    [pf]: ref:ethereum.forks.bogota.transactions.frame_transaction.ProofFrame
    """  # noqa: E501
    frame = tx.frames[index]
    assert isinstance(frame, ProofFrame)
    key, msg = resolve_claim(frame, signature_hash)
    return key + msg + tx.proofs[index]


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

    The three are compared as whole words with a proof frame's target,
    left-padded, and with the `key` and `msg` that [`resolve_claim`][rc]
    returns for it. `msg` is thus the message the verifier checked: a
    claim over the canonical signature hash is matched by that hash, and
    a zero `msg` only by a claim over the digest zero. The result depends
    on the set of claims the proof frames prove, not on their order, on
    how many prove the same claim, or on their proofs.

    A transaction is valid only if every claim holds, and the proof frames
    run before any other frame, so code testing for a claim can treat it
    as verified.

    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    [rc]: ref:ethereum.forks.bogota.transactions.frame_transaction.resolve_claim
    """  # noqa: E501
    for frame in tx.frames:
        if not isinstance(frame, ProofFrame):
            continue
        frame_verifier = left_pad_zero_bytes(frame.target, 32)
        frame_key, frame_msg = resolve_claim(frame, signature_hash)
        if (verifier, key, msg) == (frame_verifier, frame_key, frame_msg):
            return True
    return False


@final
@slotted_freezable
@dataclass
class SigningData(SszContainer):
    """
    The object that a signature over an SSZ object signs ([EIP-6493]):
    the object's root, bound to a domain.

    [EIP-6493]: https://eips.ethereum.org/EIPS/eip-6493
    """

    object_root: Bytes32
    """
    The `hash_tree_root` of the signed object.
    """

    domain: Bytes32
    """
    The signing domain.
    """


def compute_frame_signature_hash(tx: FrameTransaction) -> Hash32:
    """
    Compute the canonical signature hash of a frame transaction.

    The hash covers the transaction's [`payload`][p] in the domain
    [`DOMAIN_FRAME_TX`][d], with the SSZ signature scheme of [EIP-6493].
    The proofs lie beside the payload, so the hash commits only to the
    length of each proof, which its [`ProofFrame`][pf] holds. A proof over
    the canonical hash cannot commit to its own bytes, but committing to
    their length fixes what the payer is charged for them. The proof
    bytes themselves are left unsigned, so code relies on the claims a
    transaction proves, never on which proof it carries.

    [EIP-6493]: https://eips.ethereum.org/EIPS/eip-6493
    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameTransaction.payload
    [d]: ref:ethereum.forks.bogota.transactions.frame_transaction.DOMAIN_FRAME_TX
    [pf]: ref:ethereum.forks.bogota.transactions.frame_transaction.ProofFrame
    """  # noqa: E501
    signing_data = SigningData(
        object_root=ssz.hash_tree_root(tx.payload, TransactionPayload),
        domain=Bytes32(right_pad_zero_bytes(DOMAIN_FRAME_TX, 32)),
    )
    return Hash32(sha256(ssz.encode(signing_data)).digest())


def decode_frame_transaction(data: Bytes) -> FrameTransaction:
    """
    Decode a frame transaction from its EIP-2718 payload, which must be
    the transaction's serialization.

    A decoder can accept data that is not the canonical serialization of
    the value it yields, so the value is encoded again and compared.
    """
    try:
        tx = ssz.decode(FrameTransaction, data)
    except Exception as e:
        raise InvalidFrameError("invalid frame transaction encoding") from e
    if ssz.encode(tx) != data:
        raise InvalidFrameError("non-canonical frame transaction encoding")
    return tx


def compute_frame_transaction_hash(tx: FrameTransaction) -> Hash32:
    """
    Compute the identifying hash of a frame transaction: the hash of its
    type followed by its `hash_tree_root`.

    The root covers the [`payload`][p], over which the canonical signature
    hash is computed, and the root of each proof, in frame order.
    Replacing a proof therefore changes this hash even though the
    canonical signature hash does not commit to it, while a proof known
    only by its root still reproduces it.

    `TXPARAM` returns the canonical signature hash, not this hash.

    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameTransaction.payload
    """  # noqa: E501
    return keccak256(b"\x06" + ssz.hash_tree_root(tx))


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
    any other frame executes, and the proof of each is the transaction's
    proof at the frame's index. A proof frame sets no flags, its state
    gas budget is zero, its claim's `key` is not zero, and it holds the
    length of its proof.

    This relies on [`validate_frame_transaction`][v] having checked that
    the transaction holds exactly one proof per proof frame: as the proof
    frames lead the list, the frame's index is then also the index of its
    proof.

    [p]: ref:ethereum.forks.bogota.transactions.frame_transaction.FrameMode.PROOF
    [v]: ref:ethereum.forks.bogota.transactions.frame_transaction.validate_frame_transaction
    """  # noqa: E501
    frame = tx.frames[index]
    assert isinstance(frame, ProofFrame)
    if index > 0 and tx.frames[index - 1].mode != FrameMode.PROOF:
        raise InvalidFrameError("proof frames must lead the frame list")
    if frame.flags != FrameFlag(0):
        raise InvalidFrameError("invalid flags for a proof frame")
    if frame.limits.state != U64(0):
        raise InvalidFrameError("proof frame with state gas")
    if frame.claim.key == Bytes32(b"\x00" * 32):
        raise InvalidFrameError("proof frame key cannot be zero")
    if ulen(tx.proofs[index]) != Uint(frame.proof_length):
        raise InvalidFrameError("proof length mismatch")


def validate_frame_transaction(
    tx: FrameTransaction,
) -> FrameTransactionValidation:
    """
    Check the statically determinable validity constraints of a frame
    transaction and derive its gas anchors.

    Constraints on individual fields — frame modes, reserved flag bits,
    and field widths — are mostly enforced by their types while the
    transaction is decoded. Checked here instead are the reserved nonce
    keys, which must be empty, the nonce upper bound, which is tighter
    than its type, the frame option each mode takes, the flags each mode
    may set, and the constraints that span several fields.

    A frame transaction has no gas limit field; its two gas anchors are
    derived instead. The per-transaction gas cap of [EIP-7825] bounds
    the transaction's execution dimension — the larger of its intrinsic
    cost plus the frames' execution gas budgets and its calldata floor —
    while state gas budgets are exempt from the cap.

    [EIP-7825]: https://eips.ethereum.org/EIPS/eip-7825
    """
    from ..vm.gas import GasCosts
    from . import BLOB_COUNT_LIMIT, VERSIONED_HASH_VERSION_KZG

    if len(tx.nonce_keys) != 0:
        raise InvalidFrameError("nonce keys must be empty")

    if tx.nonce >= U64.MAX_VALUE:
        raise NonceOverflowError("Nonce too high")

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

    proof_frame_count = sum(
        1 for frame in tx.frames if frame.mode == FrameMode.PROOF
    )
    if len(tx.proofs) != proof_frame_count:
        raise InvalidFrameError("one proof per proof frame")

    has_expiry_verifier_frame = False
    total_frame_gas = Uint(0)
    total_frame_execution_gas = Uint(0)
    total_frame_state_gas = Uint(0)
    for index, frame in enumerate(tx.frames):
        if isinstance(frame, ProofFrame) != (frame.mode == FrameMode.PROOF):
            raise InvalidFrameError("frame option does not match its mode")

        total_frame_execution_gas += Uint(frame.limits.execution)
        total_frame_state_gas += Uint(frame.limits.state)
        total_frame_gas += Uint(frame.limits.execution) + Uint(
            frame.limits.state
        )
        if total_frame_gas > Uint(U64.MAX_VALUE):
            raise InvalidFrameError("total frame gas overflows")

        if frame.mode != FrameMode.SENDER and frame_value(frame) != U256(0):
            raise InvalidFrameError("only sender frames can transfer value")

        if frame.mode == FrameMode.PROOF:
            validate_proof_frame(tx, index)

        if FrameFlag.APPROVE_EXECUTION in frame.flags:
            target = frame_target(frame)
            if target is not None and target != tx.sender:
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

        if (
            frame.mode == FrameMode.VERIFY
            and frame_target(frame) == EXPIRY_VERIFIER
        ):
            assert isinstance(frame, BasicFrame)
            if has_expiry_verifier_frame:
                raise InvalidFrameError("multiple expiry verifier frames")
            has_expiry_verifier_frame = True
            if frame.flags != FrameFlag(0):
                raise InvalidFrameError("expiry verifier frame with flags")
            if frame.value != U256(0):
                raise InvalidFrameError("expiry verifier frame with value")
            if frame.limits.state != U64(0):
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


def calculate_frame_transaction_intrinsic_cost(
    tx: FrameTransaction,
) -> "IntrinsicGasCost":
    """
    Calculate the gas that is charged to the payer of a frame transaction
    before execution is started.

    The intrinsic cost is the base cost, the per-frame cost, the calldata
    cost of each frame's `data`, and the value transfer cost of each
    value-bearing frame with an explicit target other than the sender,
    covering the recipient balance write and transfer log. A
    [`ProofFrame`][pf] is priced for its claim and its proof, and its proof
    is priced as if all non-zero, since the canonical signature hash
    commits only to its length.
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
    [pf]: ref:ethereum.forks.bogota.transactions.frame_transaction.ProofFrame
    """  # noqa: E501
    from ..vm.gas import GasCosts
    from . import IntrinsicGasCost, count_tokens_in_data

    tokens = Uint(0)
    data_length = Uint(0)
    value_transfer_gas = Uint(0)
    for index, frame in enumerate(tx.frames):
        if isinstance(frame, ProofFrame):
            claim = frame.claim.key + frame.claim.msg
            proof_length = ulen(tx.proofs[index])
            tokens += count_tokens_in_data(claim)
            tokens += proof_length * Uint(4)
            data_length += ulen(claim) + proof_length
        else:
            tokens += count_tokens_in_data(frame.data)
            data_length += ulen(frame.data)
        target = frame_target(frame)
        if (
            frame_value(frame) > U256(0)
            and target is not None
            and target != tx.sender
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
