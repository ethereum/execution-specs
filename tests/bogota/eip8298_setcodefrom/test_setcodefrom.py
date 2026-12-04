"""Test SETCODEFROM semantics, source validity and reverts."""

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    AuthorizationTuple,
    BalAccountExpectation,
    BalCodeChange,
    BalNonceChange,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    Bytecode,
    Bytes,
    CodeGasMeasure,
    Conditional,
    EIPChecklist,
    Fork,
    GasConsumer,
    Hash,
    Initcode,
    Op,
    StateTestFiller,
    Transaction,
    compute_create_address,
)

from ...prague.eip7702_set_code_tx.spec import Spec as Spec7702
from .helpers import (
    ADOPT_FROM_CALLDATA,
    MARKER_A,
    MARKER_C,
    MARKER_SLOT,
    RESULT_SLOT,
    REVERT_WITH_CODE_HASH,
    SENTINEL,
    SSTORE_MARKER_A,
    SSTORE_MARKER_B,
    SSTORE_MARKER_C_THEN_ADOPT,
    adoption,
    call_with,
    word,
)
from .spec import ref_spec_8298

REFERENCE_SPEC_GIT_PATH = ref_spec_8298.git_path
REFERENCE_SPEC_VERSION = ref_spec_8298.version

pytestmark = pytest.mark.valid_from("EIP8298")


def test_adopt(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """Verify adoption replaces only the code hash and pushes 1."""
    template = pre.deploy_contract(SSTORE_MARKER_A)
    adopter = pre.deploy_contract(
        ADOPT_FROM_CALLDATA,
        storage={5: 7, RESULT_SLOT: SENTINEL},
        balance=10,
        nonce=3,
    )
    tx = Transaction(sender=pre.fund_eoa(), to=adopter, data=word(template))
    post = {
        adopter: Account(
            code=SSTORE_MARKER_A,
            storage={5: 7, RESULT_SLOT: 1},
            balance=10,
            nonce=3,
        ),
    }
    state_test(
        pre=pre,
        post=post,
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                adopter: BalAccountExpectation(
                    code_changes=adoption(1, SSTORE_MARKER_A)
                ),
                template: BalAccountExpectation.empty(),
            }
        ),
    )


