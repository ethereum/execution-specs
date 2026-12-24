"""
Warmth tests for
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

Each frame of a frame transaction starts warm with the transaction
sender, the coinbase, and the precompiles — but not its own target,
whose warm or cold access is charged at frame entry within the frame's
own gas. A successful frame commits everything it accessed to the warm
journal shared across frames; a reverting or halting frame discards
its accesses, so nothing it touched stays warm, and an atomic batch
that unrolls discards the accesses of every frame in it.

A protocol verifier is no precompile: outside a proof frame it starts
cold, and becomes warm as any other address does.

The tests observe warmth in two ways: by measuring the gas of a
`BALANCE` on a subject address inside a frame, and by declaring a
frame's target warm or cold, which the frame receipt's `gas_used`
then pins.
"""

from enum import StrEnum, auto
from typing import Any, Self

import pytest
from execution_testing import (
    AccessList,
    Account,
    Address,
    Alloc,
    BalAccountExpectation,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    Bytecode,
    CodeGasMeasure,
    Environment,
    Fork,
    Frame,
    FrameFlag,
    FrameMode,
    FrameOutcome,
    Op,
    StateTestFiller,
    Storage,
    Transaction,
)

from .helpers import identity_gas
from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")

IDENTITY = Address(0x04)
"""A precompile, warm in every frame."""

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
        self.pre = pre
        self.subject = subject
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

    def reentry_frame(self) -> Frame:
        """Return a frame entering the warm subject as its target."""
        return Frame.default(target=self.subject, warm=True)

    def warming_frame(self, mode: FrameMode = FrameMode.DEFAULT) -> Frame:
        """Return a frame warming the subject with a `BALANCE`."""
        code = Op.POP(Op.BALANCE(self.subject))
        return Frame(
            mode=mode,
            flags=FrameFlag(0),
            target=self.pre.deploy_contract(code=code),
            code=code,
        )

    @property
    def post(self) -> dict[Address, Account]:
        """Return the post state the measurement expects."""
        return {self.address: self.post_account}

    @classmethod
    def deploy(cls, pre: Alloc, fork: Fork, *, warm: bool) -> Self:
        """Deploy a probe measuring a new, funded account."""
        return cls(pre, pre.fund_eoa(amount=1), fork, warm=warm)


class StorageProbe:
    """
    A contract that warms its own storage key and reads it again.

    The measure frame's receipt pins its gas, which prices the key.
    """

    def __init__(
        self, pre: Alloc, *, key: int = 1, warm: bool = False
    ) -> None:
        """Deploy a contract reading storage `key`."""
        self.key = key
        self.warm = warm
        self.address = pre.deploy_contract(code=Op.POP(Op.SLOAD(self.key)))

    def warming_frame(self, mode: FrameMode = FrameMode.DEFAULT) -> Frame:
        """Return a frame reading the key cold, warming it."""
        return Frame(
            mode=mode,
            flags=FrameFlag(0),
            target=self.address,
            code=Op.POP(Op.SLOAD(self.key, key_warm=False)),
        )

    def reentry_frame(self) -> Frame:
        """Return a frame entering the probe and reading the warm key."""
        return Frame.default(
            target=self.address,
            code=Op.POP(Op.SLOAD(self.key, key_warm=True)),
            warm=True,
        )

    def measure_frame(self) -> Frame:
        """
        Return a `DEFAULT` frame reading the key again, per `warm`.

        The frame enters the probe warm, so an earlier frame must have
        accessed the probe, as `warming_frame` does.
        """
        return Frame.default(
            target=self.address,
            code=Op.POP(Op.SLOAD(self.key, key_warm=self.warm)),
            warm=True,
        )

    @property
    def post(self) -> dict[Address, Account]:
        """Return the post state the measurement expects: none."""
        return {}

    @classmethod
    def deploy(cls, pre: Alloc, fork: Fork, *, warm: bool) -> Self:
        """Deploy a probe measuring its own storage key."""
        del fork
        return cls(pre, warm=warm)


class EntrySubject(StrEnum):
    """Which address entering a frame warms, for a later frame to measure."""

    PLAIN_TARGET = auto()
    """The target, a contract."""
    DELEGATED_TARGET = auto()
    """The target, an account delegating to a contract."""
    DELEGATE = auto()
    """The contract the target delegates to."""

    @property
    def delegated(self) -> bool:
        """Check whether the frame's target delegates."""
        return self is not EntrySubject.PLAIN_TARGET


