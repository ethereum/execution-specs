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
    FrameSettlement,
    GasConsumer,
    Hash,
    Op,
    Transaction,
    add_kzg_version,
)
from execution_testing.base_types import CamelModel
from pydantic import TypeAdapter

from ...prague.eip7702_set_code_tx.helpers import parametrize_code_at
from .spec import Spec

MAX_FLOOR_PADDING = 1 << 16
"""Default upper bound of the floor-binding padding search."""


def floor_binding_padding(
    floor_binds: Callable[[int], bool], upper_bound: int = MAX_FLOOR_PADDING
) -> int:
    """
    Return the fewest bytes of frame data for which `floor_binds` holds.

    With that padding the calldata floor binds by the smallest margin the
    data allows, and one byte less leaves it unbound, so a client that
    miscounts the encoded frames by a single byte charges the wrong side.
    """
    low, high = 0, upper_bound
    assert not floor_binds(low) and floor_binds(high)
    while high - low > 1:
        middle = (low + high) // 2
        if floor_binds(middle):
            high = middle
        else:
            low = middle
    return high


def identity_gas(fork: Fork, data: bytes) -> int:
    """Return the gas `IDENTITY` charges for `data`."""
    gas_costs = fork.gas_costs()
    words = (len(data) + 31) // 32
    return (
        gas_costs.PRECOMPILE_IDENTITY_BASE
        + gas_costs.PRECOMPILE_IDENTITY_PER_WORD * words
    )


def floor_boundary_tx(
    fork: Fork,
    floor_bound: bool,
    build: Callable[[int], Transaction],
    binds: Callable[
        [FrameSettlement], bool
    ] = FrameSettlement.payer_floor_binds,
) -> Transaction:
    """
    Return `build`'s transaction with the fewest padding bytes that bind
    the calldata floor, or one byte fewer when not `floor_bound`. The floor
    is the payer's, unless `binds` checks the block's.
    """

    def floor_binds(data_length: int) -> bool:
        return binds(build(data_length).frame_settlement(fork))

    data_length = floor_binding_padding(floor_binds)
    if not floor_bound:
        data_length -= 1
    tx = build(data_length)
    assert binds(tx.frame_settlement(fork)) == floor_bound
    return tx


def floor_padding_code(fork: Fork, frames: Sequence[Frame]) -> GasConsumer:
    """
    Return code burning the calldata floor of `frames`, so that a
    transaction running it alongside them never binds the floor before
    it carries padding data.
    """
    floor = fork.frame_transaction_data_floor_cost_calculator()
    return GasConsumer(gas=floor(frames=frames), fork=fork)


def blob_versioned_hashes(count: int) -> List[Hash]:
    """Return `count` versioned hashes for a transaction to carry."""
    return add_kzg_version(list(range(1, count + 1)), 1)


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


class TransactionHashVectorProof(CamelModel):
    """A vector's proof frame as its signature hash includes it."""

    elided_data: Bytes


class TransactionHashVector(CamelModel):
    """
    One of the EIP's transaction hash vectors. An entry that is not a
    valid transaction gives the hashes it projects to, if any.
    """

    name: str
    raw_transaction: Bytes
    signing_preimage: Optional[Bytes] = None
    sig_hash: Optional[Hash] = None
    wide_sig_hash: Optional[Bytes] = None
    tx_hash: Optional[Hash] = None
    payload_hash: Optional[Hash] = None
    proofs: List[TransactionHashVectorProof] = []
    resolved_claims: Optional[List[Bytes]] = None
    valid_transaction: bool = True
    complete_form: Optional[str] = None
    note: Optional[str] = None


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


with_code_at_verifier = parametrize_code_at("verifier")
"""
Run a test with the protocol verifier's account empty, holding code, and
holding a designation that names an account with that code.
"""
