"""
Tests use of set-code transactions from EIP-7702.

Tests use of set-code transactions from
[EIP-7702: Set EOA account code for one transaction](https://eips.ethereum.org/EIPS/eip-7702).
"""

from enum import StrEnum
from hashlib import sha256
from itertools import count
from typing import List

import pytest
from execution_testing import (
    AccessList,
    Account,
    Address,
    Alloc,
    AuthorizationTuple,
    BalAccountExpectation,
    BalBalanceChange,
    BalCodeChange,
    BalNonceChange,
    BalStorageChange,
    BalStorageSlot,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    BuilderPQRegistrationRequest,
    Bytecode,
    Bytes,
    ChainConfig,
    CodeGasMeasure,
    Conditional,
    EIPChecklist,
    Environment,
    FeeSystemContractRequest,
    Fork,
    Hash,
    Header,
    Initcode,
    Op,
    ParameterSet,
    RecipientType,
    Requests,
    StateTestFiller,
    Storage,
    Transaction,
    TransactionException,
    TransactionReceipt,
    ValidatorPQRegistrationRequest,
    add_kzg_version,
    call_return_code,
    compute_create_address,
    max_count_with_gas_limit,
)
from execution_testing import Macros as Om
from execution_testing.base_types import HexNumber
from execution_testing.test_types import ChainConfigDefaults

from ...amsterdam.eip7708_eth_transfer_logs.spec import transfer_log
from ...cancun.eip4844_blobs.spec import Spec as Spec4844
from ..eip7685_general_purpose_el_requests.test_multi_type_requests import (
    REQUEST_TYPE_BY_ADDRESS,
)
from .helpers import (
    AddressType,
    CodeAt,
    place_code_at,
    with_code_at_precompile,
)
from .spec import Spec, ref_spec_7702

REFERENCE_SPEC_GIT_PATH = ref_spec_7702.git_path
REFERENCE_SPEC_VERSION = ref_spec_7702.version

pytestmark = pytest.mark.valid_from("Prague")

auth_account_start_balance = 0


@pytest.mark.parametrize(
    "tx_value",
    [0, 1],
)
@pytest.mark.parametrize(
    "suffix,succeeds",
    [
        pytest.param(Op.STOP, True, id="stop"),
        pytest.param(Op.RETURN(0, 0), True, id="return"),
        pytest.param(Op.REVERT, False, id="revert"),
        pytest.param(Op.INVALID, False, id="invalid"),
        pytest.param(Om.OOG, False, id="out-of-gas"),
    ],
)
def test_self_sponsored_set_code(
    state_test: StateTestFiller,
    pre: Alloc,
    suffix: Bytecode,
    succeeds: bool,
    tx_value: int,
) -> None:
    """
    Test the executing a self-sponsored set-code transaction.

    The transaction is sent to the sender, and the sender is the signer of the
    only authorization tuple in the authorization list.

    The authorization tuple has a nonce of 1 because the self-sponsored
    transaction increases the nonce of the sender from zero to one first.

    The expected nonce at the end of the transaction is 2.
    """
    storage = Storage()
    sender = pre.fund_eoa()

    set_code = (
        Op.SSTORE(storage.store_next(sender), Op.ORIGIN)
        + Op.SSTORE(storage.store_next(sender), Op.CALLER)
        + Op.SSTORE(storage.store_next(tx_value), Op.CALLVALUE)
        + suffix
    )
    set_code_to_address = pre.deploy_contract(
        set_code,
    )

    tx = Transaction(
        to=sender,
        value=tx_value,
        authorization_list=[
            AuthorizationTuple(
                address=set_code_to_address,
                nonce=1,
                signer=sender,
            ),
        ],
        sender=sender,
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            set_code_to_address: Account(storage=dict.fromkeys(storage, 0)),
            sender: Account(
                nonce=2,
                code=Spec.delegation_designation(set_code_to_address),
                storage=storage if succeeds else {},
            ),
        },
    )


@pytest.mark.parametrize(
    "eoa_balance,self_sponsored",
    [
        pytest.param(0, False, id="zero_balance_authority"),
        pytest.param(1, False, id="one_wei_balance_authority"),
        pytest.param(None, True, id="self_sponsored_tx"),
    ],
)
@pytest.mark.parametrize(
    "tx_value",
    [0, 1],
)
@pytest.mark.parametrize(
    "suffix,succeeds",
    [
        pytest.param(Op.STOP, True, id="stop"),
        pytest.param(Op.RETURN(0, 0), True, id="return"),
        pytest.param(Op.REVERT(0, 0), False, id="revert"),
        pytest.param(Op.INVALID, False, id="invalid"),
        pytest.param(Om.OOG + Op.STOP, False, id="out-of-gas"),
    ],
)
def test_set_code_to_sstore(
    state_test: StateTestFiller,
    pre: Alloc,
    suffix: Bytecode,
    succeeds: bool,
    tx_value: int,
    eoa_balance: int,
    self_sponsored: bool,
) -> None:
    """Test the executing a simple SSTORE in a set-code transaction."""
    storage = Storage()
    if self_sponsored:
        sender = pre.fund_eoa()
        auth_signer = sender
    else:
        auth_signer = pre.fund_eoa(eoa_balance)
        sender = pre.fund_eoa()

    set_code = (
        Op.SSTORE(storage.store_next(sender), Op.ORIGIN)
        + Op.SSTORE(storage.store_next(sender), Op.CALLER)
        + Op.SSTORE(storage.store_next(tx_value), Op.CALLVALUE)
        + suffix
    )
    set_code_to_address = pre.deploy_contract(
        set_code,
    )

    tx = Transaction(
        to=auth_signer,
        value=tx_value,
        authorization_list=[
            AuthorizationTuple(
                address=set_code_to_address,
                nonce=1 if self_sponsored else 0,
                signer=auth_signer,
            ),
        ],
        sender=sender,
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            set_code_to_address: Account(
                storage=dict.fromkeys(storage, 0),
            ),
            auth_signer: Account(
                nonce=2 if self_sponsored else 1,
                code=Spec.delegation_designation(set_code_to_address),
                storage=storage if succeeds else {},
            ),
        },
    )


def test_set_code_to_non_empty_storage_non_zero_nonce(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """Test the setting the code to an account that has non-empty storage."""
    auth_signer = pre.fund_eoa(
        amount=0,
        storage=Storage({0: 1}),  # type: ignore
    )
    sender = pre.fund_eoa()

    set_code = Op.SSTORE(0, Op.ADD(Op.SLOAD(0), 1)) + Op.STOP
    set_code_to_address = pre.deploy_contract(
        set_code,
    )

    tx = Transaction(
        to=auth_signer,
        value=0,
        authorization_list=[
            AuthorizationTuple(
                address=set_code_to_address,
                nonce=auth_signer.nonce,
                signer=auth_signer,
            ),
        ],
        sender=sender,
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            set_code_to_address: Account(
                storage={},
            ),
            auth_signer: Account(
                storage={0: 2},
            ),
        },
    )


@pytest.mark.parametrize(
    "access_list_in_tx",
    [
        pytest.param(None, id=""),
        pytest.param("sender", id="sender_in_access_list"),
        pytest.param("auth_signer", id="auth_signer_in_access_list"),
    ],
)
def test_set_code_to_sstore_then_sload(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    access_list_in_tx: str | None,
) -> None:
    """
    Test the executing a simple SSTORE then SLOAD in two separate set-code
    transactions.
    """
    auth_signer = pre.fund_eoa(auth_account_start_balance)
    sender = pre.fund_eoa()

    storage_key_1 = 0x1
    storage_key_2 = 0x2
    storage_value = 0x1234

    set_code_1 = Op.SSTORE(storage_key_1, storage_value) + Op.STOP
    set_code_1_address = pre.deploy_contract(set_code_1)

    set_code_2 = (
        Op.SSTORE(storage_key_2, Op.ADD(Op.SLOAD(storage_key_1), 1)) + Op.STOP
    )
    set_code_2_address = pre.deploy_contract(set_code_2)

    tx_1 = Transaction(
        to=auth_signer,
        value=0,
        authorization_list=[
            AuthorizationTuple(
                address=set_code_1_address,
                nonce=0,
                signer=auth_signer,
            ),
        ],
        sender=sender,
    )

    access_list = (
        [
            AccessList(
                address=sender
                if access_list_in_tx == "sender"
                else auth_signer,
                storage_keys=[Hash(storage_key_1)],
            )
        ]
        if access_list_in_tx
        else []
    )
    tx_2 = Transaction(
        to=auth_signer,
        value=0,
        authorization_list=[
            AuthorizationTuple(
                address=set_code_2_address,
                nonce=1,
                signer=auth_signer,
            ),
        ],
        access_list=access_list,
        sender=sender,
    )

    block = Block(
        txs=[tx_1, tx_2],
    )

    blockchain_test(
        pre=pre,
        post={
            auth_signer: Account(
                nonce=2,
                code=Spec.delegation_designation(set_code_2_address),
                storage={
                    storage_key_1: storage_value,
                    storage_key_2: storage_value + 1,
                },
            ),
        },
        blocks=[block],
    )


@pytest.mark.parametrize(
    "return_opcode",
    [
        Op.RETURN,
        Op.REVERT,
    ],
)
@pytest.mark.with_all_call_opcodes
def test_set_code_to_tstore_reentry(
    state_test: StateTestFiller,
    pre: Alloc,
    call_opcode: Op,
    return_opcode: Op,
) -> None:
    """
    Test the executing a simple TSTORE in a set-code transaction, which also
    performs a re-entry to TLOAD the value.
    """
    auth_signer = pre.fund_eoa(auth_account_start_balance)

    tload_value = 0x1234
    set_code = Conditional(
        condition=Op.ISZERO(Op.TLOAD(1)),
        if_true=Op.TSTORE(1, tload_value)
        + call_opcode(address=Op.ADDRESS)
        + Op.RETURNDATACOPY(0, 0, 32)
        + Op.SSTORE(2, Op.MLOAD(0)),
        if_false=Op.MSTORE(0, Op.TLOAD(1)) + return_opcode(size=32),
    )
    set_code_to_address = pre.deploy_contract(set_code)

    tx = Transaction(
        to=auth_signer,
        value=0,
        authorization_list=[
            AuthorizationTuple(
                address=set_code_to_address,
                nonce=0,
                signer=auth_signer,
            ),
        ],
        sender=pre.fund_eoa(),
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            auth_signer: Account(
                nonce=1,
                code=Spec.delegation_designation(set_code_to_address),
                storage={2: tload_value},
            ),
        },
    )


@pytest.mark.with_all_call_opcodes(
    selector=lambda call_opcode: (
        call_opcode
        not in [
            Op.DELEGATECALL,
            Op.CALLCODE,
            Op.STATICCALL,
        ]
    )
)
@pytest.mark.parametrize("call_eoa_first", [True, False])
def test_set_code_to_tstore_available_at_correct_address(
    state_test: StateTestFiller,
    pre: Alloc,
    call_opcode: Op,
    call_eoa_first: bool,
) -> None:
    """
    Test TLOADing from slot 2 and then SSTORE this in slot 1, then TSTORE 3 in
    slot 2. This is done both from the EOA which is delegated to account A, and
    then A is called. The storage should stay empty on both the EOA and the
    delegated account.
    """
    auth_signer = pre.fund_eoa(auth_account_start_balance)

    storage_slot = 1
    tload_slot = 2
    tstore_value = 3

    tstore_check_code = Op.SSTORE(
        storage_slot, Op.TLOAD(tload_slot)
    ) + Op.TSTORE(tload_slot, tstore_value)

    set_code_to_address = pre.deploy_contract(tstore_check_code)

    def make_call(call_type: Op, call_eoa: bool) -> Bytecode:
        call_target = auth_signer if call_eoa else set_code_to_address
        return call_type(address=call_target)

    chain_code = make_call(
        call_type=call_opcode, call_eoa=call_eoa_first
    ) + make_call(call_type=call_opcode, call_eoa=not call_eoa_first)

    target_call_chain_address = pre.deploy_contract(chain_code)

    tx = Transaction(
        to=target_call_chain_address,
        value=0,
        authorization_list=[
            AuthorizationTuple(
                address=set_code_to_address,
                nonce=0,
                signer=auth_signer,
            ),
        ],
        sender=pre.fund_eoa(),
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            auth_signer: Account(
                storage={storage_slot: 0},
            ),
            set_code_to_address: Account(
                storage={storage_slot: 0},
            ),
        },
    )


@pytest.mark.parametrize(
    "external_sendall_recipient",
    [False, True],
)
@pytest.mark.parametrize(
    "balance",
    [0, 1],
)
@pytest.mark.parametrize("tx_value", [0, 1])
def test_set_code_to_self_destruct(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    external_sendall_recipient: bool,
    balance: int,
    tx_value: int,
) -> None:
    """Test the executing self-destruct opcode in a set-code transaction."""
    # With balance 0 the authority does not exist until the authorization
    # creates it.
    auth_signer = pre.fund_eoa(balance)
    if external_sendall_recipient:
        recipient = pre.fund_eoa(0)
    else:
        recipient = auth_signer

    set_code_to_address = pre.deploy_contract(
        Op.SSTORE(1, 1) + Op.SELFDESTRUCT(recipient)
    )

    sender = pre.fund_eoa()
    tx = Transaction(
        to=auth_signer,
        value=tx_value,
        authorization_list=[
            AuthorizationTuple(
                address=set_code_to_address,
                nonce=0,
                signer=auth_signer,
            ),
        ],
        sender=sender,
    )

    # The authorization does not make the authority a contract created in
    # this transaction, so SELFDESTRUCT only moves its balance.
    total_balance = balance + tx_value
    final_balance = 0 if external_sendall_recipient else total_balance
    post: dict[Address, Account | None] = {
        auth_signer: Account(
            nonce=1,
            code=Spec.delegation_designation(set_code_to_address),
            storage={1: 1},
            balance=final_balance,
        ),
    }

    if external_sendall_recipient:
        if total_balance > 0:
            post[recipient] = Account(balance=total_balance)
        else:
            post[recipient] = Account.NONEXISTENT

    if fork.is_eip_enabled(7708):
        # SELFDESTRUCT logs nothing when it sends to itself or moves zero.
        logs = []
        if tx_value > 0:
            logs.append(transfer_log(sender, auth_signer, tx_value))
        if external_sendall_recipient and total_balance > 0:
            logs.append(transfer_log(auth_signer, recipient, total_balance))
        tx.expected_receipt = TransactionReceipt(logs=logs)

    expected_block_access_list = None
    if fork.is_eip_enabled(7928):
        # A balance that ends the transaction where it started, such as
        # value received and sent on, records no balance change.
        authority_balance_changes = []
        if final_balance != balance:
            authority_balance_changes.append(
                BalBalanceChange(
                    block_access_index=1, post_balance=final_balance
                )
            )
        account_expectations = {
            auth_signer: BalAccountExpectation(
                nonce_changes=[
                    BalNonceChange(block_access_index=1, post_nonce=1)
                ],
                code_changes=[
                    BalCodeChange(
                        block_access_index=1,
                        new_code=Spec.delegation_designation(
                            set_code_to_address
                        ),
                    )
                ],
                storage_changes=[
                    BalStorageSlot(
                        slot=1,
                        slot_changes=[
                            BalStorageChange(
                                block_access_index=1, post_value=1
                            )
                        ],
                    )
                ],
                balance_changes=authority_balance_changes,
            ),
        }
        if external_sendall_recipient:
            recipient_balance_changes = []
            if total_balance > 0:
                recipient_balance_changes.append(
                    BalBalanceChange(
                        block_access_index=1, post_balance=total_balance
                    )
                )
            account_expectations[recipient] = BalAccountExpectation(
                balance_changes=recipient_balance_changes,
            )
        expected_block_access_list = BlockAccessListExpectation(
            account_expectations=account_expectations
        )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post=post,
        expected_block_access_list=expected_block_access_list,
    )


