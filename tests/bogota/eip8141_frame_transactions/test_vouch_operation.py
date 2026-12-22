"""
Tests of the vouch operation of the EIP-8141 default code, which writes
the EIP-8565 vouch storage of a sender on the default code, so that an
account delegated to it can vouch for an `ecRecover` signature of its own
ECDSA key.
"""

from typing import Any, Dict, List

import pytest
from execution_testing import (
    EOA,
    Account,
    Alloc,
    BalAccountExpectation,
    BlockAccessListExpectation,
    DelegationDesignation,
    Fork,
    Frame,
    FrameFlag,
    FrameOutcome,
    Op,
    StateTestFiller,
    Transaction,
)

from ..eip7851_code_controlled_delegation.test_default_code import (
    set_delegate,
    set_delegate_frame,
)
from ..eip8151_account_code_restricted_ecrecover.helpers import (
    SENTINEL,
    signed_input,
)
from ..eip8565_vouch_instruction_for_ecrecover.helpers import (
    deploy_probe,
    vouch_key,
)
from .keystore_helpers import (
    BUDGET,
    call_message,
    full_row,
    fund_default_code_account,
    key_proof,
    make_key,
    row_read_gas,
    set_keystore,
    vouch_data,
)
from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = [
    pytest.mark.valid_from("EIP7851"),
    # The Keystore has a fixed address.
    pytest.mark.pre_alloc_mutable,
    # A live network sets a delegation only through an authorization,
    # which cannot write the ECDSA-disabled designation.
    pytest.mark.execute(
        pytest.mark.skip(reason="Requires an ECDSA-disabled pre-state")
    ),
]

VOUCH = Op.VOUCH.with_metadata()
"""The `VOUCH` instruction, whose gas the vouch operation charges."""


def vouch_frame(data: bytes, *, execution_gas: int, **overrides: Any) -> Frame:
    """
    Return the `SENDER` frame at the sender that carries `data`, expecting
    `execution_gas` and no state gas, with a budget of `BUDGET` unless
    `overrides` give one relative to its cost.
    """
    fields: Dict[str, Any] = {
        "data": data,
        "logs": [],
        "execution_gas": execution_gas,
        "state_gas_limit": 0,
        "state_gas_used": 0,
    }
    if "gas_limit_delta" not in overrides:
        fields["gas_limit"] = BUDGET
    fields.update(overrides)
    return Frame.sender(**fields)


def approved_sender(
    pre: Alloc, fork: Fork
) -> tuple[EOA, bytes, List[Frame], int]:
    """
    Return an account delegated to the default code, its key, the frames
    that prove the key and approve the account's transaction, and the gas of
    reading the key's row once warm.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    account = fund_default_code_account(pre)
    set_keystore(pre, full_row(account, key, verifier))
    frames = [
        key_proof(verifier, key),
        Frame.verify(data=key, execution_gas=row_read_gas(fork)),
    ]
    reads = row_read_gas(fork, keystore_warm=True, row_warm=True)
    return account, key, frames, reads


@pytest.mark.parametrize(
    "values",
    [
        pytest.param([1], id="vouch"),
        pytest.param([2**256 - 1], id="vouch_max_value"),
        pytest.param([2**255], id="vouch_top_bit_only"),
        pytest.param([1, 0], id="vouch_then_clear"),
    ],
)
def test_vouch_serves_ecrecover_in_later_frames(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    values: List[int],
) -> None:
    """
    Vouch for a signature of an account's own ECDSA key, which `ecRecover`
    then returns the account for in later frames, until a vouch of zero
    clears it.
    """
    account, name, sender_frames, reads = approved_sender(pre, fork)
    signed = bytes(signed_input(account))
    key = vouch_key(signed)
    vouched = values[-1] != 0
    before = deploy_probe(pre, SENTINEL, label="before")
    after = deploy_probe(pre, account if vouched else SENTINEL, label="after")
    tx = Transaction(
        sender=account,
        frames=[
            *sender_frames,
            before.frame(fork, data=signed),
            *(
                vouch_frame(
                    vouch_data(key, value, name=name),
                    execution_gas=reads + VOUCH.gas_cost(fork),
                )
                for value in values
            ),
            after.frame(fork, data=signed),
        ],
    ).resolve_frames(fork, pin_total_gas=False)
    state_test(
        pre=pre,
        tx=tx,
        post={
            before.address: before.account,
            after.address: after.account,
        },
    )


def test_clearing_a_vouch_earns_no_refund(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Vouch and then clear the vouch with a value of zero, which earns no
    refund, with the transaction's gas pinned.
    """
    account, name, sender_frames, reads = approved_sender(pre, fork)
    key = vouch_key(bytes(signed_input(account)))
    tx = Transaction(
        sender=account,
        frames=[
            *sender_frames,
            *(
                vouch_frame(
                    vouch_data(key, value, name=name),
                    execution_gas=reads + VOUCH.gas_cost(fork),
                )
                for value in (1, 0)
            ),
        ],
    ).resolve_frames(fork)
    # The premise of the test: a refund would lower the gas the payer is
    # charged.
    assert not tx.frame_settlement(fork).floor_binds()
    state_test(pre=pre, tx=tx, post={})


