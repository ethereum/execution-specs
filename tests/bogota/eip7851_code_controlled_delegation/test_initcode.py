"""
Tests of `SETSELFDELEGATE` in initcode, which creates an account that
starts as an ECDSA-disabled delegation, of
[EIP-7851: Code-Controlled EOA Delegation](https://eips.ethereum.org/EIPS/eip-7851).
"""

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    BalAccountExpectation,
    BalCodeChange,
    BlockAccessListExpectation,
    Bytecode,
    Bytes,
    Conditional,
    DelegationDesignation,
    Fork,
    Frame,
    Op,
    StateTestFiller,
    Storage,
    Transaction,
    TransactionReceipt,
    compute_create_address,
)

from .spec import ref_spec_7851

REFERENCE_SPEC_GIT_PATH = ref_spec_7851.git_path
REFERENCE_SPEC_VERSION = ref_spec_7851.version

pytestmark = pytest.mark.valid_from("EIP7851")

LIBRARY = Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))
"""
Code that runs the instruction with the first word of its calldata, for
the account in whose context it runs.
"""

RECORDS_ITS_RUN = Op.SSTORE(2, 1)
"""Delegate code that sets slot 2 of the account it runs for."""

REGULAR_CODE = Op.STOP
"""Code that an initcode returns for a creation to deposit."""

RETURNS_REGULAR_CODE = Op.MSTORE8(0, 0) + Op.RETURN(0, 1)
"""Initcode ending that returns `REGULAR_CODE`."""

CREATION_GAS = 3_000_000
"""Gas that `creating_caller` gives the factory."""


def disabled(delegate: Address) -> Bytes:
    """Return the ECDSA-disabled delegation indicator of `delegate`."""
    return DelegationDesignation.ECDSA_DISABLED.designate(delegate)


def in_memory(code: Bytecode) -> Bytecode:
    """Return code that writes `code`, of at most 32 bytes, at memory 0."""
    assert len(code) <= 32
    return Op.MSTORE(0, int.from_bytes(bytes(code).ljust(32, b"\0"), "big"))


def run_library(
    library: Address, delegate: Address, call_opcode: Op = Op.DELEGATECALL
) -> Bytecode:
    """
    Return an expression that calls `library` with `delegate` as the
    first word of the calldata and leaves the call's result on the stack.
    Not all the gas is given: a halt burns what the call was given.
    """
    return Op.MSTORE(0, delegate) + call_opcode(
        gas=100_000, address=library, args_size=32
    )


def creating_caller(
    pre: Alloc,
    create_opcode: Op,
    storage: Storage,
    *,
    created: Address,
    burns_its_gas: bool,
    value: int = 0,
) -> tuple[Address, Address]:
    """
    Deploy a factory that creates an account from its calldata with
    `create_opcode`, and a contract that calls it and stores the factory's
    success, the address `created`, which is zero for a creation that
    fails, and whether the creation burned the gas it was given, as an
    exceptional halt does and a revert does not. Return that contract
    and the factory.
    """
    factory = pre.deploy_contract(
        code=Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.MSTORE(
            0, create_opcode(value=value, offset=0, size=Op.CALLDATASIZE)
        )
        + Op.MSTORE(32, Op.GAS)
        + Op.RETURN(0, 64),
        balance=value,
    )
    caller = pre.deploy_contract(
        code=Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.SSTORE(
            storage.store_next(1, "factory returns"),
            Op.CALL(
                gas=CREATION_GAS,
                address=factory,
                args_size=Op.CALLDATASIZE,
                ret_offset=0,
                ret_size=64,
            ),
        )
        + Op.SSTORE(storage.store_next(created, "created"), Op.MLOAD(0))
        + Op.SSTORE(
            storage.store_next(int(burns_its_gas), "creation burned its gas"),
            Op.LT(Op.MLOAD(32), CREATION_GAS // 2),
        )
    )
    return caller, factory


def created_by(
    factory: Address, create_opcode: Op, initcode: Bytecode
) -> Address:
    """Return the address that `factory` creates first, from `initcode`."""
    return compute_create_address(
        address=factory, nonce=1, initcode=initcode, opcode=create_opcode
    )


@pytest.mark.with_all_create_opcodes
@pytest.mark.parametrize("funded", [False, True])
def test_initcode_creates_a_disabled_account(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Op,
    funded: bool,
) -> None:
    """
    Create an account that holds the ECDSA-disabled indicator as its code
    when its initcode runs the instruction, also at an address that
    already holds a balance. The instruction ends the initcode, whose
    storage writes are kept. The indicator is the account's code as soon
    as the creation completes: code reads return it, and a call runs the
    delegate.
    """
    delegate = pre.deploy_contract(code=RECORDS_ITS_RUN)
    initcode = Op.SSTORE(1, 1) + Op.SETSELFDELEGATE(delegate) + Op.SSTORE(1, 2)
    indicator = disabled(delegate)
    storage = Storage()
    factory_code = Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE) + Op.SSTORE(
        0, create_opcode(value=1, offset=0, size=Op.CALLDATASIZE)
    )
    storage.store_next(0, "created")
    factory_code += (
        Op.SSTORE(
            storage.store_next(len(indicator), "code size"),
            Op.EXTCODESIZE(Op.SLOAD(0)),
        )
        + Op.SSTORE(
            storage.store_next(indicator.keccak256(), "code hash"),
            Op.EXTCODEHASH(Op.SLOAD(0)),
        )
        + Op.EXTCODECOPY(Op.SLOAD(0), 0, 0, 32)
        + Op.SSTORE(
            storage.store_next(indicator.ljust(32, b"\0"), "code"),
            Op.MLOAD(0),
        )
        + Op.SSTORE(
            storage.store_next(1, "call succeeds"),
            Op.CALL(address=Op.SLOAD(0)),
        )
    )
    factory = pre.deploy_contract(code=factory_code, balance=1)
    created = compute_create_address(
        address=factory, nonce=1, initcode=initcode, opcode=create_opcode
    )
    storage[0] = created
    balance = 1
    if funded:
        pre.fund_address(created, 5)
        balance += 5
    state_test(
        pre=pre,
        tx=Transaction(sender=pre.fund_eoa(), to=factory, data=initcode),
        post={
            factory: Account(storage=storage),
            created: Account(
                nonce=1,
                balance=balance,
                code=indicator,
                storage={1: 1, 2: 1},
            ),
        },
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                created: BalAccountExpectation(
                    code_changes=[
                        BalCodeChange(block_access_index=1, new_code=indicator)
                    ]
                )
            }
        ),
    )


