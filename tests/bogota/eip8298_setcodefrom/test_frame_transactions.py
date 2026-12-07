"""
Test SETCODEFROM inside the frames of an
[EIP-8141](https://eips.ethereum.org/EIPS/eip-8141) frame transaction.

A `VERIFY` frame is static, so `SETCODEFROM` halts in it. An adoption in a
later frame changes the code that following frames resolve, unrolls with a
failed atomic batch, and treats every frame of the transaction as the same
transaction when checking whether its source was created in it.
"""

from typing import Dict

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    BalAccountAbsentValues,
    BalAccountExpectation,
    BalCodeChange,
    BalNonceChange,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    Bytecode,
    Conditional,
    Fork,
    Frame,
    Initcode,
    Op,
    StateTestFiller,
    Transaction,
    TransactionException,
    compute_create_address,
)

from ..eip8141_frame_transactions.spec import Spec as Spec8141
from .helpers import (
    MARKER_A,
    MARKER_SLOT,
    RESULT_SLOT,
    SENTINEL,
    SSTORE_MARKER_A,
    SSTORE_MARKER_B,
    adoption,
    word,
)
from .spec import ref_spec_8298

REFERENCE_SPEC_GIT_PATH = ref_spec_8298.git_path
REFERENCE_SPEC_VERSION = ref_spec_8298.version

pytestmark = pytest.mark.valid_from("EIP8298")

APPROVE_ALL = Op.APPROVE(0, 0, Spec8141.APPROVE_EXECUTION_AND_PAYMENT)
"""Approve the transaction's execution and payment."""


def approve_then(later_frames_code: Bytecode) -> Bytecode:
    """
    Return sender code that approves in the transaction's first frame and
    runs `later_frames_code` in every later frame.
    """
    return Conditional(
        condition=Op.ISZERO(Op.TXPARAM(Spec8141.TXPARAM_CURRENT_FRAME_INDEX)),
        if_true=APPROVE_ALL,
        if_false=later_frames_code,
    )


def adopt(source: Address) -> Bytecode:
    """Return code that adopts `source` and stores the result."""
    return Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(source)) + Op.STOP


@pytest.mark.exception_test
def test_verify_frame_halts(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Verify `SETCODEFROM` halts in a `VERIFY` frame, which runs static, so
    the sender never approves and the transaction is invalid.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    sender_code = Op.POP(Op.SETCODEFROM(template)) + APPROVE_ALL
    sender = pre.deploy_contract(sender_code, balance=10**18)

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[Frame.verify()],
        error=TransactionException.TYPE_6_INVALID_FRAME_EXECUTION,
    )

    state_test(
        pre=pre, post={sender: Account(code=sender_code, nonce=1)}, tx=tx
    )


def test_later_frame_runs_adopted_code(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Verify the sender adopting code in a `SENDER` frame finishes that
    frame on its old code, and the next frame targeting the sender runs
    the adopted code.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    sender_code = approve_then(
        Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(template))
        + Op.SSTORE(1, Op.EXTCODEHASH(Op.ADDRESS))
        + Op.STOP
    )
    sender = pre.deploy_contract(sender_code, balance=10**18)

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[Frame.verify(), Frame.sender(), Frame.sender()],
    )

    state_test(
        pre=pre,
        post={
            sender: Account(
                code=SSTORE_MARKER_A,
                storage={
                    RESULT_SLOT: 1,
                    1: sender_code.keccak256(),
                    MARKER_SLOT: MARKER_A,
                },
            )
        },
        tx=tx,
    )


@pytest.mark.parametrize(
    "atomic,later_frame_reverts",
    [
        pytest.param(True, False, id="batch-succeeds"),
        pytest.param(True, True, id="batch-fails"),
        pytest.param(False, True, id="non-atomic-later-frame-reverts"),
    ],
)
def test_atomic_batch(
    state_test: StateTestFiller,
    pre: Alloc,
    atomic: bool,
    later_frame_reverts: bool,
) -> None:
    """
    Verify frame-end adoption commitment under atomic and non-atomic frames:
    - In an atomic batch, Frame 1's adoption is kept when Frame 2 succeeds
      and unrolled when Frame 2 reverts.
    - Outside an atomic batch, Frame 2 reverting discards Frame 2's pending
      adoption while keeping Frame 1's committed adoption.
    """
    v3 = pre.deploy_contract(SSTORE_MARKER_B)
    v2_code = (
        Op.POP(Op.SETCODEFROM(v3)) + Op.REVERT(0, 0)
        if later_frame_reverts
        else SSTORE_MARKER_A
    )
    v2 = pre.deploy_contract(v2_code)
    sender_code = approve_then(adopt(v2))
    sender = pre.deploy_contract(sender_code, balance=10**18)

    frame1_flags = (
        Spec8141.ATOMIC_BATCH_FLAG if atomic else Spec8141.APPROVE_NONE
    )
    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[
            Frame.verify(),
            Frame.sender(flags=frame1_flags),
            Frame.sender(),
            Frame.default(target=pre.deploy_contract(Op.STOP)),
        ],
    )

    if not later_frame_reverts:
        post_sender = Account(
            code=v2_code, storage={RESULT_SLOT: 1, MARKER_SLOT: MARKER_A}
        )
    elif atomic:
        post_sender = Account(code=sender_code, storage={})
    else:
        post_sender = Account(code=v2_code, storage={RESULT_SLOT: 1})

    state_test(pre=pre, post={sender: post_sender}, tx=tx)


