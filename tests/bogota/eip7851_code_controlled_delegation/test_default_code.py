"""
Tests of the set-delegate operation of the EIP-8141 default code, which
gives an account without code its first ECDSA-disabled delegation under
[EIP-7851: Code-Controlled EOA Delegation](https://eips.ethereum.org/EIPS/eip-7851).
"""

from typing import Any, Callable, Dict, List, Tuple

import pytest
from execution_testing import (
    EOA,
    Account,
    Address,
    Alloc,
    AuthorizationTuple,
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
    Storage,
    Transaction,
    TransactionException,
    TransactionType,
    compute_create_address,
)

from ..eip8141_frame_transactions.spec import Spec as FrameSpec
from .spec import ref_spec_7851

REFERENCE_SPEC_GIT_PATH = ref_spec_7851.git_path
REFERENCE_SPEC_VERSION = ref_spec_7851.version

pytestmark = pytest.mark.valid_from("EIP7851")

RECORDS_ITS_RUN = Op.SSTORE(1, 1) + Op.STOP
"""Code that stores 1 in slot 1, so the post-state shows that it ran."""

BUDGET = 200_000
"""Gas for a frame whose cost a test does not drive."""


@pytest.fixture
def recorder(pre: Alloc) -> Address:
    """Return a contract that runs `RECORDS_ITS_RUN`, the usual delegate."""
    return pre.deploy_contract(code=RECORDS_ITS_RUN)


def set_delegate(delegate: Address) -> bytes:
    """Return the operation's input: the selector and the 20-byte address."""
    return FrameSpec.SET_DELEGATE_SELECTOR + delegate


def set_delegate_frame(fork: Fork, data: bytes, **overrides: Any) -> Frame:
    """
    Return the `SENDER` frame at the sender that carries `data`, opening
    an atomic batch, and expecting the operation's cost unless
    `overrides` say otherwise.
    """
    fields: Dict[str, Any] = {
        "data": data,
        # Not required: "The sender should set `ATOMIC_BATCH_FLAG` on
        # the frame". `test_sets_the_first_delegation` also runs it alone.
        "flags": FrameFlag.ATOMIC_BATCH,
        # "The frame ends successfully, with no return data and no logs"
        # (step 5).
        "logs": [],
        # "Charge SETSELFDELEGATE_WRITE_GAS from gas_left" (EIP-8141,
        # step 4) is the operation's only execution charge.
        "execution_gas": fork.gas_costs().OPCODE_SETSELFDELEGATE_WRITE,
        "state_gas_used": fork.gas_costs().AUTH_BASE,
    }
    fields.update(overrides)
    if "gas_limit_delta" not in fields:
        fields.setdefault("gas_limit", BUDGET)
    fields.setdefault("state_gas_limit", BUDGET)
    return Frame.sender(**fields)


def next_frame(
    build: Callable[..., Frame] = Frame.sender, **overrides: Any
) -> Frame:
    """
    Return the frame, by default a `SENDER` frame at the sender, that
    follows the operation and runs the new delegate's code when the
    operation succeeded.
    """
    fields: Dict[str, Any] = {
        "gas_limit": BUDGET,
        "state_gas_limit": BUDGET,
        "pin_gas": False,
        "state_gas_used": 0,
    }
    fields.update(overrides)
    return build(**fields)


def recorder_frame(
    fork: Fork, *, delegation_warm: bool = False, **overrides: Any
) -> Frame:
    """
    Return the following frame in which the account's delegate runs
    `RECORDS_ITS_RUN`; the delegate is cold unless `delegation_warm`.
    """
    fields: Dict[str, Any] = {
        "code": RECORDS_ITS_RUN,
        "delegated": True,
        "delegation_warm": delegation_warm,
        "pin_gas": True,
        "state_gas_used": Op.SSTORE(1, 1).state_cost(fork),
    }
    fields.update(overrides)
    return next_frame(**fields)


def skipped_frame() -> Frame:
    """Return the following frame, skipped once the operation failed."""
    return next_frame(outcome=FrameOutcome.SKIPPED)


def unchanged() -> Account:
    """Return the account the transaction leaves without a delegation."""
    return Account(code=b"", storage={}, nonce=1)


def delegated_to(delegate: Address) -> Account:
    """Return the account the operation delegated to `delegate`."""
    return Account(
        code=DelegationDesignation.ECDSA_DISABLED.designate(delegate),
        storage={},
        nonce=1,
    )


