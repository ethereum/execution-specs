"""
Warmth tests for
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

Each frame of a frame transaction starts warm with the transaction
sender, the coinbase, and the precompiles — but not its own target,
whose warm or cold access is charged at frame entry within the frame's
own gas. A successful frame commits everything it accessed to the warm
journal shared across frames; a reverting or halting frame discards
its accesses, so nothing it touched stays warm.

A protocol verifier is no precompile: outside a proof frame it starts
cold, and becomes warm as any other address does.

The tests observe warmth in two ways: by measuring the gas of a
`BALANCE` on a subject address inside a frame, and by declaring a
frame's target warm or cold, which the frame receipt's `gas_used`
then pins.
"""

from typing import Any

import pytest
from execution_testing import (
    AccessList,
    Account,
    Address,
    Alloc,
    Bytecode,
    CodeGasMeasure,
    Environment,
    Fork,
    Frame,
    FrameOutcome,
    Op,
    StateTestFiller,
    Storage,
    Transaction,
)

from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")

TOUCH_FRAME_GAS = 200_000
"""Gas limit of the frames that warm the subject address."""


class BalanceProbe:
    """
    A deployed contract measuring the gas of a `BALANCE` on a subject.

    The measurement lands in storage slot 0, where `CodeGasMeasure`
    writes it, and the probe's post account expects the warm or cold
    access cost there, per `warm`, the access the probe is expected to
    perform. `warm` also tags the measured `BALANCE`'s metadata, so the
    probe's code prices the frame's actual execution.
    """

    def __init__(
        self, pre: Alloc, subject: Address, fork: Fork, *, warm: bool = False
    ) -> None:
        """Deploy a probe measuring a `BALANCE` on `subject`."""
        access_gas = Op.BALANCE(address_warm=warm).gas_cost(fork)
        measured = Op.BALANCE(address=subject, address_warm=warm)
        self.code = CodeGasMeasure(
            code=measured,
            overhead_cost=measured.gas_cost(fork) - access_gas,
            extra_stack_items=1,
        )
        self.address = pre.deploy_contract(code=self.code)
        self.post_account = Account(storage={0: access_gas})

    def measure_frame(self) -> Frame:
        """
        Return a `DEFAULT` frame calling the probe.

        The probe is always a fresh, untouched frame target, so its
        entry access is cold. The frame takes the default budgets,
        since its receipt's gas follows from its code.
        """
        return Frame.default(target=self.address, code=self.code)


def outcome_tail(outcome: FrameOutcome) -> Bytecode:
    """Return the code ending a contract with the given outcome."""
    match outcome:
        case FrameOutcome.SUCCESS:
            return Op.STOP
        case FrameOutcome.REVERT:
            return Op.REVERT(0, 0)
        case FrameOutcome.HALT:
            return Op.INVALID
        case _:
            raise ValueError(f"no code ends a frame as {outcome}")


def account_read(opcode: Op, subject: Address, *, warm: bool) -> Bytecode:
    """
    Return code reading `subject`'s account with `opcode` and leaving
    nothing on the stack, priced as a warm or a cold access.
    """
    if opcode == Op.EXTCODECOPY:
        return Op.EXTCODECOPY(address=subject, size=0, address_warm=warm)
    return Op.POP(opcode(address=subject, address_warm=warm))


def test_sender_is_warm(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Measure a `BALANCE` of the transaction sender from a `DEFAULT`
    frame.

    The sender seeds the warm journal of every frame transaction, so
    the access is warm even though the frame involves the sender in no
    other way.
    """
    sender = pre.fund_eoa()
    probe = BalanceProbe(pre, sender, fork, warm=True)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            probe.measure_frame(),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            probe.address: probe.post_account,
        },
    )


def test_coinbase_is_warm(
    state_test: StateTestFiller,
    env: Environment,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Measure a `BALANCE` of the coinbase from a `DEFAULT` frame.

    The coinbase is warmed at the entry of every frame, so the access
    is warm.
    """
    sender = pre.fund_eoa()
    probe = BalanceProbe(pre, env.fee_recipient, fork, warm=True)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            probe.measure_frame(),
        ],
    ).resolve_frames(fork)

    state_test(
        env=env,
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            probe.address: probe.post_account,
        },
    )