@pytest.mark.parametrize(
    "created_in_earlier_frame",
    [
        pytest.param(False, id="pre-existing-source"),
        pytest.param(True, id="source-created-earlier-frame"),
    ],
)
def test_source_created_in_earlier_frame(
    state_test: StateTestFiller,
    pre: Alloc,
    created_in_earlier_frame: bool,
) -> None:
    """
    Verify a source created by an earlier frame of the same frame
    transaction is invalid, so the adoption pushes 0, while a source that
    existed before the transaction is adopted.
    """
    initcode = Initcode(deploy_code=SSTORE_MARKER_A)
    factory = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.POP(Op.CREATE(0, 0, Op.CALLDATASIZE))
        + Op.STOP
    )
    if created_in_earlier_frame:
        source = compute_create_address(address=factory, nonce=1)
    else:
        source = pre.deploy_contract(SSTORE_MARKER_A)
    sender_code = approve_then(adopt(source))
    sender = pre.deploy_contract(
        sender_code, balance=10**18, storage={RESULT_SLOT: SENTINEL}
    )

    post: Dict[Address, Account] = {
        sender: (
            Account(code=sender_code, storage={RESULT_SLOT: 0})
            if created_in_earlier_frame
            else Account(code=SSTORE_MARKER_A, storage={RESULT_SLOT: 1})
        ),
        source: Account(code=SSTORE_MARKER_A),
    }
    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[
            Frame.verify(),
            Frame.default(target=factory, data=initcode),
            Frame.sender(),
        ],
    )

    state_test(pre=pre, post=post, tx=tx)


@pytest.mark.parametrize(
    "frame2_restores_original",
    [
        pytest.param(False, id="frame2-adopts-new-code-single-bal"),
        pytest.param(True, id="frame2-restores-original-empty-code-changes"),
    ],
)
def test_frame2_adoption_and_bal(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    frame2_restores_original: bool,
) -> None:
    """
    Verify frame-end commitment and BAL net effect when Frame 2 executes
    freshly adopted code and adopts again:
    - Frame 1 adopts `P`; Frame 2 runs `P` (passing the own-code check against
      the freshly written hash) and adopts `Q` -> single BAL `adoption(1, Q)`
      with no intermediate entry for `P`.
    - If `Q` has the same code hash as the original sender code -> empty
      `code_changes` in BAL.
    """
    q_code = SSTORE_MARKER_B
    q = pre.deploy_contract(q_code)

    # `p_code` adopts calldata target (either `q` or `original_twin`).
    p_code = Op.SSTORE(1, Op.SETCODEFROM(Op.CALLDATALOAD(0))) + Op.STOP
    p = pre.deploy_contract(p_code)

    sender_code = approve_then(adopt(p))
    original_twin = pre.deploy_contract(sender_code)
    sender = pre.deploy_contract(sender_code, balance=10**18)

    frame2_target = original_twin if frame2_restores_original else q
    final_code = sender_code if frame2_restores_original else q_code
    sender_bal = (
        BalAccountExpectation(code_changes=[])
        if frame2_restores_original
        else BalAccountExpectation(
            code_changes=adoption(1, q_code),
            absent_values=BalAccountAbsentValues(
                code_changes=adoption(1, p_code)
            ),
        )
    )

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[
            Frame.verify(),
            Frame.sender(),
            Frame.sender(data=word(frame2_target)),
        ],
    )

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        sender: sender_bal,
                    }
                ),
            )
        ],
        post={
            sender: Account(
                code=final_code,
                storage={RESULT_SLOT: 1, 1: 1},
            )
        },
    )