def test_later_call_runs_adopted_code(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Verify same-tx frames still observe pre-adoption code while a later
    transaction observes and runs the adopted code.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    shell = pre.deploy_contract(
        ADOPT_FROM_CALLDATA, storage={RESULT_SLOT: SENTINEL}
    )
    driver = pre.deploy_contract(
        Conditional(
            condition=Op.ISZERO(Op.CALLDATALOAD(0)),
            if_true=(
                Op.POP(call_with(shell, template))
                + Op.SSTORE(1, Op.EXTCODEHASH(shell))
                + Op.SSTORE(2, Op.EXTCODESIZE(shell))
                + Op.EXTCODECOPY(shell, 0, 0, 32)
                + Op.SSTORE(3, Op.MLOAD(0))
                + Op.STOP
            ),
            if_false=(
                Op.SSTORE(4, Op.EXTCODEHASH(shell))
                + Op.SSTORE(5, Op.EXTCODESIZE(shell))
                + Op.EXTCODECOPY(shell, 0, 0, 32)
                + Op.SSTORE(6, Op.MLOAD(0))
                + Op.POP(call_with(shell))
                + Op.STOP
            ),
        )
    )
    sender = pre.fund_eoa()
    tx1 = Transaction(sender=sender, to=driver, data=Hash(0), nonce=0)
    tx2 = Transaction(sender=sender, to=driver, data=Hash(1), nonce=1)
    post = {
        shell: Account(
            code=SSTORE_MARKER_A,
            storage={RESULT_SLOT: 1, MARKER_SLOT: MARKER_A},
        ),
        driver: Account(
            storage={
                1: ADOPT_FROM_CALLDATA.keccak256(),
                2: len(ADOPT_FROM_CALLDATA),
                3: Hash(bytes(ADOPT_FROM_CALLDATA)[:32], right_padding=True),
                4: SSTORE_MARKER_A.keccak256(),
                5: len(SSTORE_MARKER_A),
                6: Hash(bytes(SSTORE_MARKER_A)[:32], right_padding=True),
            }
        ),
    }
    blockchain_test(pre=pre, blocks=[Block(txs=[tx1, tx2])], post=post)


def test_self_inspection_after_adopt(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Verify `EXTCODE*` and `CODE*` of the current account continue to observe
    the pre-adoption code throughout the adopting transaction.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    code = (
        Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(template))
        + Op.SSTORE(1, Op.EXTCODEHASH(Op.ADDRESS))
        + Op.SSTORE(2, Op.EXTCODESIZE(Op.ADDRESS))
        + Op.EXTCODECOPY(Op.ADDRESS, 0, 0, 32)
        + Op.SSTORE(3, Op.MLOAD(0))
        + Op.SSTORE(4, Op.CODESIZE)
        + Op.CODECOPY(32, 0, 32)
        + Op.SSTORE(5, Op.MLOAD(32))
        + Op.STOP
    )
    adopter = pre.deploy_contract(code)
    tx = Transaction(sender=pre.fund_eoa(), to=adopter)
    post = {
        adopter: Account(
            code=SSTORE_MARKER_A,
            storage={
                RESULT_SLOT: 1,
                1: code.keccak256(),
                2: len(code),
                3: Hash(bytes(code)[:32], right_padding=True),
                4: len(code),
                5: Hash(bytes(code)[:32], right_padding=True),
            },
        ),
    }
    state_test(pre=pre, post=post, tx=tx)


@pytest.mark.with_all_call_opcodes(
    selector=lambda call_opcode: call_opcode != Op.STATICCALL
)
def test_reentrant_adoption(
    state_test: StateTestFiller,
    pre: Alloc,
    call_opcode: Op,
) -> None:
    """
    Verify an inner re-entrant frame running the account's own code can
    record a pending adoption while the outer frame and any later same-tx
    call keep running the original code until the transaction ends.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    adopter = pre.deploy_contract(
        Conditional(
            condition=Op.CALLDATASIZE,
            if_true=ADOPT_FROM_CALLDATA,
            if_false=Conditional(
                condition=Op.SLOAD(1),
                if_true=Op.SSTORE(2, 1) + Op.STOP,
                if_false=Op.POP(
                    call_with(Op.ADDRESS, template, call_opcode=call_opcode)
                )
                + Op.SSTORE(1, 1)
                + Op.POP(call_with(Op.ADDRESS, call_opcode=call_opcode))
                + Op.STOP,
            ),
        ),
        storage={RESULT_SLOT: SENTINEL},
    )
    tx = Transaction(sender=pre.fund_eoa(), to=adopter)
    post = {
        adopter: Account(
            code=SSTORE_MARKER_A,
            storage={RESULT_SLOT: 1, 1: 1, 2: 1},
        ),
    }
    state_test(pre=pre, post=post, tx=tx)


@pytest.mark.parametrize(
    "high_bits",
    [
        pytest.param(
            1 << 160,
            id="bit_160",
            marks=EIPChecklist.Opcode.Test.OutOfBounds.Verify.MaxPlusOne(),
        ),
        pytest.param(
            (2**256 - 1) ^ (2**160 - 1),
            id="all_high_bits",
            marks=EIPChecklist.Opcode.Test.OutOfBounds.Verify.Max(),
        ),
    ],
)
def test_source_high_bits_ignored(
    state_test: StateTestFiller,
    pre: Alloc,
    high_bits: int,
) -> None:
    """Verify only the low 160 bits of the stack input select the source."""
    template = pre.deploy_contract(SSTORE_MARKER_A)
    source = high_bits | int.from_bytes(template, "big")
    adopter = pre.deploy_contract(
        Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(source)) + Op.STOP,
        storage={RESULT_SLOT: SENTINEL},
    )
    tx = Transaction(sender=pre.fund_eoa(), to=adopter)
    post = {adopter: Account(code=SSTORE_MARKER_A, storage={RESULT_SLOT: 1})}
    state_test(pre=pre, post=post, tx=tx)


@pytest.mark.parametrize("second", ["other_source", "restore"])
def test_two_adoptions_same_frame(
    state_test: StateTestFiller,
    pre: Alloc,
    second: str,
) -> None:
    """
    Verify a second adoption in one frame replaces the first, and that
    restoring the original code hash leaves no code change.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    template_b = pre.deploy_contract(SSTORE_MARKER_B)
    code = (
        Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(Op.CALLDATALOAD(0)))
        + Op.SSTORE(1, Op.EXTCODEHASH(Op.ADDRESS))
        + Op.SSTORE(2, Op.SETCODEFROM(Op.CALLDATALOAD(32)))
        + Op.STOP
    )
    adopter = pre.deploy_contract(code)
    final_code: Bytecode
    if second == "other_source":
        second_source = template_b
        final_code = SSTORE_MARKER_B
        code_changes = adoption(1, SSTORE_MARKER_B)
    elif second == "restore":
        second_source = pre.deploy_contract(code)
        final_code = code
        code_changes = []
    else:
        raise ValueError(f"Unknown second: {second}")
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=adopter,
        data=word(template) + word(second_source),
    )
    post = {
        adopter: Account(
            code=final_code,
            storage={RESULT_SLOT: 1, 1: code.keccak256(), 2: 1},
        ),
    }
    state_test(
        pre=pre,
        post=post,
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                adopter: BalAccountExpectation(code_changes=code_changes),
            }
        ),
    )