@pytest.mark.parametrize(
    "outcome",
    [
        pytest.param(FrameOutcome.SUCCESS, id="success_carries_target_warmth"),
        pytest.param(FrameOutcome.REVERT, id="revert_discards_target_warmth"),
        pytest.param(FrameOutcome.HALT, id="halt_discards_target_warmth"),
    ],
)
def test_frame_target_entry_charge(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    outcome: FrameOutcome,
) -> None:
    """
    Charge a frame's target access at frame entry, within the frame's
    own gas.

    The target is not pre-warmed, so the first frame pays the cold
    account access — pinned by its receipt's `gas_used`. A second
    frame with the same target pays only the warm access if the first
    frame succeeded; a reverting frame discards the warmth it charged
    for, so the second frame pays the cold access again.

    A halting frame forfeits its whole gas limit regardless of the
    entry charge, which would leave the receipts blind if both frames
    halted, so the halt scenario gates the target on its call data:
    the first frame sends none and halts, the second sends one byte
    and executes cleanly — pinning a cold entry charge, because the
    halting frame discarded the target's warmth.
    """
    sender = pre.fund_eoa()

    if outcome is FrameOutcome.HALT:
        # Halt on empty call data, return cleanly otherwise: a zero
        # `CALLDATASIZE` falls through the `JUMPI` into `INVALID`;
        # non-empty data jumps to the `JUMPDEST` at offset 5.
        target_code = (
            Op.JUMPI(5, Op.CALLDATASIZE) + Op.INVALID + Op.JUMPDEST + Op.STOP
        )
    else:
        target_code = outcome_tail(outcome)
    target = pre.deploy_contract(code=target_code)

    def touch(**facts: Any) -> Frame:
        return Frame.default(
            target=target,
            code=target_code,
            gas_limit=TOUCH_FRAME_GAS,
            **facts,
        )

    match outcome:
        case FrameOutcome.SUCCESS:
            # The first frame's success leaves the target warm.
            touches = [touch(), touch(warm=True)]
        case FrameOutcome.REVERT:
            # The revert discards the warmth it charged for.
            touches = [touch(outcome=outcome), touch(outcome=outcome)]
        case FrameOutcome.HALT:
            touches = [touch(outcome=outcome, data=b""), touch(data=b"\x01")]
        case _:
            raise ValueError(f"unhandled outcome: {outcome}")

    tx = Transaction(
        sender=sender,
        frames=[Frame.verify(), *touches],
    ).resolve_frames(fork)

    state_test(pre=pre, tx=tx, post={sender: Account(nonce=1)})


@pytest.mark.parametrize(
    "outcome,carries",
    [
        pytest.param(FrameOutcome.SUCCESS, True, id="success_carries"),
        pytest.param(FrameOutcome.REVERT, False, id="revert_discards"),
        pytest.param(FrameOutcome.HALT, False, id="halt_discards"),
    ],
)
def test_warmth_carry_to_next_frame(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    outcome: FrameOutcome,
    carries: bool,
) -> None:
    """
    Warm an address in one frame and measure its access cost in the
    next.

    A successful frame commits its accesses to the warm journal shared
    across frames, so the next frame sees the address warm. A frame
    that reverts or halts discards them, and the next frame pays the
    cold access again.
    """
    sender = pre.fund_eoa()
    subject = pre.fund_eoa(amount=1)
    warmer_code = Op.POP(Op.BALANCE(subject)) + outcome_tail(outcome)
    warmer = pre.deploy_contract(code=warmer_code)
    probe = BalanceProbe(pre, subject, fork, warm=carries)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.default(
                target=warmer,
                code=warmer_code,
                gas_limit=TOUCH_FRAME_GAS,
                outcome=outcome,
            ),
            probe.measure_frame(),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            probe.address: probe.post_account,
        },
    )