def transaction(account: EOA, fork: Fork, frames: List[Frame]) -> Transaction:
    """
    Return the frame transaction of `account`, approved by the default
    code for the account's secp256k1 proof, that runs `frames`.
    """
    return Transaction(
        sender=account,
        frames=[Frame.proof(account), Frame.verify(), *frames],
    ).resolve_frames(fork, pin_total_gas=False)


def accepting_frames(
    fork: Fork, delegate: Address, follower: Frame
) -> List[Frame]:
    """
    Return the operation's frame for `delegate`, outside a batch so the
    write stays whatever the next frame does, and the next frame.
    """
    return [
        set_delegate_frame(fork, set_delegate(delegate), flags=FrameFlag(0)),
        follower,
    ]


def runs_no_code(*, delegation_warm: bool) -> Frame:
    """
    Return the next frame at the account for a delegate without code to
    run, which succeeds for its entry cost alone.
    """
    return next_frame(
        delegated=True, delegation_warm=delegation_warm, pin_gas=True
    )


def halts_on_the_indicator() -> Frame:
    """
    Return the next frame at the account for a delegate that holds a
    delegation indicator: it is not followed again, so its first byte
    halts the frame.
    """
    return next_frame(outcome=FrameOutcome.HALT, pin_gas=True)


ENDINGS = ["reverts", "halts", "is_unrolled", "succeeds"]
"""How the operation of `ending_frames` ends."""


def ending_frames(
    fork: Fork, delegate: Address, ending: str
) -> Tuple[List[Frame], bool]:
    """
    Return the frames whose set-delegate operation for `delegate` ends as
    `ending`, and whether its write stays. `delegate` reverts, so a batch
    whose next frame runs it is unrolled.
    """
    alone = FrameFlag(0)
    if ending == "reverts":
        frames = [
            set_delegate_frame(
                fork,
                set_delegate(Address(0)),
                flags=alone,
                outcome=FrameOutcome.REVERT,
                execution_gas=0,
                state_gas_limit=0,
                state_gas_used=0,
            )
        ]
    elif ending == "halts":
        frames = [
            set_delegate_frame(
                fork,
                set_delegate(delegate),
                flags=alone,
                gas_limit_delta=-1,
                outcome=FrameOutcome.HALT,
                state_gas_used=0,
            )
        ]
    elif ending == "is_unrolled":
        frames = [
            set_delegate_frame(
                fork,
                set_delegate(delegate),
                outcome=FrameOutcome.UNROLLED,
                state_gas_used=0,
            ),
            next_frame(outcome=FrameOutcome.REVERT),
        ]
    elif ending == "succeeds":
        frames = [
            set_delegate_frame(fork, set_delegate(delegate), flags=alone)
        ]
    else:
        raise ValueError(ending)
    return frames, ending == "succeeds"


@pytest.mark.parametrize(
    "batch",
    [
        "atomic_batch",
        "no_atomic_batch",
        "next_frame_is_default",
        "next_frame_at_another_account",
        "last_frame",
    ],
)
@pytest.mark.parametrize("delegate_warm", [False, True])
@pytest.mark.parametrize("sender_named", ["in_neither", "in_both"])
def test_sets_the_first_delegation(
    state_test: StateTestFiller,
    pre: Alloc,
    recorder: Address,
    fork: Fork,
    delegate_warm: bool,
    sender_named: str,
    batch: str,
) -> None:
    """
    Give an account without code an ECDSA-disabled delegation for the
    write gas of `SETSELFDELEGATE` and the state gas of the indicator,
    whatever the delegate's warmth and whether a batch follows. The two
    frames reach the sender through an empty target or its address.
    """
    account = pre.fund_eoa()
    target: Dict[str, Any] = {}
    if sender_named == "in_both":
        target["target"] = account
    elif sender_named != "in_neither":
        raise ValueError(sender_named)
    flags = FrameFlag.ATOMIC_BATCH
    storage: Dict[int, int] = {1: 1}
    followers: List[Frame]
    if batch == "atomic_batch":
        followers = [
            recorder_frame(fork, delegation_warm=delegate_warm, **target)
        ]
    elif batch == "no_atomic_batch":
        flags = FrameFlag(0)
        followers = [
            recorder_frame(fork, delegation_warm=delegate_warm, **target)
        ]
    elif batch == "next_frame_is_default":
        followers = [
            recorder_frame(
                fork,
                delegation_warm=delegate_warm,
                build=Frame.default,
                target=account,
            )
        ]
    elif batch == "next_frame_at_another_account":
        followers = [next_frame(target=pre.deploy_contract(code=Op.STOP))]
        storage = {}
    elif batch == "last_frame":
        flags = FrameFlag(0)
        followers = []
        storage = {}
    else:
        raise ValueError(batch)
    frames = [
        set_delegate_frame(
            fork, set_delegate(recorder), flags=flags, **target
        ),
        *followers,
    ]
    if delegate_warm:
        # An earlier frame at the delegate leaves it warm.
        frames.insert(0, Frame.default(target=recorder, code=RECORDS_ITS_RUN))
    state_test(
        pre=pre,
        tx=transaction(account, fork, frames),
        post={
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(recorder),
                storage=storage,
            ),
        },
    )