@pytest.mark.parametrize(
    "sequence",
    [
        pytest.param("x_then_y", id="x-then-y"),
        pytest.param("x_y_x", id="x-y-x"),
        pytest.param("x_then_x", id="x-then-x"),
        pytest.param("x_then_self", id="x-then-self"),
    ],
)
def test_multiple_adoptions_across_subcalls(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    sequence: str,
) -> None:
    """
    Verify repeated adoptions on the same account across separate subcalls
    compare against the pending code hash, charge `ACCOUNT_WRITE` only when
    the pending hash changes (not on `x-then-x`, and yes on `x-then-self`),
    and commit the net code change (empty BAL on `x-then-self`) at tx end.
    """
    template_x = pre.deploy_contract(SSTORE_MARKER_A)
    template_y = pre.deploy_contract(SSTORE_MARKER_B)
    adopter_code = (
        CodeGasMeasure(
            code=Op.SETCODEFROM(Op.CALLDATALOAD(0)),
            extra_stack_items=1,
            sstore_key=0,
        )
        + Op.MSTORE(0, Op.SLOAD(0))
        + Op.RETURN(0, 32)
    )
    adopter = pre.deploy_contract(adopter_code)

    def call_and_record(source: Address, slot: int) -> Bytecode:
        return (
            Op.MSTORE(0, source)
            + Op.POP(
                Op.CALL(
                    address=adopter,
                    args_offset=0,
                    args_size=32,
                    ret_offset=32,
                    ret_size=32,
                )
            )
            + Op.SSTORE(slot, Op.MLOAD(32))
        )

    cold_write = Op.CALLDATALOAD(0).gas_cost(fork) + Op.SETCODEFROM(
        address_warm=False, source_valid=True, code_changed=True
    ).gas_cost(fork)
    warm_write = Op.CALLDATALOAD(0).gas_cost(fork) + Op.SETCODEFROM(
        address_warm=True, source_valid=True, code_changed=True
    ).gas_cost(fork)
    warm_unchanged = Op.CALLDATALOAD(0).gas_cost(fork) + Op.SETCODEFROM(
        address_warm=True, source_valid=True, code_changed=False
    ).gas_cost(fork)

    if sequence == "x_then_y":
        driver_code = (
            call_and_record(template_x, 0)
            + call_and_record(template_y, 1)
            + Op.STOP
        )
        final_code = SSTORE_MARKER_B
        driver_storage = {0: cold_write, 1: cold_write}
        adopter_last_gas = cold_write
        code_changes = adoption(1, final_code)
    elif sequence == "x_y_x":
        driver_code = (
            call_and_record(template_x, 0)
            + call_and_record(template_y, 1)
            + call_and_record(template_x, 2)
            + Op.STOP
        )
        final_code = SSTORE_MARKER_A
        driver_storage = {0: cold_write, 1: cold_write, 2: warm_write}
        adopter_last_gas = warm_write
        code_changes = adoption(1, final_code)
    elif sequence == "x_then_x":
        driver_code = (
            call_and_record(template_x, 0)
            + call_and_record(template_x, 1)
            + Op.STOP
        )
        final_code = SSTORE_MARKER_A
        driver_storage = {0: cold_write, 1: warm_unchanged}
        adopter_last_gas = warm_unchanged
        code_changes = adoption(1, final_code)
    elif sequence == "x_then_self":
        driver_code = (
            call_and_record(template_x, 0)
            + call_and_record(adopter, 1)
            + Op.STOP
        )
        final_code = adopter_code
        driver_storage = {0: cold_write, 1: warm_write}
        adopter_last_gas = warm_write
        code_changes = []
    else:
        raise ValueError(f"Unknown sequence: {sequence}")

    driver = pre.deploy_contract(driver_code)
    tx = Transaction(sender=pre.fund_eoa(), to=driver)
    state_test(
        pre=pre,
        post={
            driver: Account(storage=driver_storage),
            adopter: Account(code=final_code, storage={0: adopter_last_gas}),
        },
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                adopter: BalAccountExpectation(code_changes=code_changes),
            }
        ),
    )


