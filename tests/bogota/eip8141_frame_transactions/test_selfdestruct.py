"""
`SELFDESTRUCT` in frame transactions, under
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

`SELFDESTRUCT` is disabled in frame transactions: it reverts the current
call before it reads the stack or charges gas, whether the account was
created in the transaction or before it. Deleting a sender created in the
transaction would reset the nonce that binds the transaction to one
inclusion, so the same transaction would be valid again.
"""

from typing import Any, Dict

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    BlockAccessListExpectation,
    Bytecode,
    CodeGasMeasure,
    Fork,
    Frame,
    FrameOutcome,
    Initcode,
    Op,
    StateTestFiller,
    Transaction,
    compute_create_address,
)
from execution_testing import Macros as Om

from .spec import ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")

SLOT_STORED = 0x01
"""Storage slot the self-destructing contract holds a value in."""

SLOT_BEFORE = 0x02
"""
Storage slot the self-destructing contract sets right before its
`SELFDESTRUCT`, which its revert undoes.
"""

SLOT_CREATED = 0x01
"""Storage slot of the caller recording the address it created."""

SLOT_CALL_RESULT = 0x02
"""Storage slot of the caller recording the result of its call."""

SLOT_CREATE_GAS = 0x03
"""Storage slot of the factory recording the gas its create spent."""

SLOT_CALL_GAS = 0x04
"""Storage slot of the factory recording the gas its call spent."""

SLOT_EXECUTED = 0x01
"""Storage slot the last frame's target sets once it runs."""

ENDOWMENT = 7
"""Wei the self-destructing contract holds."""

FRAME_GAS = dict(gas_limit=1_000_000, state_gas_limit=2_000_000)
"""Budgets of the frames that create and call the contract."""

FRAME_MODES = pytest.mark.parametrize("mode", ["sender", "default"])


def frame(mode: str, target: Address, **fields: Any) -> Frame:
    """Return a frame of `mode` that calls `target`."""
    if mode == "sender":
        return Frame.sender(target=target, **FRAME_GAS, **fields)
    return Frame.default(target=target, **FRAME_GAS, **fields)


@FRAME_MODES
@pytest.mark.parametrize(
    "beneficiary_source",
    ["other", "self", "none"],
    ids=["to_other", "to_self", "empty_stack"],
)
@pytest.mark.parametrize("via", ["frame", "call", "staticcall"])
def test_selfdestruct_reverts_existing_account(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    mode: str,
    beneficiary_source: str,
    via: str,
) -> None:
    """
    Run `SELFDESTRUCT` in a contract created before the transaction, as
    a frame's target or through a call or static call from it.

    It reverts before it reads the stack or charges gas, so an empty
    stack, a static call and a call leaving it less than its base cost
    all revert alike: the contract's store right before it is undone,
    the contract keeps its balance, the beneficiary receives nothing and
    the call returns 0 with its unspent gas and no return data. Only the
    reverting frame or call fails, so the last frame still runs.
    """
    beneficiary = pre.fund_eoa(amount=1)
    # The callee of a static call skips the store, which would halt.
    before_selfdestruct = (
        Bytecode() if via == "staticcall" else Op.SSTORE(SLOT_BEFORE, 1)
    )
    if beneficiary_source == "other":
        before_selfdestruct += Op.PUSH20[beneficiary]
    elif beneficiary_source == "self":
        before_selfdestruct += Op.ADDRESS
    code = before_selfdestruct + Op.SELFDESTRUCT
    contract = pre.deploy_contract(
        code, balance=ENDOWMENT, storage={SLOT_STORED: 1}
    )
    last_code = Op.SSTORE(SLOT_EXECUTED, 1)
    last = pre.deploy_contract(last_code)
    post = {
        contract: Account(
            code=code, balance=ENDOWMENT, storage={SLOT_STORED: 1}
        ),
        beneficiary: Account(balance=1),
        last: Account(storage={SLOT_EXECUTED: 1}),
    }

    if via != "frame":
        call_opcode = Op.STATICCALL if via == "staticcall" else Op.CALL
        # Leaves the `SELFDESTRUCT` less gas than its base cost, and
        # records any return data in the result.
        call_gas = (
            before_selfdestruct.execution_cost(fork)
            + fork.gas_costs().OPCODE_SELFDESTRUCT_BASE
            - 1
        )
        caller_code = Op.SSTORE(
            SLOT_CALL_RESULT,
            call_opcode(gas=call_gas, address=contract)
            + Op.RETURNDATASIZE
            + Op.OR,
            new_value=0,
        )
        caller = pre.deploy_contract(caller_code)
        post[caller] = Account(storage={SLOT_CALL_RESULT: 0})
        # The revert hands the call's unspent gas back, so the frame
        # spends only what ran before the `SELFDESTRUCT`.
        destructing_frame = frame(
            mode,
            caller,
            code=caller_code,
            execution_gas=(caller_code + before_selfdestruct).execution_cost(
                fork
            ),
        )
    else:
        destructing_frame = frame(
            mode,
            contract,
            code=before_selfdestruct,
            outcome=FrameOutcome.REVERT,
        )

    state_test(
        pre=pre,
        tx=Transaction(
            sender=pre.fund_eoa(),
            frames=[
                Frame.verify(),
                destructing_frame,
                Frame.sender(target=last, code=last_code),
            ],
        ).resolve_frames(fork),
        post=post,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={beneficiary: None}
        ),
    )


