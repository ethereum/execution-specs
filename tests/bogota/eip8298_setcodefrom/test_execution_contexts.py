"""Test `SETCODEFROM` across call contexts, initcode and system calls."""

from typing import Iterator

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    AuthorizationTuple,
    BalAccountExpectation,
    BalNonceChange,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    BlockException,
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
    ParameterSet,
    StateTestFiller,
    Storage,
    SystemCallPhase,
    Transaction,
    TransactionReceipt,
    compute_create_address,
)

from ...cancun.eip4788_beacon_root.spec import Spec as BeaconSpec
from ...prague.eip7702_set_code_tx.spec import Spec as Spec7702
from .helpers import (
    ADOPT_FROM_CALLDATA,
    MARKER_A,
    MARKER_B,
    MARKER_SLOT,
    RESULT_SLOT,
    REVERT_WITH_CODE_HASH,
    SENTINEL,
    SSTORE_MARKER_A,
    SSTORE_MARKER_B,
    adopt_code,
    adoption,
    call_with,
    word,
)
from .spec import ref_spec_8298

REFERENCE_SPEC_GIT_PATH = ref_spec_8298.git_path
REFERENCE_SPEC_VERSION = ref_spec_8298.version

pytestmark = pytest.mark.valid_from("EIP8298")


@pytest.mark.with_all_call_opcodes(
    selector=lambda call_opcode: call_opcode != Op.STATICCALL
)
@EIPChecklist.Opcode.Test.ExecutionContext.Call()
@EIPChecklist.Opcode.Test.ExecutionContext.Callcode()
@EIPChecklist.Opcode.Test.ExecutionContext.Delegatecall()
def test_call_opcodes(
    state_test: StateTestFiller,
    pre: Alloc,
    call_opcode: Op,
) -> None:
    """
    Verify `CALL` lets the callee adopt from its own code, while `CALLCODE`
    and `DELEGATECALL` into different code halt before accessing `source`.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    callee_code = adopt_code()
    callee = pre.deploy_contract(callee_code)
    caller_code = (
        Op.SSTORE(
            RESULT_SLOT, call_with(callee, template, call_opcode=call_opcode)
        )
        + Op.STOP
    )
    caller = pre.deploy_contract(caller_code, storage={RESULT_SLOT: SENTINEL})
    if call_opcode == Op.CALL:
        adopter = callee
        post = {
            caller: Account(code=caller_code, storage={RESULT_SLOT: 1}),
            callee: Account(code=SSTORE_MARKER_A),
        }
    elif call_opcode in (Op.CALLCODE, Op.DELEGATECALL):
        # Different code executing in caller's context halts before accessing
        # the source account.
        adopter = None
        post = {
            caller: Account(code=caller_code, storage={RESULT_SLOT: 0}),
            callee: Account(code=callee_code),
        }
    else:
        raise ValueError(f"unexpected call opcode: {call_opcode}")
    bal: dict[Address, BalAccountExpectation | None]
    if adopter is None:
        bal = {template: None}
    else:
        bal = {
            template: BalAccountExpectation.empty(),
            adopter: BalAccountExpectation(
                code_changes=adoption(1, SSTORE_MARKER_A)
            ),
        }
    state_test(
        pre=pre,
        post=post,
        tx=Transaction(sender=pre.fund_eoa(), to=caller),
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations=bal
        ),
    )


@pytest.mark.parametrize(
    "account_kind",
    [
        pytest.param("contract", id="contract"),
        pytest.param("delegated_eoa", id="delegated-eoa"),
    ],
)
@pytest.mark.parametrize(
    "call_opcode",
    [
        pytest.param(Op.DELEGATECALL, id="DELEGATECALL"),
        pytest.param(Op.CALLCODE, id="CALLCODE"),
    ],
)
@pytest.mark.parametrize(
    "module_reverts",
    [
        pytest.param(False, id="commits"),
        pytest.param(True, id="module-reverts"),
    ],
)
def test_delegatecall_reentry_call_self_adopts(
    state_test: StateTestFiller,
    pre: Alloc,
    account_kind: str,
    call_opcode: Op,
    module_reverts: bool,
) -> None:
    """
    Verify an account delegating to a module (`DELEGATECALL`/`CALLCODE`) that
    re-enters `ADDRESS` via `CALL` runs its own code in the re-entrant frame,
    allowing `SETCODEFROM` to succeed, and that a revert in the module discards
    that pending adoption.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    module_code = (
        Op.MSTORE(0, 1)
        + Op.SSTORE(2, Op.CALL(address=Op.ADDRESS, args_size=32))
        + (Op.REVERT(0, 0) if module_reverts else Op.STOP)
    )
    module = pre.deploy_contract(module_code)
    entry_code = Conditional(
        condition=Op.EQ(Op.CALLDATALOAD(0), 1),
        if_true=Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(template)) + Op.STOP,
        if_false=Op.SSTORE(1, call_opcode(address=module)) + Op.STOP,
    )

    post: dict[Address, Account] = {}
    initial_code: Bytecode | Bytes
    if account_kind == "contract":
        target = pre.deploy_contract(entry_code, storage={1: SENTINEL})
        initial_code = entry_code
    elif account_kind == "delegated_eoa":
        delegate = pre.deploy_contract(entry_code)
        target = pre.fund_eoa(
            delegation=delegate,
            storage=Storage({1: SENTINEL}),  # type: ignore[dict-item]
        )
        initial_code = Spec7702.delegation_designation(delegate)
        post[delegate] = Account(code=entry_code, storage={})
    else:
        raise ValueError(f"unexpected account_kind: {account_kind}")

    if module_reverts:
        post[target] = Account(code=initial_code, storage={1: 0})
        code_changes = []
    else:
        post[target] = Account(
            code=SSTORE_MARKER_A, storage={RESULT_SLOT: 1, 1: 1, 2: 1}
        )
        code_changes = adoption(1, SSTORE_MARKER_A)

    state_test(
        pre=pre,
        post=post,
        tx=Transaction(sender=pre.fund_eoa(), to=target),
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                target: BalAccountExpectation(code_changes=code_changes),
                template: BalAccountExpectation.empty(),
            }
        ),
    )