@pytest.mark.parametrize(
    "shape",
    [
        "one_byte_short",
        "one_byte_long",
        "selector_alone",
        "padded_delegate",
        "zero_delegate",
        "default_account_delegate",
    ],
)
@pytest.mark.parametrize("sender", ["exists", "does_not_exist"])
def test_reverts_for_a_malformed_input(
    state_test: StateTestFiller,
    pre: Alloc,
    recorder: Address,
    fork: Fork,
    shape: str,
    sender: str,
) -> None:
    """
    Revert, for the frame's entry cost alone, when the input is not
    exactly the selector and one 20-byte address other than zero and the
    default account, before any charge for a sender that does not exist
    yet.
    """
    data = set_delegate(recorder)
    if shape == "one_byte_short":
        data = data[:-1]
    elif shape == "one_byte_long":
        data = data + b"\0"
    elif shape == "selector_alone":
        data = FrameSpec.SET_DELEGATE_SELECTOR
    elif shape == "padded_delegate":
        # The address left-padded to 32 bytes, as the ABI encodes it.
        data = FrameSpec.SET_DELEGATE_SELECTOR + Hash(
            recorder, left_padding=True
        )
    elif shape == "zero_delegate":
        data = set_delegate(Address(0))
    elif shape == "default_account_delegate":
        # Only the set-key operation writes a delegation to the default
        # code, together with a key.
        data = set_delegate(FrameSpec.DEFAULT_ACCOUNT)
    else:
        raise ValueError(shape)
    # No state gas: a check made after a state charge would halt the frame
    # instead of reverting it.
    reverts = set_delegate_frame(
        fork,
        data,
        outcome=FrameOutcome.REVERT,
        execution_gas=0,
        state_gas_limit=0,
        state_gas_used=0,
    )
    if sender == "exists":
        account = pre.fund_eoa()
        tx = transaction(account, fork, [reverts, skipped_frame()])
    elif sender == "does_not_exist":
        # Payment is approved after the operation, so the sender does not
        # exist when it runs, and the payer's approval creates it.
        account = pre.fund_eoa(amount=0)
        payer = pre.fund_eoa()
        new_account = fork.gas_costs().NEW_ACCOUNT
        tx = Transaction(
            sender=account,
            frames=[
                Frame.proof(account),
                Frame.proof(payer),
                Frame.verify(flags=FrameFlag.APPROVE_EXECUTION),
                reverts,
                skipped_frame(),
                Frame.verify(
                    flags=FrameFlag.APPROVE_PAYMENT,
                    target=payer,
                    state_gas_limit=new_account,
                    state_gas_used=new_account,
                ),
            ],
        ).resolve_frames(fork, payer=payer, pin_total_gas=False)
    else:
        raise ValueError(sender)
    state_test(pre=pre, tx=tx, post={account: unchanged()})


@pytest.mark.parametrize(
    "shape",
    [
        "no_data",
        "another_selector",
        "four_byte_selector",
        "default_frame",
        "another_account",
    ],
)
def test_other_frames_at_an_account_without_code_do_nothing(
    state_test: StateTestFiller,
    pre: Alloc,
    recorder: Address,
    fork: Fork,
    shape: str,
) -> None:
    """
    Succeed without a delegation, as empty code does, in a frame that
    is not a `SENDER` frame at the sender carrying the selector.
    """
    account = pre.fund_eoa()
    data = set_delegate(recorder)
    target: Address = account
    build = Frame.sender
    if shape == "no_data":
        data = b""
    elif shape == "another_selector":
        # A selector that no operation of the default code takes.
        data = b"\xff" + data[1:]
    elif shape == "four_byte_selector":
        # The selector of `setDelegate(address)` that the operation took
        # before it had a one-byte selector.
        data = bytes.fromhex("ca5eb5e1") + recorder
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