class FrameFailure(StrEnum):
    """Where a frame fails."""

    REVERT = auto()
    """Its code reverts."""
    DELEGATED_REVERT = auto()
    """Its code, run through a delegation, reverts."""
    HALT = auto()
    """Its code halts."""
    DELEGATED_HALT = auto()
    """Its code, run through a delegation, halts."""
    ENTRY_HALT = auto()
    """Its gas cannot pay the target's entry access."""
    DELEGATE_ACCESS_SHORT = auto()
    """Its gas cannot pay the delegate's access."""
    BALANCE_SHORT = auto()
    """The sender cannot pay the frame's value."""
    REVIVAL_STATE_GAS_SHORT = auto()
    """Its gas cannot pay to create the target it sends value to."""

    @property
    def delegated(self) -> bool:
        """Check whether the failing frame's target delegates."""
        return self in (
            FrameFailure.DELEGATED_REVERT,
            FrameFailure.DELEGATED_HALT,
            FrameFailure.DELEGATE_ACCESS_SHORT,
        )

    @property
    def tail(self) -> Bytecode:
        """Return the code the target's failing path ends with."""
        if self in (FrameFailure.REVERT, FrameFailure.DELEGATED_REVERT):
            return Op.REVERT(0, 0)
        if self in (FrameFailure.HALT, FrameFailure.DELEGATED_HALT):
            return Op.INVALID
        return Op.STOP

    @property
    def targets_new_account(self) -> bool:
        """Check whether the frame sends value to an account not yet made."""
        return self is FrameFailure.REVIVAL_STATE_GAS_SHORT

    def frame(self, fork: Fork, *, target: Address, warm: bool) -> Frame:
        """
        Return a frame entering `target` that fails this way. A code
        failure takes the target's failing path, chosen by call data.
        """
        match self:
            case FrameFailure.REVERT | FrameFailure.DELEGATED_REVERT:
                return Frame.default(
                    target=target,
                    delegated=self.delegated,
                    delegation_warm=self.delegated and warm,
                    data=b"\x01",
                    warm=warm,
                    outcome=FrameOutcome.REVERT,
                    pin_gas=False,
                )
            case FrameFailure.HALT | FrameFailure.DELEGATED_HALT:
                return Frame.default(
                    target=target,
                    delegated=self.delegated,
                    delegation_warm=self.delegated and warm,
                    data=b"\x01",
                    warm=warm,
                    outcome=FrameOutcome.HALT,
                )
            case FrameFailure.ENTRY_HALT | FrameFailure.DELEGATE_ACCESS_SHORT:
                # The last entry charge, the target's or the delegate's,
                # fails.
                return Frame.default(
                    target=target,
                    delegated=self.delegated,
                    delegation_warm=self.delegated and warm,
                    warm=warm,
                    gas_limit_delta=-1,
                    outcome=FrameOutcome.HALT,
                )
            case FrameFailure.BALANCE_SHORT:
                # Far more than the sender holds, which only the value
                # check reads.
                return Frame.sender(
                    target=target,
                    value=2**200,
                    warm=warm,
                    outcome=FrameOutcome.REVERT,
                )
            case FrameFailure.REVIVAL_STATE_GAS_SHORT:
                return Frame.sender(
                    target=target,
                    value=1,
                    warm=warm,
                    # Nothing left after the entry access to spill into.
                    gas_limit_delta=0,
                    state_gas_limit=fork.gas_costs().NEW_ACCOUNT - 1,
                    state_gas_used=0,
                    outcome=FrameOutcome.HALT,
                )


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


class WarmingEnding(StrEnum):
    """How the frames of a `WarmingFrames` end."""

    SUCCESS = auto()
    """The accessing frame succeeds alone."""
    BATCH_SUCCESS = auto()
    """The accessing frame opens an atomic batch that succeeds."""
    CLOSING_BATCH_SUCCESS = auto()
    """The accessing frame closes an atomic batch that succeeds."""
    REVERT = auto()
    """The accessing frame reverts."""
    HALT = auto()
    """The accessing frame halts."""
    UNROLLED = auto()
    """The accessing frame succeeds, then the batch's closing frame
    reverts."""
    UNROLLED_MID_BATCH = auto()
    """The accessing frame succeeds, then the next frame reverts, and
    the batch's closing frame is skipped."""
    UNROLLED_BY_HALT = auto()
    """The accessing frame succeeds, then the batch's closing frame
    halts."""

    @property
    def stays_warm(self) -> bool:
        """Check whether the access stays warm for the next frame."""
        return self in (
            WarmingEnding.SUCCESS,
            WarmingEnding.BATCH_SUCCESS,
            WarmingEnding.CLOSING_BATCH_SUCCESS,
        )


ENDINGS = [
    pytest.param(
        ending,
        id=f"{ending}_{'carries' if ending.stays_warm else 'discards'}",
    )
    for ending in WarmingEnding
]
"""Every ending, with an id saying whether the warmth carries."""


