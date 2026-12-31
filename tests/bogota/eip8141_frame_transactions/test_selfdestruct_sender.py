"""
Tests for `SELFDESTRUCT` of the sender of a frame transaction, under
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

`SELFDESTRUCT` never deletes the sender, not even one created in the
transaction. Every other account follows EIP-6780 and EIP-8246.
"""

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    BalAccountExpectation,
    BalCodeChange,
    BalNonceChange,
    BalStorageChange,
    BalStorageSlot,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    Bytecode,
    Conditional,
    Fork,
    Frame,
    Hash,
    Initcode,
    Op,
    StateTestFiller,
    Transaction,
    compute_create2_address,
)

from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")

SALT = Hash(0)
"""Salt every account is created with."""

SLOT = 0x01
"""Storage slot the tests write."""

DEPOSIT = 10**15
"""Balance an account holds before it is created."""

COUNTER_CODE = Op.SSTORE(SLOT, Op.ADD(Op.SLOAD(SLOT), 1)) + Op.STOP
"""Code that counts its calls."""


def create_frame(factory: Address, initcode: Bytecode | Initcode) -> Frame:
    """Return a `DEFAULT` frame that creates an account."""
    return Frame.default(
        target=factory,
        data=bytes(SALT) + bytes(initcode),
        gas_limit=1_000_000,
        state_gas_limit=2_000_000,
    )


def account_code(scope: int, beneficiary: Address) -> Bytecode:
    """
    Return code that approves `scope` when called without calldata, as a
    `VERIFY` frame does, and self-destructs otherwise.
    """
    return Conditional(
        condition=Op.CALLDATASIZE,
        if_true=Op.SELFDESTRUCT(beneficiary),
        if_false=Op.APPROVE(0, 0, scope),
    )


@pytest.mark.parametrize(
    "deposit",
    [
        pytest.param(0, id="no_deposit"),
        pytest.param(DEPOSIT, id="deposit"),
    ],
)
def test_selfdestruct_deletes_other_created_account(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    deposit: int,
) -> None:
    """
    Create and destroy one account in a frame transaction, twice at the
    same address.

    The account is not the sender, so it is deleted at the end of the
    transaction. The second creation meets no collision and collects the
    second deposit.
    """
    beneficiary = pre.fund_eoa(amount=1)
    counter = pre.deploy_contract(COUNTER_CODE)
    # The constructor does all the work and leaves no code.
    initcode = Op.POP(Op.CALL(address=counter, gas=Op.GAS)) + Op.SELFDESTRUCT(
        beneficiary
    )
    factory = fork.deterministic_factory_contract_address()
    assert factory is not None
    account = compute_create2_address(factory, SALT, initcode)
    depositor = pre.fund_eoa()
    sender = pre.fund_eoa()

    def block() -> Block:
        run = Transaction(
            sender=sender,
            frames=[Frame.verify(), create_frame(factory, initcode)],
        )
        if not deposit:
            return Block(txs=[run])
        return Block(
            txs=[
                Transaction(sender=depositor, to=account, value=deposit),
                run,
            ]
        )

    blockchain_test(
        pre=pre,
        blocks=[block(), block()],
        post={
            account: Account.NONEXISTENT,
            counter: Account(storage={SLOT: 2}),
            beneficiary: Account(balance=1 + 2 * deposit),
        },
    )


def test_selfdestruct_keeps_created_sender(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Destroy the sender in the frame transaction that creates it, then
    send another transaction from it.

    `SELFDESTRUCT` moves the sender's balance. Its nonce, code and
    storage stay, so the next transaction is valid with the next nonce.
    """
    beneficiary = pre.fund_eoa(amount=1)
    code = account_code(Spec.APPROVE_EXECUTION, beneficiary)
    initcode = Initcode(deploy_code=code, initcode_prefix=Op.SSTORE(SLOT, 1))
    factory = fork.deterministic_factory_contract_address()
    assert factory is not None
    sender = compute_create2_address(factory, SALT, initcode)
    pre.fund_address(sender, DEPOSIT)
    counter = pre.deploy_contract(COUNTER_CODE)
    payer = pre.fund_eoa()
    approvals = [
        Frame.verify(flags=Spec.APPROVE_EXECUTION),
        Frame.verify(flags=Spec.APPROVE_PAYMENT, target=payer),
    ]

    create_and_destroy = Transaction(
        sender=sender,
        nonce=0,
        frames=[
            Frame.proof(payer),
            create_frame(factory, initcode),
            *approvals,
            Frame.sender(target=sender, data=b"\x01"),
        ],
    )
    # The deployment and the transaction each advanced the nonce.
    next_transaction = Transaction(
        sender=sender,
        nonce=2,
        frames=[
            Frame.proof(payer),
            *approvals,
            Frame.sender(target=counter),
        ],
    )

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[create_and_destroy],
                # The slot stays written, so it is a change. In a deleted
                # account it would be a read.
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        sender: BalAccountExpectation(
                            nonce_changes=[
                                BalNonceChange(
                                    block_access_index=1, post_nonce=2
                                )
                            ],
                            code_changes=[
                                BalCodeChange(
                                    block_access_index=1, new_code=code
                                )
                            ],
                            storage_changes=[
                                BalStorageSlot(
                                    slot=SLOT,
                                    slot_changes=[
                                        BalStorageChange(
                                            block_access_index=1, post_value=1
                                        )
                                    ],
                                )
                            ],
                            storage_reads=[],
                        )
                    }
                ),
            ),
            Block(txs=[next_transaction]),
        ],
        post={
            sender: Account(nonce=3, code=code, storage={SLOT: 1}, balance=0),
            beneficiary: Account(balance=1 + DEPOSIT),
            counter: Account(storage={SLOT: 1}),
        },
    )


def test_selfdestruct_deletes_payer_beside_kept_sender(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Create the sender and the payer in one frame transaction and destroy
    both.

    Only the sender is kept. The payer loses its nonce, code and storage
    and holds its refund.
    """
    beneficiary = pre.fund_eoa(amount=1)
    factory = fork.deterministic_factory_contract_address()
    assert factory is not None
    sender_code = account_code(Spec.APPROVE_EXECUTION, beneficiary)
    sender_initcode, payer_initcode = (
        Initcode(deploy_code=code, initcode_prefix=Op.SSTORE(SLOT, 1))
        for code in (
            sender_code,
            account_code(Spec.APPROVE_PAYMENT, beneficiary),
        )
    )
    sender = compute_create2_address(factory, SALT, sender_initcode)
    payer = compute_create2_address(factory, SALT, payer_initcode)
    pre.fund_address(payer, 10**18)

    state_test(
        pre=pre,
        tx=Transaction(
            sender=sender,
            nonce=0,
            frames=[
                create_frame(factory, sender_initcode),
                create_frame(factory, payer_initcode),
                Frame.verify(flags=Spec.APPROVE_EXECUTION),
                Frame.verify(flags=Spec.APPROVE_PAYMENT, target=payer),
                Frame.sender(target=payer, data=b"\x01"),
                Frame.sender(target=sender, data=b"\x01"),
            ],
        ),
        post={
            sender: Account(nonce=2, code=sender_code, storage={SLOT: 1}),
            payer: Account(nonce=0, code=b"", storage={}),
        },
    )