@pytest.mark.with_all_contract_creating_tx_types
def test_creation_transaction_creates_a_disabled_account(
    state_test: StateTestFiller,
    pre: Alloc,
    tx_type: int,
) -> None:
    """
    Create an account that holds the indicator when the initcode of a
    creation transaction runs the instruction: the creation deposits it,
    and the end of the top-level frame writes nothing more.
    """
    delegate = pre.deploy_contract(code=RECORDS_ITS_RUN)
    initcode = Op.SSTORE(1, 1) + Op.SETSELFDELEGATE(delegate) + Op.SSTORE(1, 2)
    indicator = disabled(delegate)
    tx = Transaction(
        ty=tx_type, sender=pre.fund_eoa(), to=None, data=initcode, value=3
    )
    created = tx.created_contract
    state_test(
        pre=pre,
        tx=tx,
        post={
            created: Account(
                nonce=1, balance=3, code=indicator, storage={1: 1}
            ),
        },
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                created: BalAccountExpectation(
                    code_changes=[
                        BalCodeChange(block_access_index=1, new_code=indicator)
                    ]
                )
            }
        ),
    )


@pytest.mark.parametrize(
    "runs",
    ["in_the_initcode", "in_a_library", "twice", "the_same_indicator_twice"],
)
@pytest.mark.parametrize("gas", ["its_cost", "one_less"])
def test_gas_cost_in_initcode(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    runs: str,
    gas: str,
) -> None:
    """
    Charge only the access for every execution in an account that is
    being created, whether or not it changes the pending indicator, and
    the deposit of the 23-byte indicator once, when the creation
    completes. A creation transaction given exactly that gas creates the
    account, and one given one less fails at the deposit, its last charge,
    which burns all its gas.
    """
    delegate = pre.deploy_contract(code=Op.STOP)
    other = pre.deploy_contract(code=Op.STOP)
    library_code = Op.SETSELFDELEGATE(
        Op.CALLDATALOAD(0), authority_being_created=True
    )
    library = pre.deploy_contract(code=library_code)
    library_runs = 0
    if runs == "in_the_initcode":
        initcode = Op.SETSELFDELEGATE(
            delegate, authority_being_created=True, indicator_deposited=True
        )
    else:
        if runs == "in_a_library":
            delegates = [delegate]
        elif runs == "twice":
            delegates = [other, delegate]
        elif runs == "the_same_indicator_twice":
            delegates = [delegate, delegate]
        else:
            raise ValueError(runs)
        initcode = Bytecode()
        for index, named in enumerate(delegates):
            initcode += Op.MSTORE(
                0,
                named,
                new_memory_size=32,
                old_memory_size=32 * min(index, 1),
            ) + Op.POP(
                Op.DELEGATECALL(
                    address=library, args_size=32, address_warm=index > 0
                )
            )
        # The initcode ends without data, so the creation deposits the
        # pending indicator.
        initcode += Op.STOP
        library_runs = len(delegates)
    deposit = Op.SETSELFDELEGATE(
        authority_being_created=True, indicator_deposited=True
    ).gas_cost(fork) - Op.SETSELFDELEGATE(
        authority_being_created=True
    ).gas_cost(fork)
    assert deposit > 0
    gas_used = (
        fork.transaction_intrinsic_cost_calculator()(
            calldata=initcode,
            contract_creation=True,
            return_cost_deducted_prior_execution=True,
        )
        + initcode.gas_cost(fork)
        + library_runs * library_code.gas_cost(fork)
        + fork.transaction_top_frame_state_gas(contract_creation=True)
    )
    if runs != "in_the_initcode":
        gas_used += deposit
    receipt = None
    if gas == "its_cost":
        gas_limit = gas_used
        receipt = TransactionReceipt(gas_used=gas_used)
    elif gas == "one_less":
        gas_limit = gas_used - 1
        receipt = TransactionReceipt(gas_used=gas_limit)
    else:
        raise ValueError(gas)
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=None,
        data=initcode,
        gas_limit=gas_limit,
        expected_receipt=receipt,
    )
    created = tx.created_contract
    post: dict[Address, Account | None]
    if gas == "its_cost":
        post = {created: Account(nonce=1, code=disabled(delegate))}
    else:
        post = {created: Account.NONEXISTENT}
    state_test(pre=pre, tx=tx, post=post)


