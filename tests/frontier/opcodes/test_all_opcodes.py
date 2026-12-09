"""
Call every possible opcode and test that the subcall is successful if the
opcode is supported by the fork and fails otherwise.
"""

from typing import Dict, Generator, Iterator

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    Bytecode,
    Environment,
    Fork,
    Op,
    Opcode,
    ParameterSet,
    StateTestFiller,
    Transaction,
    gas_test,
)

REFERENCE_SPEC_GIT_PATH = "N/A"
REFERENCE_SPEC_VERSION = "N/A"


def prepare_stack(opcode: Opcode) -> Bytecode:
    """Prepare valid stack for opcode."""
    if opcode == Op.CREATE:
        return (
            Op.MSTORE(0, 0x6001600155)
            + Op.PUSH1(5)
            + Op.PUSH1(27)
            + Op.PUSH1(5)
        )
    if opcode == Op.CREATE2:
        return (
            Op.MSTORE(0, 0x6001600155)
            + Op.PUSH1(1)
            + Op.PUSH1(5)
            + Op.PUSH1(27)
            + Op.PUSH1(5)
        )
    if opcode == Op.JUMPI:
        return Op.PUSH1(1) + Op.PUSH1(5)
    if opcode == Op.JUMP:
        return Op.PUSH1(3)
    if opcode == Op.CALLSUB:
        # EIP-7979: call the CALLDEST placed right after the CALLSUB.
        return Op.PUSH1(3)
    if opcode == Op.RETURNSUB:
        # EIP-7979: jump over the RETURNSUB to the suffix, which calls the
        # CALLDEST just before it; the RETURNSUB then returns to the STOP.
        return Op.PUSH1(5) + Op.JUMP + Op.CALLDEST
    if opcode == Op.RETURNDATACOPY:
        return Op.PUSH1(0) * 3
    return Op.PUSH1(0x01) * 32


def prepare_suffix(opcode: Opcode) -> Bytecode:
    """Prepare after opcode instructions."""
    if opcode == Op.JUMPI or opcode == Op.JUMP:
        return Op.JUMPDEST
    if opcode == Op.CALLSUB:
        return Op.CALLDEST
    if opcode == Op.RETURNSUB:
        return Op.JUMPDEST + Op.PUSH1(3) + Op.CALLSUB + Op.STOP
    return Op.STOP


# EIP-8141's instructions are valid opcodes from Bogota, but outside a
# frame transaction they exceptionally halt.
FRAME_TRANSACTION_OPCODES = [
    Op.APPROVE,
    Op.TXPARAM,
    Op.FRAMEDATALOAD,
    Op.FRAMEDATACOPY,
    Op.FRAMEPARAM,
    Op.HASCLAIM,
]