def test_payer_warm_after_default_code_payment_approval(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Measure a `BALANCE` of the payer in the frame after a sponsored
    payment approval through the payer's protocol default code.

    The payer needs no warming rule of its own: it is the resolved
    target of the frame that approves payment, so that frame charges
    the payer's access at entry — a cold one, the transaction having
    touched the sponsor nowhere else — and commits the warmth to the
    journal shared across frames when it succeeds.
    """
    sender = pre.fund_eoa()
    payer = pre.fund_eoa()
    probe = BalanceProbe(pre, payer, fork, warm=True)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.proof(payer),
            Frame.verify(flags=Spec.APPROVE_EXECUTION),
            Frame.verify(flags=Spec.APPROVE_PAYMENT, target=payer),
            probe.measure_frame(),
        ],
    ).resolve_frames(fork, payer=payer)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            probe.address: probe.post_account,
        },
    )


@pytest.mark.parametrize(
    "mode,origin_warm",
    [
        pytest.param(Spec.MODE_DEFAULT, False, id="default_frame_origin_cold"),
        pytest.param(Spec.MODE_VERIFY, False, id="verify_frame_origin_cold"),
        pytest.param(Spec.MODE_SENDER, True, id="sender_frame_origin_warm"),
    ],
)
def test_origin_warmth_by_frame_mode(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    mode: int,
    origin_warm: bool,
) -> None:
    """
    Access the balance of `ORIGIN` in each frame mode, pinning its
    warm or cold cost through the frame receipt's gas.

    The frame entry point is not pre-warmed, so the access is cold in
    `DEFAULT` and `VERIFY` frames, where `ORIGIN` is the entry point.
    In a `SENDER` frame `ORIGIN` is the transaction sender, which
    seeds the warm journal. The receipt pins the gas — rather than a
    stored measurement — so the probe stays free of state writes and
    runs unchanged in a `VERIFY` frame.
    """
    sender = pre.fund_eoa()
    code = Op.POP(Op.BALANCE(Op.ORIGIN, address_warm=origin_warm)) + Op.STOP
    prober = pre.deploy_contract(code=code)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame(
                target=prober,
                mode=mode,
                code=code,
                gas_limit=TOUCH_FRAME_GAS,
            ),
        ],
    ).resolve_frames(fork)

    state_test(pre=pre, tx=tx, post={sender: Account(nonce=1)})


@pytest.mark.parametrize(
    "child_outcome,frame_outcome,carries",
    [
        pytest.param(
            FrameOutcome.SUCCESS,
            FrameOutcome.SUCCESS,
            True,
            id="child_and_frame_succeed",
        ),
        pytest.param(
            FrameOutcome.REVERT,
            FrameOutcome.SUCCESS,
            False,
            id="child_reverts",
        ),
        pytest.param(
            FrameOutcome.HALT, FrameOutcome.SUCCESS, False, id="child_halts"
        ),
        pytest.param(
            FrameOutcome.SUCCESS,
            FrameOutcome.REVERT,
            False,
            id="frame_reverts",
        ),
        pytest.param(
            FrameOutcome.SUCCESS, FrameOutcome.HALT, False, id="frame_halts"
        ),
    ],
)
def test_warmth_from_inner_call(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    child_outcome: FrameOutcome,
    frame_outcome: FrameOutcome,
    carries: bool,
) -> None:
    """
    Warm an address at call depth 1 inside a frame and measure its
    access cost in the next frame.

    The child call's accesses surface into the frame's top-level EVM
    only when the child returns successfully, and reach the warm
    journal shared across frames only when the frame itself succeeds
    as well. Either the child or the frame reverting or halting
    discards the access, and the next frame pays the cold cost.
    """
    sender = pre.fund_eoa()
    subject = pre.fund_eoa(amount=1)
    child_code = Op.POP(Op.BALANCE(subject)) + outcome_tail(child_outcome)
    child = pre.deploy_contract(code=child_code)
    outer_code = Op.POP(Op.CALL(Op.GAS, child, 0, 0, 0, 0, 0)) + outcome_tail(
        frame_outcome
    )
    outer = pre.deploy_contract(code=outer_code)
    probe = BalanceProbe(pre, subject, fork, warm=carries)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.default(
                target=outer,
                gas_limit=TOUCH_FRAME_GAS,
                outcome=frame_outcome,
                execution_gas=(
                    outer_code.execution_cost(fork)
                    + child_code.execution_cost(fork)
                ),
                # A halting child consumes all the gas forwarded to it,
                # an amount the 63/64 retention rule sets rather than
                # the code under test.
                pin_gas=child_outcome is not FrameOutcome.HALT,
            ),
            probe.measure_frame(),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            probe.address: probe.post_account,
        },
    )


@pytest.mark.with_all_precompiles
def test_precompile_is_warm(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    precompile: int,
) -> None:
    """
    Measure a `BALANCE` of each precompile from a `DEFAULT` frame: the
    precompiles are warm at the entry of every frame.
    """
    sender = pre.fund_eoa()
    probe = BalanceProbe(pre, Address(precompile), fork, warm=True)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            probe.measure_frame(),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            probe.address: probe.post_account,
        },
    )


@pytest.mark.with_all_protocol_verifiers
@pytest.mark.parametrize(
    "opcode", [Op.BALANCE, Op.EXTCODESIZE, Op.EXTCODEHASH, Op.EXTCODECOPY]
)
@pytest.mark.parametrize(
    "mode",
    [
        pytest.param(Spec.MODE_DEFAULT, id="default_frame"),
        pytest.param(Spec.MODE_VERIFY, id="verify_frame"),
        pytest.param(Spec.MODE_SENDER, id="sender_frame"),
    ],
)
def test_protocol_verifier_is_cold(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    opcode: Op,
    mode: int,
) -> None:
    """
    Read a protocol verifier's account twice in a frame of each mode,
    after the sender's own proof frame evaluated the secp256k1 verifier.

    A protocol verifier is warm only in a proof frame's own access sets,
    so the first read is cold and the second warm. The frame receipt
    pins the gas, which keeps the code free of state writes and so able
    to run in a `VERIFY` frame.
    """
    sender = pre.fund_eoa()
    code = (
        account_read(opcode, protocol_verifier, warm=False)
        + account_read(opcode, protocol_verifier, warm=True)
        + Op.STOP
    )
    reader = pre.deploy_contract(code=code)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame(
                target=reader,
                mode=mode,
                code=code,
                gas_limit=TOUCH_FRAME_GAS,
            ),
        ],
    ).resolve_frames(fork)

    state_test(pre=pre, tx=tx, post={sender: Account(nonce=1)})


@pytest.mark.with_all_protocol_verifiers
@pytest.mark.with_all_call_opcodes
def test_verifier_call_access_charge(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    call_opcode: Op,
) -> None:
    """
    Measure two calls to a protocol verifier, then a `BALANCE` of it,
    in one frame.

    Each call fails, but only after its access to the verifier is
    charged and recorded: the first call pays the cold access, and the
    second call and the `BALANCE` pay the warm one.
    """
    sender = pre.fund_eoa()
    cold_call = call_opcode(gas=0, address=protocol_verifier)
    warm_call = call_opcode(
        gas=0, address=protocol_verifier, address_warm=True
    )
    balance = Op.BALANCE(address=protocol_verifier, address_warm=True)

    storage = Storage()
    code = Bytecode()
    for measured in (cold_call, warm_call, balance):
        code += CodeGasMeasure(
            code=measured,
            extra_stack_items=1,
            sstore_key=storage.store_next(measured.gas_cost(fork)),
        )
    caller = pre.deploy_contract(code=code)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.default(target=caller, code=code),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            caller: Account(storage=storage),
        },
    )


@pytest.mark.with_all_protocol_verifiers
@pytest.mark.with_all_call_opcodes
@pytest.mark.parametrize(
    "child_outcome,frame_outcome,carries",
    [
        pytest.param(None, FrameOutcome.SUCCESS, True, id="frame_succeeds"),
        pytest.param(
            FrameOutcome.REVERT,
            FrameOutcome.SUCCESS,
            False,
            id="child_reverts",
        ),
        pytest.param(None, FrameOutcome.REVERT, False, id="frame_reverts"),
    ],
)
def test_warmth_from_failed_verifier_call(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    call_opcode: Op,
    child_outcome: FrameOutcome | None,
    frame_outcome: FrameOutcome,
    carries: bool,
) -> None:
    """
    Call a protocol verifier in one frame and measure a `BALANCE` of it
    in the next.

    The failed call leaves the verifier accessed in the context that
    made the call, so its warmth follows that context like any other
    access: a successful frame carries it to the next frame, and a
    reverting child call or frame discards it. Without a child, the
    frame's own code makes the call.
    """
    sender = pre.fund_eoa()
    calling_code = Op.POP(call_opcode(gas=0, address=protocol_verifier))
    if child_outcome is None:
        frame_code = calling_code + outcome_tail(frame_outcome)
        execution_gas = frame_code.execution_cost(fork)
    else:
        child_code = calling_code + outcome_tail(child_outcome)
        child = pre.deploy_contract(code=child_code)
        frame_code = Op.POP(Op.CALL(gas=Op.GAS, address=child)) + outcome_tail(
            frame_outcome
        )
        execution_gas = frame_code.execution_cost(
            fork
        ) + child_code.execution_cost(fork)
    target = pre.deploy_contract(code=frame_code)
    probe = BalanceProbe(pre, protocol_verifier, fork, warm=carries)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.default(
                target=target,
                gas_limit=TOUCH_FRAME_GAS,
                outcome=frame_outcome,
                execution_gas=execution_gas,
            ),
            probe.measure_frame(),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            probe.address: probe.post_account,
        },
    )


@pytest.mark.with_all_protocol_verifiers
def test_protocol_verifier_as_coinbase_is_warm(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
) -> None:
    """
    Measure a `BALANCE` of a protocol verifier that is the block's
    coinbase: the coinbase is warm in every frame, whatever its address.
    """
    sender = pre.fund_eoa()
    probe = BalanceProbe(pre, protocol_verifier, fork, warm=True)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            probe.measure_frame(),
        ],
    ).resolve_frames(fork)

    state_test(
        env=Environment(fee_recipient=protocol_verifier),
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            probe.address: probe.post_account,
        },
    )


@pytest.mark.with_all_protocol_verifiers
@pytest.mark.with_all_tx_types(selector=lambda tx_type: tx_type in (1, 2))
def test_protocol_verifier_in_access_list_is_warm(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    tx_type: int,
) -> None:
    """
    Measure a `BALANCE` of a protocol verifier that the transaction's
    access list names: the access list warms it like any other address.
    """
    probe = BalanceProbe(pre, protocol_verifier, fork, warm=True)

    tx = Transaction(
        ty=tx_type,
        sender=pre.fund_eoa(),
        to=probe.address,
        access_list=[AccessList(address=protocol_verifier, storage_keys=[])],
    )

    state_test(pre=pre, tx=tx, post={probe.address: probe.post_account})