@pytest.mark.with_all_delegation_designations
def test_an_account_with_code_runs_its_code(
    state_test: StateTestFiller,
    pre: Alloc,
    delegation_designation: DelegationDesignation,
) -> None:
    """
    Run the code of an account that has a delegation for the selector,
    as for any input: the default code is for accounts without code,
    whichever indicator the account holds.
    """
    approve = FrameFlag.APPROVE_EXECUTION | FrameFlag.APPROVE_PAYMENT
    delegate_code = Conditional(
        condition=Op.ISZERO(Op.CALLDATASIZE),
        if_true=Op.APPROVE(0, 0, approve),
        if_false=Op.SSTORE(1, 1) + Op.STOP,
    )
    delegate = pre.deploy_contract(code=delegate_code)
    other = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(
        delegation=delegate, delegation_designation=delegation_designation
    )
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
                code=delegation_designation.designate(delegate),
                storage={1: 1},
            ),
        },
    )


@pytest.mark.parametrize(
    "delegate",
    [
        "no_account",
        "key_only_account",
        "created_in_an_earlier_frame",
        "the_account_itself",
    ],
)
def test_accepts_a_delegate_without_runnable_code(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, delegate: str
) -> None:
    """
    Write the delegation to a delegate with no code, with code created in
    this transaction, or that is the account itself, without checking it.
    The next frame at the account then runs that delegate's code.
    """
    account = pre.fund_eoa()
    earlier: List[Frame] = []
    post: Dict[Address, Account] = {}
    argument: Address
    if delegate == "no_account":
        argument = pre.fund_eoa(amount=0)
        follower = runs_no_code(delegation_warm=False)
    elif delegate == "key_only_account":
        argument = pre.fund_eoa()
        follower = runs_no_code(delegation_warm=False)
    elif delegate == "the_account_itself":
        argument = account
        follower = halts_on_the_indicator()
    elif delegate == "created_in_an_earlier_frame":
        # The operation does not look at the delegate: one create opcode.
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
        # The creation in the earlier frame left the delegate warm.
        follower = next_frame(
            code=Op.STOP, delegated=True, delegation_warm=True, pin_gas=True
        )
    else:
        raise ValueError(delegate)
    post[account] = delegated_to(argument)
    frames = [*earlier, *accepting_frames(fork, argument, follower)]
    state_test(pre=pre, tx=transaction(account, fork, frames), post=post)


@pytest.mark.with_all_delegation_designations
def test_accepts_a_delegate_with_a_delegation(
    state_test: StateTestFiller, pre: Alloc, recorder: Address, fork: Fork
) -> None:
    """
    Write the delegation to a delegate that holds a delegation of its
    own, which the next frame at the account cannot run.
    """
    account = pre.fund_eoa()
    delegate = pre.fund_eoa(delegation=recorder)
    frames = accepting_frames(fork, delegate, halts_on_the_indicator())
    state_test(
        pre=pre,
        tx=transaction(account, fork, frames),
        post={account: delegated_to(delegate)},
    )


@pytest.mark.with_all_precompiles
def test_accepts_a_precompile_delegate(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, precompile: int
) -> None:
    """
    Write the delegation to a precompile, which the next frame at the
    account runs as empty code.
    """
    account = pre.fund_eoa()
    delegate = Address(precompile)
    # Every frame starts with the precompiles warm.
    frames = accepting_frames(
        fork, delegate, runs_no_code(delegation_warm=True)
    )
    state_test(
        pre=pre,
        tx=transaction(account, fork, frames),
        post={account: delegated_to(delegate)},
    )


@pytest.mark.with_all_protocol_verifiers
def test_accepts_a_protocol_verifier_delegate(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
) -> None:
    """
    Write the delegation to a protocol verifier, which the next frame at
    the account runs as empty code.
    """
    account = pre.fund_eoa()
    frames = accepting_frames(
        fork, protocol_verifier, runs_no_code(delegation_warm=False)
    )
    state_test(
        pre=pre,
        tx=transaction(account, fork, frames),
        post={account: delegated_to(protocol_verifier)},
    )


