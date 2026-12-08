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
    BalAccountExpectation,
    BalCodeChange,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    Bytecode,
    Conditional,
    DelegationDesignation,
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

from ..eip8141_frame_transactions.spec import Spec as FrameSpec
from .spec import ref_spec_7851

REFERENCE_SPEC_GIT_PATH = ref_spec_7851.git_path
REFERENCE_SPEC_VERSION = ref_spec_7851.version

pytestmark = pytest.mark.valid_from("EIP7851")

WALLET = Op.SSTORE(1, 1) + Op.STOP
"""Code that records that it ran."""

BUDGET = 200_000
"""Gas for a frame whose cost a test does not drive."""


def set_delegate(delegate: Address) -> bytes:
    """Return the input of `setDelegate(delegate)`."""
    return FrameSpec.SET_DELEGATE_SELECTOR + Hash(delegate, left_padding=True)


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
    access = Op.BALANCE.with_metadata(address_warm=delegate_warm)
    fields: Dict[str, Any] = {
        "data": data,
        "flags": FrameFlag.ATOMIC_BATCH,
        "execution_gas": access.gas_cost(fork),
        "state_gas_used": fork.gas_costs().AUTH_BASE,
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


def wallet_frame(fork: Fork, **overrides: Any) -> Frame:
    """
    Return the following frame in which `WALLET` runs: the account is
    delegated by then, and the operation left the delegate warm.
    """
    return next_frame(
        **overrides,
        code=WALLET,
        delegated=True,
        delegation_warm=True,
        pin_gas=True,
        state_gas_used=Op.SSTORE(1, 1).state_cost(fork),
    )


def skipped_frame() -> Frame:
    """Return the following frame, skipped once the operation failed."""
    return next_frame(outcome=FrameOutcome.SKIPPED)


def halting_frames(fork: Fork, delegate: Address) -> List[Frame]:
    """
    Return the operation's frame for a `delegate` it halts on, which
    costs the frame its execution budget, and the skipped next frame.
    """
    return [
        set_delegate_frame(
            fork,
            set_delegate(delegate),
            outcome=FrameOutcome.HALT,
            state_gas_used=0,
        ),
        skipped_frame(),
    ]


def unchanged() -> Account:
    """Return the account the transaction leaves without a delegation."""
    return Account(code=b"", storage={}, nonce=1)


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
@pytest.mark.parametrize("sender_named", ["in_neither", "in_both"])
def test_sets_the_first_delegation(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    delegate_warm: bool,
    sender_named: str,
) -> None:
    """
    Give an account without code an ECDSA-disabled delegation, for the
    delegate's cold or warm access and the state gas of the indicator,
    and run the delegate's code, already warm, in the next frame. The
    two frames reach the sender through an empty target or its address.
    """
    wallet = pre.deploy_contract(code=WALLET)
    account = pre.fund_eoa()
    target: Dict[str, Any] = {}
    if sender_named == "in_both":
        target["target"] = account
    elif sender_named != "in_neither":
        raise ValueError(sender_named)
    frames = [
        set_delegate_frame(
            fork, set_delegate(wallet), delegate_warm=delegate_warm, **target
        ),
        wallet_frame(fork, **target),
    ]
    if delegate_warm:
        # An earlier frame at the delegate leaves it warm.
        frames.insert(0, Frame.default(target=wallet, code=WALLET))
    state_test(
        pre=pre,
        tx=transaction(account, fork, frames),
        post={
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(wallet),
                storage={1: 1},
            ),
        },
    )


@pytest.mark.parametrize(
    "shape",
    [
        "one_byte_short",
        "one_byte_long",
        "selector_alone",
        "nonzero_first_padding_byte",
        "nonzero_last_padding_byte",
        "no_atomic_batch",
        "next_frame_is_default",
        "next_frame_at_another_account",
    ],
)
def test_reverts_for_a_malformed_input_or_batch(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, shape: str
) -> None:
    """
    Revert, for the frame's entry cost alone, when the input is not
    exactly one padded address or the frame is not in an atomic batch
    whose next frame is a `SENDER` frame at the sender.
    """
    wallet = pre.deploy_contract(code=WALLET)
    account = pre.fund_eoa()
    data = set_delegate(wallet)
    flags = FrameFlag.ATOMIC_BATCH
    follower = skipped_frame()
    if shape == "one_byte_short":
        data = data[:-1]
    elif shape == "one_byte_long":
        data = data + b"\0"
    elif shape == "selector_alone":
        data = FrameSpec.SET_DELEGATE_SELECTOR
    elif shape == "nonzero_first_padding_byte":
        data = data[:4] + b"\x01" + data[5:]
    elif shape == "nonzero_last_padding_byte":
        data = data[:15] + b"\x01" + data[16:]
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
        follower = next_frame(
            target=pre.deploy_contract(code=Op.STOP),
            outcome=FrameOutcome.SKIPPED,
        )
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
        post={account: unchanged()},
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
        data = FrameSpec.SET_DELEGATE_SELECTOR[:3]
    elif shape == "another_selector":
        last = (data[3] + 1) % 256
        data = data[:3] + bytes([last]) + data[4:]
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
        post={account: unchanged()},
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
            account: Account(
                code=DelegationDesignation.ECDSA_ENABLED.designate(wallet),
                storage={1: 1},
            ),
        },
    )