STATIC = EIPChecklist.Opcode.Test.ExecutionContext.Staticcall


@pytest.mark.parametrize(
    "source_kind",
    [
        pytest.param("valid", marks=STATIC.BanCheck()),
        pytest.param("same_hash", marks=STATIC.BanNoModification()),
        pytest.param("nonexistent", marks=STATIC.BanNoModification()),
    ],
)
@EIPChecklist.Opcode.Test.ExceptionalAbort()
@STATIC()
def test_static_halts(
    state_test: StateTestFiller,
    pre: Alloc,
    source_kind: str,
) -> None:
    """Verify `SETCODEFROM` halts in a static context before reading source."""
    adopter_code = adopt_code()
    if source_kind == "valid":
        source = pre.deploy_contract(SSTORE_MARKER_A)
    elif source_kind == "same_hash":
        source = pre.deploy_contract(adopter_code)
    elif source_kind == "nonexistent":
        source = pre.nonexistent_account()
    else:
        raise ValueError(f"unexpected source kind: {source_kind}")
    adopter = pre.deploy_contract(adopter_code)
    driver = pre.deploy_contract(
        Op.TSTORE(0, Op.GAS)
        + Op.TSTORE(1, call_with(adopter, source, call_opcode=Op.STATICCALL))
        + Op.TSTORE(2, Op.GAS)
        + Op.SSTORE(RESULT_SLOT, Op.TLOAD(1))
        + Op.SSTORE(1, Op.LT(Op.TLOAD(2), Op.DIV(Op.TLOAD(0), 32)))
        + Op.STOP,
        storage={RESULT_SLOT: SENTINEL, 1: SENTINEL},
    )
    state_test(
        pre=pre,
        post={
            driver: Account(storage={RESULT_SLOT: 0, 1: 1}),
            adopter: Account(code=adopter_code),
        },
        tx=Transaction(sender=pre.fund_eoa(), to=driver),
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={source: None}
        ),
    )