def test_reentrant_multiple_adoptions(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Verify an account adopting `X` in an outer call and re-entering itself
    to adopt `Y` (with all frames returning normally) commits `Y`.
    """
    template_x = pre.deploy_contract(SSTORE_MARKER_A)
    template_y = pre.deploy_contract(SSTORE_MARKER_B)
    adopter = pre.deploy_contract(
        Conditional(
            condition=Op.EQ(Op.CALLDATASIZE, 64),
            if_true=(
                Op.SSTORE(0, Op.SETCODEFROM(Op.CALLDATALOAD(0)))
                + Op.MSTORE(0, Op.CALLDATALOAD(32))
                + Op.SSTORE(1, Op.CALL(address=Op.ADDRESS, args_size=32))
                + Op.STOP
            ),
            if_false=(
                Op.SSTORE(2, Op.SETCODEFROM(Op.CALLDATALOAD(0))) + Op.STOP
            ),
        ),
        storage={0: SENTINEL, 1: SENTINEL, 2: SENTINEL},
    )
    driver = pre.deploy_contract(
        Op.MSTORE(0, template_x)
        + Op.MSTORE(32, template_y)
        + Op.SSTORE(0, Op.CALL(address=adopter, args_size=64))
        + Op.STOP,
        storage={0: SENTINEL},
    )
    tx = Transaction(sender=pre.fund_eoa(), to=driver)
    state_test(
        pre=pre,
        post={
            driver: Account(storage={0: 1}),
            adopter: Account(code=SSTORE_MARKER_B, storage={0: 1, 1: 1, 2: 1}),
        },
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                adopter: BalAccountExpectation(
                    code_changes=adoption(1, SSTORE_MARKER_B)
                ),
            }
        ),
    )


@pytest.mark.parametrize("source", ["twin", "self"])
def test_same_hash_source(
    state_test: StateTestFiller,
    pre: Alloc,
    source: str,
) -> None:
    """Verify adopting the current code hash succeeds as a no-op."""
    shell = pre.deploy_contract(
        ADOPT_FROM_CALLDATA, storage={RESULT_SLOT: SENTINEL}
    )
    shell_twin = pre.deploy_contract(ADOPT_FROM_CALLDATA)
    if source == "twin":
        source_address = shell_twin
    elif source == "self":
        source_address = shell
    else:
        raise ValueError(f"Unknown source: {source}")
    tx = Transaction(
        sender=pre.fund_eoa(), to=shell, data=word(source_address)
    )
    post = {shell: Account(code=ADOPT_FROM_CALLDATA, storage={RESULT_SLOT: 1})}
    state_test(
        pre=pre,
        post=post,
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                shell: BalAccountExpectation(code_changes=[]),
            }
        ),
    )


def test_pending_hash_not_adopted_from_source(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Verify a pending code hash on `source` is not visible to another
    `SETCODEFROM` in the same tx: `second_adopter` reads `first_adopter`'s
    pre-adoption code hash.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    first_adopter = pre.deploy_contract(SSTORE_MARKER_C_THEN_ADOPT)
    second_adopter = pre.deploy_contract(
        ADOPT_FROM_CALLDATA, storage={RESULT_SLOT: SENTINEL}
    )
    driver = pre.deploy_contract(
        Op.POP(call_with(first_adopter, template))
        + Op.POP(call_with(second_adopter, first_adopter))
        + Op.STOP
    )
    tx = Transaction(sender=pre.fund_eoa(), to=driver)
    post = {
        first_adopter: Account(
            code=SSTORE_MARKER_A,
            storage={MARKER_SLOT: MARKER_C, RESULT_SLOT: 1},
        ),
        second_adopter: Account(
            code=SSTORE_MARKER_C_THEN_ADOPT, storage={RESULT_SLOT: 1}
        ),
    }
    state_test(
        pre=pre,
        post=post,
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                first_adopter: BalAccountExpectation(
                    code_changes=adoption(1, SSTORE_MARKER_A)
                ),
                second_adopter: BalAccountExpectation(
                    code_changes=adoption(1, SSTORE_MARKER_C_THEN_ADOPT)
                ),
            }
        ),
    )


def test_transitive_adopt_across_txs(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """Verify a source that adopted in an earlier tx hands over its hash."""
    template = pre.deploy_contract(SSTORE_MARKER_A)
    first_adopter = pre.deploy_contract(ADOPT_FROM_CALLDATA)
    second_adopter = pre.deploy_contract(
        ADOPT_FROM_CALLDATA, storage={RESULT_SLOT: SENTINEL}
    )
    sender = pre.fund_eoa()
    block = Block(
        txs=[
            Transaction(sender=sender, to=first_adopter, data=word(template)),
            Transaction(
                sender=sender, to=second_adopter, data=word(first_adopter)
            ),
        ],
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                first_adopter: BalAccountExpectation(
                    code_changes=adoption(1, SSTORE_MARKER_A)
                ),
                second_adopter: BalAccountExpectation(
                    code_changes=adoption(2, SSTORE_MARKER_A)
                ),
            }
        ),
    )
    post = {
        first_adopter: Account(code=SSTORE_MARKER_A, storage={RESULT_SLOT: 1}),
        second_adopter: Account(
            code=SSTORE_MARKER_A, storage={RESULT_SLOT: 1}
        ),
    }
    blockchain_test(pre=pre, blocks=[block], post=post)


def test_source_created_earlier_in_block(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Verify a source deployed earlier in the block is valid, and that its
    bytecode outlives its own replacement.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    shell = pre.deploy_contract(
        ADOPT_FROM_CALLDATA, storage={RESULT_SLOT: SENTINEL}
    )
    sender = pre.fund_eoa()
    source = compute_create_address(address=sender, nonce=0)
    block_1 = Block(
        txs=[
            Transaction(
                sender=sender,
                to=None,
                data=Initcode(deploy_code=SSTORE_MARKER_C_THEN_ADOPT),
            ),
            Transaction(sender=sender, to=shell, data=word(source)),
            Transaction(sender=sender, to=source, data=word(template)),
        ],
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                source: BalAccountExpectation(
                    code_changes=[
                        BalCodeChange(
                            block_access_index=1,
                            new_code=SSTORE_MARKER_C_THEN_ADOPT,
                        )
                    ]
                    + adoption(3, SSTORE_MARKER_A)
                ),
                shell: BalAccountExpectation(
                    code_changes=adoption(2, SSTORE_MARKER_C_THEN_ADOPT)
                ),
            }
        ),
    )
    block_2 = Block(
        txs=[
            Transaction(sender=sender, to=shell),
            Transaction(sender=sender, to=source),
        ]
    )
    post = {
        shell: Account(
            code=SSTORE_MARKER_C_THEN_ADOPT,
            storage={RESULT_SLOT: 0, MARKER_SLOT: MARKER_C},
        ),
        source: Account(
            code=SSTORE_MARKER_A,
            storage={RESULT_SLOT: 1, MARKER_SLOT: MARKER_A},
        ),
    }
    blockchain_test(pre=pre, blocks=[block_1, block_2], post=post)


def test_adoptions_across_txs(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """Verify each tx's adoption is recorded at its own BAL index."""
    shell = pre.deploy_contract(
        ADOPT_FROM_CALLDATA, storage={RESULT_SLOT: SENTINEL}
    )
    shell_twin = pre.deploy_contract(ADOPT_FROM_CALLDATA)
    sender = pre.fund_eoa()
    source = pre.deploy_contract(SSTORE_MARKER_C_THEN_ADOPT)
    block = Block(
        txs=[
            Transaction(sender=sender, to=shell, data=word(source)),
            Transaction(sender=sender, to=shell, data=word(shell_twin)),
        ],
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                shell: BalAccountExpectation(
                    code_changes=adoption(1, SSTORE_MARKER_C_THEN_ADOPT)
                    + adoption(2, ADOPT_FROM_CALLDATA)
                ),
                shell_twin: BalAccountExpectation.empty(),
            }
        ),
    )
    post = {
        shell: Account(
            code=ADOPT_FROM_CALLDATA,
            storage={RESULT_SLOT: 1, MARKER_SLOT: MARKER_C},
        ),
    }
    blockchain_test(pre=pre, blocks=[block], post=post)


