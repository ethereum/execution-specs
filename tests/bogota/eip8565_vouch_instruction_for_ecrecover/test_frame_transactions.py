"""
Tests for vouches across the frames of an
[EIP-8141](https://eips.ethereum.org/EIPS/eip-8141) frame transaction under
[EIP-8565: VOUCH Instruction for ecRecover](https://eips.ethereum.org/EIPS/eip-8565).

Vouch storage lasts for the whole transaction: a vouch made in one frame
serves ecrecover in every later frame until it is cleared, while transient
storage is discarded between frames. A frame that fails and an atomic
batch that is unrolled restore the vouch storage with the state.
"""

from dataclasses import dataclass
from typing import Any

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    Block,
    BlockchainTestFiller,
    Bytecode,
    Conditional,
    Fork,
    Frame,
    FrameOutcome,
    Hash,
    Op,
    StateTestFiller,
    Storage,
    Transaction,
    TransactionException,
)

from ..eip8141_frame_transactions.spec import Spec as Spec8141
from ..eip8151_account_code_restricted_ecrecover.helpers import (
    INPUT_SIZE,
    OUTPUT_OFFSET,
    SENTINEL,
    recover,
    signed_input,
)
from .helpers import (
    APPROVE_ALL,
    HALTING_CALL_GAS,
    LOAD_INPUT,
    VOUCH_CODE,
    store_recovery,
    vouch_key,
    write_vouch,
)
from .spec import Spec, ref_spec_8565

REFERENCE_SPEC_GIT_PATH = ref_spec_8565.git_path
REFERENCE_SPEC_VERSION = ref_spec_8565.version

pytestmark = pytest.mark.valid_from("EIP8565")

frame_modes = [
    pytest.param(Spec8141.MODE_DEFAULT, id="default"),
    pytest.param(Spec8141.MODE_SENDER, id="sender"),
]
"""Modes of a frame that is not static, so that its target can vouch."""


@dataclass(frozen=True)
class Target:
    """
    A contract a frame targets: its address, its code, which prices a
    frame whose receipt is checked, and the storage it holds if its frame
    is kept.
    """

    address: Address
    code: Bytecode
    storage: Storage

    @property
    def account(self) -> Account:
        """Return the account expected after a kept frame."""
        return Account(storage=self.storage)

    def frame(self, fork: Fork | None = None, **overrides: Any) -> Frame:
        """
        Return a `DEFAULT` frame targeting the contract. Given a `fork`,
        the frame's receipt expects the state gas of the contract's code,
        and leaves the execution gas open.
        """
        overrides.setdefault("target", self.address)
        if fork is not None:
            overrides.setdefault("code", self.code)
            overrides.setdefault("pin_gas", False)
        return Frame(**overrides)


def deploy_writer(
    pre: Alloc,
    signer: Address,
    key: int,
    *,
    value: int = 1,
    then: Bytecode | None = None,
) -> Target:
    """
    Deploy a frame target that has `signer`, which runs `VOUCH_CODE`, write
    `value` to its vouch key `key`, stores that the call succeeded, and
    then runs `then`.
    """
    storage = Storage()
    code = Op.SSTORE(
        storage.store_next(1, "vouch_call"),
        write_vouch(signer, key, value=value),
    )
    if then is not None:
        code += then
    return Target(pre.deploy_contract(code), code, storage)


def deploy_probe(
    pre: Alloc,
    output: int | Address,
    *,
    label: str,
    then: Bytecode | None = None,
) -> Target:
    """
    Deploy a frame target that recovers the input in its frame's data,
    expecting `output`, with `SENTINEL` for empty output, and then runs
    `then`.
    """
    storage = Storage()
    code = LOAD_INPUT + store_recovery(storage, output, label=label)
    if then is not None:
        code += then
    return Target(pre.deploy_contract(code), code, storage)