class WarmingFrames:
    """
    Frames where one frame runs `code`, then end as `ending`.

    `stays_warm` tells whether what `code` accessed is still warm for
    the next frame.
    """

    def __init__(
        self,
        pre: Alloc,
        code: Bytecode,
        ending: WarmingEnding,
        *,
        mode: FrameMode = FrameMode.DEFAULT,
        delegated: bool = False,
    ) -> None:
        """Deploy the frames, and the target of the accessing frame."""

        def partner_frame(
            outcome: FrameOutcome = FrameOutcome.SUCCESS,
        ) -> Frame:
            partner_code = outcome_tail(outcome)
            return Frame(
                mode=mode,
                target=pre.deploy_contract(code=partner_code),
                code=partner_code,
                gas_limit=TOUCH_FRAME_GAS,
                outcome=outcome,
            )

        self.stays_warm = ending.stays_warm
        self.bal: BlockAccessListExpectation | None = None
        outcome = FrameOutcome.SUCCESS
        if ending is WarmingEnding.REVERT:
            outcome = FrameOutcome.REVERT
        elif ending is WarmingEnding.HALT:
            # The halt forfeits the whole budget, so only the block access
            # list, listing an address read after `code`, shows it ran.
            witness = pre.fund_eoa(amount=0)
            self.bal = BlockAccessListExpectation(
                account_expectations={witness: BalAccountExpectation.empty()}
            )
            code += Op.POP(Op.BALANCE(witness))
            outcome = FrameOutcome.HALT

        code += outcome_tail(outcome)
        self.code_address = pre.deploy_contract(code=code)
        self.target = (
            pre.fund_eoa(delegation=self.code_address)
            if delegated
            else self.code_address
        )
        accessing = Frame(
            mode=mode,
            flags=FrameFlag(0),
            target=self.target,
            delegated=delegated,
            code=code,
            gas_limit=TOUCH_FRAME_GAS,
            outcome=outcome,
        )

        match ending:
            case (
                WarmingEnding.SUCCESS
                | WarmingEnding.REVERT
                | WarmingEnding.HALT
            ):
                self.frames = [accessing]
            case WarmingEnding.BATCH_SUCCESS:
                self.frames = Frame.batch(accessing, partner_frame())
            case WarmingEnding.CLOSING_BATCH_SUCCESS:
                self.frames = Frame.batch(partner_frame(), accessing)
            case WarmingEnding.UNROLLED:
                self.frames = Frame.batch(
                    accessing, partner_frame(FrameOutcome.REVERT)
                )
            case WarmingEnding.UNROLLED_MID_BATCH:
                self.frames = Frame.batch(
                    accessing,
                    partner_frame(FrameOutcome.REVERT),
                    partner_frame(),
                )
            case WarmingEnding.UNROLLED_BY_HALT:
                self.frames = Frame.batch(
                    accessing, partner_frame(FrameOutcome.HALT)
                )


def account_read(opcode: Op, subject: Address, *, warm: bool) -> Bytecode:
    """
    Return code reading `subject`'s account with `opcode` and leaving
    nothing on the stack, priced as a warm or a cold access.
    """
    if opcode == Op.EXTCODECOPY:
        return Op.EXTCODECOPY(address=subject, size=0, address_warm=warm)
    return Op.POP(opcode(address=subject, address_warm=warm))


