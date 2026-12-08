"""
Tests of the set-delegate operation of the EIP-8141 default code, which
gives an account without code its first ECDSA-disabled delegation under
[EIP-7851: Code-Controlled EOA Delegation](https://eips.ethereum.org/EIPS/eip-7851).
"""

from typing import Any, Dict, List

import pytest
from execution_testing import (
    EOA,
    Account,
    Address,
    Alloc,
    Bytecode,
    Conditional,
    Fork,
    Frame,
    FrameFlag,
    FrameOutcome,
    Hash,
    Op,
    StateTestFiller,
    Transaction,
    compute_create_address,
)

from .spec import Spec, ref_spec_7851

REFERENCE_SPEC_GIT_PATH = ref_spec_7851.git_path
REFERENCE_SPEC_VERSION = ref_spec_7851.version

pytestmark = pytest.mark.valid_from("EIP7851")

WALLET = Op.SSTORE(1, 1) + Op.STOP
"""Code that records that it ran."""

BUDGET = 200_000
"""Gas for a frame whose cost a test does not drive."""


def set_delegate(delegate: Address) -> bytes:
    """Return the input of `setDelegate(delegate)`."""
    return Spec.SET_DELEGATE_SELECTOR + Hash(delegate, left_padding=True)


def set_delegate_frame(
    fork: Fork,
    data: bytes,
    *,
    delegate_warm: bool = False,
    **overrides: Any,
) -> Frame:
    """
    Return the atomic `SENDER` frame at the sender that carries `data`,
    expecting the operation's cost unless `overrides` say otherwise.
    """
    costs = fork.gas_costs()
    access = costs.COLD_ACCOUNT_ACCESS
    if delegate_warm:
        access = costs.WARM_ACCESS
    fields: Dict[str, Any] = {
        "data": data,
        "flags": FrameFlag.ATOMIC_BATCH,
        "execution_gas": access,
        "state_gas_used": costs.AUTH_BASE,
    }
    fields.update(overrides)
    if "gas_limit_delta" not in fields:
        fields.setdefault("gas_limit", BUDGET)
    fields.setdefault("state_gas_limit", BUDGET)
    return Frame.sender(**fields)


def next_frame(**overrides: Any) -> Frame:
    """
    Return the `SENDER` frame at the sender that follows the operation,
    which runs the new delegate's code when the operation succeeded.
    """
    fields: Dict[str, Any] = {
        "gas_limit": BUDGET,
        "state_gas_limit": BUDGET,
        "pin_gas": False,
        "state_gas_used": 0,
    }
    fields.update(overrides)
    return Frame.sender(**fields)


def ran(fork: Fork) -> Dict[str, Any]:
    """
    Return what a following frame reports once `WALLET` ran in it: the
    account is delegated by then, and the operation left the delegate
    warm.
    """
    return {
        "code": WALLET,
        "delegated": True,
        "delegation_warm": True,
        "pin_gas": True,
        "state_gas_used": Op.SSTORE(1, 1).state_cost(fork),
    }


def transaction(account: EOA, fork: Fork, frames: List[Frame]) -> Transaction:
    """
    Return the frame transaction of `account`, approved by the default
    code for the account's secp256k1 proof, that runs `frames`.
    """
    return Transaction(
        sender=account,
        frames=[Frame.proof(account), Frame.verify(), *frames],
    ).resolve_frames(fork, pin_total_gas=False)


@pytest.mark.parametrize("delegate_warm", [False, True])
def test_sets_the_first_delegation(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, delegate_warm: bool
) -> None:
    """
    Give an account without code an ECDSA-disabled delegation, for the
    delegate's cold or warm access and the state gas of the indicator,
    and run the delegate's code, already warm, in the next frame.
    """
    wallet = pre.deploy_contract(code=WALLET)
    account = pre.fund_eoa()
    frames = [
        set_delegate_frame(
            fork, set_delegate(wallet), delegate_warm=delegate_warm
        ),
        next_frame(**ran(fork)),
    ]
    if delegate_warm:
        # An earlier frame at the delegate leaves it warm.
        frames.insert(0, Frame.default(target=wallet, code=WALLET))
    state_test(
        pre=pre,
        tx=transaction(account, fork, frames),
        post={
            account: Account(
                code=Spec.ECDSA_DISABLED + wallet, storage={1: 1}
            ),
        },
    )