@pytest.mark.with_all_create_opcodes
def test_creating_tx_to_contract_creator(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Op,
) -> None:
    """
    Test executing a contract-creating opcode in a 7702-context called from a
    creating transaction.
    """
    creator_storage = Storage()
    initcode_storage = Storage()

    inner_create_result_slot = creator_storage.peek_slot()
    creator_code = Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE) + Op.SSTORE(
        creator_storage.store_next(0, hint="inner create result"),
        create_opcode(value=0, offset=0, size=Op.CALLDATASIZE),
    )

    creator_code_address = pre.deploy_contract(creator_code)

    auth_signer = pre.fund_eoa(delegation=creator_code_address)

    deployed_code = Op.STOP
    # pad right to ensure code size is multiple of 32 bytes to MSTORE
    inner_initcode = Initcode(deploy_code=deployed_code)
    inner_initcode_bytes = inner_initcode + b"\x00" * (
        32 - (len(inner_initcode) % 32)
    )

    test_bytes = b"\xde" * 32

    initcode = (
        Op.SSTORE(initcode_storage.store_next(1, hint="outer code worked"), 1)
        + Op.MSTORE(0, Op.PUSH32(bytes(inner_initcode_bytes)))
        + Op.SSTORE(
            initcode_storage.store_next(1, hint="outer call result"),
            Op.CALL(address=auth_signer, args_size=len(inner_initcode_bytes)),
        )
        + Op.MSTORE(32, Op.PUSH32(test_bytes))
        + Op.RETURN(32, len(test_bytes))
    )

    tx = Transaction(
        to=None,
        value=0,
        data=initcode,
        sender=auth_signer,
    )

    deployed_contract_address = tx.created_contract

    inner_create_code_address = compute_create_address(
        address=auth_signer,
        nonce=2,
        initcode=inner_initcode_bytes,
        opcode=create_opcode,
    )
    creator_storage[inner_create_result_slot] = inner_create_code_address

    state_test(
        pre=pre,
        tx=tx,
        post={
            creator_code_address: Account(storage={}),
            auth_signer: Account(
                nonce=3,
                code=Spec.delegation_designation(creator_code_address),
                storage=creator_storage,
            ),
            deployed_contract_address: Account(
                code=test_bytes, storage=initcode_storage
            ),
            inner_create_code_address: Account(code=deployed_code),
        },
    )


@pytest.mark.with_all_contract_creating_tx_types()
def test_delegated_eoa_can_send_creating_tx(
    state_test: StateTestFiller,
    pre: Alloc,
    tx_type: int,
    fork: Fork,
) -> None:
    """
    Test the executing a delegated EOA can send creating tx, with correct
    context.
    """
    storage = Storage()

    delegation_code = Op.STOP
    delegation_address = pre.deploy_contract(delegation_code)
    designation = Spec.delegation_designation(delegation_address)

    auth_signer = pre.fund_eoa(delegation=delegation_address)

    test_bytes = b"\xde" * 32

    deployed_address = compute_create_address(
        address=auth_signer,
        nonce=1,
    )

    initcode_len = 72
    initcode = (
        Op.SSTORE(storage.store_next(1, hint="outer code worked"), 1)
        # verify that the sender being delegated doesn't affect context values
        + Op.SSTORE(storage.store_next(auth_signer, hint="sender"), Op.CALLER)
        + Op.SSTORE(storage.store_next(auth_signer, hint="origin"), Op.ORIGIN)
        + Op.SSTORE(
            storage.store_next(deployed_address, hint="address"), Op.ADDRESS
        )
        + Op.SSTORE(
            storage.store_next(initcode_len, hint="codesize"), Op.CODESIZE
        )
        + Op.SSTORE(
            storage.store_next(Bytes().keccak256(), hint="codehash_address"),
            Op.EXTCODEHASH(Op.ADDRESS),
        )
        + Op.SSTORE(
            storage.store_next(
                designation.keccak256(), hint="codehash_origin"
            ),
            Op.EXTCODEHASH(Op.ORIGIN),
        )
        # deploy
        + Op.MSTORE(0, Op.PUSH32(test_bytes))
        + Op.RETURN(0, len(test_bytes))
    )
    assert initcode_len == len(initcode)

    tx = Transaction(
        ty=tx_type,
        to=None,
        value=0,
        data=initcode,
        sender=auth_signer,
    )

    assert deployed_address == tx.created_contract

    state_test(
        pre=pre,
        tx=tx,
        post={
            auth_signer: Account(
                nonce=2,
                code=Spec.delegation_designation(delegation_address),
                storage={},
            ),
            deployed_address: Account(code=test_bytes, storage=storage),
        },
    )


@pytest.mark.with_all_create_opcodes
@pytest.mark.slow()
def test_set_code_to_contract_creator(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Op,
) -> None:
    """
    Test the executing a contract-creating opcode in a set-code transaction.
    """
    storage = Storage()
    auth_signer = pre.fund_eoa(auth_account_start_balance)

    deployed_code: Bytecode = Op.STOP
    initcode: Bytecode = Initcode(deploy_code=deployed_code)

    deployed_contract_address = compute_create_address(
        address=auth_signer,
        nonce=1,
        initcode=initcode,
        opcode=create_opcode,
    )

    creator_code: Bytecode = Op.CALLDATACOPY(
        0, 0, Op.CALLDATASIZE
    ) + Op.SSTORE(
        storage.store_next(deployed_contract_address),
        create_opcode(value=0, offset=0, size=Op.CALLDATASIZE),
    )

    creator_code_address = pre.deploy_contract(creator_code)

    tx = Transaction(
        to=auth_signer,
        value=0,
        data=initcode,
        authorization_list=[
            AuthorizationTuple(
                address=creator_code_address,
                nonce=0,
                signer=auth_signer,
            ),
        ],
        sender=pre.fund_eoa(),
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            creator_code_address: Account(storage={}),
            auth_signer: Account(
                nonce=2,
                code=Spec.delegation_designation(creator_code_address),
                storage=storage,
            ),
            deployed_contract_address: Account(
                code=deployed_code,
                storage={},
            ),
        },
    )


@pytest.mark.parametrize(
    "value",
    [0, 1],
)
@pytest.mark.with_all_call_opcodes
@pytest.mark.filter_combinations(
    lambda call_opcode, value, **_: (
        "value" in call_opcode.kwargs or value == 0
    ),
    reason="opcode does not support value argument",
)
def test_set_code_to_self_caller(
    state_test: StateTestFiller,
    pre: Alloc,
    call_opcode: Op,
    value: int,
) -> None:
    """Test the executing a self-call in a set-code transaction."""
    storage = Storage()
    auth_signer = pre.fund_eoa(auth_account_start_balance)

    static_call = call_opcode == Op.STATICCALL

    first_entry_slot = storage.store_next(True)
    re_entry_success_slot = storage.store_next(not static_call)
    re_entry_call_return_code_slot = storage.store_next(
        call_return_code(opcode=call_opcode, success=not static_call)
    )
    if "value" in call_opcode.kwargs:
        call_bytecode = call_opcode(address=auth_signer, value=value)
    else:
        call_bytecode = call_opcode(address=auth_signer)
    set_code = Conditional(
        condition=Op.ISZERO(Op.SLOAD(first_entry_slot)),
        if_true=Op.SSTORE(first_entry_slot, 1)
        + Op.SSTORE(re_entry_call_return_code_slot, call_bytecode)
        + Op.STOP,
        if_false=Op.SSTORE(re_entry_success_slot, 1) + Op.STOP,
    )
    set_code_to_address = pre.deploy_contract(set_code)

    tx = Transaction(
        to=auth_signer,
        value=value,
        authorization_list=[
            AuthorizationTuple(
                address=set_code_to_address,
                nonce=0,
                signer=auth_signer,
            ),
        ],
        sender=pre.fund_eoa(),
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            set_code_to_address: Account(storage={}),
            auth_signer: Account(
                nonce=1,
                code=Spec.delegation_designation(set_code_to_address),
                storage=storage,
                balance=auth_account_start_balance + value,
            ),
        },
    )


@pytest.mark.execute(pytest.mark.skip(reason="excessive gas"))
@pytest.mark.eels_base_coverage
def test_set_code_max_depth_call_stack(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Test re-entry to delegated account until the max call stack depth possible
    in a transaction is reached.
    """
    storage = Storage()
    auth_signer = pre.fund_eoa(auth_account_start_balance)
    tx_gas_limit_cap = fork.transaction_gas_limit_cap()
    match tx_gas_limit_cap:
        case None:
            gas_limit = 100_000_000_000_000
            max_depth = 1025
        case 16_777_216:
            gas_limit = tx_gas_limit_cap
            max_depth = 389
        case _:
            raise NotImplementedError(
                f"Unexpected transaction gas limit cap: {tx_gas_limit_cap}"
            )

    set_code = Conditional(
        condition=Op.ISZERO(Op.TLOAD(0)),
        if_true=Op.TSTORE(0, 1)
        + Op.CALL(address=auth_signer)
        + Op.SSTORE(storage.store_next(max_depth), Op.TLOAD(0)),
        if_false=Op.TSTORE(0, Op.ADD(1, Op.TLOAD(0)))
        + Op.CALL(address=auth_signer),
    )
    set_code_to_address = pre.deploy_contract(set_code)

    tx = Transaction(
        gas_limit=gas_limit,
        to=auth_signer,
        authorization_list=[
            AuthorizationTuple(
                address=set_code_to_address,
                nonce=0,
                signer=auth_signer,
            ),
        ],
        sender=pre.fund_eoa(),
    )

    state_test(
        env=Environment(gas_limit=tx.gas_limit),
        pre=pre,
        tx=tx,
        post={
            set_code_to_address: Account(storage={}),
            auth_signer: Account(
                nonce=1,
                code=Spec.delegation_designation(set_code_to_address),
                storage=storage,
                balance=auth_account_start_balance,
            ),
        },
    )


@pytest.mark.with_all_call_opcodes
@pytest.mark.parametrize(
    "value",
    [0, 1],
)
@pytest.mark.filter_combinations(
    lambda call_opcode, value, **_: (
        "value" in call_opcode.kwargs or value == 0
    ),
    reason="opcode does not support value argument",
)
@pytest.mark.eels_base_coverage
def test_set_code_call_set_code(
    state_test: StateTestFiller,
    pre: Alloc,
    call_opcode: Op,
    value: int,
) -> None:
    """Test the calling a set-code account from another set-code account."""
    auth_signer_1 = pre.fund_eoa(auth_account_start_balance)
    storage_1 = Storage()

    static_call = call_opcode == Op.STATICCALL

    set_code_1_call_result_slot = storage_1.store_next(
        call_return_code(opcode=call_opcode, success=not static_call)
    )
    set_code_1_success = storage_1.store_next(True)

    auth_signer_2 = pre.fund_eoa(auth_account_start_balance)
    storage_2 = Storage().set_next_slot(storage_1.peek_slot())
    set_code_2_success = storage_2.store_next(not static_call)

    if "value" in call_opcode.kwargs:
        call_bytecode = call_opcode(address=auth_signer_2, value=value)
    else:
        call_bytecode = call_opcode(address=auth_signer_2)

    set_code_1 = (
        Op.SSTORE(set_code_1_call_result_slot, call_bytecode)
        + Op.SSTORE(set_code_1_success, 1)
        + Op.STOP
    )
    set_code_to_address_1 = pre.deploy_contract(set_code_1)

    set_code_2 = Op.SSTORE(set_code_2_success, 1) + Op.STOP
    set_code_to_address_2 = pre.deploy_contract(set_code_2)

    tx = Transaction(
        to=auth_signer_1,
        value=value,
        authorization_list=[
            AuthorizationTuple(
                address=set_code_to_address_1,
                nonce=0,
                signer=auth_signer_1,
            ),
            AuthorizationTuple(
                address=set_code_to_address_2,
                nonce=0,
                signer=auth_signer_2,
            ),
        ],
        sender=pre.fund_eoa(),
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            set_code_to_address_1: Account(
                storage=dict.fromkeys(storage_1, 0)
            ),
            set_code_to_address_2: Account(
                storage=dict.fromkeys(storage_2, 0)
            ),
            auth_signer_1: Account(
                nonce=1,
                code=Spec.delegation_designation(set_code_to_address_1),
                storage=(
                    storage_1
                    if call_opcode in [Op.CALL, Op.STATICCALL]
                    else storage_1 + storage_2
                ),
                balance=(0 if call_opcode == Op.CALL else value)
                + auth_account_start_balance,
            ),
            auth_signer_2: Account(
                nonce=1,
                code=Spec.delegation_designation(set_code_to_address_2),
                storage=storage_2 if call_opcode == Op.CALL else {},
                balance=(value if call_opcode == Op.CALL else 0)
                + auth_account_start_balance,
            ),
        },
    )


def test_address_from_set_code(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """Test the address opcode in a set-code transaction."""
    storage = Storage()
    auth_signer = pre.fund_eoa(auth_account_start_balance)

    set_code = Op.SSTORE(storage.store_next(auth_signer), Op.ADDRESS) + Op.STOP
    set_code_to_address = pre.deploy_contract(set_code)

    tx = Transaction(
        to=auth_signer,
        value=0,
        authorization_list=[
            AuthorizationTuple(
                address=set_code_to_address,
                nonce=0,
                signer=auth_signer,
            ),
        ],
        sender=pre.fund_eoa(),
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            set_code_to_address: Account(storage={}),
            auth_signer: Account(
                nonce=1,
                code=Spec.delegation_designation(set_code_to_address),
                storage=storage,
            ),
        },
    )


def test_tx_into_self_delegating_set_code(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test a transaction that has entry-point into a set-code account that
    delegates to itself.
    """
    auth_signer = pre.fund_eoa(auth_account_start_balance)

    tx = Transaction(
        to=auth_signer,
        value=0,
        authorization_list=[
            AuthorizationTuple(
                address=auth_signer,
                nonce=0,
                signer=auth_signer,
            ),
        ],
        sender=pre.fund_eoa(),
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            auth_signer: Account(
                nonce=1,
                code=Spec.delegation_designation(auth_signer),
            ),
        },
    )


