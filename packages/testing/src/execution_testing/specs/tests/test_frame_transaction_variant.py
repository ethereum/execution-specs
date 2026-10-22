"""Tests for the frame-transaction state-test variant."""

from typing import Any, Dict

import pytest

from execution_testing.base_types import SECP256K1_VERIFIER, Address, Bytes
from execution_testing.forks import Bogota
from execution_testing.test_types import (
    Account,
    Alloc,
    Environment,
    FrameFlag,
    FrameMode,
    GasFee,
    Tip,
    Transaction,
    TransactionReceipt,
)

from ..frame_transaction_variant import (
    convert_to_frame_transaction_variant,
)
from ..state import StateTest


def test_frame_transaction_variant_preserves_chain_id() -> None:
    """The frame transaction uses the state test's configured chain ID."""
    chain_id = 12345
    test = StateTest(
        fork=Bogota,
        pre=Alloc(),
        post=Alloc(),
        tx=Transaction(chain_id=chain_id),
        chain_id=chain_id,
    )

    variant = convert_to_frame_transaction_variant(test)

    assert variant.tx.chain_id == chain_id


def test_frame_transaction_variant_preserves_block_gas_limit() -> None:
    """Leave the observable block gas limit unchanged."""
    gas_limit = 4_000_000
    test = StateTest(
        fork=Bogota,
        env=Environment(gas_limit=gas_limit),
        pre=Alloc(),
        post=Alloc(),
        tx=Transaction(),
    )

    variant = convert_to_frame_transaction_variant(test)

    assert variant.env.gas_limit == gas_limit


def test_frame_transaction_variant_strips_gas_balance_terms() -> None:
    """
    Drop balance changes built from gas-pinning terms, keeping the
    account's other expectations and untouched accounts as they are.
    """
    tx = Transaction()
    assert tx.sender is not None
    coinbase = Address(0x100)
    recipient = Address(0x200)
    test = StateTest(
        fork=Bogota,
        pre=Alloc(),
        post=Alloc(
            {
                tx.sender: Account(
                    nonce=1, balance_change=-1 - GasFee(tx, gas=21_000)
                ),
                coinbase: Account(balance_change=Tip(tx, gas=21_000)),
                recipient: Account(balance_change=1),
            }
        ),
        tx=tx,
    )

    variant = convert_to_frame_transaction_variant(test)

    sender_post = variant.post[tx.sender]
    assert sender_post is not None
    assert sender_post.model_fields_set == {"nonce"}
    assert sender_post.nonce == 1
    coinbase_post = variant.post[coinbase]
    assert coinbase_post is not None
    assert coinbase_post.model_fields_set == set()
    assert variant.post[recipient] is test.post[recipient]


def test_frame_transaction_variant_keeps_post_without_gas_terms() -> None:
    """Leave the post-state object alone when nothing pins gas."""
    recipient = Address(0x200)
    test = StateTest(
        fork=Bogota,
        pre=Alloc(),
        post=Alloc({recipient: Account(balance_change=1)}),
        tx=Transaction(),
    )

    variant = convert_to_frame_transaction_variant(test)

    assert variant.post is test.post


def test_frame_transaction_variant_keeps_genesis() -> None:
    """
    Leave the pre-allocation and environment alone, so the variant
    shares its base test's pre-allocation group.
    """
    tx = Transaction(to=Address(0x200))
    test = StateTest(
        fork=Bogota,
        pre=Alloc({Address(0x200): Account(code=b"\x00")}),
        post=Alloc(),
        tx=tx,
    )

    variant = convert_to_frame_transaction_variant(test)

    assert variant.tx is not test.tx
    assert variant.pre is test.pre
    assert variant.env is test.env


def test_frame_transaction_variant_moves_status_to_sender_frame() -> None:
    """A pinned status becomes the status of the `SENDER` frame."""
    test = StateTest(
        fork=Bogota,
        pre=Alloc(),
        post=Alloc(),
        tx=Transaction(
            expected_receipt=TransactionReceipt(status=0, gas_used=1)
        ),
    )

    variant = convert_to_frame_transaction_variant(test)

    receipt = variant.tx.expected_receipt
    assert receipt is not None
    assert receipt.status is None
    assert receipt.gas_used is None
    assert receipt.frame_receipts is not None
    assert [frame.status for frame in receipt.frame_receipts] == [1, 0]


def test_frame_transaction_variant_leaves_frames_unpinned() -> None:
    """Without a pinned status, the frame receipts stay unchecked."""
    test = StateTest(
        fork=Bogota,
        pre=Alloc(),
        post=Alloc(),
        tx=Transaction(expected_receipt=TransactionReceipt(logs=[])),
    )

    variant = convert_to_frame_transaction_variant(test)

    receipt = variant.tx.expected_receipt
    assert receipt is not None
    assert receipt.frame_receipts is None


@pytest.mark.parametrize(
    "call",
    [
        pytest.param({"value": 1}, id="transfer"),
        pytest.param({"data": b"\x01\x02"}, id="contract_call"),
    ],
)
def test_frame_transaction_variant_frames(call: Dict[str, Any]) -> None:
    """
    The variant is the canonical frame transaction of an account without
    code: the sender's secp256k1 proof frame, a `VERIFY` frame with empty
    data, as the default code requires, and a `SENDER` frame making the
    original call.
    """
    tx = Transaction(to=Address(0x200), **call)
    test = StateTest(fork=Bogota, pre=Alloc(), post=Alloc(), tx=tx)

    variant = convert_to_frame_transaction_variant(test)

    assert variant.tx.frames is not None
    proof, verify, sender_frame = variant.tx.frames
    assert proof.mode == FrameMode.PROOF
    assert proof.target == SECP256K1_VERIFIER
    assert proof.signed_by == variant.tx.sender
    assert verify.mode == FrameMode.VERIFY
    assert verify.target is None
    assert verify.data == Bytes(b"")
    assert verify.flags == (
        FrameFlag.APPROVE_EXECUTION | FrameFlag.APPROVE_PAYMENT
    )
    assert sender_frame.mode == FrameMode.SENDER
    assert sender_frame.target == tx.to
    assert sender_frame.value == tx.value
    assert sender_frame.data == tx.data


@pytest.mark.parametrize(
    "env",
    [
        pytest.param(Environment(), id="default_base_fee"),
        pytest.param(
            Environment(base_fee_per_gas=100), id="explicit_base_fee"
        ),
    ],
)
def test_frame_transaction_variant_keeps_gas_price(env: Environment) -> None:
    """
    Take the tip above the base fee the fill applies, the fork's default
    when the test sets none, so `GASPRICE` reads the original gas price.
    """
    base_fee = env.set_fork_requirements(Bogota).base_fee_per_gas
    assert base_fee is not None
    tip = 3
    test = StateTest(
        fork=Bogota,
        env=env,
        pre=Alloc(),
        post=Alloc(),
        tx=Transaction(gas_price=int(base_fee) + tip),
    )

    variant = convert_to_frame_transaction_variant(test)

    assert variant.tx.max_priority_fee_per_gas == tip