@pytest.mark.with_all_create_opcodes
def test_adopt_into_account_created_same_tx(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Op,
) -> None:
    """Verify an account created earlier in the tx can adopt code."""
    template = pre.deploy_contract(SSTORE_MARKER_A)
    initcode = Initcode(deploy_code=ADOPT_FROM_CALLDATA)
    factory = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.MSTORE(32, create_opcode(offset=0, size=Op.CALLDATASIZE))
        + Op.POP(call_with(Op.MLOAD(32), template))
        + Op.STOP
    )
    created = compute_create_address(
        address=factory, nonce=1, initcode=initcode, opcode=create_opcode
    )
    tx = Transaction(sender=pre.fund_eoa(), to=factory, data=initcode)
    post = {
        created: Account(
            code=SSTORE_MARKER_A, nonce=1, storage={RESULT_SLOT: 1}
        ),
    }
    state_test(
        pre=pre,
        post=post,
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                created: BalAccountExpectation(
                    nonce_changes=[
                        BalNonceChange(block_access_index=1, post_nonce=1)
                    ],
                    code_changes=adoption(1, SSTORE_MARKER_A),
                ),
                template: BalAccountExpectation.empty(),
            }
        ),
    )


def test_adopted_account_as_delegation_target(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Verify a delegation to an adopter keeps running its pre-adoption code
    during the adopting tx and resolves to the adopted code in the next tx.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    shell = pre.deploy_contract(
        Op.SSTORE(1, 1) + ADOPT_FROM_CALLDATA, storage={RESULT_SLOT: SENTINEL}
    )
    delegating_eoa = pre.fund_eoa(delegation=shell)
    driver = pre.deploy_contract(
        Op.POP(call_with(shell, template))
        + Op.SSTORE(0, call_with(delegating_eoa))
        + Op.STOP,
        storage={0: SENTINEL},
    )
    sender = pre.fund_eoa()
    tx1 = Transaction(sender=sender, to=driver, nonce=0)
    tx2 = Transaction(sender=sender, to=delegating_eoa, nonce=1)
    post = {
        driver: Account(storage={0: 1}),
        shell: Account(code=SSTORE_MARKER_A, storage={RESULT_SLOT: 1, 1: 1}),
        delegating_eoa: Account(
            storage={RESULT_SLOT: 0, 1: 1, MARKER_SLOT: MARKER_A}
        ),
    }
    blockchain_test(pre=pre, blocks=[Block(txs=[tx1, tx2])], post=post)


def test_selfdestructed_source_stays_valid(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """Verify a source that self-destructed earlier in the tx stays valid."""
    shell = pre.deploy_contract(
        ADOPT_FROM_CALLDATA, storage={RESULT_SLOT: SENTINEL}
    )
    # Not created in this tx: post-Cancun its code stays.
    source_code = Op.SELFDESTRUCT(Op.ORIGIN)
    source = pre.deploy_contract(source_code)
    driver = pre.deploy_contract(
        Op.POP(call_with(source)) + Op.POP(call_with(shell, source)) + Op.STOP
    )
    tx = Transaction(sender=pre.fund_eoa(), to=driver)
    post = {
        shell: Account(code=source_code, storage={RESULT_SLOT: 1}),
        source: Account(code=source_code),
    }
    state_test(pre=pre, post=post, tx=tx)


@pytest.mark.with_all_system_contracts
def test_system_contract_source(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    system_contract: int,
) -> None:
    """Verify a system contract is a valid source (takes effect post-tx)."""
    source = Address(system_contract)
    adopter = pre.deploy_contract(
        Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(source))
        + Op.SSTORE(
            1, Op.EQ(Op.EXTCODEHASH(Op.ADDRESS), Op.EXTCODEHASH(source))
        )
        + Op.STOP,
        storage={RESULT_SLOT: SENTINEL},
    )
    checker = pre.deploy_contract(
        Op.SSTORE(0, Op.EQ(Op.EXTCODEHASH(adopter), Op.EXTCODEHASH(source)))
        + Op.STOP
    )
    sender = pre.fund_eoa()
    tx1 = Transaction(sender=sender, to=adopter, nonce=0)
    tx2 = Transaction(sender=sender, to=checker, nonce=1)
    post = {
        adopter: Account(storage={RESULT_SLOT: 1, 1: 0}),
        checker: Account(storage={0: 1}),
    }
    blockchain_test(pre=pre, blocks=[Block(txs=[tx1, tx2])], post=post)


@pytest.mark.parametrize(
    "source_kind",
    [
        "nonexistent",
        "eoa_with_balance",
        pytest.param("eoa_nonce_only", marks=pytest.mark.pre_alloc_mutable),
        "delegated_eoa",
        pytest.param(
            "ef_prefixed_non_designator", marks=pytest.mark.pre_alloc_mutable
        ),
        pytest.param("mainnet_ef", marks=pytest.mark.pre_alloc_mutable),
        pytest.param(
            "mainnet_ef_f09f918bf09f9fa9", marks=pytest.mark.pre_alloc_mutable
        ),
    ],
)
def test_invalid_source(
    state_test: StateTestFiller,
    pre: Alloc,
    source_kind: str,
) -> None:
    """Verify an invalid source pushes 0 and leaves the adopter unchanged."""
    template = pre.deploy_contract(SSTORE_MARKER_A)
    shell = pre.deploy_contract(
        ADOPT_FROM_CALLDATA, storage={RESULT_SLOT: SENTINEL}
    )
    bal: dict[Address, BalAccountExpectation | None] = {}
    if source_kind == "nonexistent":
        source = pre.nonexistent_account()
    elif source_kind == "eoa_with_balance":
        source = pre.fund_eoa()
    elif source_kind == "eoa_nonce_only":
        source = pre.fund_eoa(amount=0, nonce=1)
    elif source_kind == "delegated_eoa":
        source = pre.fund_eoa(delegation=template)
        bal[template] = None  # the delegation target is never accessed
    elif source_kind == "ef_prefixed_non_designator":
        source = pre.deploy_contract(Bytes("0xef00") + bytes(40))
    elif source_kind == "mainnet_ef":
        # Code of 0xca7bf67ab492b49806e24b6e2e4ec105183caa01 and
        # 0x897da0f23ccc5e939ec7a53032c5e80fd1a947ec, deployed before
        # EIP-3541.
        source = pre.deploy_contract(Bytes("0xef"))
    elif source_kind == "mainnet_ef_f09f918bf09f9fa9":
        # Code of 0x6e51d4d9be52b623a3d3a2fa8d3c5e3e01175cd0, deployed
        # before EIP-3541.
        source = pre.deploy_contract(Bytes("0xeff09f918bf09f9fa9"))
    else:
        raise ValueError(f"Unknown source_kind: {source_kind}")
    bal[source] = BalAccountExpectation.empty()
    tx = Transaction(sender=pre.fund_eoa(), to=shell, data=word(source))
    state_test(
        pre=pre,
        post={
            shell: Account(code=ADOPT_FROM_CALLDATA, storage={RESULT_SLOT: 0})
        },
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations=bal
        ),
    )