def test_tx_into_chain_delegating_set_code(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test a transaction that has entry-point into a set-code account that
    delegates to another set-code account.
    """
    auth_signer_1 = pre.fund_eoa(auth_account_start_balance)
    auth_signer_2 = pre.fund_eoa(auth_account_start_balance)

    tx = Transaction(
        to=auth_signer_1,
        value=0,
        authorization_list=[
            AuthorizationTuple(
                address=auth_signer_2,
                nonce=0,
                signer=auth_signer_1,
            ),
            AuthorizationTuple(
                address=auth_signer_1,
                nonce=0,
                signer=auth_signer_2,
            ),
        ],
        sender=pre.fund_eoa(),
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            auth_signer_1: Account(
                nonce=1, code=Spec.delegation_designation(auth_signer_2)
            ),
            auth_signer_2: Account(
                nonce=1, code=Spec.delegation_designation(auth_signer_1)
            ),
        },
    )


@pytest.mark.with_all_call_opcodes
def test_call_into_self_delegating_set_code(
    state_test: StateTestFiller,
    pre: Alloc,
    call_opcode: Op,
    fork: Fork,
) -> None:
    """Test call into a set-code account that delegates to itself."""
    auth_signer = pre.fund_eoa(auth_account_start_balance)

    storage = Storage()
    return_slot = storage.store_next(
        call_return_code(opcode=call_opcode, success=False)
    )
    entry_code = (
        Op.SSTORE(return_slot, call_opcode(address=auth_signer)) + Op.STOP
    )
    entry_address = pre.deploy_contract(entry_code)

    tx = Transaction(
        to=entry_address,
        value=0,
        authorization_list=[
            AuthorizationTuple(
                address=auth_signer,
                nonce=0,
                signer=auth_signer,
            ),
        ],
        sender=pre.fund_eoa(),
    )

    expected_block_access_list = None
    if fork.is_eip_enabled(7928):
        # Degenerate one-hop: auth_signer's delegation target IS itself.
        # CALL(auth_signer) resolves once, runs the 0xef0100... designator
        # as bytecode -> INVALID -> returns 0. SSTORE(slot, 0) is no-op.
        expected_block_access_list = BlockAccessListExpectation(
            account_expectations={
                tx.sender: BalAccountExpectation(
                    nonce_changes=[
                        BalNonceChange(block_access_index=1, post_nonce=1)
                    ],
                ),
                entry_address: BalAccountExpectation(
                    storage_changes=[],
                    storage_reads=[return_slot],
                ),
                auth_signer: BalAccountExpectation(
                    nonce_changes=[
                        BalNonceChange(block_access_index=1, post_nonce=1)
                    ],
                    code_changes=[
                        BalCodeChange(
                            block_access_index=1,
                            new_code=Spec.delegation_designation(auth_signer),
                        )
                    ],
                ),
            }
        )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            entry_address: Account(storage=storage),
            auth_signer: Account(
                nonce=1, code=Spec.delegation_designation(auth_signer)
            ),
        },
        expected_block_access_list=expected_block_access_list,
    )


@pytest.mark.with_all_call_opcodes
def test_call_into_chain_delegating_set_code(
    state_test: StateTestFiller,
    pre: Alloc,
    call_opcode: Op,
    fork: Fork,
) -> None:
    """
    Test call into a set-code account that delegates to another set-code
    account.
    """
    auth_signer_1 = pre.fund_eoa(auth_account_start_balance)
    auth_signer_2 = pre.fund_eoa(auth_account_start_balance)

    storage = Storage()
    return_slot = storage.store_next(
        call_return_code(
            opcode=call_opcode,
            success=False,
        )
    )
    entry_code = (
        Op.SSTORE(
            return_slot,
            call_opcode(address=auth_signer_1),
        )
        + Op.STOP
    )
    entry_address = pre.deploy_contract(entry_code)

    tx = Transaction(
        to=entry_address,
        value=0,
        authorization_list=[
            AuthorizationTuple(
                address=auth_signer_2,
                nonce=0,
                signer=auth_signer_1,
            ),
            AuthorizationTuple(
                address=auth_signer_1,
                nonce=0,
                signer=auth_signer_2,
            ),
        ],
        sender=pre.fund_eoa(),
    )

    expected_block_access_list = None
    if fork.is_eip_enabled(7928):
        # One-hop delegation resolution: CALL(A) resolves A->B once; B's
        # 0xef0100... bytecode aborts as INVALID. CALL returns 0, so
        # SSTORE(slot, 0) is a no-op write and is demoted to storage_reads.
        expected_block_access_list = BlockAccessListExpectation(
            account_expectations={
                tx.sender: BalAccountExpectation(
                    nonce_changes=[
                        BalNonceChange(block_access_index=1, post_nonce=1)
                    ],
                ),
                entry_address: BalAccountExpectation(
                    storage_changes=[],
                    storage_reads=[return_slot],
                ),
                auth_signer_1: BalAccountExpectation(
                    nonce_changes=[
                        BalNonceChange(block_access_index=1, post_nonce=1)
                    ],
                    code_changes=[
                        BalCodeChange(
                            block_access_index=1,
                            new_code=Spec.delegation_designation(
                                auth_signer_2
                            ),
                        )
                    ],
                ),
                auth_signer_2: BalAccountExpectation(
                    nonce_changes=[
                        BalNonceChange(block_access_index=1, post_nonce=1)
                    ],
                    code_changes=[
                        BalCodeChange(
                            block_access_index=1,
                            new_code=Spec.delegation_designation(
                                auth_signer_1
                            ),
                        )
                    ],
                ),
            }
        )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            entry_address: Account(storage=storage),
            auth_signer_1: Account(
                nonce=1, code=Spec.delegation_designation(auth_signer_2)
            ),
            auth_signer_2: Account(
                nonce=1, code=Spec.delegation_designation(auth_signer_1)
            ),
        },
        expected_block_access_list=expected_block_access_list,
    )


@pytest.mark.parametrize(
    "balance",
    [0, 1],
)
@pytest.mark.parametrize(
    "set_code_type",
    list(AddressType),
    ids=lambda address_type: address_type.name,
)
def test_ext_code_on_set_code(
    state_test: StateTestFiller,
    pre: Alloc,
    balance: int,
    set_code_type: AddressType,
) -> None:
    """Test different ext*code operations on a set-code address."""
    auth_signer = pre.fund_eoa(balance)

    slot = count(1)
    slot_ext_code_size_result = next(slot)
    slot_ext_code_hash_result = next(slot)
    slot_ext_code_copy_result = next(slot)
    slot_ext_balance_result = next(slot)

    callee_code = (
        Op.SSTORE(slot_ext_code_size_result, Op.EXTCODESIZE(auth_signer))
        + Op.SSTORE(slot_ext_code_hash_result, Op.EXTCODEHASH(auth_signer))
        + Op.EXTCODECOPY(auth_signer, 0, 0, Op.EXTCODESIZE(auth_signer))
        + Op.SSTORE(slot_ext_code_copy_result, Op.MLOAD(0))
        + Op.SSTORE(slot_ext_balance_result, Op.BALANCE(auth_signer))
        + Op.STOP
    )
    callee_address = pre.deploy_contract(callee_code)

    set_code_to_address: Address
    set_code: Bytecode | Bytes
    match set_code_type:
        case AddressType.EMPTY_ACCOUNT:
            set_code = Bytecode()
            set_code_to_address = pre.fund_eoa(0)
        case AddressType.EOA:
            set_code = Bytecode()
            set_code_to_address = pre.fund_eoa(1)
        case AddressType.EOA_WITH_SET_CODE:
            set_code_account = pre.fund_eoa(0)
            set_code = Spec.delegation_designation(set_code_account)
            set_code_to_address = pre.fund_eoa(1, delegation=set_code_account)
        case AddressType.CONTRACT:
            set_code = Op.STOP
            set_code_to_address = pre.deploy_contract(set_code)
        case _:
            raise ValueError(f"Unsupported set code type: {set_code_type}")

    callee_storage = Storage()
    callee_storage[slot_ext_code_size_result] = len(
        Spec.delegation_designation(set_code_to_address)
    )
    callee_storage[slot_ext_code_hash_result] = Spec.delegation_designation(
        set_code_to_address
    ).keccak256()
    callee_storage[slot_ext_code_copy_result] = Hash(
        Spec.delegation_designation(set_code_to_address), right_padding=True
    )
    callee_storage[slot_ext_balance_result] = balance

    tx = Transaction(
        to=callee_address,
        authorization_list=[
            AuthorizationTuple(
                address=set_code_to_address,
                nonce=0,
                signer=auth_signer,
            ),
        ],
        sender=pre.fund_eoa(),
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            set_code_to_address: (
                Account.NONEXISTENT
                if set_code_type == AddressType.EMPTY_ACCOUNT
                else Account(storage={})
            ),
            auth_signer: Account(
                nonce=1,
                code=Spec.delegation_designation(set_code_to_address),
                balance=balance,
            ),
            callee_address: Account(storage=callee_storage),
        },
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                auth_signer: BalAccountExpectation(
                    nonce_changes=[
                        BalNonceChange(block_access_index=1, post_nonce=1)
                    ],
                    code_changes=[
                        BalCodeChange(
                            block_access_index=1,
                            new_code=Spec.delegation_designation(
                                set_code_to_address
                            ),
                        )
                    ],
                    balance_changes=[],
                ),
                # Code-reading opcodes return the designation itself
                # rather than resolving it, so the address it points at
                # is never accessed.
                set_code_to_address: None,
            }
        ),
    )


@pytest.mark.parametrize(
    "balance",
    [0, 1],
)
def test_ext_code_on_self_set_code(
    state_test: StateTestFiller,
    pre: Alloc,
    balance: int,
) -> None:
    """Test different ext*code operations on self set-code address."""
    auth_signer = pre.fund_eoa(balance)

    slot = count(1)
    slot_ext_code_size_result = next(slot)
    slot_ext_code_hash_result = next(slot)
    slot_ext_code_copy_result = next(slot)
    slot_ext_balance_result = next(slot)

    set_code = (
        Op.SSTORE(slot_ext_code_size_result, Op.EXTCODESIZE(auth_signer))
        + Op.SSTORE(slot_ext_code_hash_result, Op.EXTCODEHASH(auth_signer))
        + Op.EXTCODECOPY(auth_signer, 0, 0, Op.EXTCODESIZE(auth_signer))
        + Op.SSTORE(slot_ext_code_copy_result, Op.MLOAD(0))
        + Op.SSTORE(slot_ext_balance_result, Op.BALANCE(auth_signer))
        + Op.STOP
    )
    set_code_address = pre.deploy_contract(set_code)

    set_code_storage = Storage()
    set_code_storage[slot_ext_code_size_result] = len(
        Spec.delegation_designation(set_code_address)
    )
    set_code_storage[slot_ext_code_hash_result] = Spec.delegation_designation(
        set_code_address
    ).keccak256()
    set_code_storage[slot_ext_code_copy_result] = Hash(
        Spec.delegation_designation(set_code_address), right_padding=True
    )
    set_code_storage[slot_ext_balance_result] = balance

    tx = Transaction(
        to=auth_signer,
        authorization_list=[
            AuthorizationTuple(
                address=set_code_address,
                nonce=0,
                signer=auth_signer,
            ),
        ],
        sender=pre.fund_eoa(),
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            auth_signer: Account(storage=set_code_storage),
        },
    )


@pytest.mark.parametrize(
    "set_code_address_first",
    [
        pytest.param(True, id="call_set_code_address_first_then_authority"),
        pytest.param(False, id="call_authority_first_then_set_code_address"),
    ],
)
def test_set_code_address_and_authority_warm_state(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    set_code_address_first: bool,
) -> None:
    """
    Test set to code address and authority warm status after a call to
    authority address, or vice-versa.
    """
    auth_signer = pre.fund_eoa(auth_account_start_balance)

    slot = count(1)
    slot_call_success = next(slot)
    slot_set_code_to_warm_state = next(slot)
    slot_authority_warm_state = next(slot)

    set_code = Op.STOP
    set_code_to_address = pre.deploy_contract(set_code)

    call_opcode = Op.CALL
    overhead_cost = 3 * len(call_opcode.kwargs)
    if call_opcode == Op.CALL:
        overhead_cost -= 1  # GAS opcode is less expensive than a PUSH

    code_gas_measure_set_code = CodeGasMeasure(
        code=call_opcode(address=set_code_to_address),
        overhead_cost=overhead_cost,
        extra_stack_items=1,
        sstore_key=slot_set_code_to_warm_state,
    )
    code_gas_measure_authority = CodeGasMeasure(
        code=call_opcode(address=auth_signer),
        overhead_cost=overhead_cost,
        extra_stack_items=1,
        sstore_key=slot_authority_warm_state,
    )

    callee_code = Bytecode()
    if set_code_address_first:
        callee_code += code_gas_measure_set_code + code_gas_measure_authority
    else:
        callee_code += code_gas_measure_authority + code_gas_measure_set_code
    callee_code += Op.SSTORE(slot_call_success, 1) + Op.STOP

    callee_address = pre.deploy_contract(callee_code)
    gas_costs = fork.gas_costs()
    cold_account_cost = gas_costs.COLD_ACCOUNT_ACCESS
    warm_account_cost = gas_costs.WARM_ACCESS
    callee_storage = Storage()
    callee_storage[slot_call_success] = 1
    callee_storage[slot_set_code_to_warm_state] = (
        cold_account_cost if set_code_address_first else warm_account_cost
    )
    callee_storage[slot_authority_warm_state] = (
        2 * warm_account_cost
        if set_code_address_first
        else warm_account_cost + cold_account_cost
    )

    tx = Transaction(
        to=callee_address,
        authorization_list=[
            AuthorizationTuple(
                address=set_code_to_address,
                nonce=0,
                signer=auth_signer,
            ),
        ],
        sender=pre.fund_eoa(),
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            callee_address: Account(storage=callee_storage),
            auth_signer: Account(
                nonce=1,
                code=Spec.delegation_designation(set_code_to_address),
                balance=auth_account_start_balance,
            ),
        },
    )


@pytest.mark.with_all_call_opcodes()
@pytest.mark.parametrize(
    "set_code_address_first",
    [
        pytest.param(True, id="call_set_code_address_first_then_authority"),
        pytest.param(False, id="call_authority_first_then_set_code_address"),
    ],
)
def test_set_code_address_and_authority_warm_state_call_types(
    state_test: StateTestFiller,
    pre: Alloc,
    call_opcode: Op,
    set_code_address_first: bool,
) -> None:
    """
    Test set to code address and authority warm status after a call to
    authority address, or vice-versa, using all available call opcodes without
    using `GAS` opcode.
    """
    auth_signer = pre.fund_eoa(auth_account_start_balance)

    slot = count(1)
    slot_call_return_code = next(slot)
    slot_call_success = next(slot)

    set_code = Op.STOP
    set_code_to_address = pre.deploy_contract(set_code)

    call_set_code_to_address = Op.SSTORE(
        slot_call_return_code, call_opcode(address=set_code_to_address)
    )
    call_authority_address = Op.SSTORE(
        slot_call_return_code, call_opcode(address=auth_signer)
    )

    callee_code = Bytecode()
    if set_code_address_first:
        callee_code += call_set_code_to_address + call_authority_address
    else:
        callee_code += call_authority_address + call_set_code_to_address
    callee_code += Op.SSTORE(slot_call_success, 1) + Op.STOP

    callee_address = pre.deploy_contract(callee_code)
    callee_storage = Storage()
    callee_storage[slot_call_return_code] = call_return_code(
        opcode=call_opcode, success=True
    )
    callee_storage[slot_call_success] = 1

    tx = Transaction(
        to=callee_address,
        authorization_list=[
            AuthorizationTuple(
                address=set_code_to_address,
                nonce=0,
                signer=auth_signer,
            ),
        ],
        sender=pre.fund_eoa(),
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            callee_address: Account(storage=callee_storage),
            auth_signer: Account(
                nonce=1,
                code=Spec.delegation_designation(set_code_to_address),
                balance=auth_account_start_balance,
            ),
        },
    )


@pytest.mark.parametrize(
    "balance,self_sponsored",
    [
        pytest.param(0, False, id="zero_balance_authority"),
        pytest.param(1, False, id="one_wei_balance_authority"),
        pytest.param(None, True, id="self_sponsored_tx"),
    ],
)
def test_ext_code_on_self_delegating_set_code(
    state_test: StateTestFiller,
    pre: Alloc,
    balance: int | None,
    self_sponsored: bool,
) -> None:
    """
    Test different ext*code operations on a set-code address that delegates to
    itself.
    """
    # Pin gas so BALANCE(auth_signer) is deterministic when the authority
    # is also the sender (up-front max-fee hold).
    gas_limit = 1_000_000
    max_fee_per_gas = 7

    if self_sponsored:
        auth_balance = 10**18
        auth_signer = pre.fund_eoa(auth_balance)
        sender = auth_signer
        expected_ext_balance = auth_balance - gas_limit * max_fee_per_gas
    else:
        assert balance is not None
        auth_balance = balance
        auth_signer = pre.fund_eoa(auth_balance)
        sender = pre.fund_eoa()
        expected_ext_balance = auth_balance

    slot = count(1)
    slot_ext_code_size_result = next(slot)
    slot_ext_code_hash_result = next(slot)
    slot_ext_code_copy_result = next(slot)
    slot_ext_balance_result = next(slot)

    callee_code = (
        Op.SSTORE(slot_ext_code_size_result, Op.EXTCODESIZE(auth_signer))
        + Op.SSTORE(slot_ext_code_hash_result, Op.EXTCODEHASH(auth_signer))
        + Op.EXTCODECOPY(auth_signer, 0, 0, Op.EXTCODESIZE(auth_signer))
        + Op.SSTORE(slot_ext_code_copy_result, Op.MLOAD(0))
        + Op.SSTORE(slot_ext_balance_result, Op.BALANCE(auth_signer))
        + Op.STOP
    )
    callee_address = pre.deploy_contract(callee_code)
    callee_storage = Storage()

    callee_storage[slot_ext_code_size_result] = len(
        Spec.delegation_designation(auth_signer)
    )
    callee_storage[slot_ext_code_hash_result] = Spec.delegation_designation(
        auth_signer
    ).keccak256()
    callee_storage[slot_ext_code_copy_result] = Hash(
        Spec.delegation_designation(auth_signer), right_padding=True
    )
    callee_storage[slot_ext_balance_result] = expected_ext_balance

    tx_kwargs: dict[str, int] = {}
    if self_sponsored:
        tx_kwargs = {
            "gas_limit": gas_limit,
            "max_fee_per_gas": max_fee_per_gas,
            "max_priority_fee_per_gas": 0,
        }
    tx = Transaction(
        to=callee_address,
        authorization_list=[
            AuthorizationTuple(
                address=auth_signer,
                nonce=1 if self_sponsored else 0,
                signer=auth_signer,
            ),
        ],
        sender=sender,
        **tx_kwargs,
    )

    post_auth: dict = {
        "nonce": 2 if self_sponsored else 1,
        "code": Spec.delegation_designation(auth_signer),
    }
    if not self_sponsored:
        # Self-sponsored post balance depends on exact gas_used refunds;
        # the EXT* BALANCE slot already covers the mid-tx hold.
        post_auth["balance"] = auth_balance

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            auth_signer: Account(**post_auth),
            callee_address: Account(storage=callee_storage),
        },
    )


@pytest.mark.parametrize(
    "self_sponsored",
    [
        pytest.param(False, id="not_self_sponsored"),
        pytest.param(True, id="self_sponsored"),
    ],
)
def test_ext_code_on_chain_delegating_set_code(
    state_test: StateTestFiller,
    pre: Alloc,
    self_sponsored: bool,
) -> None:
    """
    Test different ext*code operations on a set-code address that references
    another delegated address.
    """
    # Pin gas so BALANCE(auth_signer_1) is deterministic when that authority
    # is also the sender (up-front max-fee hold).
    gas_limit = 2_000_000
    max_fee_per_gas = 7

    auth_signer_2_balance = 0
    if self_sponsored:
        auth_signer_1_balance = 10**18
        auth_signer_1 = pre.fund_eoa(auth_signer_1_balance)
        sender = auth_signer_1
        expected_ext_balance_1 = (
            auth_signer_1_balance - gas_limit * max_fee_per_gas
        )
    else:
        auth_signer_1_balance = 1
        auth_signer_1 = pre.fund_eoa(auth_signer_1_balance)
        sender = pre.fund_eoa()
        expected_ext_balance_1 = auth_signer_1_balance
    auth_signer_2 = pre.fund_eoa(auth_signer_2_balance)

    slot = count(1)

    slot_ext_code_size_result_1 = next(slot)
    slot_ext_code_hash_result_1 = next(slot)
    slot_ext_code_copy_result_1 = next(slot)
    slot_ext_balance_result_1 = next(slot)

    slot_ext_code_size_result_2 = next(slot)
    slot_ext_code_hash_result_2 = next(slot)
    slot_ext_code_copy_result_2 = next(slot)
    slot_ext_balance_result_2 = next(slot)

    callee_code = (
        # Address 1
        Op.SSTORE(slot_ext_code_size_result_1, Op.EXTCODESIZE(auth_signer_1))
        + Op.SSTORE(slot_ext_code_hash_result_1, Op.EXTCODEHASH(auth_signer_1))
        + Op.EXTCODECOPY(auth_signer_1, 0, 0, Op.EXTCODESIZE(auth_signer_1))
        + Op.SSTORE(slot_ext_code_copy_result_1, Op.MLOAD(0))
        + Op.SSTORE(slot_ext_balance_result_1, Op.BALANCE(auth_signer_1))
        # Address 2
        + Op.SSTORE(slot_ext_code_size_result_2, Op.EXTCODESIZE(auth_signer_2))
        + Op.SSTORE(slot_ext_code_hash_result_2, Op.EXTCODEHASH(auth_signer_2))
        + Op.EXTCODECOPY(auth_signer_2, 0, 0, Op.EXTCODESIZE(auth_signer_2))
        + Op.SSTORE(slot_ext_code_copy_result_2, Op.MLOAD(0))
        + Op.SSTORE(slot_ext_balance_result_2, Op.BALANCE(auth_signer_2))
        + Op.STOP
    )
    callee_address = pre.deploy_contract(callee_code)
    callee_storage = Storage()

    callee_storage[slot_ext_code_size_result_1] = len(
        Spec.delegation_designation(auth_signer_2)
    )
    callee_storage[slot_ext_code_hash_result_1] = Spec.delegation_designation(
        auth_signer_2
    ).keccak256()
    callee_storage[slot_ext_code_copy_result_1] = Hash(
        Spec.delegation_designation(auth_signer_2), right_padding=True
    )
    callee_storage[slot_ext_balance_result_1] = expected_ext_balance_1

    callee_storage[slot_ext_code_size_result_2] = len(
        Spec.delegation_designation(auth_signer_1)
    )
    callee_storage[slot_ext_code_hash_result_2] = Spec.delegation_designation(
        auth_signer_1
    ).keccak256()
    callee_storage[slot_ext_code_copy_result_2] = Hash(
        Spec.delegation_designation(auth_signer_1), right_padding=True
    )
    callee_storage[slot_ext_balance_result_2] = auth_signer_2_balance

    tx_kwargs: dict[str, int] = {}
    if self_sponsored:
        tx_kwargs = {
            "gas_limit": gas_limit,
            "max_fee_per_gas": max_fee_per_gas,
            "max_priority_fee_per_gas": 0,
        }
    tx = Transaction(
        to=callee_address,
        authorization_list=[
            AuthorizationTuple(
                address=auth_signer_2,
                nonce=1 if self_sponsored else 0,
                signer=auth_signer_1,
            ),
            AuthorizationTuple(
                address=auth_signer_1,
                nonce=0,
                signer=auth_signer_2,
            ),
        ],
        sender=sender,
        **tx_kwargs,
    )

    post_auth_1: dict = {
        "nonce": 2 if self_sponsored else 1,
        "code": Spec.delegation_designation(auth_signer_2),
    }
    if not self_sponsored:
        post_auth_1["balance"] = auth_signer_1_balance

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            auth_signer_1: Account(**post_auth_1),
            auth_signer_2: Account(
                nonce=1,
                code=Spec.delegation_designation(auth_signer_1),
                balance=auth_signer_2_balance,
            ),
            callee_address: Account(storage=callee_storage),
        },
    )


@pytest.mark.parametrize(
    "balance",
    [0, 1],
)
def test_self_code_on_set_code(
    state_test: StateTestFiller,
    pre: Alloc,
    balance: int,
) -> None:
    """Test codesize and codecopy operations on a set-code address."""
    auth_signer = pre.fund_eoa(balance)

    slot = count(1)
    slot_code_size_result = next(slot)
    slot_code_copy_result = next(slot)
    slot_self_balance_result = next(slot)

    set_code = (
        Op.SSTORE(slot_code_size_result, Op.CODESIZE)
        + Op.CODECOPY(0, 0, Op.CODESIZE)
        + Op.SSTORE(slot_code_copy_result, Op.MLOAD(0))
        + Op.SSTORE(slot_self_balance_result, Op.SELFBALANCE)
        + Op.STOP
    )
    set_code_to_address = pre.deploy_contract(set_code)

    storage = Storage()
    storage[slot_code_size_result] = len(set_code)
    storage[slot_code_copy_result] = bytes(set_code).ljust(32, b"\x00")[:32]
    storage[slot_self_balance_result] = balance

    tx = Transaction(
        to=auth_signer,
        authorization_list=[
            AuthorizationTuple(
                address=set_code_to_address,
                nonce=0,
                signer=auth_signer,
            ),
        ],
        sender=pre.fund_eoa(),
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            set_code_to_address: Account(storage={}),
            auth_signer: Account(
                nonce=1,
                code=Spec.delegation_designation(set_code_to_address),
                storage=storage,
                balance=balance,
            ),
        },
    )


@pytest.mark.with_all_create_opcodes
def test_set_code_to_account_deployed_in_same_tx(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Op,
) -> None:
    """
    Test setting the code of an account to an address that is deployed in the
    same transaction, and test calling the set-code address and the deployed
    contract.
    """
    auth_signer = pre.fund_eoa(auth_account_start_balance)

    success_slot = 1

    deployed_code: Bytecode = Op.SSTORE(success_slot, 1) + Op.STOP
    initcode: Bytecode = Initcode(deploy_code=deployed_code)

    deployed_contract_address_slot = 1
    signer_call_return_code_slot = 2
    deployed_contract_call_return_code_slot = 3

    call_opcode = Op.CALL

    contract_creator_code: Bytecode = (
        Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.SSTORE(
            deployed_contract_address_slot,
            create_opcode(offset=0, size=Op.CALLDATASIZE),
        )
        + Op.SSTORE(
            signer_call_return_code_slot, call_opcode(address=auth_signer)
        )
        + Op.SSTORE(
            deployed_contract_call_return_code_slot,
            call_opcode(address=Op.SLOAD(deployed_contract_address_slot)),
        )
        + Op.STOP()
    )

    contract_creator_address = pre.deploy_contract(contract_creator_code)

    deployed_contract_address = compute_create_address(
        address=contract_creator_address,
        nonce=1,
        salt=0,
        initcode=initcode,
        opcode=create_opcode,
    )

    tx = Transaction(
        to=contract_creator_address,
        value=0,
        data=initcode,
        authorization_list=[
            AuthorizationTuple(
                address=deployed_contract_address,
                nonce=0,
                signer=auth_signer,
            ),
        ],
        sender=pre.fund_eoa(),
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            deployed_contract_address: Account(
                storage={success_slot: 1},
            ),
            auth_signer: Account(
                nonce=1,
                code=Spec.delegation_designation(deployed_contract_address),
                storage={success_slot: 1},
            ),
            contract_creator_address: Account(
                storage={
                    deployed_contract_address_slot: deployed_contract_address,
                    signer_call_return_code_slot: 1,
                    deployed_contract_call_return_code_slot: 1,
                }
            ),
        },
    )


@pytest.mark.parametrize(
    "external_sendall_recipient",
    [False, True],
)
@pytest.mark.parametrize(
    "balance",
    [0, 1],
)
@pytest.mark.parametrize("call_set_code_first", [False, True])
@pytest.mark.parametrize("create_opcode", [Op.CREATE, Op.CREATE2])
def test_set_code_to_self_destructing_account_deployed_in_same_tx(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Op,
    call_set_code_first: bool,
    external_sendall_recipient: bool,
    balance: int,
) -> None:
    """
    Test setting the code of an account to an account that contains the
    SELFDESTRUCT opcode and was deployed in the same transaction, and test
    calling the set-code address and the deployed in both sequence orders.
    """
    auth_signer = pre.fund_eoa(balance)
    if external_sendall_recipient:
        recipient = pre.fund_eoa(0)
    else:
        recipient = auth_signer

    success_slot = 1

    deployed_code = Op.SSTORE(success_slot, 1) + Op.SELFDESTRUCT(recipient)
    initcode = Initcode(deploy_code=deployed_code)

    deployed_contract_address_slot = 1
    signer_call_return_code_slot = 2
    deployed_contract_call_return_code_slot = 3

    call_opcode = Op.CALL

    contract_creator_code: Bytecode = Op.CALLDATACOPY(
        0, 0, Op.CALLDATASIZE
    ) + Op.SSTORE(
        deployed_contract_address_slot,
        create_opcode(offset=0, size=Op.CALLDATASIZE),
    )
    if call_set_code_first:
        contract_creator_code += Op.SSTORE(
            signer_call_return_code_slot, call_opcode(address=auth_signer)
        ) + Op.SSTORE(
            deployed_contract_call_return_code_slot,
            call_opcode(address=Op.SLOAD(deployed_contract_address_slot)),
        )
    else:
        contract_creator_code += Op.SSTORE(
            deployed_contract_call_return_code_slot,
            call_opcode(address=Op.SLOAD(deployed_contract_address_slot)),
        ) + Op.SSTORE(
            signer_call_return_code_slot, call_opcode(address=auth_signer)
        )

    contract_creator_code += Op.STOP

    contract_creator_address = pre.deploy_contract(contract_creator_code)

    deployed_contract_address = compute_create_address(
        address=contract_creator_address,
        nonce=1,
        initcode=initcode,
        opcode=create_opcode,
    )

    tx = Transaction(
        to=contract_creator_address,
        value=0,
        data=initcode,
        authorization_list=[
            AuthorizationTuple(
                address=deployed_contract_address,
                nonce=0,
                signer=auth_signer,
            ),
        ],
        sender=pre.fund_eoa(),
    )

    post = {
        deployed_contract_address: Account.NONEXISTENT,
        auth_signer: Account(
            nonce=1,
            code=Spec.delegation_designation(deployed_contract_address),
            storage={success_slot: 1},
            balance=balance if not external_sendall_recipient else 0,
        ),
        contract_creator_address: Account(
            storage={
                deployed_contract_address_slot: deployed_contract_address,
                signer_call_return_code_slot: 1,
                deployed_contract_call_return_code_slot: 1,
            }
        ),
    }

    if external_sendall_recipient and balance > 0:
        post[recipient] = Account(balance=balance)

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post=post,
    )


@pytest.mark.bigmem
@pytest.mark.xdist_group(name="bigmem")
def test_set_code_multiple_first_valid_authorization_tuples_same_signer(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test setting the code of an account with multiple authorization tuples from
    the same signer.
    """
    auth_signer = pre.fund_eoa(auth_account_start_balance)

    tuple_count = 10

    success_slot = 0

    addresses = [
        pre.deploy_contract(Op.SSTORE(i, 1) + Op.STOP)
        for i in range(tuple_count)
    ]

    tx = Transaction(
        to=auth_signer,
        value=0,
        authorization_list=[
            AuthorizationTuple(
                address=address,
                nonce=0,
                signer=auth_signer,
            )
            for address in addresses
        ],
        sender=pre.fund_eoa(),
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            auth_signer: Account(
                nonce=1,
                code=Spec.delegation_designation(addresses[0]),
                storage={
                    success_slot: 1,
                },
            ),
        },
    )


