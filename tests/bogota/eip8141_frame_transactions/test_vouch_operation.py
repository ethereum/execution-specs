"""
Tests of the vouch operation of the EIP-8141 default code, which writes
the EIP-8565 vouch storage of a sender on the default code, so that a
keyed account can vouch for an `ecRecover` signature of its own key.
"""

from typing import Any, Dict, List

import pytest
from execution_testing import (
    EOA,
    Account,
    Alloc,
    BalAccountExpectation,
    BlockAccessListExpectation,
    Bytecode,
    Conditional,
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
from ..eip7851_code_controlled_delegation.test_keyed_accounts import (
    BUDGET,
    KEYED,
    key_proof,
    key_reads,
    key_storage,
    key_words,
    keyed_account,
    make_key,
)
from ..eip8151_account_code_restricted_ecrecover.helpers import (
    SENTINEL,
    signed_input,
)
from ..eip8565_vouch_instruction_for_ecrecover.helpers import (
    deploy_probe,
    vouch_key,
)
from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = [
    pytest.mark.valid_from("EIP7851"),
    # A live network sets a delegation only through an authorization,
    # which cannot write the ECDSA-disabled designation.
    pytest.mark.execute(
        pytest.mark.skip(reason="Requires an ECDSA-disabled pre-state")
    ),
]

VOUCH = Op.VOUCH.with_metadata()
"""The `VOUCH` instruction, whose gas the vouch operation charges."""


def vouch_data(key: int, value: int = 1) -> bytes:
    """Return the vouch operation's input."""
    return (
        Spec.VOUCH_SELECTOR
        + key.to_bytes(32, "big")
        + value.to_bytes(32, "big")
    )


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


def keyed_sender(pre: Alloc, fork: Fork) -> tuple[EOA, List[Frame], int]:
    """
    Return a keyed account, the frames that prove its key and approve its
    transaction, and the gas of reading its key once warm.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(44)
    words = key_words(verifier, key)
    account = keyed_account(pre, words)
    frames = [
        key_proof(verifier, key),
        Frame.verify(execution_gas=key_reads(fork, len(words), warm=False)),
    ]
    return account, frames, key_reads(fork, len(words), warm=True)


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
    Vouch for a signature of a keyed account's own key, which `ecRecover`
    then returns the account for in later frames, until a vouch of zero
    clears it.
    """
    account, sender_frames, reads = keyed_sender(pre, fork)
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
                    vouch_data(key, value),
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
    account, sender_frames, reads = keyed_sender(pre, fork)
    key = vouch_key(bytes(signed_input(account)))
    tx = Transaction(
        sender=account,
        frames=[
            *sender_frames,
            *(
                vouch_frame(
                    vouch_data(key, value),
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
    ECDSA key and which reads no storage. A set-delegate frame then gives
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
        # The operation reads and writes no storage of the account.
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                account: BalAccountExpectation(
                    storage_reads=[], storage_changes=[]
                )
            }
        ),
    )


@pytest.mark.parametrize(
    "shape",
    [
        "data_one_byte_short",
        "data_one_byte_long",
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
    Revert the vouch operation, vouching for nothing, when its data is not
    the selector followed by two words, before the sender's key is read.
    """
    account, sender_frames, _ = keyed_sender(pre, fork)
    signed = bytes(signed_input(account))
    data = vouch_data(vouch_key(signed))
    if shape == "data_one_byte_short":
        data = data[:-1]
    elif shape == "data_one_byte_long":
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


@pytest.mark.parametrize("stored", ["no_key", "other_key"])
def test_vouch_proves_the_stored_key_itself(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    stored: str,
) -> None:
    """
    Revert the vouch operation of an account that its wallet approved and
    then moved to the default code, as no claim proves the key stored for
    it: the operation tests the claim itself, not the sender's approval.
    """
    store = Bytecode()
    storage: Dict[int, Any] = {}
    reads = key_reads(fork, 2, warm=False)
    if stored == "other_key":
        verifier = pre.deploy_contract(code=Op.STOP)
        words = key_words(verifier, make_key(40))
        storage = key_storage(words)
        for slot, word in storage.items():
            store += Op.SSTORE(slot, word)
        # The wallet's writes warmed the words.
        reads = key_reads(fork, len(words), warm=True)
    elif stored != "no_key":
        raise ValueError(stored)
    # Called without data, the wallet approves, and called with data, it
    # moves the account to the default code.
    wallet = pre.deploy_contract(
        code=Conditional(
            condition=Op.ISZERO(Op.CALLDATASIZE),
            if_true=Op.APPROVE(
                0, 0, FrameFlag.APPROVE_EXECUTION | FrameFlag.APPROVE_PAYMENT
            ),
            if_false=store
            + Op.SETSELFDELEGATE(Spec.DEFAULT_ACCOUNT)
            + Op.STOP,
        )
    )
    account = pre.fund_eoa(
        delegation=wallet,
        delegation_designation=DelegationDesignation.ECDSA_DISABLED,
    )
    signed = bytes(signed_input(account))
    after = deploy_probe(pre, SENTINEL, label="after")
    tx = Transaction(
        sender=account,
        frames=[
            Frame.verify(gas_limit=BUDGET, pin_gas=False),
            Frame.sender(
                data=b"\x01",
                gas_limit=BUDGET,
                state_gas_limit=BUDGET,
                state_gas_used=store.state_cost(fork),
                pin_gas=False,
            ),
            vouch_frame(
                vouch_data(vouch_key(signed)),
                execution_gas=reads,
                outcome=FrameOutcome.REVERT,
            ),
            after.frame(fork, data=signed),
        ],
        prove_sender=False,
    ).resolve_frames(fork, pin_total_gas=False)
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(code=KEYED, storage=storage, nonce=2),
            after.address: after.account,
        },
    )


@pytest.mark.parametrize(
    "budget",
    [
        pytest.param(0, id="exact"),
        pytest.param(-1, id="one_short_of_vouch_gas"),
        pytest.param(None, id="one_short_of_key_reads"),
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
    cover the key reads or the gas of `VOUCH` after them, consuming the
    frame's execution budget, while the transaction stays valid.
    """
    account, sender_frames, reads = keyed_sender(pre, fork)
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
                vouch_data(vouch_key(signed)),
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
    account, sender_frames, reads = keyed_sender(pre, fork)
    signed = bytes(signed_input(account))
    reverter = pre.deploy_contract(code=Op.REVERT(0, 0))
    after = deploy_probe(pre, SENTINEL, label="after")
    tx = Transaction(
        sender=account,
        frames=[
            *sender_frames,
            *Frame.batch(
                vouch_frame(
                    vouch_data(vouch_key(signed)),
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


@pytest.mark.parametrize(
    "shape", ["default_frame", "another_account", "another_keyed_account"]
)
def test_only_a_sender_frame_at_the_sender_vouches(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, shape: str
) -> None:
    """
    Run no vouch operation for vouch data in a `DEFAULT` frame at the
    sender, or in a `SENDER` frame at another account, which run no code,
    even for a keyed account whose key the transaction proves.
    """
    account, sender_frames, _ = keyed_sender(pre, fork)
    signer = account
    proofs: List[Frame] = []
    if shape == "another_keyed_account":
        verifier = pre.deploy_contract(code=Op.STOP)
        key = make_key(44, seed=2)
        signer = keyed_account(pre, key_words(verifier, key))
        proofs = [key_proof(verifier, key)]
    signed = bytes(signed_input(signer))
    data = vouch_data(vouch_key(signed))
    if shape == "default_frame":
        frame = Frame.default(data=data, logs=[], execution_gas=0)
    elif shape == "another_account":
        other = pre.fund_eoa(amount=0)
        frame = vouch_frame(data, execution_gas=0, target=other)
    elif shape == "another_keyed_account":
        frame = vouch_frame(data, execution_gas=0, target=signer)
    else:
        raise ValueError(shape)
    after = deploy_probe(pre, SENTINEL, label="after")
    tx = Transaction(
        sender=account,
        frames=[
            *proofs,
            *sender_frames,
            frame,
            after.frame(fork, data=signed),
        ],
    ).resolve_frames(fork, pin_total_gas=False)
    state_test(pre=pre, tx=tx, post={after.address: after.account})