@pytest.mark.parametrize("creation", ["committed", "reverted", "failed"])
def test_source_created_same_tx(
    state_test: StateTestFiller,
    pre: Alloc,
    creation: str,
) -> None:
    """
    Verify a source created earlier in the same tx is invalid, as is the
    address of a creation whose frame reverted or whose deployment failed.
    """
    shell = pre.deploy_contract(
        ADOPT_FROM_CALLDATA, storage={RESULT_SLOT: SENTINEL}
    )
    adopt = Op.POP(Op.CALL(address=shell, args_offset=32, args_size=32))
    post: dict[Address, Account | None] = {
        shell: Account(code=ADOPT_FROM_CALLDATA, storage={RESULT_SLOT: 0}),
    }
    initcode = Initcode(deploy_code=SSTORE_MARKER_A)
    if creation == "committed":
        driver = pre.deploy_contract(
            Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
            + Op.MSTORE(32, Op.CREATE(0, 0, Op.CALLDATASIZE))
            + adopt
            + Op.STOP
        )
        source = compute_create_address(address=driver, nonce=1)
        post[source] = Account(code=SSTORE_MARKER_A)
    elif creation == "reverted":
        # The creator reverts with the new address as its revert data.
        creator = pre.deploy_contract(
            Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
            + Op.MSTORE(0, Op.CREATE(0, 0, Op.CALLDATASIZE))
            + Op.REVERT(0, 32)
        )
        driver = pre.deploy_contract(
            Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
            + Op.POP(
                Op.CALL(
                    address=creator,
                    args_size=Op.CALLDATASIZE,
                    ret_offset=32,
                    ret_size=32,
                )
            )
            + Op.SSTORE(0, Op.MLOAD(32))
            + adopt
            + Op.STOP
        )
        source = compute_create_address(address=creator, nonce=1)
        post[source] = Account.NONEXISTENT
        post[driver] = Account(storage={0: source})
    elif creation == "failed":
        # EIP-3541 rejects the deposit, so CREATE returns 0.
        initcode = Initcode(deploy_code=Bytes("0xef"))
        creator = pre.deploy_contract(
            Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
            + Op.MSTORE(0, Op.CREATE(0, 0, Op.CALLDATASIZE))
            + Op.RETURN(0, 32)
        )
        source = compute_create_address(address=creator, nonce=1)
        driver = pre.deploy_contract(
            Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
            + Op.POP(
                Op.CALL(
                    address=creator,
                    args_size=Op.CALLDATASIZE,
                    ret_offset=32,
                    ret_size=32,
                )
            )
            + Op.SSTORE(0, Op.MLOAD(32))
            + Op.MSTORE(32, source)
            + adopt
            + Op.STOP,
            storage={0: SENTINEL},
        )
        post[source] = Account.NONEXISTENT
        post[driver] = Account(storage={0: 0})
    else:
        raise ValueError(f"Unknown creation: {creation}")
    tx = Transaction(sender=pre.fund_eoa(), to=driver, data=initcode)
    state_test(pre=pre, post=post, tx=tx)