@pytest.mark.bigmem
@pytest.mark.xdist_group(name="bigmem")
def test_set_code_multiple_valid_authorization_tuples_same_signer_increasing_nonce(  # noqa: E501
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test setting the code of an account with multiple authorization tuples from
    the same signer and each authorization tuple has an increasing nonce,
    therefore the last tuple is executed.
    """
    auth_signer = pre.fund_eoa(auth_account_start_balance)

    tuple_count = 10

    success_slot = tuple_count - 1

    addresses = [
        pre.deploy_contract(Op.SSTORE(i, 1) + Op.STOP)
        for i in range(tuple_count)
    ]

    tx = Transaction(
        to=auth_signer,
        value=0,
        authorization_list=[
            AuthorizationTuple(
                address=address,
                nonce=i,
                signer=auth_signer,
            )
            for i, address in enumerate(addresses)
        ],
        sender=pre.fund_eoa(),
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            auth_signer: Account(
                nonce=10,
                code=Spec.delegation_designation(addresses[success_slot]),
                storage={
                    success_slot: 1,
                },
            ),
        },
    )


@pytest.mark.bigmem
@pytest.mark.xdist_group(name="bigmem")
def test_set_code_multiple_valid_authorization_tuples_same_signer_increasing_nonce_self_sponsored(  # noqa: E501
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test setting the code of an account with multiple authorization tuples from
    the same signer and each authorization tuple has an increasing nonce,
    therefore the last tuple is executed, and the transaction is
    self-sponsored.
    """
    auth_signer = pre.fund_eoa()

    tuple_count = 10

    success_slot = tuple_count - 1

    addresses = [
        pre.deploy_contract(Op.SSTORE(i, 1) + Op.STOP)
        for i in range(tuple_count)
    ]

    tx = Transaction(
        to=auth_signer,
        value=0,
        authorization_list=[
            AuthorizationTuple(
                address=address,
                nonce=i + 1,
                signer=auth_signer,
            )
            for i, address in enumerate(addresses)
        ],
        sender=auth_signer,
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            auth_signer: Account(
                nonce=11,
                code=Spec.delegation_designation(addresses[success_slot]),
                storage={
                    success_slot: 1,
                },
            ),
        },
    )