@pytest.mark.parametrize(
    "call_opcode",
    [
        pytest.param(Op.DELEGATECALL, id="DELEGATECALL"),
        pytest.param(Op.CALLCODE, id="CALLCODE"),
    ],
)
@EIPChecklist.Opcode.Test.ExecutionContext.Staticcall.SubCalls()
def test_static_propagates_through_delegatecall(
    state_test: StateTestFiller,
    pre: Alloc,
    call_opcode: Op,
) -> None:
    """
    Verify DELEGATECALL or CALLCODE into identical code under STATICCALL
    still halts due to propagated static mode (passing the own-code check)
    and forfeits forwarded gas before reading `source`.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    middle_code = Conditional(
        condition=Op.EQ(Op.CALLDATALOAD(32), 1),
        if_true=Op.POP(Op.SETCODEFROM(Op.CALLDATALOAD(0))) + Op.STOP,
        if_false=(
            Op.CALLDATACOPY(0, 0, 32)
            + Op.MSTORE(32, 1)
            + Op.MSTORE(64, Op.GAS)
            + Op.MSTORE(0, call_opcode(address=Op.ADDRESS, args_size=64))
            + Op.MSTORE(32, Op.LT(Op.GAS, Op.DIV(Op.MLOAD(64), 32)))
            + Op.RETURN(0, 64)
        ),
    )
    middle = pre.deploy_contract(middle_code)
    # Slot 1 holds the inner DELEGATECALL/CALLCODE result and slot 2 holds
    # whether the inner frame forfeited its forwarded gas (halted vs reverted).
    driver = pre.deploy_contract(
        Op.SSTORE(
            RESULT_SLOT,
            call_with(
                middle,
                template,
                call_opcode=Op.STATICCALL,
                ret_offset=0,
                ret_size=64,
            ),
        )
        + Op.SSTORE(1, Op.MLOAD(0))
        + Op.SSTORE(2, Op.MLOAD(32))
        + Op.STOP,
        storage={RESULT_SLOT: SENTINEL, 1: SENTINEL, 2: SENTINEL},
    )
    state_test(
        pre=pre,
        post={
            driver: Account(storage={RESULT_SLOT: 1, 1: 0, 2: 1}),
            middle: Account(code=middle_code),
        },
        tx=Transaction(sender=pre.fund_eoa(), to=driver),
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={template: None}
        ),
    )


@pytest.mark.with_all_contract_creating_tx_types
@EIPChecklist.Opcode.Test.ExecutionContext.Initcode.Behavior.Tx()
def test_initcode_creation_tx(
    state_test: StateTestFiller,
    pre: Alloc,
    tx_type: int,
) -> None:
    """Verify a creation tx's initcode adopts instead of depositing code."""
    template = pre.deploy_contract(SSTORE_MARKER_A)
    tx = Transaction(
        ty=tx_type,
        sender=pre.fund_eoa(),
        to=None,
        data=Op.SSTORE(0, Op.SETCODEFROM(template)) + Op.STOP,
    )
    created = tx.created_contract
    state_test(
        pre=pre,
        post={created: Account(code=SSTORE_MARKER_A, storage={0: 1}, nonce=1)},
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


@pytest.mark.with_all_create_opcodes
@EIPChecklist.Opcode.Test.ExecutionContext.Initcode.Behavior.Opcode()
def test_initcode_create_opcodes(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Op,
) -> None:
    """Verify CREATE/CREATE2 initcode adopts instead of depositing code."""
    template = pre.deploy_contract(SSTORE_MARKER_A)
    initcode = Op.SSTORE(0, Op.SETCODEFROM(template)) + Op.STOP
    factory = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.SSTORE(0, create_opcode(offset=0, size=Op.CALLDATASIZE))
        + Op.STOP
    )
    created = compute_create_address(
        address=factory,
        nonce=1,
        salt=0,
        initcode=initcode,
        opcode=create_opcode,
    )
    state_test(
        pre=pre,
        post={
            factory: Account(storage={0: created}, nonce=2),
            created: Account(code=SSTORE_MARKER_A, storage={0: 1}, nonce=1),
        },
        tx=Transaction(sender=pre.fund_eoa(), to=factory, data=initcode),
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


def self_inspection(
    template: Address,
) -> tuple[Bytecode, dict[int, int | Hash]]:
    """
    Return initcode that adopts `template` (`SSTORE_MARKER_A`) and stores
    what `EXTCODE*` and `CODE*` show of the new account, and that storage.
    """
    initcode = (
        Op.POP(Op.SETCODEFROM(template))
        + Op.SSTORE(0, Op.EXTCODEHASH(Op.ADDRESS))
        + Op.SSTORE(1, Op.EXTCODESIZE(Op.ADDRESS))
        + Op.EXTCODECOPY(Op.ADDRESS, 0, 0, 32)
        + Op.SSTORE(2, Op.MLOAD(0))
        + Op.SSTORE(3, Op.CODESIZE)
        + Op.CODECOPY(32, 0, 32)
        + Op.SSTORE(4, Op.MLOAD(32))
        + Op.STOP
    )
    storage: dict[int, int | Hash] = {
        0: Bytecode().keccak256(),
        1: 0,
        2: Hash(0),
        3: len(initcode),
        4: Hash(bytes(initcode)[:32], right_padding=True),
    }
    return initcode, storage


@EIPChecklist.Opcode.Test.ExecutionContext.Initcode.Behavior()
def test_initcode_self_inspection(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """Verify EXTCODE* stay empty during initcode and CODE* see initcode."""
    template = pre.deploy_contract(SSTORE_MARKER_A)
    initcode, storage = self_inspection(template)
    tx = Transaction(sender=pre.fund_eoa(), to=None, data=initcode)
    state_test(
        pre=pre,
        post={
            tx.created_contract: Account(code=SSTORE_MARKER_A, storage=storage)
        },
        tx=tx,
    )


@pytest.mark.with_all_create_opcodes
def test_initcode_self_inspection_create_opcodes(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Op,
) -> None:
    """
    Verify EXTCODE* stay empty during CREATE/CREATE2 initcode and CODE*
    see the initcode.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    initcode, storage = self_inspection(template)
    factory = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.POP(create_opcode(offset=0, size=Op.CALLDATASIZE))
        + Op.STOP
    )
    created = compute_create_address(
        address=factory,
        nonce=1,
        salt=0,
        initcode=initcode,
        opcode=create_opcode,
    )
    state_test(
        pre=pre,
        post={created: Account(code=SSTORE_MARKER_A, storage=storage)},
        tx=Transaction(sender=pre.fund_eoa(), to=factory, data=initcode),
    )


@pytest.mark.parametrize(
    "creation_path,payload",
    [
        pytest.param(path, payload, id=f"{path_id}-{payload}")
        for path, path_id in [
            ("tx", "creation-tx"),
            ("create", "CREATE"),
            ("create2", "CREATE2"),
        ]
        for payload in [
            "one_byte",
            "ef_prefixed",
            "over_max_code_size",
            "template_b_code",
            "adopted_template_bytes",
        ]
    ]
    + [
        pytest.param("create", "revert_control", id="CREATE-revert_control"),
        pytest.param("create2", "revert_control", id="CREATE2-revert_control"),
    ],
)
def test_initcode_return_data_halts(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    creation_path: str,
    payload: str,
) -> None:
    """
    Verify creation fails with an exceptional halt (forfeiting the creation
    frame's gas) when initcode both adopts code and returns non-empty data,
    contrasted with a `REVERT` control on `CREATE`/`CREATE2` that refunds
    unused gas.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    adopt = Op.SSTORE(
        0,
        Op.SETCODEFROM(
            template, address_warm=False, source_valid=True, code_changed=True
        ),
    )
    initcode: Bytecode
    if payload == "one_byte":
        initcode = adopt + Op.RETURN(0, 1)
    elif payload == "ef_prefixed":
        initcode = Initcode(
            initcode_prefix=adopt, deploy_code=b"\xef" + bytes(31)
        )
    elif payload == "over_max_code_size":
        initcode = adopt + Op.RETURN(0, fork.max_code_size() + 1)
    elif payload == "template_b_code":
        initcode = Initcode(initcode_prefix=adopt, deploy_code=SSTORE_MARKER_B)
    elif payload == "adopted_template_bytes":
        initcode = Initcode(initcode_prefix=adopt, deploy_code=SSTORE_MARKER_A)
    elif payload == "revert_control":
        initcode = adopt + Op.REVERT(0, 1, new_memory_size=1)
    else:
        raise ValueError(f"unexpected payload: {payload}")

    if creation_path == "tx":
        gas_limit = 500_000
        tx = Transaction(
            sender=pre.fund_eoa(),
            to=None,
            data=initcode,
            gas_limit=gas_limit,
            expected_receipt=TransactionReceipt(cumulative_gas_used=gas_limit),
        )
        post: dict[Address, Account | None] = {
            tx.created_contract: Account.NONEXISTENT
        }
    elif creation_path in ("create", "create2"):
        create_opcode = Op.CREATE if creation_path == "create" else Op.CREATE2
        is_revert = payload == "revert_control"
        initcode_size = len(initcode)
        copy_initcode = Op.CALLDATACOPY(
            0,
            0,
            Op.CALLDATASIZE,
            data_size=initcode_size,
            new_memory_size=initcode_size,
        )
        create_code = copy_initcode + create_opcode(
            offset=0,
            size=Op.CALLDATASIZE,
            init_code_size=initcode_size,
            old_memory_size=initcode_size,
            new_memory_size=initcode_size,
            # The creation address is pre-funded, so the account exists
            # and no new-account state gas is charged.
            account_new=False,
        )
        # The factory returns its results instead of storing them, so that
        # the measured call charges no state gas, whose source (`gas_left`
        # or the reservoir) differs between transaction types.
        factory_code = (
            Op.MSTORE(
                0,
                create_code,
                old_memory_size=initcode_size,
                new_memory_size=max(initcode_size, 32),
            )
            + Op.MSTORE(
                32,
                Op.RETURNDATASIZE,
                old_memory_size=max(initcode_size, 32),
                new_memory_size=max(initcode_size, 64),
            )
            + Op.RETURN(
                0,
                64,
                old_memory_size=max(initcode_size, 64),
                new_memory_size=max(initcode_size, 64),
            )
        )
        factory = pre.deploy_contract(factory_code)
        created = compute_create_address(
            address=factory,
            nonce=1,
            salt=0,
            initcode=initcode,
            opcode=create_opcode,
        )
        pre.fund_address(created, 1)
        # The fixed gas of the call into the factory makes the gas left at
        # the CREATE known: enough for the initcode to reach its last
        # instruction, with a kept 64th (EIP-150) that pays for the factory
        # code after the CREATE.
        gas_after_create = factory_code.gas_cost(fork) - create_code.gas_cost(
            fork
        )
        gas_at_create = 64 * (gas_after_create + initcode.gas_cost(fork))
        factory_call_gas = create_code.gas_cost(fork) + gas_at_create
        if is_revert:
            # REVERT returns the child's unused gas and refills the state
            # gas of its SSTORE.
            child_gas_used = initcode.execution_cost(fork)
        else:
            # The halt burns all gas forwarded to the child: all but one
            # 64th (EIP-150).
            # TODO: use `fork.max_call_gas_forwarded(gas_at_create)` once
            # the base branch includes it.
            child_gas_used = gas_at_create - gas_at_create // 64
        measured_call = Op.CALL(
            gas=factory_call_gas,
            address=factory,
            args_size=Op.CALLDATASIZE,
            address_warm=False,
            old_memory_size=initcode_size,
            new_memory_size=initcode_size,
            inner_call_cost=factory_code.gas_cost(fork) + child_gas_used,
        )
        caller = pre.deploy_contract(
            copy_initcode
            + CodeGasMeasure(
                code=measured_call, extra_stack_items=1, sstore_key=0
            )
            + Op.RETURNDATACOPY(0, 0, 64)
            + Op.SSTORE(1, Op.MLOAD(0))
            + Op.SSTORE(2, Op.MLOAD(32))
            + Op.STOP,
            storage={1: SENTINEL, 2: SENTINEL},
        )
        tx = Transaction(sender=pre.fund_eoa(), to=caller, data=initcode)
        post = {
            caller: Account(
                storage={
                    0: measured_call.gas_cost(fork),
                    1: 0,
                    2: 1 if is_revert else 0,
                },
            ),
            factory: Account(nonce=2),
            # The failed creation leaves the pre-funded account untouched.
            created: Account(nonce=0, balance=1, code=b"", storage={}),
        }
    else:
        raise ValueError(f"unexpected creation_path: {creation_path}")

    state_test(
        pre=pre,
        post=post,
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                template: BalAccountExpectation.empty(),
            }
        ),
    )


@pytest.mark.parametrize(
    "creation_path",
    [
        pytest.param("tx", id="creation-tx"),
        pytest.param("create", id="CREATE"),
        pytest.param("create2", id="CREATE2"),
    ],
)
@pytest.mark.parametrize(
    "offset",
    [
        pytest.param(0, id="offset-0"),
        pytest.param(64, id="offset-64"),
    ],
)
def test_initcode_empty_return_succeeds(
    state_test: StateTestFiller,
    pre: Alloc,
    creation_path: str,
    offset: int,
) -> None:
    """
    Verify initcode that adopts code and returns zero bytes succeeds for
    both zero and non-zero return offsets across all creation paths.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    initcode = (
        Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(template))
        + Op.SSTORE(1, Op.EXTCODEHASH(Op.ADDRESS))
        + Op.RETURN(offset, 0)
    )
    created_post = Account(
        code=SSTORE_MARKER_A,
        nonce=1,
        storage={RESULT_SLOT: 1, 1: Bytecode().keccak256()},
    )
    if creation_path == "tx":
        tx = Transaction(sender=pre.fund_eoa(), to=None, data=initcode)
        created = tx.created_contract
        post: dict[Address, Account] = {created: created_post}
    elif creation_path in ("create", "create2"):
        create_opcode = Op.CREATE if creation_path == "create" else Op.CREATE2
        factory = pre.deploy_contract(
            Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
            + Op.SSTORE(0, create_opcode(offset=0, size=Op.CALLDATASIZE))
            + Op.SSTORE(1, Op.RETURNDATASIZE)
            + Op.STOP,
            storage={0: SENTINEL, 1: SENTINEL},
        )
        created = compute_create_address(
            address=factory,
            nonce=1,
            salt=0,
            initcode=initcode,
            opcode=create_opcode,
        )
        tx = Transaction(sender=pre.fund_eoa(), to=factory, data=initcode)
        post = {
            factory: Account(storage={0: created, 1: 0}, nonce=2),
            created: created_post,
        }
    else:
        raise ValueError(f"unexpected creation_path: {creation_path}")

    state_test(
        pre=pre,
        post=post,
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                template: BalAccountExpectation.empty(),
                created: BalAccountExpectation(
                    code_changes=adoption(1, SSTORE_MARKER_A)
                ),
            }
        ),
    )


@pytest.mark.with_all_create_opcodes
@pytest.mark.parametrize("probe", ["returndatasize", "returndatacopy"])
def test_initcode_return_data_not_in_caller_buffer(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Op,
    probe: str,
) -> None:
    """
    Verify a creation whose initcode adopted and returned empty data
    succeeds and leaves the creator's return data buffer empty (EIP-211).
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    initcode = Op.POP(Op.SETCODEFROM(template)) + Op.RETURN(0, 0)
    if probe == "returndatasize":
        probe_code = Op.SSTORE(1, Op.RETURNDATASIZE)
        halts = False
    elif probe == "returndatacopy":
        # Only probe after a successful creation; copying one byte out of an
        # empty buffer halts the whole tx.
        probe_code = Conditional(
            condition=Op.SLOAD(0),
            if_true=Op.RETURNDATACOPY(0, 0, 1) + Op.SSTORE(1, 1),
            if_false=Op.STOP,
        )
        halts = True
    else:
        raise ValueError(f"unexpected probe: {probe}")
    factory = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.SSTORE(0, create_opcode(offset=0, size=Op.CALLDATASIZE))
        + probe_code
        + Op.STOP,
        storage={0: SENTINEL, 1: SENTINEL},
    )
    created = compute_create_address(
        address=factory,
        nonce=1,
        salt=0,
        initcode=initcode,
        opcode=create_opcode,
    )
    post: dict[Address, Account | None]
    if halts:
        post = {
            factory: Account(storage={0: SENTINEL, 1: SENTINEL}, nonce=1),
            created: Account.NONEXISTENT,
        }
    else:
        post = {
            factory: Account(storage={0: created, 1: 0}, nonce=2),
            created: Account(code=SSTORE_MARKER_A, nonce=1),
        }
    state_test(
        pre=pre,
        post=post,
        tx=Transaction(sender=pre.fund_eoa(), to=factory, data=initcode),
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                template: BalAccountExpectation.empty(),
            }
        ),
    )