@pytest.mark.with_all_create_opcodes
@pytest.mark.with_all_call_opcodes
def test_only_code_in_the_context_of_the_created_account_runs_it(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Op,
    call_opcode: Op,
) -> None:
    """
    Run the instruction in a library that the initcode enters with
    `DELEGATECALL` or `CALLCODE`, where the account being created is the
    current account, and halt in a contract that the initcode calls,
    which is not being created. The creation deposits the indicator that
    the library recorded when the initcode ends without data.
    """
    delegate = pre.deploy_contract(code=RECORDS_ITS_RUN)
    library = pre.deploy_contract(code=LIBRARY)
    runs_for_the_account = call_opcode in (Op.DELEGATECALL, Op.CALLCODE)
    initcode = (
        Op.SSTORE(1, run_library(library, delegate, call_opcode))
        # The code stays empty until the creation completes.
        + Op.SSTORE(3, Op.ISZERO(Op.EXTCODESIZE(Op.ADDRESS)))
        + Op.STOP
    )
    storage = Storage()
    caller, factory = creating_caller(
        pre,
        create_opcode,
        storage,
        created=Address(0),
        burns_its_gas=False,
    )
    created = created_by(factory, create_opcode, initcode)
    storage[1] = created
    if runs_for_the_account:
        account = Account(
            nonce=1, code=disabled(delegate), storage={1: 1, 3: 1}
        )
    else:
        account = Account(nonce=1, code=b"", storage={3: 1})
    state_test(
        pre=pre,
        tx=Transaction(sender=pre.fund_eoa(), to=caller, data=initcode),
        post={
            caller: Account(storage=storage),
            created: account,
            library: Account(code=LIBRARY, storage={}),
        },
    )


@pytest.mark.with_all_create_opcodes
@pytest.mark.parametrize(
    "returned",
    [
        "nothing",
        "one_byte",
        "regular_code",
        "the_indicator",
        "the_indicator_with_none_pending",
        "a_revert",
    ],
)
def test_returned_data_with_a_pending_indicator_fails_the_creation(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Op,
    returned: str,
) -> None:
    """
    Fail the creation with an exceptional halt, which burns its gas and
    discards the indicator, when its initcode returns data while an
    indicator is pending for the account, also data that would be valid
    code and the indicator itself. Without data the creation deposits the
    indicator, and a revert fails it without burning its gas. Only the
    pending indicator is exempt from EIP-3541: an initcode that returns
    the indicator's bytes with none pending fails as well.
    """
    delegate = pre.deploy_contract(code=Op.STOP)
    library = pre.deploy_contract(code=LIBRARY)
    indicator = disabled(delegate)
    initcode = Bytecode()
    if returned != "the_indicator_with_none_pending":
        initcode = Op.SSTORE(1, run_library(library, delegate))
    if returned == "nothing":
        initcode += Op.RETURN(0, 0)
    elif returned == "one_byte":
        initcode += Op.MSTORE8(0, 0) + Op.RETURN(0, 1)
    elif returned == "regular_code":
        initcode += in_memory(Op.SSTORE(0, 1) + Op.STOP) + Op.RETURN(0, 6)
    elif returned in ("the_indicator", "the_indicator_with_none_pending"):
        initcode += Op.MSTORE(
            0, int.from_bytes(indicator.ljust(32, b"\0"), "big")
        ) + Op.RETURN(0, len(indicator))
    elif returned == "a_revert":
        initcode += Op.REVERT(0, 32)
    else:
        raise ValueError(returned)
    succeeds = returned == "nothing"
    storage = Storage()
    caller, factory = creating_caller(
        pre,
        create_opcode,
        storage,
        created=Address(0),
        burns_its_gas=returned not in ("nothing", "a_revert"),
    )
    created = created_by(factory, create_opcode, initcode)
    post: dict[Address, Account | None] = {}
    if succeeds:
        storage[1] = created
        post[created] = Account(nonce=1, code=indicator, storage={1: 1})
    else:
        post[created] = Account.NONEXISTENT
    post[caller] = Account(storage=storage)
    state_test(
        pre=pre,
        tx=Transaction(sender=pre.fund_eoa(), to=caller, data=initcode),
        post=post,
    )