@pytest.mark.parametrize(
    "shape",
    [
        "one_byte_short",
        "one_byte_long",
        "selector_alone",
        "nonzero_padding",
        "no_atomic_batch",
        "next_frame_is_default",
        "next_frame_at_another_account",
    ],
)
def test_reverts_unless_the_next_frame_can_run_the_delegate(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, shape: str
) -> None:
    """
    Revert, for the frame's entry cost alone, when the input is not
    exactly one padded address or the frame is not in an atomic batch
    whose next frame is a `SENDER` frame at the sender.
    """
    wallet = pre.deploy_contract(code=WALLET)
    other = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa()
    data = set_delegate(wallet)
    flags = FrameFlag.ATOMIC_BATCH
    follower = next_frame(outcome=FrameOutcome.SKIPPED)
    if shape == "one_byte_short":
        data = data[:-1]
    elif shape == "one_byte_long":
        data = data + b"\0"
    elif shape == "selector_alone":
        data = Spec.SET_DELEGATE_SELECTOR
    elif shape == "nonzero_padding":
        data = Spec.SET_DELEGATE_SELECTOR + b"\x01" + data[5:]
    elif shape == "no_atomic_batch":
        flags = FrameFlag(0)
        follower = next_frame()
    elif shape == "next_frame_is_default":
        follower = Frame.default(
            target=account,
            gas_limit=BUDGET,
            outcome=FrameOutcome.SKIPPED,
        )
    elif shape == "next_frame_at_another_account":
        follower = next_frame(target=other, outcome=FrameOutcome.SKIPPED)
    else:
        raise ValueError(shape)
    frames = [
        set_delegate_frame(
            fork,
            data,
            flags=flags,
            outcome=FrameOutcome.REVERT,
            execution_gas=0,
            state_gas_used=0,
        ),
        follower,
    ]
    state_test(
        pre=pre,
        tx=transaction(account, fork, frames),
        post={account: Account(code=b"", storage={}, nonce=1)},
    )


@pytest.mark.parametrize(
    "shape",
    [
        "three_selector_bytes",
        "another_selector",
        "default_frame",
        "another_account",
    ],
)
def test_other_frames_at_an_account_without_code_do_nothing(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, shape: str
) -> None:
    """
    Succeed without a delegation, as empty code does, in a frame that
    is not a `SENDER` frame at the sender carrying the selector.
    """
    wallet = pre.deploy_contract(code=WALLET)
    account = pre.fund_eoa()
    data = set_delegate(wallet)
    target: Address = account
    build = Frame.sender
    if shape == "three_selector_bytes":
        data = Spec.SET_DELEGATE_SELECTOR[:3]
    elif shape == "another_selector":
        data = b"\xca\x5e\xb5\xe2" + data[4:]
    elif shape == "default_frame":
        build = Frame.default
    elif shape == "another_account":
        target = pre.fund_eoa(amount=0)
    else:
        raise ValueError(shape)
    frames = [
        build(
            target=target,
            data=data,
            flags=FrameFlag.ATOMIC_BATCH,
            gas_limit=BUDGET,
            state_gas_limit=BUDGET,
        ),
        next_frame(),
    ]
    state_test(
        pre=pre,
        tx=transaction(account, fork, frames),
        post={account: Account(code=b"", storage={}, nonce=1)},
    )