@pytest.mark.parametrize(
    "position",
    [
        pytest.param("first", id="first_frame"),
        pytest.param("after_success", id="after_success"),
        pytest.param("after_failure", id="after_failure"),
        pytest.param("after_unrolled_batch", id="after_unrolled_batch"),
    ],
)
@pytest.mark.parametrize(
    "access",
    [
        pytest.param("read", id="access_read"),
        pytest.param("target", id="access_target"),
        pytest.param("delegate", id="access_delegate"),
    ],
)
@pytest.mark.parametrize(
    "seeded",
    [
        pytest.param("sender", id="seeded_sender"),
        pytest.param("coinbase", id="seeded_coinbase"),
        pytest.param("precompile", id="seeded_precompile"),
    ],
)
def test_seeded_address_is_warm(
    state_test: StateTestFiller,
    env: Environment,
    pre: Alloc,
    fork: Fork,
    seeded: str,
    access: str,
    position: str,
) -> None:
    """
    Read the sender, the coinbase or a precompile in a frame, enter it
    as the frame's target, or follow a delegation to it: each is warm
    from the start of the transaction, so before any frame succeeds,
    and after a frame or an atomic batch that touched it and failed.
    """
    sender = pre.fund_eoa()
    subject: Address
    run_gas = 0
    if seeded == "sender":
        subject = sender
    elif seeded == "coinbase":
        subject = env.fee_recipient
    elif seeded == "precompile":
        subject = IDENTITY
        # Entered as the target, the precompile runs on empty call data.
        run_gas = identity_gas(fork, b"")
    else:
        raise ValueError(f"unknown seeded address: {seeded}")

    post: dict[Address, Account] = {sender: Account(nonce=1)}
    if access == "read":
        probe = BalanceProbe(pre, subject, fork, warm=True)
        entering = probe.measure_frame()
        post.update(probe.post)
    elif access == "target":
        # The receipt pins the frame's gas, which prices the entry.
        entering = Frame.default(
            target=subject, warm=True, execution_gas=run_gas
        )
    elif access == "delegate":
        entering = Frame.default(
            target=pre.fund_eoa(delegation=subject),
            delegated=True,
            delegation_warm=True,
        )
    else:
        raise ValueError(f"unknown access: {access}")

    touching = Op.POP(Op.BALANCE(subject, address_warm=True))
    if position == "first":
        frames = [entering, Frame.verify()]
    elif position == "after_success":
        frames = [Frame.verify(), entering]
    elif position == "after_failure":
        reverting = touching + Op.REVERT(0, 0)
        failing = Frame.default(
            target=pre.deploy_contract(code=reverting),
            code=reverting,
            outcome=FrameOutcome.REVERT,
        )
        frames = [failing, entering, Frame.verify()]
    elif position == "after_unrolled_batch":
        # No batch may sit before the frame approving the transaction.
        reverting = Op.REVERT(0, 0)
        batch = Frame.batch(
            Frame.default(
                target=pre.deploy_contract(code=touching), code=touching
            ),
            Frame.default(
                target=pre.deploy_contract(code=reverting),
                code=reverting,
                outcome=FrameOutcome.REVERT,
            ),
        )
        frames = [Frame.verify(), *batch, entering]
    else:
        raise ValueError(f"unknown position: {position}")

    tx = Transaction(sender=sender, frames=frames).resolve_frames(fork)

    state_test(env=env, pre=pre, tx=tx, post=post)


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
    "mode",
    [
        pytest.param(FrameMode.DEFAULT, id="default_mode"),
        pytest.param(FrameMode.SENDER, id="sender_mode"),
    ],
)
@pytest.mark.parametrize("ending", ENDINGS)
def test_warmth_carry_to_next_frame(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    ending: WarmingEnding,
    mode: FrameMode,
) -> None:
    """
    Warm an address in one frame and measure its access cost in the
    next.

    A successful frame commits its accesses to the warm journal shared
    across frames, so the next frame sees the address warm. A frame
    that reverts or halts discards them, as does an atomic batch that
    unrolls, and the next frame pays the cold access again.
    """
    sender = pre.fund_eoa()
    subject = pre.fund_eoa(amount=1)

    warming = WarmingFrames(
        pre,
        Op.POP(Op.BALANCE(subject)),
        ending,
        mode=mode,
    )

    probe = BalanceProbe(pre, subject, fork, warm=warming.stays_warm)

    tx = Transaction(
        sender=sender,
        frames=[Frame.verify(), *warming.frames, probe.measure_frame()],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            probe.address: probe.post_account,
        },
        expected_block_access_list=warming.bal,
    )


@pytest.mark.parametrize(
    "mode",
    [
        pytest.param(FrameMode.DEFAULT, id="default_mode"),
        pytest.param(FrameMode.SENDER, id="sender_mode"),
    ],
)
@pytest.mark.parametrize("ending", ENDINGS)
@pytest.mark.parametrize("subject", EntrySubject)
def test_entry_warmth_carry_to_next_frame(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    ending: WarmingEnding,
    mode: FrameMode,
    subject: EntrySubject,
) -> None:
    """
    Enter a target in one frame and measure a `BALANCE` of the target,
    or of its delegate, in the next: the accesses charged at frame entry
    carry under the same rule as the accesses the frame's code makes.
    """
    sender = pre.fund_eoa()

    warming = WarmingFrames(
        pre,
        Bytecode(),
        ending,
        mode=mode,
        delegated=subject.delegated,
    )

    measured = (
        warming.code_address
        if subject is EntrySubject.DELEGATE
        else warming.target
    )
    probe = BalanceProbe(pre, measured, fork, warm=warming.stays_warm)

    tx = Transaction(
        sender=sender,
        frames=[Frame.verify(), *warming.frames, probe.measure_frame()],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            probe.address: probe.post_account,
        },
        expected_block_access_list=warming.bal,
    )