def test_set_code_multiple_valid_authorization_tuples_first_invalid_same_signer(  # noqa: E501
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test setting the code of an account with multiple authorization tuples from
    the same signer but the first tuple is invalid.
    """
    auth_signer = pre.fund_eoa(auth_account_start_balance)

    success_slot = 1

    tuple_count = 10

    addresses = [
        pre.deploy_contract(Op.SSTORE(i, 1) + Op.STOP)
        for i in range(tuple_count)
    ]

    tx = Transaction(
        to=auth_signer,
        value=0,
        authorization_list=[
            AuthorizationTuple(
                address=address,
                nonce=1 if i == 0 else 0,
                signer=auth_signer,
            )
            for i, address in enumerate(addresses)
        ],
        sender=pre.fund_eoa(),
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            auth_signer: Account(
                nonce=1,
                code=Spec.delegation_designation(addresses[1]),
                storage={
                    success_slot: 1,
                },
            ),
        },
    )


@pytest.mark.bigmem
@pytest.mark.xdist_group(name="bigmem")
def test_set_code_all_invalid_authorization_tuples(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test setting the code of an account with multiple authorization tuples from
    the same signer and all of them are invalid.
    """
    auth_signer = pre.fund_eoa(auth_account_start_balance)

    tuple_count = 10

    addresses = [
        pre.deploy_contract(Op.SSTORE(i, 1) + Op.STOP)
        for i in range(tuple_count)
    ]

    tx = Transaction(
        to=auth_signer,
        value=0,
        authorization_list=[
            AuthorizationTuple(
                address=address,
                nonce=1,
                signer=auth_signer,
            )
            for _, address in enumerate(addresses)
        ],
        sender=pre.fund_eoa(),
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            auth_signer: Account.NONEXISTENT,
        },
    )


@pytest.mark.bigmem
@pytest.mark.xdist_group(name="bigmem")
def test_set_code_using_chain_specific_id(
    state_test: StateTestFiller,
    pre: Alloc,
    chain_config: ChainConfig,
) -> None:
    """
    Test sending a transaction to set the code of an account using a
    chain-specific ID.
    """
    auth_signer = pre.fund_eoa(auth_account_start_balance)

    success_slot = 1

    set_code = Op.SSTORE(success_slot, 1) + Op.STOP
    set_code_to_address = pre.deploy_contract(set_code)

    tx = Transaction(
        to=auth_signer,
        value=0,
        authorization_list=[
            AuthorizationTuple(
                address=set_code_to_address,
                nonce=0,
                chain_id=chain_config.chain_id,
                signer=auth_signer,
            )
        ],
        sender=pre.fund_eoa(),
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            auth_signer: Account(
                nonce=1,
                code=Spec.delegation_designation(set_code_to_address),
                storage={
                    success_slot: 1,
                },
            ),
        },
    )


SECP256K1N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
SECP256K1N_OVER_2 = SECP256K1N // 2


@pytest.mark.bigmem
@pytest.mark.xdist_group(name="bigmem")
@pytest.mark.parametrize(
    "v,r,s",
    [
        pytest.param(0, 1, 1, id="v=0,r=1,s=1"),
        pytest.param(1, 1, 1, id="v=1,r=1,s=1"),
        pytest.param(0, SECP256K1N - 2, 1, id="v=0,r=SECP256K1N-2,s=1"),
        pytest.param(1, SECP256K1N - 2, 1, id="v=1,r=SECP256K1N-2,s=1"),
        pytest.param(
            0, 1, SECP256K1N_OVER_2, id="v=0,r=1,s=SECP256K1N_OVER_2"
        ),
        pytest.param(
            1, 1, SECP256K1N_OVER_2, id="v=1,r=1,s=SECP256K1N_OVER_2"
        ),
    ],
)
def test_set_code_using_valid_synthetic_signatures(
    state_test: StateTestFiller,
    pre: Alloc,
    chain_config: ChainConfig,
    v: int,
    r: int,
    s: int,
) -> None:
    """
    Test sending a transaction to set the code of an account using synthetic
    signatures.
    """
    success_slot = 1

    set_code = Op.SSTORE(success_slot, 1) + Op.STOP
    set_code_to_address = pre.deploy_contract(set_code)

    authorization_tuple = AuthorizationTuple(
        address=set_code_to_address,
        nonce=0,
        chain_id=chain_config.chain_id,
        v=v,
        r=r,
        s=s,
    )

    auth_signer = authorization_tuple.signer

    tx = Transaction(
        to=auth_signer,
        value=0,
        authorization_list=[authorization_tuple],
        sender=pre.fund_eoa(),
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            auth_signer: Account(
                nonce=1,
                code=Spec.delegation_designation(set_code_to_address),
                storage={
                    success_slot: 1,
                },
            ),
        },
    )


@pytest.mark.bigmem
@pytest.mark.xdist_group(name="bigmem")
@pytest.mark.parametrize(
    "v,r,s",
    [
        # V
        pytest.param(2, 1, 1, id="v=2"),
        pytest.param(27, 1, 1, id="v=27"),  # Type-0 transaction valid value
        pytest.param(28, 1, 1, id="v=28"),  # Type-0 transaction valid value
        pytest.param(29, 1, 1, id="v=29"),  # Type-0 replay-protected
        # transaction valid value (chain_id=2)
        pytest.param(35, 1, 1, id="v=35"),  # Type-0 replay-protected
        # transaction valid value
        pytest.param(36, 1, 1, id="v=36"),  # Type-0 replay-protected
        # transaction valid value
        pytest.param(2**8 - 1, 1, 1, id="v=2**8-1"),
        # R
        pytest.param(1, 0, 1, id="r=0"),
        # In range but not the x-coordinate of any curve point: 5 is the
        # smallest such value, as 5**3 + 7 is a quadratic non-residue mod p.
        # Recovery has no solution, so the authorization is skipped.
        pytest.param(0, 5, 1, id="r=5_not_on_curve"),
        # SECP256K1N - 1 is in range and, by chance, also off the curve.
        pytest.param(0, SECP256K1N - 1, 1, id="r=SECP256K1N-1"),
        pytest.param(0, SECP256K1N, 1, id="r=SECP256K1N"),
        pytest.param(0, SECP256K1N + 1, 1, id="r=SECP256K1N+1"),
        pytest.param(1, 2**256 - 1, 1, id="r=2**256-1"),
        # S
        pytest.param(1, 1, 0, id="s=0"),
        pytest.param(0, 1, SECP256K1N_OVER_2 - 1, id="s=SECP256K1N_OVER_2-1"),
        pytest.param(0, 1, SECP256K1N_OVER_2, id="s=SECP256K1N_OVER_2"),
        pytest.param(0, 1, SECP256K1N_OVER_2 + 1, id="s=SECP256K1N_OVER_2+1"),
        pytest.param(0, 1, SECP256K1N - 1, id="s=SECP256K1N-1"),
        pytest.param(0, 1, SECP256K1N, id="s=SECP256K1N"),
        pytest.param(0, 1, SECP256K1N + 1, id="s=SECP256K1N+1"),
        pytest.param(0, 1, 2**256 - 1, id="s=2**256-1"),
        # All Values
        pytest.param(0, 0, 0, id="v=r=s=0"),
        pytest.param(
            2**8 - 1, 2**256 - 1, 2**256 - 1, id="v=2**8-1,r=s=2**256-1"
        ),
    ],
)
@pytest.mark.eels_base_coverage
def test_valid_tx_invalid_auth_signature(
    state_test: StateTestFiller,
    pre: Alloc,
    chain_config: ChainConfig,
    v: int,
    r: int,
    s: int,
) -> None:
    """
    Test sending a transaction to set the code of an account using synthetic
    signatures, the transaction is valid but the authorization should not go
    through.
    """
    success_slot = 1

    callee_code = Op.SSTORE(success_slot, 1) + Op.STOP
    callee_address = pre.deploy_contract(callee_code)

    authorization_tuple = AuthorizationTuple(
        address=0,
        nonce=0,
        chain_id=chain_config.chain_id,
        v=v,
        r=r,
        s=s,
    )

    tx = Transaction(
        to=callee_address,
        value=0,
        authorization_list=[authorization_tuple],
        sender=pre.fund_eoa(),
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            callee_address: Account(
                storage={success_slot: 1},
            ),
        },
    )


def test_signature_s_out_of_range(
    state_test: StateTestFiller,
    pre: Alloc,
    chain_config: ChainConfig,
    fork: Fork,
) -> None:
    """
    Test sending a transaction with an authorization tuple where the signature
    s value is out of range by modifying its value to be `SECP256K1N - S` and
    flipping the v value.
    """
    auth_signer = pre.fund_eoa(0)

    set_code = Op.STOP
    set_code_to_address = pre.deploy_contract(set_code)

    authorization_tuple = AuthorizationTuple(
        address=set_code_to_address,
        nonce=0,
        chain_id=chain_config.chain_id,
        signer=auth_signer,
    )

    authorization_tuple.s = HexNumber(SECP256K1N - authorization_tuple.s)
    authorization_tuple.v = HexNumber(1 - authorization_tuple.v)

    assert authorization_tuple.s > SECP256K1N_OVER_2

    success_slot = 1
    entry_code = Op.SSTORE(success_slot, 1) + Op.STOP
    entry_address = pre.deploy_contract(entry_code)

    tx = Transaction(
        to=entry_address,
        value=0,
        authorization_list=[authorization_tuple],
        sender=pre.fund_eoa(),
    )

    expected_block_access_list = None
    if fork.is_eip_enabled(7928):
        # High-s rejected pre-load -> authority not in BAL (EIP-7928).
        expected_block_access_list = BlockAccessListExpectation(
            account_expectations={
                tx.sender: BalAccountExpectation(
                    nonce_changes=[
                        BalNonceChange(block_access_index=1, post_nonce=1)
                    ],
                ),
                entry_address: BalAccountExpectation(
                    storage_changes=[
                        BalStorageSlot(
                            slot=success_slot,
                            slot_changes=[
                                BalStorageChange(
                                    block_access_index=1, post_value=1
                                )
                            ],
                        )
                    ],
                ),
                auth_signer: None,
                set_code_to_address: None,
            }
        )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            auth_signer: Account.NONEXISTENT,
            entry_address: Account(
                storage={success_slot: 1},
            ),
        },
        expected_block_access_list=expected_block_access_list,
    )


class InvalidChainID(StrEnum):
    """Invalid chain IDs for the authorization tuple."""

    MAX_AUTH_CHAIN_ID = "2**256-1"
    CORRECT_CHAIN_ID_PLUS_ONE = "correct_chain_id+1"
    CORRECT_CHAIN_ID_MINUS_ONE = "correct_chain_id-1"


def invalid_chain_id_cases() -> List[ParameterSet]:
    """
    Return the invalid chain id cases that apply to the current chain.

    One less than the correct chain id is only invalid when the correct
    chain id is greater than one: zero is the wildcard that authorizes the
    tuple on any chain, so the case cannot be generated on mainnet.
    """
    cases = [
        pytest.param(
            InvalidChainID.MAX_AUTH_CHAIN_ID, id="auth_chain_id=2**256-1"
        ),
        pytest.param(
            InvalidChainID.CORRECT_CHAIN_ID_PLUS_ONE,
            id="auth_chain_id=correct_chain_id+1",
        ),
    ]
    if ChainConfigDefaults.chain_id > 1:
        cases.append(
            pytest.param(
                InvalidChainID.CORRECT_CHAIN_ID_MINUS_ONE,
                id="auth_chain_id=correct_chain_id-1",
            )
        )
    return cases


@pytest.mark.parametrize("invalid_chain_id_case", invalid_chain_id_cases())
def test_valid_tx_invalid_chain_id(
    state_test: StateTestFiller,
    pre: Alloc,
    chain_config: ChainConfig,
    invalid_chain_id_case: InvalidChainID,
) -> None:
    """
    Test sending a transaction where the chain id field does not match the
    current chain's id.
    """
    auth_signer = pre.fund_eoa(auth_account_start_balance)

    success_slot = 1
    return_slot = 2

    set_code = Op.RETURN(0, 1)
    set_code_to_address = pre.deploy_contract(set_code)

    if invalid_chain_id_case == InvalidChainID.MAX_AUTH_CHAIN_ID:
        auth_chain_id = Spec.MAX_AUTH_CHAIN_ID
    elif invalid_chain_id_case == InvalidChainID.CORRECT_CHAIN_ID_PLUS_ONE:
        auth_chain_id = chain_config.chain_id + 1
    elif invalid_chain_id_case == InvalidChainID.CORRECT_CHAIN_ID_MINUS_ONE:
        auth_chain_id = chain_config.chain_id - 1
        assert auth_chain_id != 0, (
            "zero authorizes the tuple on any chain, so the test would pass "
            "for the wrong reason"
        )
    else:
        raise ValueError(f"Invalid chain ID case: {invalid_chain_id_case}")

    authorization = AuthorizationTuple(
        address=set_code_to_address,
        nonce=0,
        chain_id=auth_chain_id,
        signer=auth_signer,
    )

    entry_code = (
        Op.SSTORE(success_slot, 1)
        + Op.CALL(address=auth_signer)
        + Op.SSTORE(return_slot, Op.RETURNDATASIZE)
    )
    entry_address = pre.deploy_contract(entry_code)

    tx = Transaction(
        to=entry_address,
        value=0,
        authorization_list=[authorization],
        error=None,
        sender=pre.fund_eoa(),
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            auth_signer: Account.NONEXISTENT,
            entry_address: Account(
                storage={
                    success_slot: 1,
                    return_slot: 0,
                },
            ),
        },
    )


@pytest.mark.parametrize(
    "account_nonce,authorization_nonce",
    [
        pytest.param(
            Spec.MAX_NONCE,
            Spec.MAX_NONCE,
            id="nonce=2**64-1",
        ),
        pytest.param(
            Spec.MAX_NONCE - 1,
            Spec.MAX_NONCE - 1,
            id="nonce=2**64-2",
        ),
        pytest.param(
            0,
            1,
            id="nonce=1,account_nonce=0",
        ),
        pytest.param(
            1,
            0,
            id="nonce=0,account_nonce=1",
        ),
    ],
)
@pytest.mark.pre_alloc_mutable()
def test_nonce_validity(
    state_test: StateTestFiller,
    pre: Alloc,
    account_nonce: int,
    authorization_nonce: int,
    fork: Fork,
) -> None:
    """
    Test sending a transaction where the nonce field of an authorization almost
    overflows the maximum value.

    Also test calling the account of the authorization signer in order to
    verify that the account is not warm.
    """
    auth_signer = pre.fund_eoa(auth_account_start_balance, nonce=account_nonce)

    success_slot = 1
    return_slot = 2

    valid_authorization = (
        authorization_nonce < 2**64 - 1
        and account_nonce == authorization_nonce
    )
    set_code = Op.RETURN(0, 1)
    set_code_to_address = pre.deploy_contract(set_code)

    authorization = AuthorizationTuple(
        address=set_code_to_address,
        nonce=authorization_nonce,
        signer=auth_signer,
    )

    entry_code = (
        Op.SSTORE(success_slot, 1)
        + Op.CALL(address=auth_signer)
        + Op.SSTORE(return_slot, Op.RETURNDATASIZE)
    )
    entry_address = pre.deploy_contract(entry_code)

    tx = Transaction(
        to=entry_address,
        value=0,
        authorization_list=[authorization],
        sender=pre.fund_eoa(),
    )

    expected_block_access_list = None
    if fork.is_eip_enabled(7928):
        # Invalid auth -> CALL(auth_signer) returns 0; SSTORE(return_slot, 0)
        # is a no-op write and is demoted to storage_reads per EIP-7928.
        if valid_authorization:
            entry_expectation = BalAccountExpectation(
                storage_changes=[
                    BalStorageSlot(
                        slot=success_slot,
                        slot_changes=[
                            BalStorageChange(
                                block_access_index=1, post_value=1
                            )
                        ],
                    ),
                    BalStorageSlot(
                        slot=return_slot,
                        slot_changes=[
                            BalStorageChange(
                                block_access_index=1, post_value=1
                            )
                        ],
                    ),
                ],
            )
            auth_signer_expectation: BalAccountExpectation | None = (
                BalAccountExpectation(
                    nonce_changes=[
                        BalNonceChange(
                            block_access_index=1,
                            post_nonce=account_nonce + 1,
                        )
                    ],
                    code_changes=[
                        BalCodeChange(
                            block_access_index=1,
                            new_code=Spec.delegation_designation(
                                set_code_to_address
                            ),
                        )
                    ],
                )
            )
            set_code_target_expectation: BalAccountExpectation | None = (
                BalAccountExpectation.empty()
            )
        else:
            entry_expectation = BalAccountExpectation(
                storage_changes=[
                    BalStorageSlot(
                        slot=success_slot,
                        slot_changes=[
                            BalStorageChange(
                                block_access_index=1, post_value=1
                            )
                        ],
                    ),
                ],
                storage_reads=[return_slot],
            )
            # Auth failed; subsequent CALL still touches the signer.
            auth_signer_expectation = BalAccountExpectation.empty()
            set_code_target_expectation = None

        expected_block_access_list = BlockAccessListExpectation(
            account_expectations={
                tx.sender: BalAccountExpectation(
                    nonce_changes=[
                        BalNonceChange(block_access_index=1, post_nonce=1)
                    ],
                ),
                entry_address: entry_expectation,
                auth_signer: auth_signer_expectation,
                set_code_to_address: set_code_target_expectation,
            }
        )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            auth_signer: Account(
                nonce=(account_nonce + 1)
                if valid_authorization
                else account_nonce,
                code=Spec.delegation_designation(set_code_to_address)
                if valid_authorization
                else b"",
            )
            if authorization_nonce < 2**64 and account_nonce > 0
            else Account.NONEXISTENT,
            entry_address: Account(
                storage={
                    success_slot: 1,
                    return_slot: 1 if valid_authorization else 0,
                },
            ),
        },
        expected_block_access_list=expected_block_access_list,
    )