@pytest.mark.with_all_create_opcodes
@pytest.mark.parametrize("delegate_is_zero", [True, False])
def test_halts_on_the_zero_address_in_initcode(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Op,
    delegate_is_zero: bool,
) -> None:
    """
    Halt on a zero delegate in initcode as in a delegated account, which
    fails the creation and burns its gas.
    """
    delegate = Address(0)
    if not delegate_is_zero:
        delegate = pre.deploy_contract(code=Op.STOP)
    initcode = Op.SETSELFDELEGATE(delegate)
    storage = Storage()
    caller, factory = creating_caller(
        pre,
        create_opcode,
        storage,
        created=Address(0),
        burns_its_gas=delegate_is_zero,
    )
    created = created_by(factory, create_opcode, initcode)
    post: dict[Address, Account | None] = {}
    if delegate_is_zero:
        post[created] = Account.NONEXISTENT
    else:
        storage[1] = created
        post[created] = Account(nonce=1, code=disabled(delegate))
    post[caller] = Account(storage=storage)
    state_test(
        pre=pre,
        tx=Transaction(sender=pre.fund_eoa(), to=caller, data=initcode),
        post=post,
    )


@pytest.mark.with_all_create_opcodes
@pytest.mark.parametrize(
    "shape",
    [
        "replaced",
        "kept_after_a_revert",
        "kept_after_a_halt",
        "discarded_by_a_revert",
        "discarded_by_a_halt",
    ],
)
def test_a_pending_indicator_in_initcode_follows_its_frames(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Op,
    shape: str,
) -> None:
    """
    Deposit the indicator recorded last when the initcode records two,
    and the one pending before a frame that records another and then
    fails. An initcode whose only indicator is discarded that way has
    none pending, so the creation deposits the code it returns.
    """
    first = pre.deploy_contract(code=Op.STOP)
    second = pre.deploy_contract(code=Op.STOP)
    library = pre.deploy_contract(code=LIBRARY)
    ending = Op.INVALID if shape.endswith("halt") else Op.REVERT(0, 0)
    # Records the indicator for the account and then fails. If the
    # instruction halted, it sets slot 0 of the account instead.
    failing_library = pre.deploy_contract(
        code=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + Conditional(
            condition=Op.DELEGATECALL(
                gas=100_000, address=library, args_size=32
            ),
            if_true=ending,
            if_false=Op.SSTORE(0, 1),
        )
    )
    storage = {1: 1}
    if shape == "replaced":
        initcode = (
            Op.SSTORE(1, run_library(library, first))
            + Op.SSTORE(2, run_library(library, second))
            + Op.STOP
        )
        code = disabled(second)
        storage[2] = 1
    elif shape.startswith("kept_after"):
        initcode = (
            Op.SSTORE(1, run_library(library, first))
            + Op.SSTORE(2, run_library(failing_library, second))
            + Op.STOP
        )
        code = disabled(first)
    elif shape.startswith("discarded_by"):
        initcode = (
            Op.SSTORE(1, Op.ISZERO(run_library(failing_library, first)))
            + RETURNS_REGULAR_CODE
        )
        code = Bytes(REGULAR_CODE)
    else:
        raise ValueError(shape)
    caller_storage = Storage()
    caller, factory = creating_caller(
        pre,
        create_opcode,
        caller_storage,
        created=Address(0),
        burns_its_gas=False,
    )
    created = created_by(factory, create_opcode, initcode)
    caller_storage[1] = created
    state_test(
        pre=pre,
        tx=Transaction(sender=pre.fund_eoa(), to=caller, data=initcode),
        post={
            caller: Account(storage=caller_storage),
            created: Account(nonce=1, code=code, storage=storage),
        },
    )