def test_vouch_of_an_account_without_code(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Run the vouch operation for an account without code, whose key is its
    ECDSA key and which reads no row. A set-delegate frame then gives
    it code, so `ecRecover` returns it only through the vouch.
    """
    account = pre.fund_eoa()
    delegate = pre.deploy_contract(code=Op.STOP)
    signed = bytes(signed_input(account))
    after = deploy_probe(pre, account, label="after")
    tx = Transaction(
        sender=account,
        frames=[
            Frame.proof(account),
            Frame.verify(),
            vouch_frame(
                vouch_data(vouch_key(signed)),
                execution_gas=VOUCH.gas_cost(fork),
            ),
            set_delegate_frame(
                fork, set_delegate(delegate), flags=FrameFlag(0)
            ),
            after.frame(fork, data=signed),
        ],
    ).resolve_frames(fork, pin_total_gas=False)
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(delegate),
                nonce=1,
            ),
            after.address: after.account,
        },
        # The operation reads and writes no storage.
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                account: BalAccountExpectation(
                    storage_reads=[], storage_changes=[]
                ),
                Spec.KEYSTORE: None,
            }
        ),
    )


@pytest.mark.parametrize(
    "shape",
    [
        "data_one_byte_short",
        "name_of_one_byte",
        "selector_alone",
    ],
)
def test_vouch_reverts_for_malformed_data(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    shape: str,
) -> None:
    """
    Revert the vouch operation, vouching for nothing, when its data is
    shorter than the selector and two words, or names a key that no row can
    hold, before a row is read.
    """
    account, _, sender_frames, _ = approved_sender(pre, fork)
    signed = bytes(signed_input(account))
    data = bytes(vouch_data(vouch_key(signed)))
    if shape == "data_one_byte_short":
        data = data[:-1]
    elif shape == "name_of_one_byte":
        data = data + b"\x01"
    elif shape == "selector_alone":
        data = Spec.VOUCH_SELECTOR
    else:
        raise ValueError(shape)
    after = deploy_probe(pre, SENTINEL, label="after")
    tx = Transaction(
        sender=account,
        frames=[
            *sender_frames,
            vouch_frame(data, execution_gas=0, outcome=FrameOutcome.REVERT),
            after.frame(fork, data=signed),
        ],
    ).resolve_frames(fork, pin_total_gas=False)
    state_test(pre=pre, tx=tx, post={after.address: after.account})


@pytest.mark.parametrize(
    "shape",
    ["no_name", "without_a_row", "unproven", "proven_for_a_call"],
)
def test_vouch_reverts_without_a_proof_of_the_named_key(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, shape: str
) -> None:
    """
    Revert the vouch operation, vouching for nothing, when the key its data
    names is not one that the transaction proves for the sender. A proof
    over the message of a call with the same data does not count, although
    the frame has the shape of such a call.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    other_key = make_key(40, seed=2)
    account = fund_default_code_account(pre)
    rows = full_row(account, key, verifier)
    signed = bytes(signed_input(account))
    data = vouch_data(vouch_key(signed), name=other_key)
    proofs = [key_proof(verifier, key)]
    execution_gas = row_read_gas(fork, keystore_warm=True)
    if shape == "no_name":
        data = vouch_data(vouch_key(signed))
        execution_gas = 0
    elif shape == "unproven":
        rows.update(full_row(account, other_key, verifier))
    elif shape == "proven_for_a_call":
        rows.update(full_row(account, other_key, verifier))
        message = call_message(account, vouch_data(vouch_key(signed)))
        proofs.append(key_proof(verifier, other_key, msg=message))
    elif shape != "without_a_row":
        raise ValueError(shape)
    set_keystore(pre, rows)
    after = deploy_probe(pre, SENTINEL, label="after")
    tx = Transaction(
        sender=account,
        frames=[
            *proofs,
            Frame.verify(data=key, execution_gas=row_read_gas(fork)),
            vouch_frame(
                data,
                execution_gas=execution_gas,
                outcome=FrameOutcome.REVERT,
            ),
            after.frame(fork, data=signed),
        ],
    ).resolve_frames(fork, pin_total_gas=False)
    state_test(pre=pre, tx=tx, post={after.address: after.account})


@pytest.mark.parametrize(
    "budget",
    [
        pytest.param(0, id="exact"),
        pytest.param(-1, id="one_short_of_vouch_gas"),
        pytest.param(None, id="one_short_of_row_read"),
    ],
)
def test_vouch_halts_below_its_cost(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    budget: int | None,
) -> None:
    """
    Halt the vouch operation, vouching for nothing, when its frame cannot
    cover the row's read or the gas of `VOUCH` after it, consuming the
    frame's execution budget, while the transaction stays valid.
    """
    account, name, sender_frames, reads = approved_sender(pre, fork)
    signed = bytes(signed_input(account))
    cost = reads + VOUCH.gas_cost(fork)
    delta = -1 - VOUCH.gas_cost(fork) if budget is None else budget
    halts = delta < 0
    after = deploy_probe(pre, SENTINEL if halts else account, label="after")
    tx = Transaction(
        sender=account,
        frames=[
            *sender_frames,
            vouch_frame(
                vouch_data(vouch_key(signed), name=name),
                execution_gas=cost,
                gas_limit_delta=delta,
                outcome=FrameOutcome.HALT if halts else FrameOutcome.SUCCESS,
            ),
            after.frame(fork, data=signed),
        ],
    ).resolve_frames(fork, pin_total_gas=False)
    state_test(pre=pre, tx=tx, post={after.address: after.account})


def test_vouch_is_undone_with_its_batch(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Undo the vouch when the frame after it in its atomic batch reverts.
    """
    account, name, sender_frames, reads = approved_sender(pre, fork)
    signed = bytes(signed_input(account))
    reverter = pre.deploy_contract(code=Op.REVERT(0, 0))
    after = deploy_probe(pre, SENTINEL, label="after")
    tx = Transaction(
        sender=account,
        frames=[
            *sender_frames,
            *Frame.batch(
                vouch_frame(
                    vouch_data(vouch_key(signed), name=name),
                    execution_gas=reads + VOUCH.gas_cost(fork),
                ),
                Frame.sender(
                    target=reverter,
                    outcome=FrameOutcome.REVERT,
                    code=Op.REVERT(0, 0),
                    gas_limit=BUDGET,
                    state_gas_limit=0,
                ),
            ),
            after.frame(fork, data=signed),
        ],
    ).resolve_frames(fork, pin_total_gas=False)
    state_test(pre=pre, tx=tx, post={after.address: after.account})


def test_a_default_frame_at_an_account_without_code_vouches_nothing(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Run no code, for the frame's entry access alone, for vouch data in a
    `DEFAULT` frame at a sender without code whose ECDSA key is proven. A
    set-delegate frame then gives it code, so `ecRecover` would return it
    only through a vouch.
    """
    account = pre.fund_eoa()
    delegate = pre.deploy_contract(code=Op.STOP)
    signed = bytes(signed_input(account))
    after = deploy_probe(pre, SENTINEL, label="after")
    tx = Transaction(
        sender=account,
        frames=[
            Frame.proof(account),
            Frame.verify(),
            Frame.default(
                target=account,
                data=vouch_data(vouch_key(signed)),
                logs=[],
                execution_gas=0,
                gas_limit=BUDGET,
                state_gas_limit=0,
                state_gas_used=0,
            ),
            set_delegate_frame(
                fork, set_delegate(delegate), flags=FrameFlag(0)
            ),
            after.frame(fork, data=signed),
        ],
    ).resolve_frames(fork, pin_total_gas=False)
    state_test(pre=pre, tx=tx, post={after.address: after.account})