@pytest.mark.parametrize("vouching_mode", frame_modes)
@pytest.mark.parametrize("recovering_mode", frame_modes)
@pytest.mark.parametrize(
    "frames_between",
    [
        pytest.param(0, id="next-frame"),
        pytest.param(2, id="two-frames-between"),
    ],
)
# Giving an account code is a pre-state only a filled test can hold.
@pytest.mark.pre_alloc_mutable
def test_vouch_reaches_later_frame(
    state_test: StateTestFiller,
    pre: Alloc,
    vouching_mode: int,
    recovering_mode: int,
    frames_between: int,
) -> None:
    """
    Test that a vouch written in one frame of a frame transaction serves
    ecrecover in a later frame, whatever the modes of the two frames and
    however many frames run in between.
    """
    signer = pre.fund_eoa(code=VOUCH_CODE)
    signed = signed_input(signer)
    sender = pre.fund_eoa()

    writer = deploy_writer(pre, signer, vouch_key(signed))
    before = deploy_probe(pre, SENTINEL, label="before")
    after = deploy_probe(pre, signer, label="after")
    bystander = pre.deploy_contract(Op.SSTORE(0, Op.ADD(Op.SLOAD(0), 1)))

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.verify(),
            before.frame(data=signed),
            writer.frame(mode=vouching_mode),
            *(Frame.default(target=bystander) for _ in range(frames_between)),
            after.frame(mode=recovering_mode, data=signed),
        ],
    )

    state_test(
        pre=pre,
        post={
            writer.address: writer.account,
            before.address: before.account,
            after.address: after.account,
            bystander: Account(storage={0: frames_between}),
        },
        tx=tx,
    )


@pytest.mark.pre_alloc_mutable
def test_frame_targeting_signer_vouches(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that a frame which targets the signer itself vouches: `VOUCH`
    runs at the top of the frame, called by the frame entry point, and the
    vouch serves the frames after it.
    """
    signer = pre.fund_eoa(code=VOUCH_CODE)
    signed = signed_input(signer)
    sender = pre.fund_eoa()

    before = deploy_probe(pre, SENTINEL, label="before")
    after = deploy_probe(pre, signer, label="after")

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.verify(),
            before.frame(data=signed),
            Frame.default(
                target=signer, data=Hash(vouch_key(signed)) + Hash(1)
            ),
            after.frame(data=signed),
        ],
    )

    state_test(
        pre=pre,
        post={
            before.address: before.account,
            after.address: after.account,
        },
        tx=tx,
    )


@pytest.mark.pre_alloc_mutable
def test_vouch_outlives_transient_storage(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that the frame boundary which discards a value in the signer's
    transient storage keeps the value the signer wrote to its vouch storage
    under the same key in the same frame.
    """
    # Called with a key and a value, the signer writes the value to both
    # storages. Called with a key alone, it returns what `TLOAD` reads.
    signer = pre.fund_eoa(
        code=Conditional(
            condition=Op.EQ(Op.CALLDATASIZE, 64),
            if_true=Op.VOUCH(Op.CALLDATALOAD(0), Op.CALLDATALOAD(32))
            + Op.TSTORE(Op.CALLDATALOAD(0), Op.CALLDATALOAD(32)),
            if_false=Op.MSTORE(0, Op.TLOAD(Op.CALLDATALOAD(0)))
            + Op.RETURN(0, 32),
        )
    )
    signed = signed_input(signer)
    key = vouch_key(signed)
    sender = pre.fund_eoa()

    def read_transient(storage: Storage, value: int, label: str) -> Bytecode:
        """Store what the signer's `TLOAD` of the key returns, plus one."""
        return (
            Op.MSTORE(OUTPUT_OFFSET, key)
            + Op.POP(
                Op.CALL(
                    gas=Op.GAS,
                    address=signer,
                    args_offset=OUTPUT_OFFSET,
                    args_size=32,
                    ret_offset=OUTPUT_OFFSET,
                    ret_size=32,
                )
            )
            + Op.SSTORE(
                storage.store_next(value + 1, f"{label}_tload"),
                Op.ADD(Op.MLOAD(OUTPUT_OFFSET), 1),
            )
        )

    value = 0x2A
    writing_storage = Storage()
    writing = pre.deploy_contract(
        LOAD_INPUT
        + Op.POP(write_vouch(signer, key, value=value))
        + read_transient(writing_storage, value, "same_frame")
        + store_recovery(writing_storage, signer, label="same_frame"),
        storage=writing_storage.canary(),
    )
    later_storage = Storage()
    later = pre.deploy_contract(
        LOAD_INPUT
        + read_transient(later_storage, 0, "later_frame")
        + store_recovery(later_storage, signer, label="later_frame"),
        storage=later_storage.canary(),
    )

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.verify(),
            Frame.default(target=writing, data=signed),
            Frame.default(target=later, data=signed),
        ],
    )

    state_test(
        pre=pre,
        post={
            writing: Account(storage=writing_storage),
            later: Account(storage=later_storage),
        },
        tx=tx,
    )