@pytest.mark.with_all_create_opcodes
def test_halts_in_a_contract_created_earlier_in_the_transaction(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Op,
) -> None:
    """
    Halt in a contract with regular code that the same transaction
    created: it is being created only until its creation completes.
    """
    delegate = pre.deploy_contract(code=Op.STOP)
    deployed = Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))
    assert len(deployed) <= 32
    initcode = in_memory(deployed) + Op.RETURN(0, len(deployed))
    storage = Storage()
    factory_code = Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE) + Op.SSTORE(
        0, create_opcode(value=0, offset=0, size=Op.CALLDATASIZE)
    )
    storage.store_next(0, "created")
    factory_code += (
        Op.MSTORE(0, delegate)
        + Op.SSTORE(
            storage.store_next(0, "call succeeds"),
            # Not all the gas: a halt burns what the call was given.
            Op.CALL(gas=100_000, address=Op.SLOAD(0), args_size=32),
        )
        + Op.SSTORE(storage.store_next(1, "reached"), 1)
    )
    factory = pre.deploy_contract(code=factory_code)
    created = compute_create_address(
        address=factory, nonce=1, initcode=initcode, opcode=create_opcode
    )
    storage[0] = created
    state_test(
        pre=pre,
        tx=Transaction(sender=pre.fund_eoa(), to=factory, data=initcode),
        post={
            factory: Account(storage=storage),
            created: Account(nonce=1, code=deployed),
        },
    )


@pytest.mark.with_all_create_opcodes
def test_the_created_account_redelegates_in_the_same_transaction(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Op,
) -> None:
    """
    Run the instruction again in the delegate of an account that the same
    transaction created with an indicator: the account is delegated by
    then, so the new indicator is pending until the top-level frame ends,
    and the account holds the deposited one until then.
    """
    wallet = pre.deploy_contract(
        code=Op.SSTORE(1, 1) + Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))
    )
    new_delegate = pre.deploy_contract(code=Op.STOP)
    initcode = Op.SETSELFDELEGATE(wallet)
    deposited = disabled(wallet)
    storage = Storage()
    factory_code = Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE) + Op.SSTORE(
        0, create_opcode(value=0, offset=0, size=Op.CALLDATASIZE)
    )
    storage.store_next(0, "created")
    factory_code += (
        Op.MSTORE(0, new_delegate)
        + Op.SSTORE(
            storage.store_next(1, "call succeeds"),
            Op.CALL(gas=100_000, address=Op.SLOAD(0), args_size=32),
        )
        + Op.SSTORE(
            storage.store_next(deposited.keccak256(), "code hash"),
            Op.EXTCODEHASH(Op.SLOAD(0)),
        )
    )
    factory = pre.deploy_contract(code=factory_code)
    created = compute_create_address(
        address=factory, nonce=1, initcode=initcode, opcode=create_opcode
    )
    storage[0] = created
    written = disabled(new_delegate)
    state_test(
        pre=pre,
        tx=Transaction(sender=pre.fund_eoa(), to=factory, data=initcode),
        post={
            factory: Account(storage=storage),
            created: Account(nonce=1, code=written, storage={1: 1}),
        },
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                created: BalAccountExpectation(
                    code_changes=[
                        BalCodeChange(block_access_index=1, new_code=written)
                    ]
                )
            }
        ),
    )


@pytest.mark.with_all_create_opcodes
@pytest.mark.parametrize(
    "shape",
    [
        "both",
        "inner_only",
        "outer_only",
        "outer_then_inner",
        "outer_then_inner_fails",
    ],
)
def test_a_nested_creation_deposits_its_own_indicator(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Op,
    shape: str,
) -> None:
    """
    Deposit, in each of two nested creations, the indicator recorded for
    the account it creates and no other: the inner creation neither takes
    nor discards the indicator pending for the outer account, and an
    indicator that the inner account deposited does not make the outer
    creation deposit one.
    """
    outer_delegate = pre.deploy_contract(code=Op.STOP)
    inner_delegate = pre.deploy_contract(code=Op.STOP)
    library = pre.deploy_contract(code=LIBRARY)
    inner_sets = shape in ("both", "inner_only", "outer_then_inner")
    outer_sets = shape != "inner_only"
    inner_fails = shape == "outer_then_inner_fails"
    if inner_sets:
        inner_initcode = Op.SETSELFDELEGATE(inner_delegate)
    elif inner_fails:
        # A revert, which leaves the outer initcode its gas.
        inner_initcode = Op.SSTORE(1, 1) + Op.REVERT(0, 0)
    else:
        inner_initcode = RETURNS_REGULAR_CODE
    create_inner = in_memory(inner_initcode) + Op.SSTORE(
        2, Op.CREATE(value=0, offset=0, size=len(inner_initcode))
    )
    if shape == "both":
        # The outer instruction ends the initcode after the inner
        # creation completed.
        initcode = create_inner + Op.SETSELFDELEGATE(outer_delegate)
    elif shape == "inner_only":
        initcode = create_inner + RETURNS_REGULAR_CODE
    else:
        # The outer indicator is pending while the inner creation runs.
        initcode = (
            Op.SSTORE(1, run_library(library, outer_delegate))
            + create_inner
            + Op.STOP
        )
    storage = Storage()
    caller, factory = creating_caller(
        pre,
        create_opcode,
        storage,
        created=Address(0),
        burns_its_gas=False,
    )
    outer = created_by(factory, create_opcode, initcode)
    storage[1] = outer
    inner = compute_create_address(address=outer, nonce=1)
    outer_storage: dict[int, int | Address] = {}
    if not inner_fails:
        outer_storage[2] = inner
    if shape.startswith("outer"):
        outer_storage[1] = 1
    inner_account: Account | None
    if inner_fails:
        inner_account = Account.NONEXISTENT
    elif inner_sets:
        inner_account = Account(nonce=1, code=disabled(inner_delegate))
    else:
        inner_account = Account(nonce=1, code=REGULAR_CODE)
    state_test(
        pre=pre,
        tx=Transaction(sender=pre.fund_eoa(), to=caller, data=initcode),
        post={
            caller: Account(storage=storage),
            outer: Account(
                nonce=2,
                code=disabled(outer_delegate) if outer_sets else REGULAR_CODE,
                storage=outer_storage,
            ),
            inner: inner_account,
        },
    )