def test_initcode_self_as_source(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Verify during initcode `SETCODEFROM(ADDRESS)` after adopting `template`
    returns 0 and preserves the pending adoption.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    initcode = (
        Op.SSTORE(0, Op.SETCODEFROM(template))
        + Op.SSTORE(1, Op.SETCODEFROM(Op.ADDRESS))
        + Op.STOP
    )
    tx = Transaction(sender=pre.fund_eoa(), to=None, data=initcode)
    state_test(
        pre=pre,
        post={
            tx.created_contract: Account(
                code=SSTORE_MARKER_A, storage={0: 1, 1: 0}
            )
        },
        tx=tx,
    )


@pytest.mark.with_all_create_opcodes
def test_same_tx_created_self_as_source(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Op,
) -> None:
    """
    Verify a contract created earlier in the same tx cannot adopt from itself
    even after creation finishes (`code_hash != EMPTY_CODE_HASH`), isolating
    the `source not in created_accounts` check on self.
    """
    deployed_code = (
        Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(Op.ADDRESS)) + Op.STOP
    )
    initcode = Initcode(
        initcode_prefix=Op.SSTORE(RESULT_SLOT, SENTINEL),
        deploy_code=deployed_code,
    )
    factory = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.MSTORE(0, create_opcode(offset=0, size=Op.CALLDATASIZE))
        + Op.SSTORE(0, Op.MLOAD(0))
        + Op.SSTORE(1, Op.CALL(address=Op.MLOAD(0)))
        + Op.STOP,
        storage={0: SENTINEL, 1: SENTINEL},
    )
    created = compute_create_address(
        address=factory,
        nonce=1,
        salt=0,
        initcode=initcode,
        opcode=create_opcode,
    )
    state_test(
        pre=pre,
        post={
            factory: Account(storage={0: created, 1: 1}, nonce=2),
            created: Account(
                code=deployed_code, storage={RESULT_SLOT: 0}, nonce=1
            ),
        },
        tx=Transaction(sender=pre.fund_eoa(), to=factory, data=initcode),
    )