@pytest.mark.parametrize("batch", ["atomic_batch", "alone"])
@pytest.mark.parametrize("delegate_warm", [False, True])
@pytest.mark.parametrize(
    "budget",
    [
        "its_cost",
        "one_gas_to_spare",
        "one_execution_gas_less",
        "one_state_gas_less",
    ],
)
def test_halts_below_its_cost(
    state_test: StateTestFiller,
    pre: Alloc,
    recorder: Address,
    fork: Fork,
    delegate_warm: bool,
    budget: str,
    batch: str,
) -> None:
    """
    Succeed in a frame whose execution budget holds exactly the entry and
    the write gas, and whose state budget holds exactly the indicator;
    halt with one unit less in either. The delegate's warmth
    does not move the boundary, since the operation does not access it.
    A frame outside a batch shows the halt itself writes nothing, with no
    batch rollback to undo it.
    """
    account = pre.fund_eoa()
    indicator = fork.gas_costs().AUTH_BASE
    fields: Dict[str, Any] = {
        "gas_limit_delta": 0,
        "state_gas_limit": indicator,
    }
    if budget == "its_cost":
        halts = False
    elif budget == "one_gas_to_spare":
        fields = {"gas_limit_delta": 1, "state_gas_limit": indicator + 1}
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
    follower = recorder_frame(fork, delegation_warm=delegate_warm)
    after = Account(
        code=DelegationDesignation.ECDSA_DISABLED.designate(recorder),
        storage={1: 1},
        nonce=1,
    )
    if halts:
        fields["outcome"] = FrameOutcome.HALT
        fields["state_gas_used"] = 0
        follower = skipped_frame()
        after = unchanged()
    if batch == "atomic_batch":
        frames = [
            set_delegate_frame(fork, set_delegate(recorder), **fields),
            follower,
        ]
    elif batch == "alone":
        fields["flags"] = FrameFlag(0)
        frames = [set_delegate_frame(fork, set_delegate(recorder), **fields)]
        if not halts:
            after = delegated_to(recorder)
    else:
        raise ValueError(batch)
    if delegate_warm:
        frames.insert(0, Frame.default(target=recorder, code=RECORDS_ITS_RUN))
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
    delegate = pre.deploy_contract(code=Op.SSTORE(1, 1) + fails)
    account = pre.fund_eoa()
    frames = [
        set_delegate_frame(
            fork,
            set_delegate(delegate),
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
    delegate = pre.deploy_contract(code=Op.STOP)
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
                set_delegate(delegate),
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
                code=DelegationDesignation.ECDSA_DISABLED.designate(delegate),
                nonce=int(tx.nonce) + 1,
            ),
        },
    )


@pytest.mark.parametrize("names", ["the_same_delegate", "another_delegate"])
def test_a_later_instruction_compares_with_the_written_indicator(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, names: str
) -> None:
    """
    Compare a `SETSELFDELEGATE` in a later frame with the indicator the
    operation wrote: naming its delegate again costs only the access and
    leaves the code, and naming another one is charged the write.
    """
    wallet = pre.deploy_contract(code=Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)))
    account = pre.fund_eoa()
    if names == "the_same_delegate":
        argument = wallet
    elif names == "another_delegate":
        argument = pre.deploy_contract(code=Op.STOP)
    else:
        raise ValueError(names)
    frames = accepting_frames(
        fork,
        wallet,
        next_frame(
            data=Hash(argument, left_padding=True),
            code=Op.SETSELFDELEGATE(
                Op.CALLDATALOAD(0),
                indicator_unchanged=argument == wallet,
            ),
            delegated=True,
            # The operation does not access its delegate.
            delegation_warm=False,
            pin_gas=True,
        ),
    )
    state_test(
        pre=pre,
        tx=transaction(account, fork, frames),
        post={account: delegated_to(argument)},
    )