@pytest.mark.parametrize("clearing_mode", frame_modes)
@pytest.mark.pre_alloc_mutable
def test_vouch_cleared_in_later_frame(
    state_test: StateTestFiller,
    pre: Alloc,
    clearing_mode: int,
) -> None:
    """
    Test that a vouch written in one frame can be withdrawn in a later
    frame: it serves every frame in between, and none after the frame that
    writes zero to its key, until the signer vouches again.
    """
    signer = pre.fund_eoa(code=VOUCH_CODE)
    signed = signed_input(signer)
    key = vouch_key(signed)
    sender = pre.fund_eoa()

    writer = deploy_writer(pre, signer, key)
    vouched = deploy_probe(pre, signer, label="vouched")
    still_vouched = deploy_probe(pre, signer, label="still_vouched")
    clearer = deploy_writer(pre, signer, key, value=0)
    cleared = deploy_probe(pre, SENTINEL, label="cleared")
    still_cleared = deploy_probe(pre, SENTINEL, label="still_cleared")
    again = deploy_writer(pre, signer, key, value=2)
    revouched = deploy_probe(pre, signer, label="again")
    targets = [
        writer,
        vouched,
        still_vouched,
        clearer,
        cleared,
        still_cleared,
        again,
        revouched,
    ]

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.verify(),
            *(
                target.frame(
                    mode=(
                        clearing_mode
                        if target is clearer
                        else Spec8141.MODE_DEFAULT
                    ),
                    data=signed,
                )
                for target in targets
            ),
        ],
    )

    state_test(
        pre=pre,
        post={target.address: target.account for target in targets},
        tx=tx,
    )


@pytest.mark.parametrize(
    "failure,outcome",
    [
        pytest.param(Op.REVERT(0, 0), FrameOutcome.REVERT, id="frame-reverts"),
        pytest.param(Op.INVALID, FrameOutcome.HALT, id="frame-halts"),
    ],
)
@pytest.mark.parametrize(
    "written",
    [
        pytest.param(1, id="vouch"),
        pytest.param(0, id="clear"),
    ],
)
@pytest.mark.parametrize("failing_mode", frame_modes)
@pytest.mark.pre_alloc_mutable
def test_vouch_in_failed_frame(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    failure: Bytecode,
    outcome: FrameOutcome,
    written: int,
    failing_mode: int,
) -> None:
    """
    Test that a frame which fails restores the vouch storage with the
    state: a vouch it wrote is gone in the next frame, and a vouch of an
    earlier frame that it cleared is back.
    """
    signer = pre.fund_eoa(code=VOUCH_CODE)
    signed = signed_input(signer)
    key = vouch_key(signed)
    sender = pre.fund_eoa()

    frames = [Frame.proof(sender), Frame.verify()]
    post: dict[Address, Account] = {}
    if not written:
        earlier = deploy_writer(pre, signer, key)
        frames.append(earlier.frame(fork))
        post[earlier.address] = earlier.account

    # The failing frame sees its own write before it fails, which shows in
    # the frame after it only through the write being undone.
    failing = deploy_writer(pre, signer, key, value=written, then=failure)
    frames.append(failing.frame(fork, mode=failing_mode, outcome=outcome))
    post[failing.address] = Account(storage={})

    after = deploy_probe(pre, SENTINEL if written else signer, label="after")
    frames.append(after.frame(fork, data=signed))
    post[after.address] = after.account

    tx = Transaction(sender=sender, frames=frames).resolve_frames(fork)

    state_test(pre=pre, post=post, tx=tx)