@pytest.mark.pre_alloc_mutable()
@pytest.mark.eels_base_coverage
def test_nonce_overflow_after_first_authorization(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test sending a transaction with two authorization where the first one bumps
    the nonce to 2**64-1 and the second would result in overflow.
    """
    nonce = 2**64 - 2
    auth_signer = pre.fund_eoa(auth_account_start_balance, nonce=nonce)

    success_slot = 1
    return_slot = 2

    set_code_1 = Op.RETURN(0, 1)
    set_code_to_address_1 = pre.deploy_contract(set_code_1)
    set_code_2 = Op.RETURN(0, 2)
    set_code_to_address_2 = pre.deploy_contract(set_code_2)

    authorization_list = [
        AuthorizationTuple(
            address=set_code_to_address_1,
            nonce=nonce,
            signer=auth_signer,
        ),
        AuthorizationTuple(
            address=set_code_to_address_2,
            nonce=nonce + 1,
            signer=auth_signer,
        ),
    ]

    entry_code = (
        Op.SSTORE(success_slot, 1)
        + Op.CALL(address=auth_signer)
        + Op.SSTORE(return_slot, Op.RETURNDATASIZE)
    )
    entry_address = pre.deploy_contract(entry_code)

    tx = Transaction(
        to=entry_address,
        value=0,
        authorization_list=authorization_list,
        sender=pre.fund_eoa(),
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            auth_signer: Account(
                nonce=nonce + 1,
                code=Spec.delegation_designation(set_code_to_address_1),
            ),
            entry_address: Account(
                storage={
                    success_slot: 1,
                    return_slot: 1,
                },
            ),
        },
    )


@pytest.mark.parametrize(
    "log_opcode",
    [
        Op.LOG0,
        Op.LOG1,
        Op.LOG2,
        Op.LOG3,
        Op.LOG4,
    ],
)
def test_set_code_to_log(
    state_test: StateTestFiller,
    pre: Alloc,
    log_opcode: Op,
) -> None:
    """
    Test setting the code of an account to a contract that performs the log
    operation.
    """
    sender = pre.fund_eoa()

    log_kwargs = {}
    if "topic_1" in log_opcode.kwargs:
        log_kwargs["topic_1"] = 1
    if "topic_2" in log_opcode.kwargs:
        log_kwargs["topic_2"] = 2
    if "topic_3" in log_opcode.kwargs:
        log_kwargs["topic_3"] = 3
    if "topic_4" in log_opcode.kwargs:
        log_kwargs["topic_4"] = 4

    set_to_code = (
        Op.MSTORE(0, 0x1234)
        + log_opcode(size=32, **log_kwargs)  # type: ignore
        + Op.STOP
    )
    set_to_address = pre.deploy_contract(set_to_code)

    tx = Transaction(
        to=sender,
        value=0,
        authorization_list=[
            AuthorizationTuple(
                address=set_to_address,
                nonce=1,
                signer=sender,
            ),
        ],
        sender=sender,
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            sender: Account(
                nonce=2,
                code=Spec.delegation_designation(set_to_address),
            ),
        },
    )


@pytest.mark.with_all_call_opcodes
@pytest.mark.with_all_precompiles
@with_code_at_precompile
@EIPChecklist.Precompile.Test.CallContexts.SetCode(eip=[7951, 7883, 7823])
def test_set_code_to_precompile(
    state_test: StateTestFiller,
    pre: Alloc,
    precompile: int,
    precompile_code: CodeAt,
    call_opcode: Op,
    fork: Fork,
) -> None:
    """
    Test setting the code of an account to a pre-compile address and executing
    all call opcodes. The delegated code is empty whatever the precompile's
    account holds, so the call costs only its access and returns the whole
    stipend: running the precompile or charging it cold changes the gas.
    """
    placed = place_code_at(pre, Address(precompile), precompile_code)
    auth_signer = pre.fund_eoa(auth_account_start_balance)

    # The authorization warms the authority, and precompiles are always warm.
    if "value" in call_opcode.kwargs:
        call_bytecode = call_opcode(
            address=auth_signer,
            gas=0,
            value=1,
            address_warm=True,
            delegated_address_warm=True,
            value_transfer=True,
        )
        value = 1
    else:
        call_bytecode = call_opcode(
            address=auth_signer,
            gas=0,
            address_warm=True,
            delegated_address_warm=True,
        )
        value = 0
    call_result = call_return_code(opcode=call_opcode, success=True)
    caller_code_storage = Storage()
    caller_code = (
        Op.SSTORE(
            caller_code_storage.store_next(call_result),
            call_bytecode,
            original_value=0,
            new_value=call_result,
        )
        + Op.SSTORE(
            caller_code_storage.store_next(0),
            Op.RETURNDATASIZE,
            original_value=0,
            new_value=0,
        )
        + Op.STOP
    )
    caller_code_address = pre.deploy_contract(caller_code, balance=value)

    authorization = AuthorizationTuple(
        address=Address(precompile),
        nonce=0,
        signer=auth_signer,
        creates_account=True,
    )
    gas_used = (
        fork.transaction_intrinsic_cost_calculator()(
            authorization_list_or_count=[authorization],
            return_cost_deducted_prior_execution=True,
        )
        + fork.transaction_top_frame_execution_gas(
            authorizations=[authorization]
        )
        + fork.transaction_top_frame_state_gas(authorizations=[authorization])
        + caller_code.gas_cost(fork)
    )
    if value:
        # The empty delegated code returns the whole stipend.
        gas_used -= fork.call_value_stipend()

    tx = Transaction(
        sender=pre.fund_eoa(),
        to=caller_code_address,
        authorization_list=[authorization],
        expected_receipt=TransactionReceipt(gas_used=gas_used),
    )

    expected_block_access_list = None
    if fork.is_eip_enabled(7928):
        # Precompile is loaded as execution target via delegation dispatch
        # for all 4 call opcodes. For DELEGATECALL/CALLCODE the precompile
        # provides the code but is not the call target, so its access has
        # to be recorded explicitly.
        expected_block_access_list = BlockAccessListExpectation(
            account_expectations={
                auth_signer: BalAccountExpectation(
                    nonce_changes=[
                        BalNonceChange(block_access_index=1, post_nonce=1)
                    ],
                    code_changes=[
                        BalCodeChange(
                            block_access_index=1,
                            new_code=Spec.delegation_designation(
                                Address(precompile)
                            ),
                        )
                    ],
                ),
                Address(precompile): BalAccountExpectation.empty(),
                **placed.absent_from_bal,
            }
        )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            auth_signer: Account(
                nonce=1,
                code=Spec.delegation_designation(Address(precompile)),
                storage={},
            ),
            **placed.post,
            caller_code_address: Account(
                storage=caller_code_storage,
            ),
        },
        expected_block_access_list=expected_block_access_list,
    )


@pytest.mark.with_all_precompiles
@with_code_at_precompile
@pytest.mark.parametrize(
    "delegation_set_in_tx",
    [
        pytest.param(False, id="delegation_in_pre"),
        pytest.param(True, id="delegation_set_in_tx"),
    ],
)
@pytest.mark.parametrize(
    "value",
    [pytest.param(0, id="zero_value"), pytest.param(1, id="non_zero_value")],
)
def test_transaction_to_account_delegating_to_precompile(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    precompile: int,
    precompile_code: CodeAt,
    delegation_set_in_tx: bool,
    value: int,
) -> None:
    """
    Send a transaction to an account delegating to a precompile: the
    delegated code is empty whatever the precompile's account holds, so the
    transaction runs nothing, pays only for reaching the account, and its
    value arrives.
    """
    placed = place_code_at(pre, Address(precompile), precompile_code)
    authorization_list: List[AuthorizationTuple] = []
    if delegation_set_in_tx:
        authority = pre.fund_eoa(amount=0)
        authorization_list = [
            AuthorizationTuple(
                address=Address(precompile),
                nonce=authority.nonce,
                signer=authority,
                creates_account=True,
                # Under EIP-2780 the value transfer already pays for
                # the write to the authority's account.
                first_write=value == 0,
            )
        ]
    else:
        authority = pre.fund_eoa(amount=0, delegation=Address(precompile))

    gas_used = (
        fork.transaction_intrinsic_cost_calculator()(
            sends_value=value > 0,
            recipient_type=RecipientType.DELEGATION_7702,
            authorization_list_or_count=authorization_list or None,
            return_cost_deducted_prior_execution=True,
        )
        + fork.transaction_top_frame_execution_gas(
            sends_value=value > 0,
            recipient_type=RecipientType.DELEGATION_7702,
            # Precompiles are always warm.
            delegation_warm=True,
            authorizations=authorization_list,
        )
        + fork.transaction_top_frame_state_gas(
            sends_value=value > 0,
            recipient_type=RecipientType.DELEGATION_7702,
            authorizations=authorization_list,
        )
    )
    sender = pre.fund_eoa()

    expected_block_access_list = None
    if fork.is_eip_enabled(7928):
        expected_block_access_list = BlockAccessListExpectation(
            account_expectations={
                Address(precompile): BalAccountExpectation.empty(),
                **placed.absent_from_bal,
            }
        )

    state_test(
        pre=pre,
        tx=Transaction(
            sender=sender,
            to=authority,
            value=value,
            authorization_list=authorization_list or None,
            expected_receipt=TransactionReceipt(gas_used=gas_used),
        ),
        post={
            sender: Account(nonce=1),
            authority: Account(
                balance=value,
                code=Spec.delegation_designation(Address(precompile)),
                storage={},
            ),
            **placed.post,
        },
        expected_block_access_list=expected_block_access_list,
    )


@pytest.mark.with_all_precompiles
@pytest.mark.valid_before("EIP8037")
def test_set_code_to_precompile_not_enough_gas_for_precompile_execution(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    precompile: int,
) -> None:
    """
    Test set code to precompile and making direct call in same transaction with
    intrinsic gas only, no extra gas for precompile execution.

    Redundant from EIP-8037: EIP-8037 replaces the one-dimensional
    gas model this test verifies. Auth intrinsic cost becomes
    (STATE_BYTES_PER_AUTH_BASE + STATE_BYTES_PER_NEW_ACCOUNT) *
    cost_per_state_byte per auth (state gas), plus
    PER_AUTH_BASE_COST (regular gas). Auth refund for existing
    accounts goes to state_gas_reservoir instead of refund_counter,
    making the discount calculation (PER_EMPTY_ACCOUNT_COST -
    PER_AUTH_BASE_COST) and receipt gas expectation invalid.

    From EIP-8037 the equivalent coverage is
    ``test_value_moving_with_tx_delegation.py`` under
    ``tests/amsterdam/eip2780_reduce_intrinsic_tx_gas/`` (value to a
    same-tx authority at exact gas) and the existing-authority receipt
    tests in ``test_state_gas_set_code.py``. A precompile delegation
    target adds no new path there because its body never runs.
    """
    auth_signer = pre.fund_eoa(amount=1)
    auth = AuthorizationTuple(
        address=Address(precompile), nonce=0, signer=auth_signer
    )

    intrinsic_gas = fork.transaction_intrinsic_cost_calculator()(
        authorization_list_or_count=[auth],
    )
    gas_costs = fork.gas_costs()
    per_auth_discount = (
        gas_costs.AUTH_PER_EMPTY_ACCOUNT
        - gas_costs.REFUND_AUTH_PER_EXISTING_ACCOUNT
    )
    discount = min(
        per_auth_discount,
        intrinsic_gas // 5,  # max discount EIP-3529
    )

    tx = Transaction(
        sender=pre.fund_eoa(),
        to=auth_signer,
        gas_limit=intrinsic_gas,
        value=1,
        authorization_list=[auth],
        # explicitly check expected gas, no precompile code executed
        expected_receipt=TransactionReceipt(
            cumulative_gas_used=intrinsic_gas - discount
        ),
    )

    state_test(
        pre=pre,
        tx=tx,
        post={
            auth_signer: Account(
                # implicitly checks no OOG, successful tx transfers ``value=1``
                balance=2,
                code=Spec.delegation_designation(Address(precompile)),
                nonce=1,
            ),
        },
    )


def deposit_contract_initial_storage() -> Storage:
    """Return the initial storage of the deposit contract."""
    storage = Storage()
    deposit_contract_tree_depth = 32
    next_hash = sha256(b"\x00" * 64).digest()
    for i in range(
        deposit_contract_tree_depth + 2, deposit_contract_tree_depth * 2 + 1
    ):
        storage[i] = next_hash
        next_hash = sha256(next_hash + next_hash).digest()
    return storage


@pytest.mark.with_all_call_opcodes(
    selector=(
        lambda opcode: (
            opcode
            not in [
                Op.STATICCALL,
                Op.CALLCODE,
                Op.DELEGATECALL,
            ]
        )
    )
)
@pytest.mark.with_all_system_contracts(
    marks=lambda system_contract: (
        pytest.mark.execute(
            pytest.mark.skip(reason="The proofs are for chain ID 1")
        )
        if REQUEST_TYPE_BY_ADDRESS.get(Address(system_contract))
        in (ValidatorPQRegistrationRequest, BuilderPQRegistrationRequest)
        else None
    )
)
def test_set_code_to_system_contract(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    system_contract: int,
    call_opcode: Op,
) -> None:
    """Test setting the code of an account to a system contract."""
    caller_code_storage = Storage()
    call_return_code_slot = caller_code_storage.store_next(
        call_return_code(
            opcode=call_opcode,
            success=True,
        )
    )
    call_return_data_size_slot = caller_code_storage.store_next(0)

    call_value = 0

    # Setup the initial storage of the account to mimic the system contract if
    # required
    match system_contract:
        case Address(0x00000000219AB540356CBB839CBE05303D7705FA):  # EIP-6110
            # Deposit contract needs specific storage values, so we set them on
            # the account
            auth_signer = pre.fund_eoa(
                auth_account_start_balance,
                storage=deposit_contract_initial_storage(),
            )
        case Address(0x000F3DF6D732807EF1319FB7B8BB8522D0BEAC02):  # EIP-4788
            auth_signer = pre.fund_eoa(
                auth_account_start_balance, storage=Storage({1: 1})
            )
        case _:
            # Pre-fund without storage
            auth_signer = pre.fund_eoa(auth_account_start_balance)

    # Fabricate the payload for the system contract
    if Address(system_contract) in REQUEST_TYPE_BY_ADDRESS:
        rt = REQUEST_TYPE_BY_ADDRESS[Address(system_contract)]
        request = rt.from_index(0)
        if isinstance(request, FeeSystemContractRequest):
            # `from_index` leaves the fee unset; pay the zero-excess fee the
            # delegated contract charges.
            request.fee = request.get_fee(0)
        caller_payload = request.calldata
        call_value = request.value
    else:
        match system_contract:
            case Address(
                0x000F3DF6D732807EF1319FB7B8BB8522D0BEAC02
            ):  # EIP-4788
                caller_payload = Hash(1)
                caller_code_storage[call_return_data_size_slot] = 32
            case Address(
                0x0000F90827F1C53A10CB7A02335B175320002935
            ):  # EIP-2935
                # This payload is used to identify the number of blocks to be
                # subtracted from the latest block number
                caller_payload = Hash(1)
                caller_code_storage[call_return_data_size_slot] = 32
            case _:
                raise ValueError(
                    f"Not implemented system contract: {system_contract}"
                )

    # Setup the code to call the system contract
    match system_contract:
        case Address(0x0000F90827F1C53A10CB7A02335B175320002935):  # EIP-2935
            # Do a trick here to get the block number of the penultimate block
            # to ensure it is saved in the history contract
            check_block_number = Op.SUB(Op.NUMBER, Op.CALLDATALOAD(0))
            call_system_contract_code = Op.MSTORE(
                0, check_block_number
            ) + Op.SSTORE(
                call_return_code_slot,
                call_opcode(
                    address=auth_signer, value=call_value, args_size=32
                ),
            )
        case _:
            # Call another system contract with fabricated payload
            call_system_contract_code = Op.CALLDATACOPY(
                0, 0, Op.CALLDATASIZE
            ) + Op.SSTORE(
                call_return_code_slot,
                call_opcode(
                    address=auth_signer,
                    value=call_value,
                    args_size=Op.CALLDATASIZE,
                ),
            )

    caller_code = (
        call_system_contract_code
        + Op.SSTORE(call_return_data_size_slot, Op.RETURNDATASIZE)
        + Op.STOP
    )
    caller_code_address = pre.deploy_contract(caller_code)
    sender = pre.fund_eoa()

    txs = [
        Transaction(
            sender=sender,
            to=caller_code_address,
            value=call_value,
            data=caller_payload,
            authorization_list=[
                AuthorizationTuple(
                    address=Address(system_contract),
                    nonce=auth_signer.nonce,
                    signer=auth_signer,
                ),
            ],
        )
    ]

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=txs,
                # Verify nothing slipped into the requests trie.
                header_verify=Header(requests_hash=Requests()),
            )
        ],
        post={
            auth_signer: Account(
                nonce=auth_signer.nonce + 1,
                code=Spec.delegation_designation(Address(system_contract)),
            ),
            caller_code_address: Account(
                storage=caller_code_storage,
            ),
        },
    )


@pytest.mark.with_all_tx_types(
    selector=lambda tx_type: tx_type not in (4, 6),
    marks=lambda tx_type: (
        pytest.mark.execute(pytest.mark.skip("incompatible tx"))
        if tx_type in [0, 3]
        else None
    ),
)
@pytest.mark.parametrize(
    "same_block",
    [
        pytest.param(
            True,
            marks=[
                pytest.mark.execute(
                    pytest.mark.skip("duplicate scenario for execute")
                )
            ],
            id="same_block",
        ),
        pytest.param(False, id="different_block"),
    ],
)
def test_eoa_tx_after_set_code(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    tx_type: int,
    fork: Fork,
    same_block: bool,
) -> None:
    """
    Test sending a transaction from an EOA after code has been set to the
    account.
    """
    auth_signer = pre.fund_eoa()

    set_code = Op.SSTORE(1, Op.ADD(Op.SLOAD(1), 1)) + Op.STOP
    set_code_to_address = pre.deploy_contract(set_code)

    first_eoa_tx = Transaction(
        sender=pre.fund_eoa(),
        to=auth_signer,
        value=0,
        authorization_list=[
            AuthorizationTuple(
                address=set_code_to_address,
                nonce=0,
                signer=auth_signer,
            ),
        ],
    )
    auth_signer.nonce += 1  # type: ignore

    follow_up_eoa_txs: List[Transaction] = []
    match tx_type:
        case 0:
            follow_up_eoa_txs.extend(
                [
                    Transaction(
                        ty=tx_type,
                        sender=auth_signer,
                        to=auth_signer,
                        value=0,
                        protected=True,
                    ),
                    Transaction(
                        ty=tx_type,
                        sender=auth_signer,
                        to=auth_signer,
                        value=0,
                        protected=False,
                    ),
                ]
            )
        case 1:
            follow_up_eoa_txs.append(
                Transaction(
                    ty=tx_type,
                    sender=auth_signer,
                    to=auth_signer,
                    value=0,
                    access_list=[
                        AccessList(
                            address=auth_signer,
                            storage_keys=[1],
                        )
                    ],
                )
            )
        case 2:
            follow_up_eoa_txs.append(
                Transaction(
                    ty=tx_type,
                    sender=auth_signer,
                    to=auth_signer,
                    value=0,
                    max_fee_per_gas=1_000,
                    max_priority_fee_per_gas=1_000,
                )
            )
        case 3:
            follow_up_eoa_txs.append(
                Transaction(
                    ty=tx_type,
                    sender=auth_signer,
                    to=auth_signer,
                    value=0,
                    max_fee_per_gas=1_000,
                    max_priority_fee_per_gas=1_000,
                    max_fee_per_blob_gas=fork.min_base_fee_per_blob_gas() * 10,
                    blob_versioned_hashes=add_kzg_version(
                        [Hash(1)],
                        Spec4844.BLOB_COMMITMENT_VERSION_KZG,
                    ),
                )
            )
        case _:
            raise ValueError(
                f"Unsupported tx type: {tx_type}, test needs update"
            )

    if same_block:
        blocks = [Block(txs=[first_eoa_tx] + follow_up_eoa_txs)]
    else:
        blocks = [
            Block(txs=[first_eoa_tx]),
            Block(txs=follow_up_eoa_txs),
        ]
    blockchain_test(
        pre=pre,
        blocks=blocks,
        post={
            auth_signer: Account(
                nonce=3 if tx_type == 0 else 2,
                code=Spec.delegation_designation(set_code_to_address),
                storage={1: 3 if tx_type == 0 else 2},
            ),
        },
    )


@pytest.mark.parametrize(
    "self_sponsored",
    [
        pytest.param(False, id="not_self_sponsored"),
        pytest.param(True, id="self_sponsored"),
    ],
)
def test_reset_code(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    self_sponsored: bool,
) -> None:
    """
    Test sending type-4 tx to reset the code of an account after code has been
    set to the account.
    """
    auth_signer = pre.fund_eoa()

    set_code_1 = Op.SSTORE(1, Op.ADD(Op.SLOAD(1), 1)) + Op.STOP
    set_code_1_address = pre.deploy_contract(set_code_1)

    set_code_2 = Op.SSTORE(2, Op.ADD(Op.SLOAD(2), 1)) + Op.STOP
    set_code_2_address = pre.deploy_contract(set_code_2)

    sender = pre.fund_eoa()

    txs = [
        Transaction(
            sender=sender,
            to=auth_signer,
            value=0,
            authorization_list=[
                AuthorizationTuple(
                    address=set_code_1_address,
                    nonce=0,
                    signer=auth_signer,
                ),
            ],
        )
    ]

    auth_signer.nonce += 1  # type: ignore

    if self_sponsored:
        sender = auth_signer

    txs.append(
        Transaction(
            sender=sender,
            to=auth_signer,
            value=0,
            authorization_list=[
                AuthorizationTuple(
                    address=set_code_2_address,
                    nonce=auth_signer.nonce + 1
                    if self_sponsored
                    else auth_signer.nonce,
                    signer=auth_signer,
                ),
            ],
        ),
    )

    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs)],
        post={
            auth_signer: Account(
                nonce=3 if self_sponsored else 2,
                code=Spec.delegation_designation(set_code_2_address),
                storage={1: 1, 2: 1},
            ),
        },
    )


@pytest.mark.inclusion_test
@pytest.mark.exception_test
@pytest.mark.eels_base_coverage
def test_contract_create(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """Test sending type-4 tx as a create transaction."""
    authorization_tuple = AuthorizationTuple(
        address=Address(0x01),
        nonce=0,
        signer=pre.fund_eoa(),
    )
    tx = Transaction(
        to=None,
        value=0,
        authorization_list=[authorization_tuple],
        error=TransactionException.TYPE_4_TX_CONTRACT_CREATION,
        sender=pre.fund_eoa(),
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={},
    )


@pytest.mark.inclusion_test
@pytest.mark.exception_test
@pytest.mark.eels_base_coverage
def test_empty_authorization_list(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """Test sending an invalid transaction with empty authorization list."""
    tx = Transaction(
        to=pre.deploy_contract(code=b""),
        value=0,
        authorization_list=[],
        error=TransactionException.TYPE_4_EMPTY_AUTHORIZATION_LIST,
        sender=pre.fund_eoa(),
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={},
    )


@pytest.mark.parametrize(
    "self_sponsored",
    [
        pytest.param(False, id="not_self_sponsored"),
        pytest.param(True, id="self_sponsored"),
    ],
)
@pytest.mark.parametrize(
    "pre_set_delegation_code",
    [
        pytest.param(Op.RETURN(0, 1), id="delegated_account"),
        pytest.param(None, id="undelegated_account"),
    ],
)
def test_delegation_clearing(
    state_test: StateTestFiller,
    pre: Alloc,
    pre_set_delegation_code: Bytecode | None,
    self_sponsored: bool,
) -> None:
    """
    Test clearing the delegation of an account under a variety of
    circumstances.

    - pre_set_delegation_code: The code to set on the account before clearing
                               delegation, or None if the account should not
                               have any code set.
    - self_sponsored: Whether the delegation clearing transaction is
                      self-sponsored.
    """  # noqa: D417
    pre_set_delegation_address: Address | None = None
    if pre_set_delegation_code is not None:
        pre_set_delegation_address = pre.deploy_contract(
            pre_set_delegation_code
        )

    if self_sponsored:
        auth_signer = pre.fund_eoa(delegation=pre_set_delegation_address)
    else:
        auth_signer = pre.fund_eoa(0, delegation=pre_set_delegation_address)

    success_slot = 1
    return_slot = 2
    ext_code_size_slot = 3
    ext_code_hash_slot = 4
    ext_code_copy_slot = 5
    entry_code = (
        Op.SSTORE(success_slot, 1)
        + Op.CALL(address=auth_signer)
        + Op.SSTORE(return_slot, Op.RETURNDATASIZE)
        + Op.SSTORE(ext_code_size_slot, Op.EXTCODESIZE(address=auth_signer))
        + Op.SSTORE(ext_code_hash_slot, Op.EXTCODEHASH(address=auth_signer))
        + Op.EXTCODECOPY(address=auth_signer, size=32)
        + Op.SSTORE(ext_code_copy_slot, Op.MLOAD(0))
        + Op.STOP
    )
    entry_address = pre.deploy_contract(entry_code)

    authorization = AuthorizationTuple(
        address=Spec.RESET_DELEGATION_ADDRESS,  # Reset
        nonce=auth_signer.nonce + (1 if self_sponsored else 0),
        signer=auth_signer,
    )

    tx = Transaction(
        to=entry_address,
        value=0,
        authorization_list=[authorization],
        sender=pre.fund_eoa() if not self_sponsored else auth_signer,
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            auth_signer: Account(
                nonce=auth_signer.nonce + 1,
                code=b"",
                storage={},
            ),
            entry_address: Account(
                storage={
                    success_slot: 1,
                    return_slot: 0,
                    ext_code_size_slot: 0,
                    ext_code_hash_slot: Bytes().keccak256(),
                    ext_code_copy_slot: 0,
                },
            ),
        },
    )


@pytest.mark.parametrize(
    "self_sponsored",
    [
        pytest.param(False, id="not_self_sponsored"),
        pytest.param(True, id="self_sponsored"),
    ],
)
def test_delegation_clearing_preserves_storage(
    state_test: StateTestFiller,
    pre: Alloc,
    self_sponsored: bool,
) -> None:
    """
    Test that clearing the delegation of an account that already carries a
    delegation in the pre-state resets its code but leaves its storage
    untouched.
    """
    slot_preserved = 1

    delegation_address = pre.deploy_contract(Op.STOP)
    storage = Storage({slot_preserved: 0x2A})  # type: ignore[dict-item]

    auth_signer = pre.fund_eoa(delegation=delegation_address, storage=storage)

    authorization = AuthorizationTuple(
        address=Spec.RESET_DELEGATION_ADDRESS,
        nonce=auth_signer.nonce + (1 if self_sponsored else 0),
        signer=auth_signer,
    )

    tx = Transaction(
        to=pre.deploy_contract(Op.STOP),
        value=0,
        authorization_list=[authorization],
        sender=auth_signer if self_sponsored else pre.fund_eoa(),
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            auth_signer: Account(
                nonce=auth_signer.nonce + 1,
                code=b"",
                storage=storage,
            ),
        },
    )


def test_delegation_clearing_and_set_preserves_storage(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that clearing a pre-state delegation and setting a new one in the
    same authorization list keeps the authority's storage intact and
    readable.
    """
    slot_preserved = 1
    slot_read_back = 2
    slot_marker = 3

    auth_signer = pre.fund_eoa(
        0,
        delegation=pre.deploy_contract(Op.STOP),
        storage=Storage({slot_preserved: 0x2A}),  # type: ignore[dict-item]
    )
    reader = pre.deploy_contract(
        Op.SSTORE(slot_read_back, Op.SLOAD(slot_preserved))
        # The write to an untouched slot forces the storage root to be
        # recomputed from the whole slot set.
        + Op.SSTORE(slot_marker, 1)
        + Op.STOP
    )

    tx = Transaction(
        to=auth_signer,
        value=0,
        authorization_list=[
            AuthorizationTuple(
                address=Spec.RESET_DELEGATION_ADDRESS,  # Reset
                nonce=auth_signer.nonce,
                signer=auth_signer,
            ),
            AuthorizationTuple(
                address=reader,
                nonce=auth_signer.nonce + 1,
                signer=auth_signer,
            ),
        ],
        sender=pre.fund_eoa(),
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            auth_signer: Account(
                nonce=auth_signer.nonce + 2,
                code=Spec.delegation_designation(reader),
                storage={
                    slot_preserved: 0x2A,
                    slot_read_back: 0x2A,
                    slot_marker: 1,
                },
            ),
        },
    )