@FRAME_MODES
@pytest.mark.with_all_create_opcodes
@pytest.mark.parametrize("destruct_in", ["creating_frame", "later_frame"])
def test_selfdestruct_reverts_created_account(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    mode: str,
    create_opcode: Op,
    destruct_in: str,
) -> None:
    """
    Create a contract in a frame and run its `SELFDESTRUCT`, through a
    call in that frame or as the target of a later frame.

    Outside a frame transaction `SELFDESTRUCT` would delete the contract,
    since the transaction created it. Here it reverts: the contract's
    store right before it is undone, a call to it gets its unspent gas
    back, and the contract keeps its code, nonce, storage and balance.
    """
    beneficiary = pre.fund_eoa(amount=1)
    before_selfdestruct = Op.SSTORE(SLOT_BEFORE, 1) + Op.PUSH20[beneficiary]
    deploy_code = before_selfdestruct + Op.SELFDESTRUCT
    initcode = Initcode(
        deploy_code=deploy_code,
        initcode_prefix=Op.SSTORE(SLOT_STORED, 1),
    )
    in_creating_frame = destruct_in == "creating_frame"
    factory_code = Om.MSTORE(bytes(initcode), 0) + Op.SSTORE(
        SLOT_CREATED,
        create_opcode(value=ENDOWMENT, offset=0, size=len(initcode)),
    )
    # The create warms the created account, and the store recording it
    # warms its slot.
    call = Op.SSTORE(
        SLOT_CALL_RESULT,
        Op.CALL(
            address=Op.SLOAD(SLOT_CREATED, key_warm=True),
            address_warm=True,
        ),
        new_value=0,
    )
    if in_creating_frame:
        factory_code += CodeGasMeasure(code=call, sstore_key=SLOT_CALL_GAS)
    factory = pre.deploy_contract(factory_code, balance=ENDOWMENT)
    created = compute_create_address(
        address=factory,
        nonce=1,
        salt=0,
        initcode=initcode,
        opcode=create_opcode,
    )

    frames = [Frame.verify(), frame(mode, factory)]
    factory_storage: Dict[int, int] = {SLOT_CREATED: int.from_bytes(created)}
    if in_creating_frame:
        factory_storage[SLOT_CALL_RESULT] = 0
        # The revert hands the call's unspent gas back.
        factory_storage[SLOT_CALL_GAS] = (
            call + before_selfdestruct
        ).execution_cost(fork)
    else:
        frames.append(frame(mode, created))

    state_test(
        pre=pre,
        tx=Transaction(sender=pre.fund_eoa(), frames=frames),
        post={
            factory: Account(storage=factory_storage, balance=0),
            created: Account(
                code=deploy_code,
                nonce=1,
                storage={SLOT_STORED: 1},
                balance=ENDOWMENT,
            ),
            beneficiary: Account(balance=1),
        },
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={beneficiary: None}
        ),
    )


@FRAME_MODES
@pytest.mark.with_all_create_opcodes
def test_selfdestruct_reverts_in_initcode(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    mode: str,
    create_opcode: Op,
) -> None:
    """
    Create a contract whose initcode runs `SELFDESTRUCT`.

    The initcode reverts before `SELFDESTRUCT` charges gas, so the create
    returns 0 with its unspent gas: nothing is deployed, the endowment
    stays with the factory, and the beneficiary receives nothing.
    """
    beneficiary = pre.fund_eoa(amount=1)
    before_selfdestruct = Op.SSTORE(SLOT_STORED, 1) + Op.PUSH20[beneficiary]
    initcode = before_selfdestruct + Op.SELFDESTRUCT
    create = Op.SSTORE(
        SLOT_CREATED,
        create_opcode(
            value=ENDOWMENT,
            offset=0,
            size=len(initcode),
            init_code_size=len(initcode),
        ),
        new_value=0,
    )
    factory = pre.deploy_contract(
        Om.MSTORE(bytes(initcode), 0)
        + CodeGasMeasure(code=create, sstore_key=SLOT_CREATE_GAS),
        balance=ENDOWMENT,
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
        tx=Transaction(
            sender=pre.fund_eoa(),
            frames=[Frame.verify(), frame(mode, factory)],
        ),
        post={
            factory: Account(
                nonce=2,
                storage={
                    SLOT_CREATED: 0,
                    # The revert hands the initcode's unspent gas back.
                    SLOT_CREATE_GAS: (
                        create + before_selfdestruct
                    ).execution_cost(fork),
                },
                balance=ENDOWMENT,
            ),
            created: Account.NONEXISTENT,
            beneficiary: Account(balance=1),
        },
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={beneficiary: None}
        ),
    )