@pytest.mark.parametrize(
    "batch_fails",
    [
        pytest.param(False, id="batch-kept"),
        pytest.param(True, id="batch-unrolled"),
    ],
)
@pytest.mark.parametrize(
    "written",
    [
        pytest.param(1, id="vouch"),
        pytest.param(0, id="clear"),
    ],
)
@pytest.mark.pre_alloc_mutable
def test_vouch_in_atomic_batch(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    batch_fails: bool,
    written: int,
) -> None:
    """
    Test that an atomic batch which is unrolled restores the vouch storage
    as it was before the batch, although the frame that wrote it succeeded:
    a vouch written in the batch is gone, and a vouch from before the batch
    that the batch cleared is back. A batch that is kept keeps its writes.
    """
    signer = pre.fund_eoa(code=VOUCH_CODE)
    signed = signed_input(signer)
    key = vouch_key(signed)
    sender = pre.fund_eoa()

    frames = [Frame.proof(sender), Frame.verify()]
    post: dict[Address, Account] = {}
    if not written:
        earlier = deploy_writer(pre, signer, key)
        frames.append(earlier.frame(fork))
        post[earlier.address] = earlier.account

    # The second frame of the batch sees the first frame's write, then
    # fails the batch or not.
    writer = deploy_writer(pre, signer, key, value=written)
    in_batch = deploy_probe(
        pre,
        signer if written else SENTINEL,
        label="in_batch",
        then=Op.REVERT(0, 0) if batch_fails else Op.STOP,
    )
    frames += Frame.batch(
        writer.frame(fork),
        in_batch.frame(
            fork,
            data=signed,
            outcome=(
                FrameOutcome.REVERT if batch_fails else FrameOutcome.SUCCESS
            ),
        ),
    )
    for target in (writer, in_batch):
        post[target.address] = (
            Account(storage={}) if batch_fails else target.account
        )

    vouched_after = bool(written) != batch_fails
    after = deploy_probe(
        pre, signer if vouched_after else SENTINEL, label="after"
    )
    frames.append(after.frame(fork, data=signed))
    post[after.address] = after.account

    tx = Transaction(sender=sender, frames=frames).resolve_frames(fork)

    state_test(pre=pre, post=post, tx=tx)