@pytest.mark.parametrize("reentry", ["via_helper", "direct"])
@EIPChecklist.Opcode.Test.ExecutionContext.Initcode.Reentry()
def test_initcode_reentrant_call_runs_no_code(
    state_test: StateTestFiller,
    pre: Alloc,
    reentry: str,
) -> None:
    """
    Verify a call back into an account under construction executes no code
    even after `SETCODEFROM` succeeded in initcode; the adopted code takes
    effect once creation completes.
    """
    template_code = (
        Op.SSTORE(0, Op.CODESIZE)
        + Op.CODECOPY(0, 0, 32)
        + Op.SSTORE(1, Op.MLOAD(0))
        + Op.STOP
    )
    template = pre.deploy_contract(template_code)
    if reentry == "via_helper":
        helper = pre.deploy_contract(
            Op.POP(Op.CALL(address=Op.CALLER)) + Op.STOP
        )
        call_back = Op.CALL(address=helper)
    elif reentry == "direct":
        call_back = Op.CALL(address=Op.ADDRESS)
    else:
        raise ValueError(f"unexpected reentry: {reentry}")
    initcode = Op.POP(Op.SETCODEFROM(template)) + Op.POP(call_back) + Op.STOP
    tx = Transaction(sender=pre.fund_eoa(), to=None, data=initcode)
    state_test(
        pre=pre,
        post={
            tx.created_contract: Account(
                code=template_code,
                storage={},
            )
        },
        tx=tx,
    )


