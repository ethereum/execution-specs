"""Helpers for EIP-8141 frame transaction tests."""

from pathlib import Path
from typing import (
    Callable,
    Dict,
    List,
    NamedTuple,
    Optional,
    Sequence,
)

from execution_testing import (
    EOA,
    Address,
    Bytes,
    Fork,
    Frame,
    Hash,
    Op,
    Transaction,
)
from pydantic import BaseModel, ConfigDict, TypeAdapter
from pydantic.alias_generators import to_camel

from .spec import Spec

MAX_FLOOR_PADDING = 1 << 16
"""Upper bound of the floor-binding padding search, far above any case."""


def floor_binding_padding(floor_binds: Callable[[int], bool]) -> int:
    """
    Return the fewest bytes of frame data for which `floor_binds` holds.

    With that padding the calldata floor binds by the smallest margin the
    data allows, and one byte less leaves it unbound, so a client that
    miscounts the charged data by a single byte charges the wrong side.
    """
    low, high = 0, MAX_FLOOR_PADDING
    assert not floor_binds(low) and floor_binds(high)
    while high - low > 1:
        middle = (low + high) // 2
        if floor_binds(middle):
            high = middle
        else:
            low = middle
    return high


def expiry_verifier_gas(fork: Fork) -> int:
    """
    Return the execution gas the verifier draws accepting its expiry.

    Its rejecting paths are never priced: a reverting `VERIFY` frame
    invalidates the whole transaction, which then reports no receipt.
    """
    accepting = (
        Op.PUSH1[0x08]
        + Op.CALLDATASIZE
        + Op.EQ
        + Op.PUSH1[0x0A]
        + Op.JUMPI
        + Op.JUMPDEST
        + Op.PUSH0
        + Op.CALLDATALOAD
        + Op.PUSH1[0xC0]
        + Op.SHR
        + Op.TIMESTAMP
        + Op.GT
        + Op.PUSH1[0x16]
        + Op.JUMPI
        + Op.STOP
    )
    return accepting.execution_cost(fork)


APPROVE_ALL = Op.APPROVE(0, 0, Spec.APPROVE_EXECUTION_AND_PAYMENT)
"""Approve execution and payment, returning no data."""

CALL_VALUE = 1
"""
Wei a test's `CALL` or `CALLCODE` sends along. An account the call must
be able to pay from is funded with exactly this much.
"""

CURRENT_FRAME_INDEX = Op.TXPARAM(Spec.TXPARAM_CURRENT_FRAME_INDEX)
"""Push the executing frame's index, which keys per-frame records."""

BASE_FEE = 7
"""Base fee of the block a fee-sensitive test's transaction lands in."""

PRIORITY_FEE = 5
"""Tip per gas a fee-sensitive test's transaction asks for when it tips."""


class FeeBudget(NamedTuple):
    """The amounts §Fee budget derives for a frame transaction."""

    max_gas: int
    """The gas limit in both dimensions, which the fee budget prices."""

    required_max_fee: int
    """`max_gas` at the base fee plus the blob gas at the blob base fee."""

    max_cost: int
    """`required_max_fee` plus the tip room: what the payer escrows."""


def as_sent(sender: EOA | Address, frames: Sequence[Frame]) -> List[Frame]:
    """
    Return `frames` as `sender`'s transaction carries them: with the
    sender's leading proof frame when they hold none and the sender holds
    a key.
    """
    tx = Transaction(
        sender=sender if isinstance(sender, EOA) else EOA(sender),
        nonce=0,
        frames=list(frames),
    )
    assert tx.frames is not None
    return tx.frames


def fee_budget(
    fork: Fork,
    sender: EOA | Address,
    frames: Sequence[Frame],
    *,
    max_priority_fee_per_gas: int = 0,
    max_fee: Optional[int] = None,
    blob_count: int = 0,
    excess_blob_gas: int = 0,
) -> FeeBudget:
    """
    Return the fee budget of `sender`'s transaction with `frames` at
    `BASE_FEE`. Frames holding no proof frame get the sender's leading
    proof frame, as the transaction adds it (none for a contract
    sender); `max_fee` defaults to room for the full tip. Pass resolved
    frames, such as `tx.frames` after `resolve_frames`.
    """
    frames = as_sent(sender, frames)
    max_gas = fork.frame_transaction_intrinsic_cost_calculator()(
        frames=frames, sender=sender
    )
    blob_gas = blob_count * fork.blob_gas_per_blob()
    blob_base_fee = fork.blob_gas_price_calculator()(
        excess_blob_gas=excess_blob_gas
    )
    required_max_fee = max_gas * BASE_FEE + blob_gas * blob_base_fee
    full_tip = max_priority_fee_per_gas * max_gas
    if max_fee is None:
        max_fee = required_max_fee + full_tip
    max_cost = required_max_fee + min(full_tip, max_fee - required_max_fee)
    return FeeBudget(max_gas, required_max_fee, max_cost)


class TransactionHashVectorModel(BaseModel):
    """
    Base of the transaction hash vector models: camelCase keys, as the
    EIP writes them, and no unknown key, so that a change to the EIP's
    schema fails the load instead of going unread.
    """

    model_config = ConfigDict(alias_generator=to_camel, extra="forbid")


class TransactionHashVectorProofInput(TransactionHashVectorModel):
    """
    A proof as a partially stripped transaction supplies it: by its
    digest alone, or by its bytes.
    """

    digest: Optional[Hash] = None
    proof: Optional[Bytes] = None


class TransactionHashVectorPartial(TransactionHashVectorModel):
    """
    A vector's transaction with its proofs supplied apart: the signing
    preimage, and each proof frame's proof, by digest or by bytes.
    """

    signing_preimage: Bytes
    proof_inputs: List[TransactionHashVectorProofInput]


class TransactionHashVector(TransactionHashVectorModel):
    """One of the EIP's transaction hash vectors."""

    name: str
    raw_transaction: Bytes
    sig_hash: Hash
    proof_digests: List[Hash]
    witness_hash: Hash
    tx_hash: Hash
    partial: Optional[TransactionHashVectorPartial] = None


TRANSACTION_HASH_VECTORS_PATH = (
    Path(__file__).parent / "transaction_hash_vectors.json"
)
"""
The EIP's transaction hash vectors: a copy of its
`assets/eip-8141/transaction-hash-vectors.json`.
"""


def load_transaction_hash_vectors() -> Dict[str, TransactionHashVector]:
    """Return the EIP's transaction hash vectors, by name."""
    vectors = TypeAdapter(List[TransactionHashVector]).validate_json(
        TRANSACTION_HASH_VECTORS_PATH.read_text()
    )
    return {vector.name: vector for vector in vectors}
