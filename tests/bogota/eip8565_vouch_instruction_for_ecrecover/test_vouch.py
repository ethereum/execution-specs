"""
Tests for the `VOUCH` instruction of
[EIP-8565: VOUCH Instruction for ecRecover](https://eips.ethereum.org/EIPS/eip-8565).

`VOUCH` pops a key and a value and writes the value to the vouch storage of
the executing account, for a flat fee. It halts in a static context, and
its storage is not the transient storage: only ecrecover reads it, so each
test observes a write through the recovery of a signer with code.
"""

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    Bytecode,
    Conditional,
    Fork,
    Hash,
    Op,
    StateTestFiller,
    Storage,
    Transaction,
    TransactionReceipt,
)

from ...frontier.precompiles.spec import EcrecoverInput
from ..eip8151_account_code_restricted_ecrecover.helpers import (
    INPUT_SIZE,
    SENTINEL,
    signed_input,
)
from .helpers import (
    HALTING_CALL_GAS,
    LOAD_INPUT,
    VOUCH_ARGS_OFFSET,
    VOUCH_ARGS_SIZE,
    VOUCH_CODE,
    store_metered_call,
    store_recovery,
    vouch_key,
    write_vouch,
)
from .spec import Spec, ref_spec_8565

REFERENCE_SPEC_GIT_PATH = ref_spec_8565.git_path
REFERENCE_SPEC_VERSION = ref_spec_8565.version

pytestmark = pytest.mark.valid_from("EIP8565")

assert bytes(Op.VOUCH) == bytes([Spec.VOUCH_OPCODE]), (
    "the framework assembles VOUCH under another number than the EIP's"
)

WARM_CALL = Op.CALL.with_metadata(address_warm=True)
"""A call of an account that an earlier access has warmed."""

VOUCH_CODE_OPERANDS = Op.CALLDATALOAD(32) + Op.CALLDATALOAD(0)
"""What `VOUCH_CODE` executes before its `VOUCH`."""


def vouch_code_gas(fork: Fork) -> int:
    """
    Return the gas `VOUCH_CODE` consumes, with the price of `VOUCH` taken
    from the EIP and not from the fork.
    """
    gas = VOUCH_CODE_OPERANDS.gas_cost(fork) + Spec.VOUCH_GAS
    assert VOUCH_CODE.gas_cost(fork) == gas
    return gas


@pytest.mark.parametrize(
    "existing,new",
    [
        pytest.param(0, 1, id="set"),
        pytest.param(0, 0, id="zero-over-zero"),
        pytest.param(1, 2, id="overwrite"),
        pytest.param(1, 1, id="same-value"),
        pytest.param(1, 0, id="clear"),
        pytest.param(2**256 - 1, 2**256 - 1, id="max-over-max"),
    ],
)
# Giving an account code is a pre-state only a filled test can hold.
@pytest.mark.pre_alloc_mutable
def test_vouch_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    existing: int,
    new: int,
) -> None:
    """
    Test that `VOUCH` costs `VOUCH_GAS` whatever the key holds and whatever
    is written, unlike `SSTORE`.
    """
    signer = pre.fund_eoa(code=VOUCH_CODE)
    key = vouch_key(signed_input(signer))

    storage = Storage()
    caller = pre.deploy_contract(
        LOAD_INPUT
        # This call also warms the signer for the metered one.
        + Op.POP(write_vouch(signer, key, value=existing))
        + store_metered_call(
            storage,
            fork,
            write_vouch(signer, key, value=new, call_opcode=WARM_CALL),
            gas_consumed=vouch_code_gas(fork),
            success=True,
            label="vouch",
        )
        + store_recovery(storage, signer if new else SENTINEL, label="after"),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller, data=signed_input(signer), sender=pre.fund_eoa()
    )

    state_test(pre=pre, post={caller: Account(storage=storage)}, tx=tx)