@pytest.mark.with_all_create_opcodes
@pytest.mark.parametrize("ending", ["revert", "invalid", "out_of_gas"])
def test_initcode_revert_after_adopt(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    create_opcode: Op,
    ending: str,
) -> None:
    """
    Verify initcode that adopts and then reverts or halts creates no
    account.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    if ending == "revert":
        ending_code = REVERT_WITH_CODE_HASH
        returned = Bytecode().keccak256()
    elif ending == "invalid":
        ending_code = Op.INVALID
        returned = Hash(0)
    elif ending == "out_of_gas":
        ending_code = GasConsumer.out_of_gas(fork)
        returned = Hash(0)
    else:
        raise ValueError(f"unexpected ending: {ending}")
    initcode = Conditional(
        condition=Op.SETCODEFROM(template),
        if_true=ending_code,
        if_false=Op.STOP,
    )
    # The return data is copied past the initcode, which fills memory first.
    factory = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.SSTORE(RESULT_SLOT, create_opcode(offset=0, size=Op.CALLDATASIZE))
        + Op.RETURNDATACOPY(Op.CALLDATASIZE, 0, Op.RETURNDATASIZE)
        + Op.SSTORE(1, Op.MLOAD(Op.CALLDATASIZE))
        + Op.STOP,
        storage={RESULT_SLOT: SENTINEL, 1: SENTINEL},
    )
    created = compute_create_address(
        address=factory,
        nonce=1,
        salt=0,
        initcode=initcode,
        opcode=create_opcode,
    )
    state_test(
        pre=pre,
        post={
            factory: Account(
                storage={RESULT_SLOT: 0, 1: returned},
                nonce=2,
            ),
            created: Account.NONEXISTENT,
        },
        tx=Transaction(sender=pre.fund_eoa(), to=factory, data=initcode),
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                template: BalAccountExpectation.empty(),
            }
        ),
    )


@EIPChecklist.Opcode.Test.ExecutionContext.SetCode()
def test_delegated_eoa_adopts(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """Verify an EOA delegated to shell code in the same tx adopts itself."""
    template = pre.deploy_contract(SSTORE_MARKER_A)
    shell = pre.deploy_contract(
        ADOPT_FROM_CALLDATA, storage={RESULT_SLOT: SENTINEL}
    )
    eoa = pre.fund_eoa(amount=0)
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=eoa,
        data=word(template),
        authorization_list=[
            AuthorizationTuple(address=shell, nonce=0, signer=eoa)
        ],
    )
    state_test(
        pre=pre,
        post={
            eoa: Account(
                code=SSTORE_MARKER_A, storage={RESULT_SLOT: 1}, nonce=1
            ),
            shell: Account(
                code=ADOPT_FROM_CALLDATA, storage={RESULT_SLOT: SENTINEL}
            ),
        },
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                eoa: BalAccountExpectation(
                    nonce_changes=[
                        BalNonceChange(block_access_index=1, post_nonce=1)
                    ],
                    code_changes=adoption(1, SSTORE_MARKER_A),
                ),
                shell: BalAccountExpectation.empty(),
            }
        ),
    )


@pytest.mark.parametrize("context", ["delegatecall", "callcode", "set_code"])
def test_adopt_code_owner(
    state_test: StateTestFiller,
    pre: Alloc,
    context: str,
) -> None:
    """
    Verify EIP-7702 delegated code adopts its own delegate contract while
    DELEGATECALL or CALLCODE into different code halts exceptionally.
    """
    shell = pre.deploy_contract(
        ADOPT_FROM_CALLDATA, storage={RESULT_SLOT: SENTINEL}
    )
    if context in ("delegatecall", "callcode"):
        call_opcode = (
            Op.DELEGATECALL if context == "delegatecall" else Op.CALLCODE
        )
        adopter_code = (
            Op.SSTORE(1, call_with(shell, shell, call_opcode=call_opcode))
            + Op.STOP
        )
        adopter = pre.deploy_contract(
            adopter_code,
            storage={RESULT_SLOT: SENTINEL, 1: SENTINEL},
        )
        tx = Transaction(sender=pre.fund_eoa(), to=adopter)
        adopter_post = Account(
            code=adopter_code, storage={RESULT_SLOT: SENTINEL, 1: 0}
        )
    elif context == "set_code":
        adopter = pre.fund_eoa(delegation=shell)
        tx = Transaction(sender=pre.fund_eoa(), to=adopter, data=word(shell))
        adopter_post = Account(
            code=ADOPT_FROM_CALLDATA, storage={RESULT_SLOT: 1}
        )
    else:
        raise ValueError(f"unexpected context: {context}")
    state_test(
        pre=pre,
        post={
            adopter: adopter_post,
            shell: Account(
                code=ADOPT_FROM_CALLDATA, storage={RESULT_SLOT: SENTINEL}
            ),
        },
        tx=tx,
    )


def request_predeploys(fork: Fork) -> set[Address]:
    """Return the addresses of the fork's request predeploys."""
    return {
        request.system_contract_address
        for request in fork.system_contract_request_types()
    }