def test_delegation_clearing_storage_readable_in_later_tx(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that the storage of an authority whose pre-state delegation is
    cleared is still readable by a later transaction of the same block.
    """
    slot_preserved = 1
    slot_read_back = 2
    slot_marker = 3

    auth_signer = pre.fund_eoa(
        0,
        delegation=pre.deploy_contract(Op.STOP),
        storage=Storage({slot_preserved: 0x2A}),  # type: ignore[dict-item]
    )
    reader = pre.deploy_contract(
        Op.SSTORE(slot_read_back, Op.SLOAD(slot_preserved))
        # The write to an untouched slot forces the storage root to be
        # recomputed from the whole slot set.
        + Op.SSTORE(slot_marker, 1)
        + Op.STOP
    )

    sender = pre.fund_eoa()

    tx_1 = Transaction(
        to=auth_signer,
        value=0,
        authorization_list=[
            AuthorizationTuple(
                address=Spec.RESET_DELEGATION_ADDRESS,  # Reset
                nonce=auth_signer.nonce,
                signer=auth_signer,
            ),
        ],
        sender=sender,
    )
    tx_2 = Transaction(
        to=auth_signer,
        value=0,
        authorization_list=[
            AuthorizationTuple(
                address=reader,
                nonce=auth_signer.nonce + 1,
                signer=auth_signer,
            ),
        ],
        sender=sender,
    )

    blockchain_test(
        pre=pre,
        blocks=[Block(txs=[tx_1, tx_2])],
        post={
            auth_signer: Account(
                nonce=auth_signer.nonce + 2,
                code=Spec.delegation_designation(reader),
                storage={
                    slot_preserved: 0x2A,
                    slot_read_back: 0x2A,
                    slot_marker: 1,
                },
            ),
        },
    )


@pytest.mark.parametrize(
    "self_sponsored",
    [
        pytest.param(False, id="not_self_sponsored"),
        pytest.param(True, id="self_sponsored"),
    ],
)
@pytest.mark.parametrize(
    "pre_set_delegation_code",
    [
        pytest.param(Op.RETURN(0, 1), id="delegated_account"),
        pytest.param(None, id="undelegated_account"),
    ],
)
def test_delegation_clearing_tx_to(
    state_test: StateTestFiller,
    pre: Alloc,
    pre_set_delegation_code: Bytecode | None,
    self_sponsored: bool,
) -> None:
    """
    Tests directly calling the account which delegation is being cleared.

    - pre_set_delegation_code: The code to set on the account before clearing
                               delegation, or None if the account should not
                               have any code set.
    - self_sponsored: Whether the delegation clearing transaction is
                      self-sponsored.
    """  # noqa: D417
    pre_set_delegation_address: Address | None = None
    if pre_set_delegation_code is not None:
        pre_set_delegation_address = pre.deploy_contract(
            pre_set_delegation_code
        )

    if self_sponsored:
        auth_signer = pre.fund_eoa(delegation=pre_set_delegation_address)
    else:
        auth_signer = pre.fund_eoa(0, delegation=pre_set_delegation_address)

    sender = pre.fund_eoa() if not self_sponsored else auth_signer

    tx = Transaction(
        to=auth_signer,
        value=0,
        authorization_list=[
            AuthorizationTuple(
                address=Spec.RESET_DELEGATION_ADDRESS,  # Reset
                nonce=auth_signer.nonce + (1 if self_sponsored else 0),
                signer=auth_signer,
            ),
        ],
        sender=sender,
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            auth_signer: Account(
                nonce=auth_signer.nonce + 1,
                code=b"",
                storage={},
            ),
        },
    )


@pytest.mark.parametrize(
    "pre_set_delegation_code",
    [
        pytest.param(Op.RETURN(0, 1), id="delegated_account"),
        pytest.param(None, id="undelegated_account"),
    ],
)
def test_delegation_clearing_and_set(
    state_test: StateTestFiller,
    pre: Alloc,
    pre_set_delegation_code: Bytecode | None,
) -> None:
    """
    Tests clearing and setting the delegation again in the same authorization
    list.

    - pre_set_delegation_code: The code to set on the account before clearing
    delegation, or None if the account should not have any code set.
    """  # noqa: D417
    pre_set_delegation_address: Address | None = None
    if pre_set_delegation_code is not None:
        pre_set_delegation_address = pre.deploy_contract(
            pre_set_delegation_code
        )

    auth_signer = pre.fund_eoa(0, delegation=pre_set_delegation_address)

    reset_code_address = pre.deploy_contract(
        Op.CALL(address=Spec.RESET_DELEGATION_ADDRESS)
        + Op.SSTORE(0, 1)
        + Op.STOP
    )

    sender = pre.fund_eoa()

    tx = Transaction(
        to=auth_signer,
        value=0,
        authorization_list=[
            AuthorizationTuple(
                address=Spec.RESET_DELEGATION_ADDRESS,  # Reset
                nonce=auth_signer.nonce,
                signer=auth_signer,
            ),
            AuthorizationTuple(
                address=reset_code_address,
                nonce=auth_signer.nonce + 1,
                signer=auth_signer,
            ),
        ],
        sender=sender,
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            auth_signer: Account(
                nonce=auth_signer.nonce + 2,
                code=Spec.delegation_designation(reset_code_address),
                storage={
                    0: 1,
                },
            ),
        },
    )


@pytest.mark.parametrize(
    "entry_code",
    [
        pytest.param(Om.OOG + Op.STOP, id="out_of_gas"),
        pytest.param(Op.INVALID, id="invalid_opcode"),
        pytest.param(Op.REVERT(0, 0), id="revert"),
    ],
)
def test_delegation_clearing_failing_tx(
    state_test: StateTestFiller,
    pre: Alloc,
    entry_code: Bytecode,
) -> None:
    """
    Test clearing the delegation of an account in a transaction that fails,
    OOGs or reverts.
    """  # noqa: D417
    pre_set_delegation_code = Op.RETURN(0, 1)
    pre_set_delegation_address = pre.deploy_contract(pre_set_delegation_code)

    auth_signer = pre.fund_eoa(0, delegation=pre_set_delegation_address)

    entry_address = pre.deploy_contract(entry_code)

    authorization = AuthorizationTuple(
        address=Spec.RESET_DELEGATION_ADDRESS,  # Reset
        nonce=auth_signer.nonce,
        signer=auth_signer,
    )

    tx = Transaction(
        to=entry_address,
        value=0,
        authorization_list=[authorization],
        sender=pre.fund_eoa(),
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            auth_signer: Account(
                nonce=auth_signer.nonce + 1,
                code=b"",
                storage={},
            ),
        },
    )


@pytest.mark.parametrize(
    "initcode_is_delegation_designation",
    [
        pytest.param(True, id="initcode_deploys_delegation_designation"),
        pytest.param(False, id="initcode_is_delegation_designation"),
    ],
)
def test_deploying_delegation_designation_contract(
    state_test: StateTestFiller,
    pre: Alloc,
    initcode_is_delegation_designation: bool,
) -> None:
    """
    Test attempting to deploy a contract that has the same format as a
    delegation designation.
    """
    sender = pre.fund_eoa()

    set_to_code = Op.RETURN(0, 1)
    set_to_address = pre.deploy_contract(set_to_code)

    initcode: Bytes | Bytecode
    if initcode_is_delegation_designation:
        initcode = Spec.delegation_designation(set_to_address)
    else:
        initcode = Initcode(
            deploy_code=Spec.delegation_designation(set_to_address)
        )

    tx = Transaction(
        sender=sender,
        to=None,
        data=initcode,
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            sender: Account(
                nonce=1,
            ),
            tx.created_contract: Account.NONEXISTENT,
        },
    )


@pytest.mark.parametrize(
    "initcode_is_delegation_designation",
    [
        pytest.param(True, id="initcode_deploys_delegation_designation"),
        pytest.param(False, id="initcode_is_delegation_designation"),
    ],
)
@pytest.mark.parametrize("create_opcode", [Op.CREATE, Op.CREATE2])
def test_creating_delegation_designation_contract(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Op,
    initcode_is_delegation_designation: bool,
) -> None:
    """
    Tx -> create -> pointer bytecode.

    Attempt to deploy contract with magic bytes result in no
    contract being created.
    """
    env = Environment()

    storage: Storage = Storage()

    sender = pre.fund_eoa()

    # An attempt to deploy code starting with ef01 result in no
    # contract being created as it is prohibited

    create_init: Bytes | Bytecode
    if initcode_is_delegation_designation:
        create_init = Spec.delegation_designation(sender)
    else:
        create_init = Initcode(deploy_code=Spec.delegation_designation(sender))
    contract_a = pre.deploy_contract(
        balance=100,
        code=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + Op.SSTORE(
            storage.store_next(0, "contract_a_create_result"),
            create_opcode(value=1, offset=0, size=Op.CALLDATASIZE()),
        )
        + Op.STOP,
    )

    tx = Transaction(
        to=contract_a,
        data=create_init,
        value=0,
        sender=sender,
    )

    create_address = compute_create_address(
        address=contract_a, nonce=1, initcode=create_init, opcode=create_opcode
    )
    post = {
        contract_a: Account(balance=100, storage=storage),
        create_address: Account.NONEXISTENT,
    }
    state_test(env=env, pre=pre, post=post, tx=tx)


@pytest.mark.parametrize(
    "signer_balance",
    [
        pytest.param(0, id="empty_balance"),
        pytest.param(
            1,
            id="non_empty_balance",
            marks=pytest.mark.execute(
                pytest.mark.skip(reason="excessive pre-fund txs")
            ),
        ),
    ],
)
@pytest.mark.slow()
def test_many_delegations(
    state_test: StateTestFiller,
    fork: Fork,
    pre: Alloc,
    signer_balance: int,
) -> None:
    """Fill the gas budget with distinct delegations and execute a write."""
    env = Environment()
    tx_gas_limit_cap = fork.transaction_gas_limit_cap()
    if tx_gas_limit_cap is not None:
        max_gas = tx_gas_limit_cap
    else:
        max_gas = env.gas_limit

    success_slot = 1
    entry_code = Op.SSTORE(success_slot, 1) + Op.STOP
    intrinsic_cost = fork.transaction_intrinsic_cost_calculator()
    top_frame_cost = fork.transaction_top_frame_gas_calculator()
    entry_code_gas = entry_code.gas_cost(fork)
    first_signer = pre.fund_eoa(signer_balance)
    authorization = AuthorizationTuple(
        address=Address(1),
        nonce=0,
        signer=first_signer,
        creates_account=signer_balance == 0,
        writes_delegation=True,
        first_write=True,
    )
    delegation_count = max_count_with_gas_limit(
        lambda count: intrinsic_cost(authorization_list_or_count=count)
        + top_frame_cost(authorizations=[authorization] * count)
        + entry_code_gas,
        max_gas,
    )

    entry_address = pre.deploy_contract(entry_code)

    assert delegation_count > 0
    signers = [first_signer] + [
        pre.fund_eoa(signer_balance) for _ in range(delegation_count - 1)
    ]

    tx = Transaction(
        gas_limit=max_gas,
        to=entry_address,
        value=0,
        authorization_list=[
            AuthorizationTuple(
                address=Address(i + 1),
                nonce=0,
                signer=signer,
                creates_account=signer_balance == 0,
                writes_delegation=True,
                first_write=True,
            )
            for (i, signer) in enumerate(signers)
        ],
        sender=pre.fund_eoa(),
    )

    post = {
        entry_address: Account(
            storage={success_slot: 1},
        ),
    } | {
        signer: Account(
            code=Spec.delegation_designation(Address(i + 1)),
        )
        for (i, signer) in enumerate(signers)
    }

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post=post,
    )


@pytest.mark.inclusion_test
@pytest.mark.exception_test
def test_invalid_transaction_after_authorization(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Test an invalid block due to a transaction reusing the same nonce as an
    authorization included in a prior transaction.
    """
    auth_signer = pre.fund_eoa()
    recipient = pre.fund_eoa(amount=0)

    txs = [
        Transaction(
            sender=pre.fund_eoa(),
            to=recipient,
            value=0,
            authorization_list=[
                AuthorizationTuple(
                    address=Address(1),
                    nonce=0,
                    signer=auth_signer,
                ),
            ],
        ),
        Transaction(
            sender=auth_signer,
            nonce=0,
            gas_limit=21_000,
            to=recipient,
            value=1,
            error=TransactionException.NONCE_MISMATCH_TOO_LOW,
        ),
    ]

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=txs,
                exception=TransactionException.NONCE_MISMATCH_TOO_LOW,
            )
        ],
        post={
            recipient: None,
        },
    )