@pytest.mark.ported_from(
    [
        "https://github.com/ethereum/tests/blob/v13.3/src/GeneralStateTestsFiller/stBadOpcode/badOpcodesFiller.json",
        "https://github.com/ethereum/tests/blob/v13.3/src/GeneralStateTestsFiller/stBugs/evmBytecodeFiller.json",
    ],
    pr=["https://github.com/ethereum/execution-spec-tests/pull/748"],
)
@pytest.mark.valid_from("Frontier")
@pytest.mark.eels_base_coverage
# The valid-opcode oracle depends on the transaction type: the frame
# transaction opcodes exceptionally halt under a legacy transaction but
# execute inside a frame transaction.
@pytest.mark.frame_tx_incompatible
def test_all_opcodes(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Test each possible opcode on the fork with a single contract that calls
    each opcode in succession. Check that each subcall passes if the opcode is
    supported and fails otherwise.
    """
    code_worked = 1000

    code_contract: Dict[Opcode, Address] = {}
    valid_opcodes = set(fork.valid_opcodes())
    all_opcodes = set(Opcode(i) for i in range(0xFF + 1))
    for opcode in sorted(valid_opcodes | all_opcodes):
        test_opcode: Opcode | Bytecode = opcode
        if opcode.has_data_portion():
            if opcode in [Op.SWAPN, Op.DUPN]:
                test_opcode = opcode[17]
            elif opcode == Op.EXCHANGE:
                test_opcode = opcode[1, 2]
            else:
                test_opcode = opcode[0]
        code_contract[opcode] = pre.deploy_contract(
            balance=10,
            code=prepare_stack(opcode) + test_opcode + prepare_suffix(opcode),
            storage={},
        )

    # EVM code to make the call and store the result
    contract_address = pre.deploy_contract(
        code=sum(
            Op.SSTORE(
                Op.PUSH1(opcode.int()),
                # Limit gas to limit the gas consumed by the exceptional aborts
                # in each subcall that uses an undefined opcode.
                Op.CALL(35_000, opcode_address, 0, 0, 0, 0, 0),
            )
            for opcode, opcode_address in code_contract.items()
        )
        + Op.SSTORE(code_worked, 1)
        + Op.STOP,
    )

    post = {
        contract_address: Account(
            storage={
                **{
                    opcode.int(): (
                        0
                        if opcode == Op.REVERT
                        or opcode in FRAME_TRANSACTION_OPCODES
                        else 1
                    )
                    for opcode in fork.valid_opcodes()
                },
                code_worked: 1,
            }
        ),
    }

    tx = Transaction(
        sender=pre.fund_eoa(),
        to=contract_address,
    )

    state_test(pre=pre, post=post, tx=tx)


@pytest.mark.valid_from("Cancun")
def test_cover_revert(state_test: StateTestFiller, pre: Alloc) -> None:
    """Cover state revert from original tests for the coverage script."""
    tx = Transaction(
        sender=pre.fund_eoa(),
        data=Op.SSTORE(1, 1) + Op.REVERT(0, 0),
        to=None,
        value=0,
        protected=False,
    )

    state_test(env=Environment(), pre=pre, post={}, tx=tx)


def fork_opcodes_increasing_stack(
    fork: Fork,
) -> Iterator[Op]:
    """
    Yields opcodes which are valid for `fork` and increase the operand stack.
    """
    for opcode in fork.valid_opcodes():
        if opcode.pushed_stack_items > opcode.popped_stack_items:
            yield opcode


@pytest.mark.parametrize_by_fork("opcode", fork_opcodes_increasing_stack)
@pytest.mark.parametrize("fails", [True, False])
@pytest.mark.eels_base_coverage
def test_stack_overflow(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    opcode: Op,
    fails: bool,
    env: Environment,
) -> None:
    """Test that opcodes which leave new items on the stack can overflow."""
    pre_stack_items = fork.max_stack_height()
    if not fails:
        pre_stack_items -= (
            opcode.pushed_stack_items - opcode.popped_stack_items
        )
    slot_code_worked = 1
    value_code_failed = 0xDEADBEEF
    value_code_worked = 1

    push_opcode = Op.PUSH0 if Op.PUSH0 in fork.valid_opcodes() else Op.PUSH1(0)

    contract = pre.deploy_contract(
        code=Op.SSTORE(slot_code_worked, value_code_worked)
        + push_opcode * pre_stack_items
        + opcode
        + Op.STOP,
        storage={slot_code_worked: value_code_failed},
    )

    tx = Transaction(
        to=contract,
        sender=pre.fund_eoa(),
    )
    expected_storage = {
        slot_code_worked: value_code_failed if fails else value_code_worked
    }

    state_test(
        env=env,
        pre=pre,
        tx=tx,
        post={contract: Account(storage=expected_storage)},
    )


def fork_opcodes_with_non_increasing_stack(
    fork: Fork,
) -> Iterator[Op]:
    """
    Yields opcodes which are valid for `fork` and decrease or leave static the
    operand stack.
    """
    for opcode in fork.valid_opcodes():
        if opcode.pushed_stack_items <= opcode.popped_stack_items:
            if opcode not in [
                # Incompatible with this test:
                Op.REVERT,  # Reverts the storage required
                Op.JUMP,  # Tries to jump to non-jumpdest
                Op.CALLSUB,  # Tries to call a non-calldest (EIP-7979)
                Op.RETURNSUB,  # Empty return stack (EIP-7979)
                Op.BLOCKHASH,  # Incompatible with state_test
                Op.SELFDESTRUCT,  # selfdestructs the contract in old forks
                *FRAME_TRANSACTION_OPCODES,  # Halt under a legacy transaction
            ]:
                yield opcode


@pytest.mark.parametrize_by_fork(
    "opcode", fork_opcodes_with_non_increasing_stack
)
def test_max_stack(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    opcode: Op,
    env: Environment,
) -> None:
    """
    Test that opcodes that don't push more items than they pop from the
    stack can operate when the stack is full.
    """
    pre_stack_items = fork.max_stack_height()
    slot_code_worked = 1
    value_code_failed = 0xDEADBEEF
    value_code_worked = 1

    push_opcode = Op.PUSH0 if Op.PUSH0 in fork.valid_opcodes() else Op.PUSH1(0)

    contract = pre.deploy_contract(
        code=Op.SSTORE(slot_code_worked, value_code_worked)
        + push_opcode * pre_stack_items
        + opcode
        + Op.STOP,
        storage={slot_code_worked: value_code_failed},
    )
    tx = Transaction(
        to=contract,
        sender=pre.fund_eoa(),
    )
    expected_storage = {slot_code_worked: value_code_worked}

    state_test(
        env=env,
        pre=pre,
        tx=tx,
        post={contract: Account(storage=expected_storage)},
    )


def prepare_stack_constant_gas_oog(opcode: Opcode) -> Bytecode:
    """Prepare valid stack for opcode."""
    if opcode == Op.JUMPI:
        return Op.PUSH1(1) + Op.PUSH1(3) + Op.PC + Op.ADD
    if opcode == Op.JUMP or opcode == Op.CALLSUB:
        return Op.PUSH1(3) + Op.PC + Op.ADD
    if opcode == Op.BLOCKHASH:
        return Op.PUSH1(0x01)
    return Op.PUSH1(0x00) * opcode.min_stack_height


def constant_gas_opcodes(fork: Fork) -> Generator[ParameterSet, None, None]:
    """
    Return the list of opcodes that are constant gas and their warm gas cost
    per fork.
    """
    valid_opcodes = set(fork.valid_opcodes())
    for opcode in sorted(valid_opcodes):
        # SSTORE - untestable due to 2300 gas stipend rule
        if opcode == Op.SSTORE:
            continue
        # EIP-8037: CREATE/CREATE2 have a state gas component charged from
        # the state reservoir that cannot be measured via the GAS opcode
        # delta used by gas_test. Excluded to keep the test meaningful.
        if fork.is_eip_enabled(8037) and opcode in (Op.CREATE, Op.CREATE2):
            continue
        # The frame transaction opcodes halt under a legacy transaction.
        if opcode in FRAME_TRANSACTION_OPCODES:
            continue
        # EIP-7979: RETURNSUB needs a CALLSUB in the same frame, which this
        # harness cannot arrange; its cost is measured in
        # tests/bogota/eip7979_callsub/test_gas.py.
        if opcode == Op.RETURNSUB:
            continue
        yield pytest.param(
            opcode,
            id=f"{opcode}",
        )


@pytest.mark.ported_from(
    [
        "state_tests/stEIP150singleCodeGasPrices/gasCostFiller.yml",
        "state_tests/stEIP150singleCodeGasPrices/gasCostBerlinFiller.yml",
    ],
)
@pytest.mark.valid_from("Berlin")
@pytest.mark.parametrize_by_fork("opcode", constant_gas_opcodes)
@pytest.mark.eels_base_coverage
def test_constant_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    opcode: Opcode,
    fork: Fork,
) -> None:
    """Test that constant gas opcodes work as expected."""
    # Using Op.GAS as salt to guarantee no address collision on CREATE2.
    create2_salt = Op.GAS if opcode == Op.CREATE2 else Bytecode()
    if opcode.has_data_portion():
        if opcode in [Op.SWAPN, Op.DUPN]:
            opcode = opcode[17]
        else:
            opcode = opcode[0]
    setup_code = (
        Op.MLOAD(0)
        + Op.POP
        + prepare_stack_constant_gas_oog(opcode)
        + create2_salt
    )
    warm_opcode_metadata = {}
    if "address_warm" in opcode.metadata:
        warm_opcode_metadata["address_warm"] = True
    if "key_warm" in opcode.metadata:
        warm_opcode_metadata["key_warm"] = True
    if warm_opcode_metadata:
        warm_opcode = opcode(**warm_opcode_metadata)
    else:
        warm_opcode = opcode
    gas_test(
        fork=fork,
        state_test=state_test,
        pre=pre,
        setup_code=setup_code,
        subject_code=opcode,
        subject_code_warm=warm_opcode,
        tear_down_code=prepare_suffix(opcode),
        out_of_gas_testing=opcode.gas_cost(fork) > 0,
    )