def block_system_calls(fork: Fork) -> Iterator[ParameterSet]:
    """Yield every system contract the block calls from SYSTEM_ADDRESS."""
    # Request predeploys are called checked, so their halt invalidates the
    # block.
    checked = request_predeploys(fork)
    for address, phase in fork.system_contract_call_phases().items():
        if phase != SystemCallPhase.NONE:
            yield pytest.param(
                address,
                id=str(address),
                marks=[pytest.mark.exception_test]
                if address in checked
                else [],
            )


@pytest.mark.pre_alloc_mutable
@pytest.mark.parametrize_by_fork("system_contract", block_system_calls)
def test_system_call_cannot_adopt(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    system_contract: Address,
) -> None:
    """Verify `SETCODEFROM` halts when run by a block's system call."""
    template = pre.deploy_contract(SSTORE_MARKER_A)
    override = Op.POP(Op.SETCODEFROM(template)) + Op.SSTORE(0, 1) + Op.STOP
    pre.update_account(system_contract, code=override, storage={})
    if system_contract in request_predeploys(fork):
        block = Block(
            txs=[], exception=BlockException.SYSTEM_CONTRACT_CALL_FAILED
        )
        post = {}
    else:
        block = Block(
            txs=[],
            expected_block_access_list=BlockAccessListExpectation(
                account_expectations={
                    system_contract: BalAccountExpectation(code_changes=[]),
                    template: None,
                }
            ),
        )
        post = {system_contract: Account(code=override, storage={})}
    blockchain_test(pre=pre, blocks=[block], post=post, sync_block=False)


@pytest.mark.pre_alloc_mutable
@pytest.mark.parametrize(
    "phase,block_access_index",
    [
        pytest.param(
            SystemCallPhase.BEFORE_TRANSACTIONS, 0, id="pre_execution"
        ),
        pytest.param(
            SystemCallPhase.AFTER_TRANSACTIONS, 1, id="post_execution"
        ),
    ],
)
@pytest.mark.parametrize("later_calls", ["touch", "readopt", "restore"])
def test_adoption_across_system_calls(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    phase: SystemCallPhase,
    block_access_index: int,
    later_calls: str,
) -> None:
    """
    Verify system calls sharing a block access index record the code the
    adopter adopted last, as a code hash, including when later calls write
    the adopter without changing its code, and no code change when a later
    call adopts the code the adopter held when the index started.
    """
    callers = [
        address
        for address, call_phase in fork.system_contract_call_phases().items()
        if call_phase == phase
    ]
    assert len(callers) >= 2, f"fewer than two system calls in {phase}"
    template = pre.deploy_contract(SSTORE_MARKER_A)
    template_b = pre.deploy_contract(SSTORE_MARKER_B)
    shell = pre.deploy_contract(
        ADOPT_FROM_CALLDATA, storage={RESULT_SLOT: SENTINEL}
    )
    if later_calls == "touch":
        # The adopted code only writes the marker.
        source = template
        final_code = SSTORE_MARKER_A
        marker = MARKER_A
    elif later_calls == "readopt":
        # The adopted code adopts `template_b` when the next call runs it.
        source = pre.deploy_contract(
            Op.SSTORE(MARKER_SLOT, MARKER_B)
            + Op.POP(Op.SETCODEFROM(template_b))
            + Op.STOP
        )
        final_code = SSTORE_MARKER_B
        marker = MARKER_B
    elif later_calls == "restore":
        # The adopted code adopts the shell's code back when the next call
        # runs it, so an even number of calls ends on the shell's code.
        assert len(callers) % 2 == 0, f"odd number of calls in {phase}"
        source = pre.deploy_contract(
            Op.SSTORE(MARKER_SLOT, MARKER_B)
            + Op.POP(Op.SETCODEFROM(pre.deploy_contract(ADOPT_FROM_CALLDATA)))
            + Op.STOP
        )
        final_code = ADOPT_FROM_CALLDATA
        marker = MARKER_B
    else:
        raise ValueError(f"unexpected later_calls: {later_calls}")
    # Each call runs the code the adopter holds when it starts, with
    # `source` as calldata, and adds to the adopter's balance.
    for caller in callers:
        pre.update_account(
            caller,
            balance=1,
            code=Op.POP(call_with(shell, source, value=1)) + Op.STOP,
        )
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        shell: BalAccountExpectation(
                            code_changes=[]
                            if later_calls == "restore"
                            else adoption(block_access_index, final_code),
                        ),
                    }
                ),
            )
        ],
        post={
            shell: Account(
                code=final_code,
                balance=len(callers),
                storage={RESULT_SLOT: 1, MARKER_SLOT: marker},
            ),
        },
    )