@pytest.mark.parametrize(
    "mode",
    [
        pytest.param(FrameMode.DEFAULT, id="default_mode"),
        pytest.param(FrameMode.SENDER, id="sender_mode"),
    ],
)
@pytest.mark.parametrize("ending", ENDINGS)
def test_storage_key_warmth_carry_to_next_frame(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    ending: WarmingEnding,
    mode: FrameMode,
) -> None:
    """
    Warm a storage key in one frame and read it again in the last.

    The key follows the same rule as an address. The subject's address
    is warmed by an earlier frame, so the last frame's gas differs only
    by the key, and an unrolled batch shows it keeps the warmth from
    before the batch.
    """
    sender = pre.fund_eoa()
    probe = StorageProbe(pre, warm=ending.stays_warm)

    address_warmer = Op.POP(Op.BALANCE(probe.address))
    address_warming = Frame.default(
        target=pre.deploy_contract(code=address_warmer), code=address_warmer
    )

    cold_key_read = Op.POP(Op.SLOAD(probe.key, key_warm=False))
    # Warming the key through a call keeps the warming frame's ending
    # apart from the probe, which the last frame enters to read it.
    call_probe = Op.CALL(
        gas=Op.GAS,
        address=probe.address,
        address_warm=True,
        inner_call_cost=cold_key_read.gas_cost(fork),
    )

    warming = WarmingFrames(pre, Op.POP(call_probe), ending, mode=mode)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            address_warming,
            *warming.frames,
            probe.measure_frame(),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={sender: Account(nonce=1)},
        expected_block_access_list=warming.bal,
    )


@pytest.mark.parametrize(
    "ending",
    [
        pytest.param(WarmingEnding.UNROLLED, id="unrolled"),
        pytest.param(
            WarmingEnding.UNROLLED_MID_BATCH, id="unrolled_mid_batch"
        ),
        pytest.param(WarmingEnding.UNROLLED_BY_HALT, id="unrolled_by_halt"),
    ],
)
@pytest.mark.parametrize(
    "earlier_in_batch",
    [
        pytest.param(False, id="earlier_frame"),
        pytest.param(True, id="earlier_batch"),
    ],
)
@pytest.mark.parametrize(
    "probe_type",
    [
        pytest.param(BalanceProbe, id="address"),
        pytest.param(StorageProbe, id="storage_key"),
    ],
)
def test_unrolled_batch_keeps_earlier_warmth(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    ending: WarmingEnding,
    earlier_in_batch: bool,
    probe_type: type[BalanceProbe | StorageProbe],
) -> None:
    """
    Warm an address or a storage key in a frame, or in an atomic batch
    that succeeds, enter it again in an atomic batch that unrolls, and
    find it warm after: the unroll restores the warmth from just before
    its own batch.
    """
    sender = pre.fund_eoa()

    probe = probe_type.deploy(pre, fork, warm=True)

    committed = [probe.warming_frame()]

    if earlier_in_batch:
        closing = pre.deploy_contract(code=Op.STOP)
        committed = Frame.batch(
            *committed, Frame.default(target=closing, code=Op.STOP)
        )
    unrolled_batch = WarmingFrames(pre, Bytecode(), ending)
    # The unrolled batch opens with a frame entering the subject again.
    reentry = probe.reentry_frame().model_copy(
        update={
            "flags": Spec.ATOMIC_BATCH_FLAG,
            "outcome": FrameOutcome.UNROLLED,
        }
    )

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            *committed,
            reentry,
            *unrolled_batch.frames,
            probe.measure_frame(),
        ],
    ).resolve_frames(fork)

    state_test(pre=pre, tx=tx, post={sender: Account(nonce=1), **probe.post})