@pytest.mark.with_all_create_opcodes
def test_an_account_created_and_self_destructed_is_deleted(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    create_opcode: Op,
) -> None:
    """
    Delete an account whose initcode records an indicator and then
    self-destructs: the creation deposits the indicator, which the
    account holds until the transaction ends, and EIP-6780 deletes the
    account all the same. Under EIP-4758, which deletes nothing, the
    account keeps the indicator.
    """
    heir = pre.fund_eoa(amount=0)
    delegate = pre.deploy_contract(code=Op.STOP)
    library = pre.deploy_contract(code=LIBRARY)
    initcode = Op.POP(run_library(library, delegate)) + Op.SELFDESTRUCT(heir)
    storage = Storage()
    factory_code = Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE) + Op.SSTORE(
        0, create_opcode(value=7, offset=0, size=Op.CALLDATASIZE)
    )
    storage.store_next(0, "created")
    factory_code += Op.SSTORE(
        storage.store_next(len(disabled(delegate)), "code size"),
        Op.EXTCODESIZE(Op.SLOAD(0)),
    )
    factory = pre.deploy_contract(code=factory_code, balance=7)
    created = compute_create_address(
        address=factory, nonce=1, initcode=initcode, opcode=create_opcode
    )
    storage[0] = created
    state_test(
        pre=pre,
        tx=Transaction(sender=pre.fund_eoa(), to=factory, data=initcode),
        post={
            factory: Account(storage=storage),
            created: (
                Account(code=disabled(delegate), balance=0)
                if fork.is_eip_enabled(4758)
                else Account.NONEXISTENT
            ),
            heir: Account(balance=7),
        },
    )


@pytest.mark.with_all_create_opcodes
@pytest.mark.parametrize("ending", ["revert", "halt"])
def test_a_failed_enclosing_frame_undoes_the_creation(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Op,
    ending: str,
) -> None:
    """
    Undo a creation that deposited an indicator when a frame that
    encloses it fails, as any creation.
    """
    delegate = pre.deploy_contract(code=Op.STOP)
    initcode = Op.SETSELFDELEGATE(delegate)
    # Fails once the creation has deposited the indicator, and sets slot
    # 0 and stops instead if it has not.
    factory = pre.deploy_contract(
        code=Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Conditional(
            condition=Op.EQ(
                Op.EXTCODESIZE(
                    create_opcode(value=0, offset=0, size=Op.CALLDATASIZE)
                ),
                len(disabled(delegate)),
            ),
            if_true=Op.INVALID if ending == "halt" else Op.REVERT(0, 0),
            if_false=Op.SSTORE(0, 1),
        )
    )
    created = compute_create_address(
        address=factory, nonce=1, initcode=initcode, opcode=create_opcode
    )
    storage = Storage()
    caller = pre.deploy_contract(
        code=Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.SSTORE(
            storage.store_next(0, "factory fails"),
            # Not all the gas: a halt burns what the call was given.
            Op.CALL(
                gas=CREATION_GAS, address=factory, args_size=Op.CALLDATASIZE
            ),
        )
        + Op.SSTORE(
            storage.store_next(0, "code size"), Op.EXTCODESIZE(created)
        )
        + Op.SSTORE(storage.store_next(1, "reached"), 1)
    )
    state_test(
        pre=pre,
        tx=Transaction(sender=pre.fund_eoa(), to=caller, data=initcode),
        post={
            caller: Account(storage=storage),
            factory: Account(storage={}),
            created: Account.NONEXISTENT,
        },
    )