@EIPChecklist.Opcode.Test.StackUnderflow()
def test_stack_underflow(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """Verify SETCODEFROM on an empty stack halts the frame."""
    callee_code = Op.SETCODEFROM + Op.STOP
    callee = pre.deploy_contract(callee_code)
    caller = pre.deploy_contract(
        Op.SSTORE(RESULT_SLOT, Op.CALL(address=callee)) + Op.STOP,
        storage={RESULT_SLOT: SENTINEL},
    )
    tx = Transaction(sender=pre.fund_eoa(), to=caller)
    post = {
        caller: Account(storage={RESULT_SLOT: 0}),
        callee: Account(code=callee_code),
    }
    state_test(pre=pre, post=post, tx=tx)


def test_revert_after_adopt(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Verify a revert discards a pending adoption while the frame continues to
    observe its pre-adoption code hash before reverting.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    adopter_code = Op.POP(Op.SETCODEFROM(template)) + REVERT_WITH_CODE_HASH
    adopter = pre.deploy_contract(adopter_code)
    driver = pre.deploy_contract(
        Op.SSTORE(RESULT_SLOT, call_with(adopter, ret_size=32))
        + Op.SSTORE(1, Op.MLOAD(0))
        + Op.STOP,
        storage={RESULT_SLOT: SENTINEL, 1: SENTINEL},
    )
    tx = Transaction(sender=pre.fund_eoa(), to=driver)
    post = {
        driver: Account(storage={RESULT_SLOT: 0, 1: adopter_code.keccak256()}),
        adopter: Account(code=adopter_code),
    }
    state_test(
        pre=pre,
        post=post,
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                adopter: BalAccountExpectation(code_changes=[]),
                template: BalAccountExpectation.empty(),
            }
        ),
    )


