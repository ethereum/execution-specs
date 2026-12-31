"""Test Account Self-destruction and Re-creation."""

import pytest
from execution_testing import (
    Account,
    Alloc,
    Block,
    BlockchainTestFiller,
    Conditional,
    Initcode,
    Op,
    Storage,
    Transaction,
    compute_create2_address,
)

from .spec import ref_spec_1014

REFERENCE_SPEC_GIT_PATH = ref_spec_1014.git_path
REFERENCE_SPEC_VERSION = ref_spec_1014.version


@pytest.mark.parametrize("recreate_on_separate_block", [True, False])
@pytest.mark.valid_from("Constantinople")
@pytest.mark.valid_before("EIP6780")
def test_recreate(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    recreate_on_separate_block: bool,
) -> None:
    """
    Test that the storage is cleared when a contract is first destructed then
    re-created using CREATE2.
    """
    creator_contract_code = Op.CALLDATACOPY(
        0, 0, Op.CALLDATASIZE
    ) + Op.CREATE2(0, 0, Op.CALLDATASIZE, 0)
    creator_address = pre.deploy_contract(creator_contract_code)
    sender = pre.fund_eoa()

    deploy_code = (
        Op.EQ(0, Op.CALLVALUE)
        + Op.PUSH1(0xC)
        + Op.JUMPI
        + Op.SSTORE(0, Op.CALLVALUE)
        + Op.STOP
        + Op.JUMPDEST
        + Op.PUSH1(0x0)
        + Op.SELFDESTRUCT
    )

    initcode = Initcode(deploy_code=deploy_code)

    create_tx = Transaction(
        to=creator_address,
        data=initcode,
        sender=sender,
    )

    created_contract_address = compute_create2_address(
        address=creator_address, salt=0, initcode=initcode
    )

    set_storage_tx = Transaction(
        to=created_contract_address,
        value=1,
        sender=sender,
    )

    blocks = [Block(txs=[create_tx, set_storage_tx])]

    destruct_tx = Transaction(
        to=created_contract_address,
        value=0,
        sender=sender,
    )

    balance = 1
    send_funds_tx = Transaction(
        to=created_contract_address,
        value=balance,
        sender=sender,
    )

    re_create_tx = Transaction(
        to=creator_address,
        data=initcode,
        sender=sender,
    )

    if recreate_on_separate_block:
        blocks.append(Block(txs=[destruct_tx, send_funds_tx]))
        blocks.append(Block(txs=[re_create_tx]))
    else:
        blocks.append(Block(txs=[destruct_tx, send_funds_tx, re_create_tx]))

    post = {
        created_contract_address: Account(
            nonce=1,
            balance=balance,
            code=deploy_code,
            storage={},
        ),
    }

    blockchain_test(pre=pre, post=post, blocks=blocks)


@pytest.mark.parametrize(
    "destroy_in_creation_tx",
    [
        pytest.param(
            False,
            id="destroy_in_later_tx",
            marks=pytest.mark.valid_before("EIP6780"),
        ),
        pytest.param(True, id="destroy_in_creation_tx"),
    ],
)
@pytest.mark.with_all_call_opcodes
@pytest.mark.valid_from("Constantinople")
def test_recreate_after_revival_between_code_reads(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    call_opcode: Op,
    destroy_in_creation_tx: bool,
) -> None:
    """
    Test that a transaction sees no code before a CREATE2 re-creation and the
    new code after it, when earlier transactions of the same block created
    the contract, destroyed it and revived its address with a value transfer.
    """
    sender = pre.fund_eoa()
    beneficiary = pre.fund_eoa(amount=0)

    # With calldata the contract returns a marker; without, it self-destructs.
    marker = 0xC0DE
    deploy_code = Conditional(
        condition=Op.CALLDATASIZE,
        if_true=Op.MSTORE(0, marker) + Op.RETURN(0, 32),
        if_false=Op.SELFDESTRUCT(beneficiary),
    )
    # Only the first creation, made without a balance, writes storage.
    initcode = Initcode(
        deploy_code=deploy_code,
        initcode_prefix=Op.SSTORE(
            Op.BALANCE(Op.ADDRESS), Op.ISZERO(Op.BALANCE(Op.ADDRESS))
        ),
    )

    # The creator CREATE2s its calldata as initcode and returns the address.
    creator_address = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.MSTORE(0, Op.CREATE2(0, 0, Op.CALLDATASIZE, 0))
        + Op.RETURN(0, 32)
    )
    created_address = compute_create2_address(
        address=creator_address, salt=0, initcode=initcode
    )

    # One byte of calldata selects the marker branch.
    marker_offset = 0x100
    call_created = call_opcode(
        address=created_address,
        args_size=1,
        ret_offset=marker_offset,
        ret_size=32,
    )
    created_address_offset = 0x200
    storage = Storage()
    reader_code = (
        Op.SSTORE(storage.store_next(1), call_created)
        # The address has no code yet, so the call returns no data.
        + Op.SSTORE(storage.store_next(0), Op.MLOAD(marker_offset))
        + Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.POP(
            Op.CALL(
                address=creator_address,
                args_size=Op.CALLDATASIZE,
                ret_offset=created_address_offset,
                ret_size=32,
            )
        )
        + Op.SSTORE(
            storage.store_next(created_address),
            Op.MLOAD(created_address_offset),
        )
        # The re-created code returns the marker.
        + Op.SSTORE(storage.store_next(1), call_created)
        + Op.SSTORE(storage.store_next(marker), Op.MLOAD(marker_offset))
    )
    reader_address = pre.deploy_contract(reader_code, storage=storage.canary())

    txs = [
        # An unrelated transfer, so that the creation does not open the
        # block.
        Transaction(to=pre.fund_eoa(amount=0), value=1, sender=sender),
    ]

    # The wei sent to the contract before its destruction goes to the
    # beneficiary, so a failed first creation leaves it in the account.
    destroy_value = 1
    if destroy_in_creation_tx:
        # Create the contract and destroy it in one transaction, which
        # deletes it after EIP-6780 too.
        setup_address = pre.deploy_contract(
            Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
            + Op.POP(
                Op.CALL(address=creator_address, args_size=Op.CALLDATASIZE)
            )
            + Op.POP(Op.CALL(address=created_address, value=destroy_value)),
            balance=destroy_value,
        )
        txs.append(Transaction(to=setup_address, data=initcode, sender=sender))
    else:
        txs += [
            # Create the contract.
            Transaction(to=creator_address, data=initcode, sender=sender),
            # Without calldata, the contract self-destructs.
            Transaction(
                to=created_address, value=destroy_value, sender=sender
            ),
        ]

    revival_balance = 1
    txs += [
        # The transfer revives the address as an account without code.
        Transaction(to=created_address, value=revival_balance, sender=sender),
        # Call the contract, re-create it, and call it again.
        Transaction(to=reader_address, data=initcode, sender=sender),
    ]

    post = {
        created_address: Account(
            nonce=1,
            balance=revival_balance,
            code=deploy_code,
            storage={},
        ),
        beneficiary: Account(balance=destroy_value),
        reader_address: Account(storage=storage),
    }

    blockchain_test(pre=pre, post=post, blocks=[Block(txs=txs)])