@pytest.mark.parametrize(
    "gas_delta,vouches",
    [
        pytest.param(1, True, id="one-spare"),
        pytest.param(0, True, id="exact"),
        pytest.param(-1, False, id="minus-one"),
        # Everything but the price of `VOUCH` itself.
        pytest.param(-Spec.VOUCH_GAS, False, id="operands-only"),
    ],
)
@pytest.mark.pre_alloc_mutable
def test_vouch_gas_boundary(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_delta: int,
    vouches: bool,
) -> None:
    """
    Test that `VOUCH` writes with exactly `VOUCH_GAS`, and with one gas
    less halts for out of gas, spending what the call was given and
    writing nothing.
    """
    signer = pre.fund_eoa(code=VOUCH_CODE)
    key = vouch_key(signed_input(signer))
    call_gas = vouch_code_gas(fork) + gas_delta

    storage = Storage()
    caller = pre.deploy_contract(
        LOAD_INPUT
        + Op.POP(Op.BALANCE(signer))
        + store_metered_call(
            storage,
            fork,
            write_vouch(signer, key, call_opcode=WARM_CALL, gas=call_gas),
            gas_consumed=vouch_code_gas(fork) if vouches else call_gas,
            success=vouches,
            label="vouch",
        )
        + store_recovery(
            storage, signer if vouches else SENTINEL, label="after"
        ),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller, data=signed_input(signer), sender=pre.fund_eoa()
    )

    state_test(pre=pre, post={caller: Account(storage=storage)}, tx=tx)