@pytest.mark.parametrize("adoption_of_y", ["kept", "unrolled"])
def test_created_account_last_write_decides_bal_form(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    adoption_of_y: str,
) -> None:
    """
    Verify the BAL form of an account created in a frame transaction with
    code `X` is decided by the last write to its code hash that was not
    reverted, after a later frame adopts `Y`, which is written when the
    frame ends.
    """
    x_code = Op.SSTORE(0, Op.SETCODEFROM(Op.CALLDATALOAD(0))) + Op.STOP
    y_code = Op.SSTORE(1, Op.SETCODEFROM(Op.CALLDATALOAD(0))) + Op.STOP
    twin_x = pre.deploy_contract(x_code)
    template_y = pre.deploy_contract(y_code)
    initcode = Initcode(deploy_code=x_code)
    factory = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.POP(Op.CREATE(0, 0, Op.CALLDATASIZE))
        + Op.STOP
    )
    created = compute_create_address(address=factory, nonce=1)
    sender = pre.deploy_contract(approve_then(Op.STOP), balance=10**18)
    if adoption_of_y == "kept":
        # The next frame adopts a twin of `X`: the write restores `X`, but
        # the last write is an adoption, so the BAL records its hash form.
        frames = [
            Frame.default(target=created, data=word(template_y)),
            Frame.default(target=created, data=word(twin_x)),
        ]
        code_changes = adoption(1, x_code)
        absent_code_changes = [
            BalCodeChange(block_access_index=1, new_code=x_code),
            *adoption(1, y_code),
        ]
        storage = {0: 1, 1: 1}
    elif adoption_of_y == "unrolled":
        # The last frame reverts once it sees `Y` installed, which fails the
        # atomic batch and unrolls the write, so the creation is the last
        # write.
        frames = [
            Frame.default(
                target=created,
                data=word(template_y),
                flags=Spec8141.ATOMIC_BATCH_FLAG,
            ),
            Frame.default(
                target=pre.deploy_contract(
                    Conditional(
                        condition=Op.EQ(
                            Op.EXTCODEHASH(created), y_code.keccak256()
                        ),
                        if_true=Op.REVERT(0, 0),
                        if_false=Op.STOP,
                    )
                )
            ),
        ]
        code_changes = [BalCodeChange(block_access_index=1, new_code=x_code)]
        absent_code_changes = adoption(1, x_code) + adoption(1, y_code)
        storage = {}
    else:
        raise ValueError(f"Unknown adoption_of_y: {adoption_of_y}")

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[
            Frame.verify(),
            Frame.default(target=factory, data=initcode),
            *frames,
        ],
    )

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        created: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=1
                                )
                            ],
                            code_changes=code_changes,
                            absent_values=BalAccountAbsentValues(
                                code_changes=absent_code_changes
                            ),
                        ),
                    }
                ),
            )
        ],
        post={
            created: Account(code=x_code, nonce=1, storage=storage),
            twin_x: Account(code=x_code, storage={}),
            template_y: Account(code=y_code, storage={}),
        },
    )


def test_created_account_selfdestructs_across_frames(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Verify an account created in one frame that adopts code and
    self-destructs in a later frame holds the adopted code in the frames
    after it, and is deleted once, after the last frame, with no code change
    in the BAL (or keeps the adopted code under EIP-4758, which only sweeps
    the balance).
    """
    template_code = Op.MSTORE(0, MARKER_A) + Op.RETURN(0, 32)
    template = pre.deploy_contract(template_code)
    initcode = Initcode(
        deploy_code=Conditional(
            condition=Op.SETCODEFROM(template),
            if_true=Op.SELFDESTRUCT(Op.ORIGIN),
            if_false=Op.REVERT(0, 0),
        )
    )
    factory = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.POP(Op.CREATE(0, 0, Op.CALLDATASIZE))
        + Op.STOP
    )
    created = compute_create_address(address=factory, nonce=1)
    probe = pre.deploy_contract(
        Op.SSTORE(0, Op.EXTCODEHASH(created))
        + Op.POP(Op.CALL(address=created, ret_size=32))
        + Op.SSTORE(1, Op.MLOAD(0))
        + Op.STOP
    )
    sender = pre.deploy_contract(approve_then(Op.STOP), balance=10**18)

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[
            Frame.verify(),
            Frame.default(target=factory, data=initcode),
            Frame.default(target=created),
            Frame.default(target=probe),
        ],
    )

    created_post: Account | None
    if fork.is_eip_enabled(4758):
        # EIP-4758 only sweeps the balance, so the account keeps the
        # code it adopted.
        created_bal = BalAccountExpectation(
            nonce_changes=[BalNonceChange(block_access_index=1, post_nonce=1)],
            code_changes=adoption(1, template_code),
        )
        created_post = Account(code=template_code, nonce=1)
    else:
        # EIP-7928: an account deleted at the end of the transaction
        # that created it records no changes.
        created_bal = BalAccountExpectation(
            nonce_changes=[],
            code_changes=[],
            balance_changes=[],
        )
        created_post = Account.NONEXISTENT

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={created: created_bal}
                ),
            )
        ],
        post={
            probe: Account(
                storage={0: template_code.keccak256(), 1: MARKER_A}
            ),
            created: created_post,
        },
    )