@pytest.mark.parametrize(
    "batch_position",
    [
        pytest.param(None, id="alone"),
        pytest.param("closing", id="closes_batch"),
        pytest.param("inner", id="inside_batch"),
    ],
)
@pytest.mark.parametrize("failure", FrameFailure)
def test_earlier_warmth_survives_failed_frame(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    failure: FrameFailure,
    batch_position: str | None,
) -> None:
    """
    Warm a target, a storage key of it and another address in one frame,
    fail the next frame at each point a frame can fail, entering what the
    first frame warmed, and find all three warm in the frame after: a
    failed frame discards only the warmth it added.

    In an atomic batch, the failure unrolls batch frames that entered the
    three again and warmed a new address: the three stay warm and the
    new address turns cold again.
    """
    sender = pre.fund_eoa()
    # Nonexistent, so the revival failure can send it value.
    subject = pre.nonexistent_account()
    post: dict[Address, Account | None] = {
        sender: Account(nonce=1),
        subject: Account.NONEXISTENT,
    }

    def reads(*, warm: bool) -> Bytecode:
        return Op.POP(Op.BALANCE(address=subject, address_warm=warm)) + Op.POP(
            Op.SLOAD(1, key_warm=warm)
        )

    # After the reads, stop on empty call data and fail otherwise.
    jump_from = len(reads(warm=False) + Op.JUMPI(0xFF, Op.CALLDATASIZE))
    branch = Op.JUMPI(jump_from + 1, Op.CALLDATASIZE)
    code = reads(warm=False) + branch + Op.STOP + Op.JUMPDEST + failure.tail
    delegated = failure.delegated
    contract = pre.deploy_contract(code=code)
    target = pre.fund_eoa(delegation=contract) if delegated else contract

    def stopping(*, warm: bool, **facts: Any) -> Frame:
        # The frame's code is the path it runs, which prices its gas.
        return Frame.default(
            target=target,
            delegated=delegated,
            code=reads(warm=warm) + branch + Op.STOP,
            warm=warm,
            delegation_warm=delegated and warm,
            **facts,
        )

    failing = failure.frame(
        fork,
        target=subject if failure.targets_new_account else target,
        warm=True,
    )

    batch = [failing]
    after: list[Frame] = []
    if batch_position is not None:
        # The batch enters the three again and warms a new address,
        # which the unroll turns cold again.
        new = BalanceProbe.deploy(pre, fork, warm=False)
        batch = [stopping(warm=True), new.warming_frame(), failing]
        if batch_position == "inner":
            closing = pre.deploy_contract(code=Op.STOP)
            batch.append(Frame.default(target=closing, code=Op.STOP))
        elif batch_position != "closing":
            raise ValueError(f"unknown batch position: {batch_position}")
        batch = Frame.batch(*batch)
        after = [new.measure_frame()]
        post.update(new.post)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            stopping(warm=False),
            *batch,
            # The receipt pins the frame's gas, which prices all three.
            stopping(warm=True),
            *after,
        ],
    ).resolve_frames(fork)

    state_test(pre=pre, tx=tx, post=post)


@pytest.mark.parametrize(
    "probe_type",
    [
        pytest.param(BalanceProbe, id="address"),
        pytest.param(StorageProbe, id="storage_key"),
    ],
)
def test_warmth_carries_within_batch(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    probe_type: type[BalanceProbe | StorageProbe],
) -> None:
    """
    Warm an address or a storage key in the opening frame of an atomic
    batch, and find it warm in the frame closing the batch.
    """
    sender = pre.fund_eoa()
    probe = probe_type.deploy(pre, fork, warm=True)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            *Frame.batch(probe.warming_frame(), probe.measure_frame()),
        ],
    ).resolve_frames(fork)

    state_test(pre=pre, tx=tx, post={sender: Account(nonce=1), **probe.post})


@pytest.mark.parametrize(
    "probe_type",
    [
        pytest.param(BalanceProbe, id="address"),
        pytest.param(StorageProbe, id="storage_key"),
    ],
)
def test_verify_frame_warmth_carry_to_next_frame(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    probe_type: type[BalanceProbe | StorageProbe],
) -> None:
    """
    Warm an address or a storage key in a `VERIFY` frame that runs code,
    and find it warm in the next frame. A failing `VERIFY` frame
    invalidates the transaction, so warmth here can only carry.
    """
    sender = pre.fund_eoa()
    probe = probe_type.deploy(pre, fork, warm=True)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            # A `VERIFY` frame that approves nothing, after the first.
            probe.warming_frame(FrameMode.VERIFY),
            probe.measure_frame(),
        ],
    ).resolve_frames(fork)

    state_test(pre=pre, tx=tx, post={sender: Account(nonce=1), **probe.post})


@pytest.mark.parametrize("subject", EntrySubject)
def test_verify_frame_entry_warmth_carry_to_next_frame(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    subject: EntrySubject,
) -> None:
    """
    Enter a target in a `VERIFY` frame, and find the target, or its
    delegate, warm in the next frame.
    """
    sender = pre.fund_eoa()
    warming = WarmingFrames(
        pre,
        Bytecode(),
        WarmingEnding.SUCCESS,
        mode=FrameMode.VERIFY,
        delegated=subject.delegated,
    )
    measured = (
        warming.code_address
        if subject is EntrySubject.DELEGATE
        else warming.target
    )
    probe = BalanceProbe(pre, measured, fork, warm=True)

    tx = Transaction(
        sender=sender,
        frames=[Frame.verify(), *warming.frames, probe.measure_frame()],
    ).resolve_frames(fork)

    state_test(pre=pre, tx=tx, post={sender: Account(nonce=1), **probe.post})