@pytest.mark.parametrize("ending", ["revert", "invalid", "out_of_gas"])
def test_parent_revert(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    ending: str,
) -> None:
    """
    Verify a parent frame's revert or exceptional halt discards its
    callee's adoption.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    shell = pre.deploy_contract(
        ADOPT_FROM_CALLDATA, storage={RESULT_SLOT: SENTINEL}
    )
    adopt = Op.POP(call_with(shell, template))
    if ending == "revert":
        parent_code = (
            adopt + Op.MSTORE(0, Op.EXTCODEHASH(shell)) + Op.REVERT(0, 32)
        )
        returned = ADOPT_FROM_CALLDATA.keccak256()
    elif ending == "invalid":
        parent_code = adopt + Op.INVALID
        returned = Hash(0)
    elif ending == "out_of_gas":
        # `call_with` has already expanded the memory to one word.
        parent_code = adopt + GasConsumer.out_of_gas(
            fork, previous_memory_size=32
        )
        returned = Hash(0)
    else:
        raise ValueError(f"Unknown ending: {ending}")
    parent = pre.deploy_contract(parent_code)
    wrapper = pre.deploy_contract(
        Op.SSTORE(RESULT_SLOT, call_with(parent, ret_size=32))
        + Op.SSTORE(1, Op.MLOAD(0))
        + Op.POP(call_with(shell))
        + Op.STOP,
        storage={RESULT_SLOT: SENTINEL, 1: SENTINEL},
    )
    tx = Transaction(sender=pre.fund_eoa(), to=wrapper)
    post = {
        wrapper: Account(storage={RESULT_SLOT: 0, 1: returned}),
        # The post-revert call ran the original code.
        shell: Account(code=ADOPT_FROM_CALLDATA, storage={RESULT_SLOT: 0}),
    }
    state_test(pre=pre, post=post, tx=tx)


def test_inner_adoption_reverts_outer_kept(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """Verify reverted inner adoption keeps the outer pending one."""
    template = pre.deploy_contract(SSTORE_MARKER_A)
    template_b = pre.deploy_contract(SSTORE_MARKER_B)
    adopter_code = Conditional(
        condition=Op.CALLDATASIZE,
        if_true=Op.POP(Op.SETCODEFROM(template_b)) + REVERT_WITH_CODE_HASH,
        if_false=(
            Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(template))
            + Op.SSTORE(1, call_with(Op.ADDRESS, template_b, ret_size=32))
            + Op.SSTORE(2, Op.MLOAD(0))
            + Op.STOP
        ),
    )
    adopter = pre.deploy_contract(
        adopter_code,
        storage={1: SENTINEL, 2: SENTINEL},
    )
    tx = Transaction(sender=pre.fund_eoa(), to=adopter)
    post = {
        adopter: Account(
            code=SSTORE_MARKER_A,
            storage={
                RESULT_SLOT: 1,
                1: 0,
                2: adopter_code.keccak256(),
            },
        ),
    }
    state_test(pre=pre, post=post, tx=tx)


def test_revert_restores_same_tx_delegation(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Verify a reverted adoption discards the pending code hash and keeps the
    delegation set in the same tx (including its two-element BAL entry).
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    impl = pre.deploy_contract(
        Op.POP(Op.SETCODEFROM(template)) + REVERT_WITH_CODE_HASH
    )
    eoa = pre.fund_eoa(amount=0)
    driver = pre.deploy_contract(
        Op.SSTORE(RESULT_SLOT, call_with(eoa, ret_size=32))
        + Op.SSTORE(1, Op.MLOAD(0))
        + Op.STOP,
        storage={RESULT_SLOT: SENTINEL, 1: SENTINEL},
    )
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=driver,
        authorization_list=[
            AuthorizationTuple(address=impl, nonce=0, signer=eoa)
        ],
    )
    designator = Spec7702.delegation_designation(impl)
    post = {
        eoa: Account(code=designator, nonce=1),
        driver: Account(storage={RESULT_SLOT: 0, 1: designator.keccak256()}),
    }
    state_test(
        pre=pre,
        post=post,
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                # The end-of-tx code was set by the authorization.
                eoa: BalAccountExpectation(
                    code_changes=[
                        BalCodeChange(
                            block_access_index=1, new_code=designator
                        )
                    ]
                ),
            }
        ),
    )


def test_created_adopter_selfdestructed(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Verify an adopter created in the same tx that runs adopted `SELFDESTRUCT`
    code (adopting during initcode so the code is installed when creation
    completes) is deleted under EIP-6780, and never under EIP-4758, which
    only sweeps the balance.
    """
    source_code = Op.SELFDESTRUCT(Op.ORIGIN)
    source = pre.deploy_contract(source_code)
    initcode = Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(source)) + Op.STOP
    factory = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.MSTORE(32, Op.CREATE2(0, 0, Op.CALLDATASIZE, 0))
        + Op.POP(call_with(Op.MLOAD(32)))
        + Op.STOP
    )
    adopter = compute_create_address(
        address=factory, salt=0, initcode=initcode, opcode=Op.CREATE2
    )
    tx = Transaction(sender=pre.fund_eoa(), to=factory, data=initcode)
    post: dict[Address, Account | None]
    if fork.is_eip_enabled(4758):
        post = {
            adopter: Account(
                code=source_code, nonce=1, storage={RESULT_SLOT: 1}
            ),
        }
        adopter_bal = BalAccountExpectation(
            nonce_changes=[BalNonceChange(block_access_index=1, post_nonce=1)],
            code_changes=adoption(1, source_code),
        )
    else:
        post = {adopter: Account.NONEXISTENT}
        # EIP-7928: a deleted account keeps no nonce or code changes,
        # and its written slots become reads.
        adopter_bal = BalAccountExpectation(
            nonce_changes=[],
            code_changes=[],
            storage_changes=[],
            storage_reads=[RESULT_SLOT],
            balance_changes=[],
        )
    state_test(
        pre=pre,
        post=post,
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={adopter: adopter_bal}
        ),
    )


def test_preexisting_adopter_selfdestructed(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Verify a pre-existing adopter that adopts `SELFDESTRUCT` in tx 1 and runs
    it in tx 2 sweeps its balance without deleting the account.
    """
    source_code = Op.SELFDESTRUCT(Op.ORIGIN)
    source = pre.deploy_contract(source_code)
    sender = pre.fund_eoa()
    adopter = pre.deploy_contract(
        ADOPT_FROM_CALLDATA, storage={RESULT_SLOT: SENTINEL}, balance=1
    )
    txs = [
        Transaction(sender=sender, to=adopter, data=word(source), nonce=0),
        Transaction(sender=sender, to=adopter, nonce=1),
    ]
    post = {
        adopter: Account(
            code=source_code, storage={RESULT_SLOT: 1}, balance=0
        ),
    }
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=txs,
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        adopter: BalAccountExpectation(
                            code_changes=adoption(1, source_code)
                        )
                    }
                ),
            )
        ],
        post=post,
    )