def test_an_account_with_code_runs_its_code(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Run the code of an account that has a delegation for the selector,
    as for any input: the default code is for accounts without code.
    """
    approve = FrameFlag.APPROVE_EXECUTION | FrameFlag.APPROVE_PAYMENT
    wallet_code = Conditional(
        condition=Op.ISZERO(Op.CALLDATASIZE),
        if_true=Op.APPROVE(0, 0, approve),
        if_false=Op.SSTORE(1, 1) + Op.STOP,
    )
    wallet = pre.deploy_contract(code=wallet_code)
    other = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    tx = Transaction(
        sender=account,
        frames=[
            Frame.verify(gas_limit=BUDGET),
            Frame.sender(
                data=set_delegate(other),
                flags=FrameFlag.ATOMIC_BATCH,
                gas_limit=BUDGET,
                state_gas_limit=BUDGET,
            ),
            Frame.sender(
                data=b"\x01", gas_limit=BUDGET, state_gas_limit=BUDGET
            ),
        ],
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(code=Spec.ECDSA_ENABLED + wallet, storage={1: 1}),
        },
    )


@pytest.mark.parametrize(
    "delegate",
    [
        "zero_address",
        "no_account",
        "key_only_account",
        "delegated_account",
        "the_account_itself",
        "precompile",
        "protocol_verifier",
        "created_in_an_earlier_frame",
    ],
)
def test_halts_for_a_delegate_the_instruction_refuses(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, delegate: str
) -> None:
    """
    Halt, consuming the frame's execution budget and no state gas, for
    every delegate `SETSELFDELEGATE` refuses, and skip the next frame.
    """
    wallet = pre.deploy_contract(code=WALLET)
    account = pre.fund_eoa()
    earlier: List[Frame] = []
    post: Dict[Address, Account] = {}
    if delegate == "zero_address":
        argument = Address(0)
    elif delegate == "no_account":
        argument = pre.fund_eoa(amount=0)
    elif delegate == "key_only_account":
        argument = pre.fund_eoa()
    elif delegate == "delegated_account":
        argument = pre.fund_eoa(delegation=wallet)
    elif delegate == "the_account_itself":
        argument = account
    elif delegate == "precompile":
        argument = fork.precompiles()[0]
    elif delegate == "protocol_verifier":
        argument = fork.protocol_verifiers()[0]
    elif delegate == "created_in_an_earlier_frame":
        initcode = Op.RETURN(0, 1)
        factory_code = Op.MSTORE(0, Op.CALLDATALOAD(0)) + Op.SSTORE(
            0, Op.CREATE(value=0, offset=0, size=len(initcode))
        )
        factory = pre.deploy_contract(code=factory_code)
        argument = compute_create_address(
            address=factory, nonce=1, initcode=initcode
        )
        earlier = [
            Frame.default(
                target=factory,
                data=bytes(initcode).ljust(32, b"\0"),
                gas_limit=500_000,
                state_gas_limit=500_000,
                pin_gas=False,
                state_gas_used=fork.create_state_gas(code_size=1)
                + Op.SSTORE(0, 1).state_cost(fork),
            )
        ]
        post[argument] = Account(code=Op.STOP)
    else:
        raise ValueError(delegate)
    frames = [
        *earlier,
        set_delegate_frame(
            fork,
            set_delegate(argument),
            outcome=FrameOutcome.HALT,
            state_gas_used=0,
        ),
        next_frame(outcome=FrameOutcome.SKIPPED),
    ]
    post[account] = Account(code=b"", storage={}, nonce=1)
    state_test(pre=pre, tx=transaction(account, fork, frames), post=post)


@pytest.mark.parametrize("delegate_warm", [False, True])
@pytest.mark.parametrize("pool", ["execution", "state"])
@pytest.mark.parametrize("budget", ["its_cost", "one_less"])
def test_halts_below_its_cost(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    delegate_warm: bool,
    pool: str,
    budget: str,
) -> None:
    """
    Succeed in a frame whose execution budget holds exactly the entry
    and the delegate's access, and whose state budget holds exactly the
    indicator; halt with one unit less in either.
    """
    wallet = pre.deploy_contract(code=WALLET)
    account = pre.fund_eoa()
    indicator = fork.gas_costs().AUTH_BASE
    fields: Dict[str, Any] = {
        "gas_limit_delta": 0,
        "state_gas_limit": indicator,
    }
    follower = next_frame(**ran(fork))
    code = Spec.ECDSA_DISABLED + wallet
    if budget == "one_less":
        if pool == "execution":
            fields["gas_limit_delta"] = -1
        elif pool == "state":
            fields["state_gas_limit"] = indicator - 1
        else:
            raise ValueError(pool)
        fields["outcome"] = FrameOutcome.HALT
        fields["state_gas_used"] = 0
        follower = next_frame(outcome=FrameOutcome.SKIPPED)
        code = b""
    elif budget != "its_cost":
        raise ValueError(budget)
    frames = [
        set_delegate_frame(
            fork, set_delegate(wallet), delegate_warm=delegate_warm, **fields
        ),
        follower,
    ]
    if delegate_warm:
        frames.insert(0, Frame.default(target=wallet, code=WALLET))
    state_test(
        pre=pre,
        tx=transaction(account, fork, frames),
        post={account: Account(code=code, nonce=1)},
    )


@pytest.mark.parametrize("ending", ["revert", "halt"])
def test_failed_next_frame_undoes_the_delegation(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, ending: str
) -> None:
    """
    Leave the account without code, and its key in use, when the next
    frame of the batch fails in the new delegate's code.
    """
    endings: Dict[str, Bytecode] = {
        "revert": Op.REVERT(0, 0),
        "halt": Op.INVALID,
    }
    outcomes = {"revert": FrameOutcome.REVERT, "halt": FrameOutcome.HALT}
    wallet = pre.deploy_contract(code=Op.SSTORE(1, 1) + endings[ending])
    account = pre.fund_eoa()
    frames = [
        set_delegate_frame(
            fork,
            set_delegate(wallet),
            outcome=FrameOutcome.UNROLLED,
            state_gas_used=0,
        ),
        next_frame(outcome=outcomes[ending]),
    ]
    state_test(
        pre=pre,
        tx=transaction(account, fork, frames),
        post={account: Account(code=b"", storage={}, nonce=1)},
    )


def test_pays_for_an_account_that_does_not_exist_yet(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Charge the account's creation with the indicator when the sender
    does not exist because payment is approved in a later frame, and
    charge that later approval no creation.
    """
    wallet = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(amount=0)
    payer = pre.fund_eoa()
    costs = fork.gas_costs()
    tx = Transaction(
        sender=account,
        frames=[
            Frame.proof(account),
            Frame.proof(payer),
            Frame.verify(flags=FrameFlag.APPROVE_EXECUTION),
            set_delegate_frame(
                fork,
                set_delegate(wallet),
                state_gas_limit=costs.AUTH_BASE + costs.NEW_ACCOUNT,
                state_gas_used=costs.AUTH_BASE + costs.NEW_ACCOUNT,
            ),
            next_frame(),
            Frame.verify(
                flags=FrameFlag.APPROVE_PAYMENT,
                target=payer,
                state_gas_limit=0,
                state_gas_used=0,
            ),
        ],
    ).resolve_frames(fork, payer=payer, pin_total_gas=False)
    state_test(
        pre=pre,
        tx=tx,
        post={account: Account(code=Spec.ECDSA_DISABLED + wallet, nonce=1)},
    )