@pytest.mark.with_all_contract_creating_tx_types
@pytest.mark.parametrize("returned", ["regular_code", "a_revert"])
def test_a_failed_creation_transaction_creates_no_account(
    state_test: StateTestFiller,
    pre: Alloc,
    tx_type: int,
    returned: str,
) -> None:
    """
    Create no account, and write no indicator when the top-level frame
    ends, in a creation transaction whose initcode records an indicator
    and then returns data, which burns all the gas, or reverts.
    """
    delegate = pre.deploy_contract(code=Op.STOP)
    library = pre.deploy_contract(code=LIBRARY)
    initcode = Op.POP(run_library(library, delegate))
    if returned == "regular_code":
        initcode += RETURNS_REGULAR_CODE
    elif returned == "a_revert":
        initcode += Op.REVERT(0, 0)
    else:
        raise ValueError(returned)
    sender = pre.fund_eoa()
    gas_limit = 1_000_000
    tx = Transaction(
        ty=tx_type,
        sender=sender,
        to=None,
        data=initcode,
        gas_limit=gas_limit,
        # The exceptional halt burns all the gas, the revert does not.
        expected_receipt=(
            TransactionReceipt(gas_used=gas_limit)
            if returned == "regular_code"
            else None
        ),
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            tx.created_contract: Account.NONEXISTENT,
        },
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                tx.created_contract: BalAccountExpectation(code_changes=[])
            }
        ),
    )


@pytest.mark.with_all_create_opcodes
def test_code_stays_empty_until_the_creation_completes(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Op,
) -> None:
    """
    Keep the code of an account that is being created empty while an
    indicator is pending for it: the initcode and a contract it calls
    read no code, and a call to the account runs no delegate. The
    creation deposits the indicator only when it completes.
    """
    delegate = pre.deploy_contract(code=RECORDS_ITS_RUN)
    library = pre.deploy_contract(code=LIBRARY)
    checker_storage = Storage()
    checker = pre.deploy_contract(
        code=Op.SSTORE(
            checker_storage.store_next(1, "code size, plus one"),
            Op.ADD(1, Op.EXTCODESIZE(Op.CALLER)),
        )
        + Op.SSTORE(
            checker_storage.store_next(
                Bytes(b"").keccak256(), "empty code hash"
            ),
            Op.EXTCODEHASH(Op.CALLER),
        )
        + Op.SSTORE(
            checker_storage.store_next(1, "call succeeds"),
            Op.CALL(address=Op.CALLER),
        )
    )
    initcode = (
        Op.SSTORE(1, run_library(library, delegate))
        + Op.SSTORE(3, Op.ADD(1, Op.EXTCODESIZE(Op.ADDRESS)))
        + Op.SSTORE(4, Op.CALL(gas=500_000, address=checker))
        + Op.SSTORE(5, Op.CALL(gas=100_000, address=Op.ADDRESS))
        + Op.STOP
    )
    storage = Storage()
    caller, factory = creating_caller(
        pre,
        create_opcode,
        storage,
        created=Address(0),
        burns_its_gas=False,
    )
    created = created_by(factory, create_opcode, initcode)
    storage[1] = created
    state_test(
        pre=pre,
        tx=Transaction(sender=pre.fund_eoa(), to=caller, data=initcode),
        post={
            caller: Account(storage=storage),
            # Slot 2 stays unset: no call ran the delegate.
            created: Account(
                nonce=1,
                code=disabled(delegate),
                storage={1: 1, 3: 1, 4: 1, 5: 1},
            ),
            checker: Account(storage=checker_storage),
        },
    )


@pytest.mark.with_all_create_opcodes
def test_create_opcode_charges_the_deposit(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    create_opcode: Op,
) -> None:
    """
    Charge a creation that deposits an indicator what one that returns 23
    bytes of regular code is charged, up to the difference of the two
    initcodes: the deposit of the indicator costs what a code deposit of
    its length costs, state gas included.
    """
    delegate = pre.deploy_contract(code=Op.STOP)
    with_indicator = Op.SETSELFDELEGATE(delegate, authority_being_created=True)
    with_code = Op.RETURN(0, len(disabled(delegate)), new_memory_size=32)
    difference = with_indicator.gas_cost(fork) - with_code.gas_cost(fork)
    assert difference > 0
    # Memory is expanded first, so that no measurement includes it.
    factory = pre.deploy_contract(
        code=Op.MSTORE(0xA0, 0)
        + in_memory(with_indicator)
        + Op.MSTORE(0x40, Op.GAS)
        + Op.POP(create_opcode(value=0, offset=0, size=len(with_indicator)))
        + Op.MSTORE(0x60, Op.GAS)
        + in_memory(with_code)
        + Op.MSTORE(0x80, Op.GAS)
        + Op.POP(create_opcode(value=0, offset=0, size=len(with_code)))
        + Op.MSTORE(0xA0, Op.GAS)
        + Op.SSTORE(
            0,
            Op.SUB(
                Op.SUB(Op.MLOAD(0x40), Op.MLOAD(0x60)),
                Op.SUB(Op.MLOAD(0x80), Op.MLOAD(0xA0)),
            ),
        )
        + Op.SSTORE(1, 1)
    )
    state_test(
        pre=pre,
        tx=Transaction(
            sender=pre.fund_eoa(), to=factory, gas_limit=CREATION_GAS
        ),
        post={
            factory: Account(storage={0: difference, 1: 1}),
            compute_create_address(
                address=factory,
                nonce=1,
                initcode=with_indicator,
                opcode=create_opcode,
            ): Account(nonce=1, code=disabled(delegate)),
            compute_create_address(
                address=factory,
                nonce=2,
                initcode=with_code,
                opcode=create_opcode,
            ): Account(nonce=1, code=b"\0" * len(disabled(delegate))),
        },
    )