@pytest.mark.pre_alloc_mutable
@pytest.mark.with_all_system_contracts
@pytest.mark.parametrize(
    "context",
    [
        "call",
        "delegatecall_out",
        "callcode_out",
    ],
)
def test_system_contract_as_current_account(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    context: str,
    system_contract: int,
) -> None:
    """
    Verify `SETCODEFROM` halts before reading `source` when a protocol-called
    system contract is the current account (via `CALL` or self-targeted
    `DELEGATECALL`/`CALLCODE` with identical bytecode so the own-code check
    passes), while non-protocol-called system contracts (EIP-6110 deposit
    contract) succeed and adopt `template`.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    address = Address(system_contract)
    adopt = Op.POP(Op.SETCODEFROM(template))
    storage: dict[int, int]
    if context == "call":
        if_false = Op.SSTORE(0, 1) + adopt + Op.STOP
        storage = {}
    elif context in ("delegatecall_out", "callcode_out"):
        out_opcode = (
            Op.DELEGATECALL if context == "delegatecall_out" else Op.CALLCODE
        )
        if_false = Conditional(
            condition=Op.CALLDATASIZE,
            if_true=Op.SSTORE(1, 1) + adopt + Op.STOP,
            if_false=(
                Op.MSTORE(0, 1)
                + Op.SSTORE(0, out_opcode(address=Op.ADDRESS, args_size=32))
                + Op.STOP
            ),
        )
        storage = {0: SENTINEL}
    else:
        raise ValueError(f"unexpected context: {context}")
    # The block's own system call takes the STOP branch.
    override = Conditional(
        condition=Op.EQ(Op.CALLER, BeaconSpec.SYSTEM_ADDRESS),
        if_true=Op.STOP,
        if_false=if_false,
    )
    pre.update_account(address, code=override, storage=storage)
    driver = pre.deploy_contract(
        Op.SSTORE(RESULT_SLOT, call_with(address)) + Op.STOP,
        storage={RESULT_SLOT: SENTINEL},
    )
    is_protocol_called = (
        fork.system_contract_call_phases()[address] != SystemCallPhase.NONE
    )
    adopter: Address | None
    if is_protocol_called and context == "call":
        adopter = None
        post = {
            driver: Account(storage={RESULT_SLOT: 0}),
            address: Account(code=override, storage={}),
        }
    elif is_protocol_called:
        adopter = None
        post = {
            driver: Account(storage={RESULT_SLOT: 1}),
            address: Account(code=override, storage={0: 0}),
        }
    elif context == "call":
        adopter = address
        post = {
            driver: Account(storage={RESULT_SLOT: 1}),
            address: Account(code=SSTORE_MARKER_A, storage={0: 1}),
        }
    else:
        adopter = address
        post = {
            driver: Account(storage={RESULT_SLOT: 1}),
            address: Account(code=SSTORE_MARKER_A, storage={0: 1, 1: 1}),
        }
    bal: dict[Address, BalAccountExpectation | None]
    if adopter is None:
        bal = {template: None}
    else:
        bal = {
            adopter: BalAccountExpectation(
                code_changes=adoption(1, SSTORE_MARKER_A)
            ),
            template: BalAccountExpectation.empty(),
        }
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[Transaction(sender=pre.fund_eoa(), to=driver)],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations=bal
                ),
            )
        ],
        post=post,
    )


@pytest.mark.pre_alloc_mutable
@pytest.mark.with_all_system_contracts
@pytest.mark.parametrize(
    "call_opcode",
    [
        pytest.param(Op.DELEGATECALL, id="DELEGATECALL"),
        pytest.param(Op.CALLCODE, id="CALLCODE"),
    ],
)
def test_system_contract_as_code_owner_same_code_adopts(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    call_opcode: Op,
    system_contract: int,
) -> None:
    """
    Verify `SETCODEFROM` checks the current target account, not the code
    owner: when a regular contract `driver` holds identical bytecode to a
    system contract and `DELEGATECALL`/`CALLCODE`s into it, the own-code
    check passes and `driver` adopts `template` for every system contract.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    address = Address(system_contract)
    override = Conditional(
        condition=Op.EQ(Op.CALLER, BeaconSpec.SYSTEM_ADDRESS),
        if_true=Op.STOP,
        if_false=Conditional(
            condition=Op.CALLDATASIZE,
            if_true=(
                Op.SSTORE(1, call_opcode(address=Op.CALLDATALOAD(0))) + Op.STOP
            ),
            if_false=(
                Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(template)) + Op.STOP
            ),
        ),
    )
    pre.update_account(address, code=override, storage={})
    driver = pre.deploy_contract(
        override,
        storage={RESULT_SLOT: SENTINEL, 1: SENTINEL},
    )
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=pre.fund_eoa(), to=driver, data=word(address)
                    )
                ],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        driver: BalAccountExpectation(
                            code_changes=adoption(1, SSTORE_MARKER_A)
                        ),
                        template: BalAccountExpectation.empty(),
                    }
                ),
            )
        ],
        post={
            driver: Account(
                code=SSTORE_MARKER_A,
                storage={RESULT_SLOT: 1, 1: 1},
            ),
            address: Account(code=override, storage={}),
        },
    )