@pytest.mark.parametrize(
    "delegate",
    [
        "zero_address",
        "no_account",
        "key_only_account",
        "the_account_itself",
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
    account = pre.fund_eoa()
    earlier: List[Frame] = []
    post: Dict[Address, Account] = {}
    if delegate == "zero_address":
        argument = Address(0)
    elif delegate == "no_account":
        argument = pre.fund_eoa(amount=0)
    elif delegate == "key_only_account":
        argument = pre.fund_eoa()
    elif delegate == "the_account_itself":
        argument = account
    elif delegate == "created_in_an_earlier_frame":
        # One create opcode: the instruction's own tests run them all.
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
    post[account] = unchanged()
    frames = [*earlier, *halting_frames(fork, argument)]
    state_test(pre=pre, tx=transaction(account, fork, frames), post=post)


@pytest.mark.with_all_delegation_designations
def test_halts_for_a_delegate_with_a_delegation(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """Halt for a delegate that holds a delegation of its own."""
    wallet = pre.deploy_contract(code=WALLET)
    account = pre.fund_eoa()
    frames = halting_frames(fork, pre.fund_eoa(delegation=wallet))
    state_test(
        pre=pre,
        tx=transaction(account, fork, frames),
        post={account: unchanged()},
    )


@pytest.mark.with_all_precompiles
def test_halts_for_a_precompile_delegate(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, precompile: int
) -> None:
    """Halt for a delegate that is a precompile, which holds no code."""
    account = pre.fund_eoa()
    frames = halting_frames(fork, Address(precompile))
    state_test(
        pre=pre,
        tx=transaction(account, fork, frames),
        post={account: unchanged()},
    )


@pytest.mark.with_all_protocol_verifiers
def test_halts_for_a_protocol_verifier_delegate(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
) -> None:
    """Halt for a delegate that is a protocol verifier."""
    account = pre.fund_eoa()
    frames = halting_frames(fork, protocol_verifier)
    state_test(
        pre=pre,
        tx=transaction(account, fork, frames),
        post={account: unchanged()},
    )


@pytest.mark.parametrize("delegate_warm", [False, True])
@pytest.mark.parametrize(
    "budget", ["its_cost", "one_execution_gas_less", "one_state_gas_less"]
)
def test_halts_below_its_cost(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    delegate_warm: bool,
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
    if budget == "its_cost":
        halts = False
    elif budget == "one_execution_gas_less":
        fields["gas_limit_delta"] = -1
        halts = True
    elif budget == "one_state_gas_less":
        # Execution gas to spare, which only a halt consumes.
        fields = {"state_gas_limit": indicator - 1}
        halts = True
    else:
        raise ValueError(budget)
    follower = wallet_frame(fork)
    after = Account(
        code=DelegationDesignation.ECDSA_DISABLED.designate(wallet),
        storage={1: 1},
        nonce=1,
    )
    if halts:
        fields["outcome"] = FrameOutcome.HALT
        fields["state_gas_used"] = 0
        follower = skipped_frame()
        after = unchanged()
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
        post={account: after},
    )


@pytest.mark.parametrize("ending", ["revert", "halt"])
def test_failed_next_frame_undoes_the_delegation(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, ending: str
) -> None:
    """
    Leave the account without code, and its key in use, when the next
    frame of the batch fails in the new delegate's code.
    """
    fails: Bytecode
    if ending == "revert":
        fails = Op.REVERT(0, 0)
        outcome = FrameOutcome.REVERT
    elif ending == "halt":
        fails = Op.INVALID
        outcome = FrameOutcome.HALT
    else:
        raise ValueError(ending)
    wallet = pre.deploy_contract(code=Op.SSTORE(1, 1) + fails)
    account = pre.fund_eoa()
    frames = [
        set_delegate_frame(
            fork,
            set_delegate(wallet),
            outcome=FrameOutcome.UNROLLED,
            state_gas_used=0,
        ),
        next_frame(outcome=outcome),
    ]
    state_test(
        pre=pre,
        tx=transaction(account, fork, frames),
        post={account: unchanged()},
    )


@pytest.mark.parametrize(
    "sender",
    [
        "does_not_exist",
        pytest.param("has_a_nonce", marks=pytest.mark.pre_alloc_mutable),
        "has_a_balance",
    ],
)
def test_pays_for_an_account_that_does_not_exist_yet(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, sender: str
) -> None:
    """
    Charge the account's creation with the indicator when the sender
    does not exist because payment is approved in a later frame, and
    charge that later approval no creation. A sender with only a nonce
    or only a balance exists, and pays for the indicator alone.
    """
    wallet = pre.deploy_contract(code=Op.STOP)
    costs = fork.gas_costs()
    state_gas = costs.AUTH_BASE
    if sender == "does_not_exist":
        account = pre.fund_eoa(amount=0)
        state_gas += costs.NEW_ACCOUNT
    elif sender == "has_a_nonce":
        account = pre.fund_eoa(amount=0, nonce=5)
    elif sender == "has_a_balance":
        account = pre.fund_eoa(amount=1)
    else:
        raise ValueError(sender)
    payer = pre.fund_eoa()
    tx = Transaction(
        sender=account,
        frames=[
            Frame.proof(account),
            Frame.proof(payer),
            Frame.verify(flags=FrameFlag.APPROVE_EXECUTION),
            set_delegate_frame(
                fork,
                set_delegate(wallet),
                state_gas_limit=state_gas,
                state_gas_used=state_gas,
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
        post={
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(wallet),
                nonce=int(tx.nonce) + 1,
            ),
        },
    )


@pytest.mark.parametrize("value", ["one_wei", "the_whole_balance"])
def test_value_is_checked_before_the_operation(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, value: str
) -> None:
    """
    Revert, for the frame's entry cost alone, a frame that carries more
    value than the sender has left once the transaction's maximum cost
    is collected, as a call would, and run the operation in a frame
    whose value the sender can cover.
    """
    wallet = pre.deploy_contract(code=WALLET)
    balance = 10**18
    account = pre.fund_eoa(amount=balance)
    if value == "one_wei":
        frames = [
            set_delegate_frame(fork, set_delegate(wallet), value=1),
            wallet_frame(fork),
        ]
        after = Account(
            code=DelegationDesignation.ECDSA_DISABLED.designate(wallet),
            storage={1: 1},
        )
    elif value == "the_whole_balance":
        frames = [
            set_delegate_frame(
                fork,
                set_delegate(wallet),
                value=balance,
                outcome=FrameOutcome.REVERT,
                execution_gas=0,
                state_gas_used=0,
            ),
            skipped_frame(),
        ]
        after = unchanged()
    else:
        raise ValueError(value)
    state_test(
        pre=pre, tx=transaction(account, fork, frames), post={account: after}
    )


@pytest.mark.parametrize(
    "shape",
    [
        "set",
        "undone_by_the_next_frame",
        "refused_delegate",
        "out_of_state_gas",
        "out_of_gas_on_the_access",
        "reverted",
    ],
)
def test_block_access_list_holds_the_delegate_once_it_is_charged(
    blockchain_test: BlockchainTestFiller, pre: Alloc, fork: Fork, shape: str
) -> None:
    """
    Record the delegate in the block access list once its access is
    charged, also when the frame then halts or its batch is undone, and
    the indicator as a code change of the sender only when it is
    written. A frame that reverts, or cannot pay for the access, records
    neither.
    """
    wallet = pre.deploy_contract(code=WALLET)
    account = pre.fund_eoa()
    delegate: Address = wallet
    fields: Dict[str, Any] = {}
    follower = skipped_frame()
    charged = True
    written = False
    if shape == "set":
        follower = wallet_frame(fork)
        written = True
    elif shape == "undone_by_the_next_frame":
        fields = {"outcome": FrameOutcome.UNROLLED, "state_gas_used": 0}
        # Too little gas to enter, so this frame never loads the delegate.
        follower = next_frame(outcome=FrameOutcome.HALT, gas_limit=1)
    elif shape == "refused_delegate":
        delegate = pre.fund_eoa()
        fields = {"outcome": FrameOutcome.HALT, "state_gas_used": 0}
    elif shape == "out_of_state_gas":
        fields = {
            "outcome": FrameOutcome.HALT,
            "state_gas_limit": fork.gas_costs().AUTH_BASE - 1,
            "state_gas_used": 0,
        }
    elif shape == "out_of_gas_on_the_access":
        fields = {
            "outcome": FrameOutcome.HALT,
            "gas_limit_delta": -1,
            "state_gas_used": 0,
        }
        charged = False
    elif shape == "reverted":
        fields = {
            "data": set_delegate(delegate) + b"\0",
            "outcome": FrameOutcome.REVERT,
            "execution_gas": 0,
            "state_gas_used": 0,
        }
        charged = False
    else:
        raise ValueError(shape)
    fields.setdefault("data", set_delegate(delegate))
    data = fields.pop("data")
    tx = transaction(
        account, fork, [set_delegate_frame(fork, data, **fields), follower]
    )
    code_changes = []
    if written:
        code_changes.append(
            BalCodeChange(
                block_access_index=1,
                new_code=DelegationDesignation.ECDSA_DISABLED.designate(
                    delegate
                ),
            )
        )
    expectations: Dict[Address, BalAccountExpectation | None] = {
        account: BalAccountExpectation(code_changes=code_changes),
        delegate: None,
    }
    if charged:
        expectations[delegate] = BalAccountExpectation.empty()
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations=expectations
                ),
            )
        ],
        post={},
    )