@pytest.mark.parametrize("value", ["one_wei", "the_whole_balance"])
def test_value_is_checked_before_the_operation(
    state_test: StateTestFiller,
    pre: Alloc,
    recorder: Address,
    fork: Fork,
    value: str,
) -> None:
    """
    Revert, for the frame's entry cost alone, a frame that carries more
    value than the sender has left once the transaction's maximum cost
    is collected, as a call would, and run the operation in a frame
    whose value the sender can cover, leaving its balance as it was.
    """
    balance = 10**18
    account = pre.fund_eoa(amount=balance)
    post = {}
    if value == "one_wei":
        # Records the account's balance, then whether it is unchanged.
        observer = pre.deploy_contract(
            code=Conditional(
                condition=Op.ISZERO(Op.CALLDATALOAD(0)),
                if_true=Op.SSTORE(0, Op.BALANCE(account)),
                if_false=Op.SSTORE(1, Op.EQ(Op.SLOAD(0), Op.BALANCE(account))),
            )
        )
        sstore = Op.SSTORE(1, 1).state_cost(fork)
        frames = [
            next_frame(
                build=Frame.default,
                target=observer,
                data=Hash(0),
                state_gas_used=sstore,
            ),
            set_delegate_frame(fork, set_delegate(recorder), value=1),
            recorder_frame(fork),
            next_frame(
                build=Frame.default,
                target=observer,
                data=Hash(1),
                state_gas_used=sstore,
            ),
        ]
        balance_unchanged = Storage()
        balance_unchanged[1] = 1
        balance_unchanged.set_expect_any(0)
        post[observer] = Account(storage=balance_unchanged)
        after = Account(
            code=DelegationDesignation.ECDSA_DISABLED.designate(recorder),
            storage={1: 1},
        )
    elif value == "the_whole_balance":
        frames = [
            set_delegate_frame(
                fork,
                set_delegate(recorder),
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
    post[account] = after
    state_test(pre=pre, tx=transaction(account, fork, frames), post=post)


@pytest.mark.parametrize(
    "shape",
    [
        "set",
        "set_then_called",
        "undone_by_the_next_frame",
        "zero_delegate",
        "out_of_state_gas",
        "out_of_gas",
        "reverted",
    ],
)
def test_block_access_list_holds_the_delegate_only_once_called(
    state_test: StateTestFiller,
    pre: Alloc,
    recorder: Address,
    fork: Fork,
    shape: str,
) -> None:
    """
    Leave the delegate out of the block access list, as the operation
    does not access it, until a later frame runs its code; record the
    indicator as a code change of the sender only when it is written.
    """
    account = pre.fund_eoa()
    delegate: Address = recorder
    fields: Dict[str, Any] = {}
    followers = [skipped_frame()]
    called = False
    written = False
    if shape == "set":
        fields = {"flags": FrameFlag(0)}
        followers = []
        written = True
    elif shape == "set_then_called":
        # The delegate's access is cold in the next frame.
        followers = [recorder_frame(fork)]
        called = True
        written = True
    elif shape == "undone_by_the_next_frame":
        fields = {"outcome": FrameOutcome.UNROLLED, "state_gas_used": 0}
        # Too little gas to enter, so this frame never loads the delegate.
        followers = [next_frame(outcome=FrameOutcome.HALT, gas_limit=1)]
    elif shape == "zero_delegate":
        delegate = Address(0)
        fields = {
            "outcome": FrameOutcome.REVERT,
            "execution_gas": 0,
            "state_gas_used": 0,
        }
    elif shape == "out_of_state_gas":
        fields = {
            "outcome": FrameOutcome.HALT,
            "state_gas_limit": fork.gas_costs().AUTH_BASE - 1,
            "state_gas_used": 0,
        }
    elif shape == "out_of_gas":
        fields = {
            "outcome": FrameOutcome.HALT,
            "gas_limit_delta": -1,
            "state_gas_used": 0,
        }
    elif shape == "reverted":
        fields = {
            "data": set_delegate(delegate) + b"\0",
            "outcome": FrameOutcome.REVERT,
            "execution_gas": 0,
            "state_gas_used": 0,
        }
    else:
        raise ValueError(shape)
    fields.setdefault("data", set_delegate(delegate))
    data = fields.pop("data")
    tx = transaction(
        account, fork, [set_delegate_frame(fork, data, **fields), *followers]
    )
    code_changes = []
    after = unchanged()
    if written:
        indicator = DelegationDesignation.ECDSA_DISABLED.designate(delegate)
        code_changes.append(
            BalCodeChange(block_access_index=1, new_code=indicator)
        )
        after = Account(code=indicator, storage={1: 1} if called else {})
    expectations: Dict[Address, BalAccountExpectation | None] = {
        account: BalAccountExpectation(code_changes=code_changes),
        delegate: None,
    }
    if called:
        expectations[delegate] = BalAccountExpectation.empty()
    state_test(
        pre=pre,
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations=expectations
        ),
        post={account: after},
    )


@pytest.mark.with_all_typed_transactions(
    selector=lambda tx_type: tx_type != TransactionType.FRAME
)
@pytest.mark.parametrize("block", ["same_block", "next_block"])
@pytest.mark.parametrize(
    "ending",
    [
        pytest.param(ending, marks=pytest.mark.exception_test)
        if ending == "succeeds"
        else ending
        for ending in ENDINGS
    ],
)
def test_a_failed_operation_leaves_the_key_sending(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    sender: EOA,
    typed_transaction: Transaction,
    ending: str,
    block: str,
) -> None:
    """
    Accept a transaction the account signs after its set-delegate
    operation failed, in the same block or the next; reject it after the
    operation succeeded.
    """
    delegate = pre.deploy_contract(code=Op.REVERT(0, 0))
    frames, written = ending_frames(fork, delegate, ending)
    # `typed_transaction` took the sender's first nonce when it was built.
    disabling = Transaction(
        sender=sender,
        nonce=0,
        frames=[Frame.proof(sender), Frame.verify(), *frames],
    ).resolve_frames(fork, pin_total_gas=False)
    stores_caller = pre.deploy_contract(code=Op.SSTORE(0, Op.CALLER))
    signed = typed_transaction.copy(nonce=1, to=stores_caller)
    if written:
        signed.error = TransactionException.SENDER_NOT_EOA
    if block == "same_block":
        blocks = [Block(txs=[disabling, signed], exception=signed.error)]
    elif block == "next_block":
        blocks = [
            Block(txs=[disabling]),
            Block(txs=[signed], exception=signed.error),
        ]
    else:
        raise ValueError(block)
    if not written:
        after = Account(code=b"", nonce=2)
        stored = Account(storage={0: sender})
    elif block == "same_block":
        # The rejected block leaves the pre-state.
        after = Account(code=b"", nonce=0)
        stored = Account(storage={})
    else:
        after = delegated_to(delegate)
        stored = Account(storage={})
    blockchain_test(
        pre=pre,
        blocks=blocks,
        post={sender: after, stores_caller: stored},
    )


@pytest.mark.parametrize("block", ["same_block", "next_block"])
@pytest.mark.parametrize("ending", ENDINGS)
def test_a_failed_operation_leaves_the_key_authorizing(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    recorder: Address,
    ending: str,
    block: str,
) -> None:
    """
    Apply an EIP-7702 authorization the account signs after its
    set-delegate operation failed, in the same block or the next; skip it
    after the operation succeeded.
    """
    account = pre.fund_eoa()
    delegate = pre.deploy_contract(code=Op.REVERT(0, 0))
    frames, written = ending_frames(fork, delegate, ending)
    disabling = transaction(account, fork, frames)
    authorizing = Transaction(
        sender=pre.fund_eoa(),
        to=recorder,
        authorization_list=[
            AuthorizationTuple(
                address=recorder, nonce=account.nonce, signer=account
            )
        ],
    )
    if block == "same_block":
        blocks = [Block(txs=[disabling, authorizing])]
    elif block == "next_block":
        blocks = [Block(txs=[disabling]), Block(txs=[authorizing])]
    else:
        raise ValueError(block)
    if written:
        after = delegated_to(delegate)
    else:
        after = Account(
            code=DelegationDesignation.ECDSA_ENABLED.designate(recorder),
            storage={},
            nonce=2,
        )
    blockchain_test(pre=pre, blocks=blocks, post={account: after})


@pytest.mark.parametrize(
    "budget",
    [
        "its_cost",
        "one_gas_to_spare",
        "one_execution_gas_less",
        "the_account_but_not_the_indicator",
        "one_gas_less_than_the_account",
    ],
)
def test_halts_below_its_cost_for_an_account_that_does_not_exist_yet(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    recorder: Address,
    budget: str,
) -> None:
    """
    Succeed in a frame whose state budget holds exactly the new account
    and the indicator, and halt with one unit less of either budget, also
    once the account's creation is charged. After a halt the payment
    approval creates the account, and charges its creation.
    """
    costs = fork.gas_costs()
    account = pre.fund_eoa(amount=0)
    payer = pre.fund_eoa()
    both = costs.NEW_ACCOUNT + costs.AUTH_BASE
    fields: Dict[str, Any] = {
        "flags": FrameFlag(0),
        "gas_limit_delta": 0,
        "state_gas_limit": both,
        "state_gas_used": both,
    }
    if budget == "its_cost":
        halts = False
    elif budget == "one_gas_to_spare":
        fields["gas_limit_delta"] = 1
        fields["state_gas_limit"] = both + 1
        halts = False
    elif budget == "one_execution_gas_less":
        # The write's execution charge follows the account's state charge.
        fields["gas_limit_delta"] = -1
        halts = True
    elif budget == "the_account_but_not_the_indicator":
        # Execution gas to spare, which only a halt consumes.
        del fields["gas_limit_delta"]
        fields["state_gas_limit"] = both - 1
        halts = True
    elif budget == "one_gas_less_than_the_account":
        fields["state_gas_limit"] = costs.NEW_ACCOUNT - 1
        halts = True
    else:
        raise ValueError(budget)
    if halts:
        fields["outcome"] = FrameOutcome.HALT
        fields["state_gas_used"] = 0
        creation = costs.NEW_ACCOUNT
        after = Account(code=b"", storage={}, nonce=1)
    else:
        creation = 0
        after = delegated_to(recorder)
    tx = Transaction(
        sender=account,
        frames=[
            Frame.proof(account),
            Frame.proof(payer),
            Frame.verify(flags=FrameFlag.APPROVE_EXECUTION),
            set_delegate_frame(fork, set_delegate(recorder), **fields),
            # The same budget either way, so its charge shows which frame
            # created the account.
            Frame.verify(
                flags=FrameFlag.APPROVE_PAYMENT,
                target=payer,
                state_gas_limit=costs.NEW_ACCOUNT,
                state_gas_used=creation,
            ),
        ],
    ).resolve_frames(fork, payer=payer, pin_total_gas=False)
    state_test(pre=pre, tx=tx, post={account: after})


@pytest.mark.parametrize("ending", ["revert", "halt"])
def test_an_unrolled_operation_leaves_the_account_to_the_approval(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, ending: str
) -> None:
    """
    Charge no creation to a set-delegate operation that created the
    account in a batch that is then unrolled, and charge it to the
    payment approval after the batch, which creates the account.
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
    costs = fork.gas_costs()
    delegate = pre.deploy_contract(code=fails)
    account = pre.fund_eoa(amount=0)
    payer = pre.fund_eoa()
    tx = Transaction(
        sender=account,
        frames=[
            Frame.proof(account),
            Frame.proof(payer),
            Frame.verify(flags=FrameFlag.APPROVE_EXECUTION),
            # "Executed frame receipts retain ... zero state gas used"
            # once the batch is unrolled.
            set_delegate_frame(
                fork,
                set_delegate(delegate),
                state_gas_limit=costs.NEW_ACCOUNT + costs.AUTH_BASE,
                outcome=FrameOutcome.UNROLLED,
                state_gas_used=0,
            ),
            next_frame(outcome=outcome),
            Frame.verify(
                flags=FrameFlag.APPROVE_PAYMENT,
                target=payer,
                state_gas_limit=costs.NEW_ACCOUNT,
                state_gas_used=costs.NEW_ACCOUNT,
            ),
        ],
    ).resolve_frames(fork, payer=payer, pin_total_gas=False)
    state_test(
        pre=pre,
        tx=tx,
        post={account: Account(code=b"", storage={}, nonce=1)},
    )


@pytest.mark.parametrize(
    "failure",
    ["halts_on_the_write", "halts_on_the_indicator", "is_unrolled"],
)
def test_a_failed_operation_charges_the_creation_again(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, failure: str
) -> None:
    """
    Charge the account's creation again to a set-delegate operation that
    follows one that charged it and then halted or was unrolled, since
    the account still does not exist; the payment approval after it
    charges none.
    """
    costs = fork.gas_costs()
    both = costs.NEW_ACCOUNT + costs.AUTH_BASE
    delegate = pre.deploy_contract(code=Op.REVERT(0, 0))
    account = pre.fund_eoa(amount=0)
    payer = pre.fund_eoa()
    failed: List[Frame]
    if failure == "halts_on_the_write":
        failed = [
            set_delegate_frame(
                fork,
                set_delegate(delegate),
                flags=FrameFlag(0),
                gas_limit_delta=-1,
                state_gas_limit=both,
                outcome=FrameOutcome.HALT,
                state_gas_used=0,
            )
        ]
    elif failure == "halts_on_the_indicator":
        failed = [
            set_delegate_frame(
                fork,
                set_delegate(delegate),
                flags=FrameFlag(0),
                state_gas_limit=both - 1,
                outcome=FrameOutcome.HALT,
                state_gas_used=0,
            )
        ]
    elif failure == "is_unrolled":
        # The next frame runs `delegate`, which reverts.
        failed = [
            set_delegate_frame(
                fork,
                set_delegate(delegate),
                state_gas_limit=both,
                outcome=FrameOutcome.UNROLLED,
                state_gas_used=0,
            ),
            next_frame(outcome=FrameOutcome.REVERT),
        ]
    else:
        raise ValueError(failure)
    tx = Transaction(
        sender=account,
        frames=[
            Frame.proof(account),
            Frame.proof(payer),
            Frame.verify(flags=FrameFlag.APPROVE_EXECUTION),
            *failed,
            set_delegate_frame(
                fork,
                set_delegate(delegate),
                flags=FrameFlag(0),
                state_gas_limit=both,
                state_gas_used=both,
            ),
            Frame.verify(
                flags=FrameFlag.APPROVE_PAYMENT,
                target=payer,
                state_gas_limit=costs.NEW_ACCOUNT,
                state_gas_used=0,
            ),
        ],
    ).resolve_frames(fork, payer=payer, pin_total_gas=False)
    state_test(pre=pre, tx=tx, post={account: delegated_to(delegate)})