@pytest.mark.pre_alloc_mutable
def test_frame_sender_vouches_in_sender_frame(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that the sender of a frame transaction can vouch for its own
    signature: a `SENDER` frame that targets the sender runs the sender's
    code, called by the sender, in a frame that is not static. The vouch
    serves a call within that frame and a later frame.
    """
    # A sender with a key and code. It approves when the entry point calls
    # it. When it calls itself, it vouches for the input and has the probe
    # named after the input recover it.
    sender_storage = Storage()
    sender = pre.fund_eoa(
        code=Conditional(
            condition=Op.EQ(Op.CALLER, Op.ADDRESS),
            if_true=LOAD_INPUT
            + Op.VOUCH(Op.SHA3(0, INPUT_SIZE), 1)
            + Op.SSTORE(
                sender_storage.store_next(1, "probe_call"),
                Op.CALL(
                    gas=Op.GAS,
                    address=Op.CALLDATALOAD(INPUT_SIZE),
                    args_offset=0,
                    args_size=INPUT_SIZE,
                ),
            ),
            if_false=APPROVE_ALL,
        )
    )
    signed = signed_input(sender)
    probe = deploy_probe(pre, sender, label="same_frame")
    later = deploy_probe(pre, sender, label="later_frame")

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.sender(
                data=bytes(signed) + Hash(probe.address, left_padding=True)
            ),
            later.frame(data=signed),
        ],
    )

    state_test(
        pre=pre,
        post={
            probe.address: probe.account,
            later.address: later.account,
            sender: Account(storage=sender_storage),
        },
        tx=tx,
    )


@pytest.mark.parametrize(
    "owner_permitted,vouch_in_earlier_frame",
    [
        # Show that only the missing vouch invalidates the third case.
        pytest.param(True, False, id="delegated-owner-verify-frame-only"),
        pytest.param(True, True, id="delegated-owner-vouched-earlier"),
        pytest.param(
            False,
            False,
            id="owner-with-code-verify-frame-only",
            marks=[pytest.mark.pre_alloc_mutable, pytest.mark.exception_test],
        ),
        pytest.param(
            False,
            True,
            id="owner-with-code-vouched-earlier",
            marks=pytest.mark.pre_alloc_mutable,
        ),
    ],
)
def test_verify_frame_recovers_vouched_owner(
    state_test: StateTestFiller,
    pre: Alloc,
    owner_permitted: bool,
    vouch_in_earlier_frame: bool,
) -> None:
    """
    Test that a `VERIFY` frame recovers an owner with code only through a
    vouch written in an earlier frame: the frame is static, so the owner
    can neither vouch nor withdraw a vouch in it, and the transaction is
    invalid without the earlier vouch.
    """
    if owner_permitted:
        owner = pre.fund_eoa(delegation=pre.deploy_contract(VOUCH_CODE))
    else:
        owner = pre.fund_eoa(code=VOUCH_CODE)
    key = vouch_key(signed_input(owner))

    # The writes halt in a static frame and burn the gas they were given,
    # so each gets a fixed amount and leaves the rest for the recovery.
    sender = pre.deploy_contract(
        LOAD_INPUT
        + Op.POP(write_vouch(owner, key, gas=HALTING_CALL_GAS))
        + Op.POP(write_vouch(owner, key, value=0, gas=HALTING_CALL_GAS))
        + Op.MSTORE(OUTPUT_OFFSET, SENTINEL)
        + Op.POP(recover())
        + Conditional(
            condition=Op.EQ(Op.MLOAD(OUTPUT_OFFSET), owner),
            if_true=APPROVE_ALL,
            if_false=Op.REVERT(0, 0),
        ),
        balance=10**18,
    )

    valid = owner_permitted or vouch_in_earlier_frame
    post = {sender: Account(nonce=2 if valid else 1)}
    frames = [Frame.verify(data=signed_input(owner))]
    if vouch_in_earlier_frame:
        voucher = deploy_writer(pre, owner, key)
        frames.insert(0, voucher.frame())
        # An invalid transaction leaves no state to show the write.
        if valid:
            post[voucher.address] = voucher.account

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=frames,
        error=(
            None
            if valid
            else TransactionException.TYPE_6_INVALID_FRAME_EXECUTION
        ),
    )

    state_test(pre=pre, post=post, tx=tx)


@pytest.mark.parametrize(
    "vouched",
    [
        pytest.param(True, id="vouched"),
        pytest.param(False, id="unvouched"),
    ],
)
@pytest.mark.pre_alloc_mutable
def test_frame_targeting_ecrecover_after_vouch(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    vouched: bool,
) -> None:
    """
    Test that a frame which targets ecrecover itself with an input a
    signer with code was called about in an earlier frame succeeds for the
    price of a warm recovery, whether that call vouched or wrote zero: the
    lookup is free at the top of a frame too.
    """
    signer = pre.fund_eoa(code=VOUCH_CODE)
    signed = signed_input(signer)
    sender = pre.fund_eoa()

    # Writing zero calls the signer just the same, so it is warm in both
    # cases.
    writer = deploy_writer(pre, signer, vouch_key(signed), value=int(vouched))
    after = deploy_probe(pre, signer if vouched else SENTINEL, label="after")

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.verify(),
            writer.frame(fork),
            Frame.default(
                target=Spec.ECRECOVER,
                data=signed,
                execution_gas=fork.ecrecover_gas(
                    recovered=True, address_warm=True
                ),
            ),
            after.frame(fork, data=signed),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        post={
            writer.address: writer.account,
            after.address: after.account,
        },
        tx=tx,
    )


@pytest.mark.parametrize(
    "vouching_is_frame_tx,later_is_frame_tx",
    [
        pytest.param(True, True, id="frame-tx-to-frame-tx"),
        pytest.param(True, False, id="frame-tx-to-legacy-tx"),
        pytest.param(False, True, id="legacy-tx-to-frame-tx"),
    ],
)
@pytest.mark.pre_alloc_mutable
def test_vouch_ends_with_frame_transaction(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    vouching_is_frame_tx: bool,
    later_is_frame_tx: bool,
) -> None:
    """
    Test that a vouch which lasts through the frames of its transaction
    does not reach the next transaction of the same block, whether either
    of the two is a frame transaction.
    """
    signer = pre.fund_eoa(code=VOUCH_CODE)
    signed = signed_input(signer)
    key = vouch_key(signed)

    writer = deploy_writer(pre, signer, key)
    vouched = deploy_probe(pre, signer, label="vouched")
    # A legacy transaction vouches and recovers in its one call.
    combined_storage = Storage()
    combined = pre.deploy_contract(
        LOAD_INPUT
        + Op.POP(write_vouch(signer, key))
        + store_recovery(combined_storage, signer, label="vouched"),
        storage=combined_storage.canary(),
    )
    later = deploy_probe(pre, SENTINEL, label="later")

    def transaction(*targets: Address, is_frame_tx: bool) -> Transaction:
        sender = pre.fund_eoa()
        if not is_frame_tx:
            (target,) = targets
            return Transaction(to=target, data=signed, sender=sender)
        return Transaction(
            sender=sender,
            frames=[
                Frame.proof(sender),
                Frame.verify(),
                *(Frame.default(target=t, data=signed) for t in targets),
            ],
        )

    post: dict[Address, Account] = {later.address: later.account}
    if vouching_is_frame_tx:
        vouching_tx = transaction(
            writer.address, vouched.address, is_frame_tx=True
        )
        post[writer.address] = writer.account
        post[vouched.address] = vouched.account
    else:
        vouching_tx = transaction(combined, is_frame_tx=False)
        post[combined] = Account(storage=combined_storage)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    vouching_tx,
                    transaction(later.address, is_frame_tx=later_is_frame_tx),
                ]
            )
        ],
        post=post,
    )