@pytest.mark.pre_alloc_mutable
def test_vouch_with_call_stipend(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that `VOUCH` runs on the stipend of a call that transfers value
    and forwards no gas, as `TSTORE` does and `SSTORE` does not.
    """
    signer = pre.fund_eoa(code=VOUCH_CODE)
    key = vouch_key(signed_input(signer))

    storage = Storage()
    caller = pre.deploy_contract(
        LOAD_INPUT
        + Op.SSTORE(
            storage.store_next(1, "vouch_call"),
            write_vouch(signer, key, gas=0, call_value=1),
        )
        + store_recovery(storage, signer, label="vouched"),
        storage=storage.canary(),
        balance=1,
    )

    tx = Transaction(
        to=caller, data=signed_input(signer), sender=pre.fund_eoa()
    )

    state_test(pre=pre, post={caller: Account(storage=storage)}, tx=tx)


@pytest.mark.parametrize(
    "stack_items,vouches",
    [
        pytest.param(0, False, id="empty-stack"),
        # The key alone: a client reading a missing value as non-zero
        # would vouch.
        pytest.param(1, False, id="key-only"),
        pytest.param(2, True, id="key-and-value"),
        # `VOUCH` pops two items and leaves the rest.
        pytest.param(3, True, id="one-item-below"),
    ],
)
@pytest.mark.pre_alloc_mutable
def test_vouch_stack_underflow(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    stack_items: int,
    vouches: bool,
) -> None:
    """
    Test that `VOUCH` halts exceptionally on a stack of fewer than two
    items, spending all gas of the call and writing nothing.
    """
    # The key is pushed last, so it is on top of whatever else is there.
    operands = Bytecode()
    for _ in range(stack_items):
        operands += Op.CALLDATALOAD(0)
    signer_code = operands + Op.VOUCH + Op.STOP
    signer = pre.fund_eoa(code=signer_code)
    key = vouch_key(signed_input(signer))

    storage = Storage()
    caller = pre.deploy_contract(
        LOAD_INPUT
        + Op.POP(Op.BALANCE(signer))
        + store_metered_call(
            storage,
            fork,
            write_vouch(
                signer, key, call_opcode=WARM_CALL, gas=HALTING_CALL_GAS
            ),
            gas_consumed=(
                operands.gas_cost(fork) + Spec.VOUCH_GAS
                if vouches
                else HALTING_CALL_GAS
            ),
            success=vouches,
            label="vouch",
        )
        + store_recovery(
            storage, signer if vouches else SENTINEL, label="after"
        ),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller, data=signed_input(signer), sender=pre.fund_eoa()
    )

    state_test(pre=pre, post={caller: Account(storage=storage)}, tx=tx)


@pytest.mark.parametrize(
    "route",
    [
        pytest.param("staticcall", id="staticcall"),
        # The static context reaches the calls below it.
        pytest.param("staticcall-call", id="staticcall-call"),
        pytest.param("staticcall-delegatecall", id="staticcall-delegatecall"),
        pytest.param("staticcall-callcode", id="staticcall-callcode"),
    ],
)
@pytest.mark.parametrize(
    "value",
    [
        pytest.param(1, id="set"),
        # Writing zero over zero changes nothing and still halts.
        pytest.param(0, id="zero"),
    ],
)
@pytest.mark.pre_alloc_mutable
def test_vouch_in_static_context(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    route: str,
    value: int,
) -> None:
    """
    Test that `VOUCH` halts exceptionally in a static context, spending
    all gas of the call that executes it and writing nothing, also when it
    would write zero.
    """
    forward = Op.CALLDATACOPY(0, 0, VOUCH_ARGS_SIZE)
    signer_storage = Storage()
    static_target: Address
    if route == "staticcall":
        signer = pre.fund_eoa(code=VOUCH_CODE)
        static_target = signer
    elif route == "staticcall-call":
        # A relay passes the write on to the signer and returns whether
        # the signer's call succeeded.
        signer = pre.fund_eoa(code=VOUCH_CODE)
        static_target = pre.deploy_contract(
            forward
            + Op.MSTORE(
                0,
                Op.CALL(
                    gas=HALTING_CALL_GAS,
                    address=signer,
                    args_offset=0,
                    args_size=VOUCH_ARGS_SIZE,
                ),
            )
            + Op.RETURN(0, 32)
        )
    elif route in ("staticcall-delegatecall", "staticcall-callcode"):
        # The signer runs `VOUCH_CODE` in its own context and returns
        # whether that call succeeded.
        call_opcode = (
            Op.DELEGATECALL
            if route == "staticcall-delegatecall"
            else Op.CALLCODE
        )
        signer = pre.fund_eoa(
            code=forward
            + Op.MSTORE(
                0,
                call_opcode(
                    gas=HALTING_CALL_GAS,
                    address=pre.deploy_contract(VOUCH_CODE),
                    args_offset=0,
                    args_size=VOUCH_ARGS_SIZE,
                ),
            )
            + Op.RETURN(0, 32)
        )
        static_target = signer
    else:
        raise ValueError(f"unknown route: {route}")
    key = vouch_key(signed_input(signer))

    storage = Storage()
    write_args = Op.MSTORE(VOUCH_ARGS_OFFSET, key) + Op.MSTORE(
        VOUCH_ARGS_OFFSET + 32, value
    )
    if route == "staticcall":
        # The halt is in the called code itself, so the call fails and
        # spends everything it was given.
        static_write = Op.POP(Op.BALANCE(signer)) + store_metered_call(
            storage,
            fork,
            write_vouch(
                signer,
                key,
                value=value,
                call_opcode=Op.STATICCALL.with_metadata(address_warm=True),
                gas=HALTING_CALL_GAS,
            ),
            gas_consumed=HALTING_CALL_GAS,
            success=False,
            label="static_write",
        )
    else:
        # The called code survives the halt of the call it makes and
        # returns that call's flag over the output word.
        static_write = (
            write_args
            + Op.SSTORE(
                storage.store_next(1, "static_call"),
                Op.STATICCALL(
                    gas=Op.GAS,
                    address=static_target,
                    args_offset=VOUCH_ARGS_OFFSET,
                    args_size=VOUCH_ARGS_SIZE,
                    ret_offset=VOUCH_ARGS_OFFSET,
                    ret_size=32,
                ),
            )
            + Op.SSTORE(
                storage.store_next(0, "inner_call"),
                Op.MLOAD(VOUCH_ARGS_OFFSET),
            )
        )
    caller = pre.deploy_contract(
        LOAD_INPUT
        + static_write
        + store_recovery(storage, SENTINEL, label="after_static")
        # Outside the static context the same write goes through.
        + Op.SSTORE(
            storage.store_next(1, "write"),
            write_vouch(static_target, key),
        )
        + store_recovery(storage, signer, label="after_write"),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller, data=signed_input(signer), sender=pre.fund_eoa()
    )

    state_test(
        pre=pre,
        post={
            caller: Account(storage=storage),
            signer: Account(storage=signer_storage),
        },
        tx=tx,
    )


# Init code that vouches is built in memory, as the key is call data:
# `PUSH32 value, PUSH32 key, VOUCH, STOP`.
INITCODE_SIZE = 1 + 32 + 1 + 32 + 2
BUILD_VOUCHING_INITCODE = (
    Op.MSTORE8(0, Op.PUSH32.int())
    + Op.MSTORE(1, Op.CALLDATALOAD(32))
    + Op.MSTORE8(33, Op.PUSH32.int())
    + Op.MSTORE(34, Op.CALLDATALOAD(0))
    + Op.MSTORE8(66, Op.VOUCH.int())
    + Op.MSTORE8(67, Op.STOP.int())
)


@pytest.mark.parametrize(
    "route,vouches",
    [
        pytest.param("delegatecall-delegatecall", True, id="nested-delegate"),
        pytest.param("callcode-delegatecall", True, id="callcode-delegate"),
        pytest.param("delegatecall-callcode", True, id="delegate-callcode"),
        # The call in the middle moves the write to the called account.
        pytest.param("delegatecall-call", False, id="delegate-call"),
        # In init code the executing account is the account being created.
        pytest.param("create", False, id="create"),
        pytest.param("create2", False, id="create2"),
    ],
)
@pytest.mark.pre_alloc_mutable
def test_vouch_executing_account(
    state_test: StateTestFiller,
    pre: Alloc,
    route: str,
    vouches: bool,
) -> None:
    """
    Test that `VOUCH` writes to the account whose storage `SSTORE` would
    write to: the signer's through nested `DELEGATECALL` and `CALLCODE`,
    and another account's once a `CALL` or a creation is in between.
    """
    forward = Op.CALLDATACOPY(0, 0, VOUCH_ARGS_SIZE)

    def run(call_opcode: Op, target: Address) -> Bytecode:
        return forward + Op.SSTORE(
            0,
            call_opcode(
                gas=Op.GAS,
                address=target,
                args_offset=0,
                args_size=VOUCH_ARGS_SIZE,
            ),
        )

    call_opcodes = {
        "call": Op.CALL,
        "delegatecall": Op.DELEGATECALL,
        "callcode": Op.CALLCODE,
    }
    if route == "create":
        signer_code = BUILD_VOUCHING_INITCODE + Op.SSTORE(
            0, Op.ISZERO(Op.ISZERO(Op.CREATE(0, 0, INITCODE_SIZE)))
        )
    elif route == "create2":
        signer_code = BUILD_VOUCHING_INITCODE + Op.SSTORE(
            0, Op.ISZERO(Op.ISZERO(Op.CREATE2(0, 0, INITCODE_SIZE, 0)))
        )
    else:
        outer, inner = route.split("-")
        helper = pre.deploy_contract(VOUCH_CODE)
        # In the signer's context, the middle code's `SSTORE` and its
        # helper's `VOUCH` both write to the signer. The signer drops
        # the result of its own call, so its storage keeps the result of
        # the middle's call of the helper, and keeps nothing if its own
        # call fails.
        middle = pre.deploy_contract(run(call_opcodes[inner], helper))
        signer_code = forward + Op.POP(
            call_opcodes[outer](
                gas=Op.GAS,
                address=middle,
                args_offset=0,
                args_size=VOUCH_ARGS_SIZE,
            )
        )
    signer = pre.fund_eoa(code=signer_code)
    key = vouch_key(signed_input(signer))

    storage = Storage()
    caller = pre.deploy_contract(
        LOAD_INPUT
        + Op.SSTORE(
            storage.store_next(1, "signer_call"), write_vouch(signer, key)
        )
        + store_recovery(
            storage, signer if vouches else SENTINEL, label="recovery"
        ),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller, data=signed_input(signer), sender=pre.fund_eoa()
    )

    state_test(
        pre=pre,
        post={
            caller: Account(storage=storage),
            # The creation, or the call that reached the helper,
            # succeeded.
            signer: Account(storage={0: 1}),
        },
        tx=tx,
    )


@pytest.mark.parametrize(
    "vouched,transient",
    [
        # `VOUCH` writes nothing `TLOAD` reads, and a `TSTORE` of zero
        # does not clear the vouch.
        pytest.param(1, 0, id="vouch-only"),
        # A value in transient storage under the vouch key is no vouch.
        pytest.param(0, 1, id="tstore-only"),
        pytest.param(2, 3, id="both"),
    ],
)
@pytest.mark.pre_alloc_mutable
def test_vouch_storage_separate_from_transient_storage(
    state_test: StateTestFiller,
    pre: Alloc,
    vouched: int,
    transient: int,
) -> None:
    """
    Test that vouch storage and transient storage hold separate values
    under the same key of the same account: `TLOAD` returns what `TSTORE`
    wrote, and ecrecover follows what `VOUCH` wrote.
    """
    # The signer writes its second call data word to vouch storage and
    # its third to transient storage, both under the key in the first.
    # It stores what `TLOAD` returns after each write, plus one to tell
    # zero from unset: the `TSTORE` would hide a `VOUCH` that also wrote
    # to transient storage.
    signer_storage = Storage()
    signer = pre.fund_eoa(
        code=Op.VOUCH(Op.CALLDATALOAD(0), Op.CALLDATALOAD(32))
        + Op.SSTORE(
            signer_storage.store_next(1, "tload_after_vouch"),
            Op.ADD(Op.TLOAD(Op.CALLDATALOAD(0)), 1),
        )
        + Op.TSTORE(Op.CALLDATALOAD(0), Op.CALLDATALOAD(64))
        + Op.SSTORE(
            signer_storage.store_next(transient + 1, "tload"),
            Op.ADD(Op.TLOAD(Op.CALLDATALOAD(0)), 1),
        )
    )
    key = vouch_key(signed_input(signer))

    storage = Storage()
    caller = pre.deploy_contract(
        LOAD_INPUT
        + Op.MSTORE(VOUCH_ARGS_OFFSET, key)
        + Op.MSTORE(VOUCH_ARGS_OFFSET + 32, vouched)
        + Op.MSTORE(VOUCH_ARGS_OFFSET + 64, transient)
        + Op.SSTORE(
            storage.store_next(1, "signer_call"),
            Op.CALL(
                gas=Op.GAS,
                address=signer,
                args_offset=VOUCH_ARGS_OFFSET,
                args_size=VOUCH_ARGS_SIZE + 32,
            ),
        )
        + store_recovery(
            storage, signer if vouched else SENTINEL, label="recovery"
        ),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller, data=signed_input(signer), sender=pre.fund_eoa()
    )

    state_test(
        pre=pre,
        post={
            caller: Account(storage=storage),
            signer: Account(storage=signer_storage),
        },
        tx=tx,
    )


@pytest.mark.pre_alloc_mutable
def test_vouch_operand_order(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that `VOUCH` takes the key from the top of the stack and the
    value from below it, and leaves the items under them: with the key of
    a second signature as the value, only the first signature is vouched.
    """
    marker = 0x42
    # A marker under the two operands, stored once `VOUCH` has run.
    signer = pre.fund_eoa(
        code=Op.PUSH1(marker)
        + Op.CALLDATALOAD(32)
        + Op.CALLDATALOAD(0)
        + Op.VOUCH
        + Op.PUSH0
        + Op.SSTORE
    )
    as_key = signed_input(signer)
    as_value = EcrecoverInput(1, *signer.sign_digest(Hash(1)))

    storage = Storage()
    caller = pre.deploy_contract(
        Op.SSTORE(
            storage.store_next(1, "signer_call"),
            write_vouch(signer, vouch_key(as_key), value=vouch_key(as_value)),
        )
        + LOAD_INPUT
        + store_recovery(storage, signer, label="key")
        + Op.CALLDATACOPY(0, INPUT_SIZE, INPUT_SIZE)
        + store_recovery(storage, SENTINEL, label="value"),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller,
        data=bytes(as_key) + bytes(as_value),
        sender=pre.fund_eoa(),
    )

    state_test(
        pre=pre,
        post={
            caller: Account(storage=storage),
            signer: Account(storage={0: marker}),
        },
        tx=tx,
    )


def test_vouch_clear_no_refund(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Test that clearing a vouch refunds nothing and that `VOUCH` charges no
    state gas: a transaction that sets, overwrites and clears vouches uses
    its intrinsic gas plus `VOUCH_GAS` per write.
    """
    writes = [(1, 1), (1, 2), (1, 0), (2, 2**256 - 1), (2, 0), (3, 0)]
    code = Bytecode()
    for key, value in writes:
        code += Op.VOUCH(key, value)
    code += Op.STOP
    operands = Bytecode()
    for key, value in writes:
        operands += Op.PUSH32(value) + Op.PUSH32(key)
    assert code.gas_cost(fork) == (
        operands.gas_cost(fork) + len(writes) * Spec.VOUCH_GAS
    )
    assert code.state_cost(fork) == 0
    contract = pre.deploy_contract(code)

    intrinsic_gas = fork.transaction_intrinsic_cost_calculator()(
        return_cost_deducted_prior_execution=True
    )
    gas_used = intrinsic_gas + code.gas_cost(fork)
    assert gas_used > fork.transaction_data_floor_cost_calculator()(
        data=b""
    ), "the floor hides the gas of the writes"

    tx = Transaction(
        to=contract,
        # A spare budget, so that a refund or a further charge shows.
        gas_limit=gas_used + 100_000,
        sender=pre.fund_eoa(),
        expected_receipt=TransactionReceipt(
            status=1, cumulative_gas_used=gas_used
        ),
    )

    state_test(pre=pre, post={contract: Account(storage={})}, tx=tx)


@pytest.mark.parametrize(
    "vouch_first",
    [
        pytest.param(True, id="vouch-then-selfdestruct"),
        pytest.param(False, id="selfdestruct-then-vouch"),
    ],
)
@pytest.mark.pre_alloc_mutable
def test_vouch_with_selfdestruct(
    state_test: StateTestFiller,
    pre: Alloc,
    vouch_first: bool,
) -> None:
    """
    Test that a signer which executes `SELFDESTRUCT` in the transaction,
    before or after it vouches, is still returned: the account existed
    before the transaction, so it keeps its code, and its vouch storage is
    neither cleared nor closed to later writes.

    The outcome is the same with and without EIP-4758, which only stops
    the deletion of an account created in the same transaction: no key
    recovers to such an account, so it cannot be a signer.
    """
    # Without call data the signer self-destructs, with it it vouches.
    signer_code = Conditional(
        condition=Op.CALLDATASIZE,
        if_true=VOUCH_CODE,
        if_false=Op.SELFDESTRUCT(Op.CALLER),
    )
    signer = pre.fund_eoa(code=signer_code)
    key = vouch_key(signed_input(signer))

    storage = Storage()
    steps = [
        Op.SSTORE(
            storage.store_next(1, "vouch_call"), write_vouch(signer, key)
        ),
        Op.SSTORE(
            storage.store_next(1, "selfdestruct_call"),
            Op.CALL(gas=Op.GAS, address=signer),
        ),
    ]
    if not vouch_first:
        steps.reverse()
    caller = pre.deploy_contract(
        LOAD_INPUT
        + sum(steps, Bytecode())
        + store_recovery(storage, signer, label="recovery"),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller, data=signed_input(signer), sender=pre.fund_eoa()
    )

    state_test(
        pre=pre,
        post={
            caller: Account(storage=storage),
            signer: Account(code=signer_code),
        },
        tx=tx,
    )