@pytest.mark.parametrize(
    "delegated",
    [pytest.param(False, id="plain"), pytest.param(True, id="delegated")],
)
@pytest.mark.parametrize(
    "mode",
    [
        pytest.param(FrameMode.DEFAULT, id="default_mode"),
        pytest.param(FrameMode.SENDER, id="sender_mode"),
    ],
)
def test_entry_halt_discards_target_warmth(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    delegated: bool,
    mode: FrameMode,
) -> None:
    """
    Leave a frame's target, and its delegate, cold for the next frame
    when the frame runs out of gas on its entry charge.
    """
    sender = pre.fund_eoa()
    target: Address
    if delegated:
        target = pre.fund_eoa(delegation=pre.deploy_contract(code=Op.STOP))
    else:
        target = pre.deploy_contract(code=Op.STOP)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame(
                mode=mode,
                target=target,
                delegated=delegated,
                gas_limit_delta=-1,
                outcome=FrameOutcome.HALT,
            ),
            Frame.default(target=target, delegated=delegated, code=Op.STOP),
        ],
    ).resolve_frames(fork)

    state_test(pre=pre, tx=tx, post={sender: Account(nonce=1)})


@pytest.mark.parametrize(
    "closes_batch",
    [
        pytest.param(True, id="closing_frame"),
        pytest.param(False, id="inner_frame"),
    ],
)
def test_skipped_frame_leaves_target_cold(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    closes_batch: bool,
) -> None:
    """
    Leave the target of a frame that its failed atomic batch skips cold
    for the next frame.
    """
    sender = pre.fund_eoa()
    target = pre.deploy_contract(code=Op.STOP)
    reverter_code = Op.REVERT(0, 0)

    reverter = Frame.default(
        target=pre.deploy_contract(code=reverter_code),
        code=reverter_code,
        outcome=FrameOutcome.REVERT,
    )

    skipped = [Frame.default(target=target, code=Op.STOP)]

    if not closes_batch:
        skipped.append(
            Frame.default(
                target=pre.deploy_contract(code=Op.STOP), code=Op.STOP
            )
        )

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            *Frame.batch(reverter, *skipped),
            Frame.default(target=target, code=Op.STOP),
        ],
    ).resolve_frames(fork)

    state_test(pre=pre, tx=tx, post={sender: Account(nonce=1)})


@pytest.mark.parametrize(
    "failure",
    [FrameFailure.BALANCE_SHORT, FrameFailure.REVIVAL_STATE_GAS_SHORT],
)
def test_value_failure_discards_target_warmth(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    failure: FrameFailure,
) -> None:
    """
    Discard the target warmth a `SENDER` frame charged at entry when the
    frame then fails its value transfer, so the next frame entering the
    same target pays the cold access again.
    """
    sender = pre.fund_eoa()
    post: dict[Address, Account | None] = {sender: Account(nonce=1)}
    target: Address
    if failure.targets_new_account:
        target = pre.nonexistent_account()
        post[target] = Account.NONEXISTENT
    else:
        target = pre.fund_eoa(amount=1)
    failing = failure.frame(fork, target=target, warm=False)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            failing,
            Frame.default(target=target),
        ],
    ).resolve_frames(fork)

    state_test(pre=pre, tx=tx, post=post)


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
    "mode",
    [
        pytest.param(Spec.MODE_DEFAULT, id="default_frame"),
        pytest.param(Spec.MODE_VERIFY, id="verify_frame"),
    ],
)
@pytest.mark.parametrize("where", ["same_frame", "later_frame"])
@pytest.mark.with_all_call_opcodes
def test_entry_point_cold_after_call_at_depth_zero(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    mode: int,
    where: str,
    call_opcode: Op,
) -> None:
    """
    Access the balance of the frame entry point after the frame's target
    made a call at depth 0, in the same frame and in a later one: the
    entry point stays cold whichever opcode made the call.

    A `DELEGATECALL` runs its callee with the entry point as `CALLER`,
    but no address becomes warm by being a caller.
    """
    sender = pre.fund_eoa()
    callee = pre.deploy_contract(code=Op.STOP)
    call = Op.POP(call_opcode(gas=Op.GAS, address=callee))
    if where == "same_frame":
        code = (
            call
            + Op.POP(Op.BALANCE(Spec.ENTRY_POINT, address_warm=False))
            + Op.STOP
        )
        later_frames = []
        post = {}
    elif where == "later_frame":
        code = call + Op.STOP
        probe = BalanceProbe(pre, Spec.ENTRY_POINT, fork, warm=False)
        later_frames = [probe.measure_frame()]
        post = probe.post
    else:
        raise ValueError(where)
    caller = pre.deploy_contract(code=code)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            # The receipt pins the gas, so the frame stays free of state
            # writes and runs unchanged in a `VERIFY` frame.
            Frame(
                target=caller,
                mode=mode,
                code=code,
                gas_limit=TOUCH_FRAME_GAS,
            ),
            *later_frames,
        ],
    ).resolve_frames(fork)

    state_test(pre=pre, tx=tx, post={sender: Account(nonce=1), **post})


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
@pytest.mark.parametrize(
    "mode",
    [
        pytest.param(FrameMode.DEFAULT, id="default_mode"),
        pytest.param(FrameMode.SENDER, id="sender_mode"),
    ],
)
@pytest.mark.parametrize(
    "delegated", [False, True], ids=["target", "delegate"]
)
def test_protocol_verifier_entry_warmth(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    mode: FrameMode,
    delegated: bool,
) -> None:
    """
    Enter a protocol verifier in a frame, as its target or as its
    target's delegate, and measure a `BALANCE` of it in the next.

    A frame targeting the verifier halts and discards its entry access,
    so the verifier stays cold. Following a delegation to it runs no
    code, so that frame succeeds and the verifier carries warm.
    """
    sender = pre.fund_eoa()
    if delegated:
        entering = Frame(
            mode=mode,
            flags=FrameFlag(0),
            target=pre.fund_eoa(delegation=protocol_verifier),
            delegated=True,
        )
    else:
        entering = Frame(
            mode=mode,
            flags=FrameFlag(0),
            target=protocol_verifier,
            gas_limit=TOUCH_FRAME_GAS,
            outcome=FrameOutcome.HALT,
        )
    probe = BalanceProbe(pre, protocol_verifier, fork, warm=delegated)

    tx = Transaction(
        sender=sender,
        frames=[Frame.verify(), entering, probe.measure_frame()],
    ).resolve_frames(fork)

    state_test(pre=pre, tx=tx, post={sender: Account(nonce=1), **probe.post})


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