def test_authorization_reusing_nonce(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Test an authorization reusing the same nonce as a prior transaction
    included in the same block.
    """
    auth_signer = pre.fund_eoa()
    sender = pre.fund_eoa()
    recipient = pre.fund_eoa(amount=0)

    intrinsic_gas_calculator = fork.transaction_intrinsic_cost_calculator()
    # Tx1: value transfer to an empty recipient -- pays the intrinsic
    # value-transfer surcharges plus the top-frame ``NEW_ACCOUNT``
    # state-gas charge.
    tx1_intrinsic = intrinsic_gas_calculator(
        recipient_type=RecipientType.EMPTY_ACCOUNT,
        sends_value=True,
    )
    tx1_top_frame_state = fork.transaction_top_frame_state_gas(
        recipient_type=RecipientType.EMPTY_ACCOUNT,
        sends_value=True,
    )
    tx1_gas = tx1_intrinsic + tx1_top_frame_state

    # Tx2: recipient is now alive (received 1 wei in tx1), so the
    # recipient is an EOA and no top-frame charge fires. The auth
    # list adds one ``AUTH_PER_EMPTY_ACCOUNT`` to intrinsic.
    tx2_gas = intrinsic_gas_calculator(
        recipient_type=RecipientType.EOA,
        authorization_list_or_count=1,
    )

    txs = [
        Transaction(
            sender=auth_signer,
            nonce=0,
            gas_limit=tx1_gas,
            to=recipient,
            value=1,
        ),
        Transaction(
            sender=sender,
            to=recipient,
            value=0,
            gas_limit=tx2_gas,
            authorization_list=[
                AuthorizationTuple(
                    address=Address(1),
                    nonce=0,
                    signer=auth_signer,
                ),
            ],
        ),
    ]

    blockchain_test(
        pre=pre,
        blocks=[Block(txs=txs)],
        post={
            recipient: Account(balance=1),
            auth_signer: Account(nonce=1, code=b""),
            sender: Account(nonce=1),
        },
    )


@pytest.mark.inclusion_test
@pytest.mark.parametrize(
    "set_code_type",
    list(AddressType),
    ids=lambda address_type: address_type.name,
)
@pytest.mark.parametrize(
    "self_sponsored",
    [True, False],
)
@pytest.mark.exception_test
@pytest.mark.pre_alloc_mutable
@pytest.mark.eels_base_coverage
def test_set_code_from_account_with_non_delegating_code(
    state_test: StateTestFiller,
    pre: Alloc,
    set_code_type: AddressType,
    self_sponsored: bool,
) -> None:
    """
    Test that a transaction is correctly rejected, if the sender account has a
    non-delegating code set.

    The auth transaction is sent from sender which has contract code (not
    delegating) But at the same time it has auth tuple that will point this
    sender account To be eoa, delegation, contract .. etc
    """
    # Set the sender account to have some code, that is specifically not a
    # delegation.
    sender = pre.fund_eoa(nonce=1, code=Op.STOP)
    random_address = pre.fund_eoa(0)

    set_code_to_address: Address
    match set_code_type:
        case AddressType.EMPTY_ACCOUNT:
            set_code_to_address = pre.fund_eoa(0)
        case AddressType.EOA:
            set_code_to_address = pre.fund_eoa(1)
        case AddressType.EOA_WITH_SET_CODE:
            set_code_account = pre.fund_eoa(0)
            set_code_to_address = pre.fund_eoa(1, delegation=set_code_account)
        case AddressType.CONTRACT:
            set_code_to_address = pre.deploy_contract(Op.STOP)
        case _:
            raise ValueError(f"Unsupported set code type: {set_code_type}")
    callee_address = pre.deploy_contract(Op.SSTORE(0, 1) + Op.STOP)

    tx = Transaction(
        to=callee_address,
        authorization_list=[
            AuthorizationTuple(
                address=set_code_to_address,
                nonce=1 if self_sponsored else 0,
                signer=sender if self_sponsored else random_address,
            ),
        ],
        sender=sender,
        error=TransactionException.SENDER_NOT_EOA,
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={
            set_code_to_address: (
                Account.NONEXISTENT
                if set_code_type == AddressType.EMPTY_ACCOUNT
                else Account(storage={})
            ),
            random_address: Account.NONEXISTENT,
            sender: Account(nonce=1),
            callee_address: Account(storage={0: 0}),
        },
    )


@pytest.mark.inclusion_test
@pytest.mark.parametrize(
    "max_fee_per_gas, max_priority_fee_per_gas, expected_error",
    [
        pytest.param(
            6,
            0,
            TransactionException.INSUFFICIENT_MAX_FEE_PER_GAS,
            marks=pytest.mark.execute(
                pytest.mark.skip(reason="requires specific base fee")
            ),
            id="insufficient_max_fee_per_gas",
        ),
        pytest.param(
            7,
            8,
            TransactionException.PRIORITY_GREATER_THAN_MAX_FEE_PER_GAS,
            id="priority_greater_than_max_fee_per_gas",
        ),
    ],
)
@pytest.mark.exception_test
@pytest.mark.slow()
def test_set_code_transaction_fee_validations(
    state_test: StateTestFiller,
    pre: Alloc,
    max_fee_per_gas: int,
    max_priority_fee_per_gas: int,
    expected_error: TransactionException,
) -> None:
    """
    Test that a transaction with an insufficient max fee per gas is rejected.
    """
    set_to_code = pre.deploy_contract(Op.STOP)
    auth_signer = pre.fund_eoa(amount=0)
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=auth_signer,
        value=0,
        max_fee_per_gas=max_fee_per_gas,
        max_priority_fee_per_gas=max_priority_fee_per_gas,
        authorization_list=[
            AuthorizationTuple(
                address=set_to_code,
                nonce=0,
                signer=auth_signer,
            ),
        ],
        error=expected_error,
    )

    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post={},
    )