@pytest.mark.with_all_create_opcodes
def test_the_created_account_redelegates_then_self_destructs(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    create_opcode: Op,
) -> None:
    """
    Delete an account that is created with an indicator and whose
    delegate then redelegates and self-destructs in the same transaction:
    the end of the top-level frame writes the new indicator before
    EIP-6780 deletes the account. Under EIP-4758, which deletes nothing,
    the account keeps the new indicator.
    """
    heir = pre.fund_eoa(amount=0)
    # Redelegates to the first word of its calldata, and self-destructs
    # if that word is zero.
    wallet = pre.deploy_contract(
        code=Conditional(
            condition=Op.CALLDATALOAD(0),
            if_true=Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)),
            if_false=Op.SELFDESTRUCT(heir),
        )
    )
    new_delegate = pre.deploy_contract(code=Op.STOP)
    initcode = Op.SETSELFDELEGATE(wallet)
    storage = Storage()
    factory_code = Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE) + Op.SSTORE(
        0, create_opcode(value=7, offset=0, size=Op.CALLDATASIZE)
    )
    storage.store_next(0, "created")
    factory_code += (
        Op.MSTORE(0, new_delegate)
        + Op.SSTORE(
            storage.store_next(1, "redelegates"),
            Op.CALL(gas=100_000, address=Op.SLOAD(0), args_size=32),
        )
        + Op.MSTORE(0, 0)
        + Op.SSTORE(
            storage.store_next(1, "self-destructs"),
            # Enough for the state gas of the heir's new account.
            Op.CALL(gas=2_000_000, address=Op.SLOAD(0), args_size=32),
        )
    )
    factory = pre.deploy_contract(code=factory_code, balance=7)
    created = compute_create_address(
        address=factory, nonce=1, initcode=initcode, opcode=create_opcode
    )
    storage[0] = created
    state_test(
        pre=pre,
        tx=Transaction(
            sender=pre.fund_eoa(),
            to=factory,
            data=initcode,
            gas_limit=CREATION_GAS,
        ),
        post={
            factory: Account(storage=storage),
            created: (
                Account(code=disabled(new_delegate), balance=0)
                if fork.is_eip_enabled(4758)
                else Account.NONEXISTENT
            ),
            heir: Account(balance=7),
        },
    )


@pytest.mark.parametrize("second_frame", ["calls_it", "redelegates"])
def test_a_frame_creates_a_disabled_account(
    state_test: StateTestFiller,
    pre: Alloc,
    second_frame: str,
) -> None:
    """
    Create an account with an indicator through a factory in one frame of
    a frame transaction, and run the account's delegate in the next: the
    creation deposited the indicator, so the account is delegated by
    then, and an indicator that the delegate records is written when that
    frame ends.
    """
    new_delegate = pre.deploy_contract(code=Op.STOP)
    if second_frame == "calls_it":
        wallet = pre.deploy_contract(code=RECORDS_ITS_RUN)
        code = disabled(wallet)
    elif second_frame == "redelegates":
        wallet = pre.deploy_contract(
            code=RECORDS_ITS_RUN + Op.SETSELFDELEGATE(new_delegate)
        )
        code = disabled(new_delegate)
    else:
        raise ValueError(second_frame)
    initcode = Op.SETSELFDELEGATE(wallet)
    factory = pre.deploy_contract(
        code=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + Op.SSTORE(0, Op.CREATE(value=0, offset=0, size=len(initcode)))
        + Op.SSTORE(1, Op.EXTCODESIZE(Op.SLOAD(0)))
    )
    created = compute_create_address(address=factory, nonce=1)
    relayer = pre.fund_eoa()
    budget = {"gas_limit": 500_000, "state_gas_limit": 500_000}
    tx = Transaction(
        sender=relayer,
        frames=[
            Frame.proof(relayer),
            Frame.verify(gas_limit=60_000),
            Frame.sender(
                target=factory,
                data=bytes(initcode).ljust(32, b"\0"),
                **budget,
            ),
            Frame.sender(target=created, data=b"", **budget),
        ],
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            factory: Account(storage={0: created, 1: len(disabled(wallet))}),
            created: Account(nonce=1, code=code, storage={2: 1}),
        },
    )