@pytest.mark.parametrize(
    "first_is_frame,second_is_frame",
    [
        pytest.param(True, True, id="frame_then_frame"),
        pytest.param(True, False, id="frame_then_legacy"),
        pytest.param(False, True, id="legacy_then_frame"),
    ],
)
@pytest.mark.parametrize(
    "subject",
    [
        pytest.param("address", id="subject_address"),
        pytest.param("storage_key", id="subject_storage_key"),
    ],
)
def test_warmth_stays_in_its_transaction(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    first_is_frame: bool,
    second_is_frame: bool,
    subject: str,
) -> None:
    """
    Measure a `BALANCE` of one address, or an `SLOAD` of one storage key,
    in each of two transactions of a block, at least one of them a frame
    transaction: both are cold, since warmth never outlives its
    transaction.
    """
    targets: list[Address]
    measuring: list[Frame]
    post: dict[Address, Account]
    if subject == "address":
        measured = pre.fund_eoa(amount=1)
        probes = [BalanceProbe(pre, measured, fork) for _ in range(2)]
        targets = [probe.address for probe in probes]
        measuring = [probe.measure_frame() for probe in probes]
        post = {probe.address: probe.post_account for probe in probes}
    elif subject == "storage_key":
        # A key belongs to one contract, so both transactions call the
        # same reader, and its slot keeps the second measurement.
        access_gas = Op.SLOAD(key_warm=False).gas_cost(fork)
        read = Op.SLOAD(1, key_warm=False)
        code = CodeGasMeasure(
            code=read,
            overhead_cost=read.gas_cost(fork) - access_gas,
            extra_stack_items=1,
        )
        reader = pre.deploy_contract(code=code)
        targets = [reader, reader]
        # The first write fills a fresh slot, which the code prices. The
        # second rewrites it, so its frame's gas goes unpinned and the
        # slot carries the check.
        measuring = [
            Frame.default(target=reader, code=code),
            Frame.default(target=reader, pin_gas=False),
        ]
        post = {reader: Account(storage={0: access_gas})}
    else:
        raise ValueError(f"unknown subject: {subject}")

    txs = []
    for index, is_frame in enumerate((first_is_frame, second_is_frame)):
        sender = pre.fund_eoa()
        if is_frame:
            # Only the block's first receipt can pin its cumulative gas.
            txs.append(
                Transaction(
                    sender=sender,
                    frames=[Frame.verify(), measuring[index]],
                ).resolve_frames(fork, pin_total_gas=index == 0)
            )
        else:
            txs.append(Transaction(sender=sender, to=targets[index]))

    blockchain_test(pre=pre, blocks=[Block(txs=txs)], post=post)
