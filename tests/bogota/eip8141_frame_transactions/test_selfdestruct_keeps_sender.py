"""
Tests for `SELFDESTRUCT` of the transaction's sender (EIP-XXXX).

`SELFDESTRUCT` never deletes the sender: it only moves its balance. The
rule holds for every transaction type, but only a frame transaction can
create its own sender, which EIP-6780 would delete.
"""

import pytest
from execution_testing import (
    EOA,
    Account,
    Address,
    Alloc,
    Bytecode,
    Conditional,
    Environment,
    Fork,
    Frame,
    FrameReceipt,
    Hash,
    Initcode,
    Op,
    StateTestFiller,
    Storage,
    Transaction,
    TransactionReceipt,
    compute_create2_address,
)
from execution_testing.test_types.balance_expectations import (
    effective_gas_price,
)

from tests.amsterdam.eip7708_eth_transfer_logs.spec import transfer_log
from tests.prague.eip7702_set_code_tx.spec import Spec as Spec7702

from .helpers import BASE_FEE
from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")

FUNDING = 10**18
"""Balance the sender holds before the transaction."""

SLOT = 0x01
"""Storage slot the sender holds a value in."""


@pytest.fixture
def beneficiary(pre: Alloc) -> Address:
    """Return the account that receives the sender's balance."""
    return pre.fund_eoa(amount=1)


@pytest.fixture
def sender_code(beneficiary: Address) -> Bytecode:
    """
    Return code that approves execution when called without calldata, as a
    `VERIFY` frame does, and self-destructs otherwise.
    """
    return Conditional(
        condition=Op.CALLDATASIZE,
        if_true=Op.SELFDESTRUCT(beneficiary),
        if_false=Op.APPROVE(0, 0, Spec.APPROVE_EXECUTION),
    )


@pytest.fixture
def code_account(pre: Alloc, sender_code: Bytecode) -> Address:
    """Return the contract an existing sender delegates to."""
    return pre.deploy_contract(sender_code)


@pytest.fixture
def sender(pre: Alloc, code_account: Address) -> EOA:
    """Return a sender that exists before the transaction."""
    return pre.fund_eoa(
        FUNDING,
        delegation=code_account,
        storage=Storage({SLOT: 1}),  # type: ignore
    )


@pytest.fixture
def type_6_default_transaction(
    pre: Alloc, fork: Fork, beneficiary: Address, sender_code: Bytecode
) -> Transaction:
    """
    Return a frame transaction that creates its sender and destroys it in
    a `DEFAULT` frame.

    `ORIGIN` is the entry point there, so it is not the sender.
    """
    factory = fork.deterministic_factory_contract_address()
    assert factory is not None
    salt = Hash(0)
    initcode = Initcode(
        deploy_code=sender_code, initcode_prefix=Op.SSTORE(SLOT, 1)
    )
    sender = compute_create2_address(factory, salt, initcode)
    pre.fund_address(sender, FUNDING)
    payer = pre.fund_eoa()
    return Transaction(
        sender=sender,
        nonce=0,
        frames=[
            Frame.proof(payer),
            Frame.default(target=factory, data=bytes(salt) + bytes(initcode)),
            Frame.verify(flags=Spec.APPROVE_EXECUTION),
            Frame.verify(flags=Spec.APPROVE_PAYMENT, target=payer),
            Frame.default(target=sender, data=b"\x01"),
        ],
        # The payer covers the fees, so the whole balance moves.
        expected_receipt=TransactionReceipt(
            frame_receipts=[
                *[FrameReceipt(status=1, logs=[])] * 4,
                FrameReceipt(
                    status=1,
                    logs=[transfer_log(sender, beneficiary, FUNDING)],
                ),
            ]
        ),
    )


@pytest.mark.with_all_typed_transactions
def test_selfdestruct_of_sender_only_moves_balance(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    beneficiary: Address,
    sender_code: Bytecode,
    code_account: Address,
    typed_transaction: Transaction,
) -> None:
    """
    Destroy the sender in every transaction type.

    The balance moves with a transfer log. The nonce, code and storage
    stay, whether the sender existed before the transaction or, in a frame
    transaction, was created in it.
    """
    tx = typed_transaction
    env = Environment(base_fee_per_gas=BASE_FEE, excess_blob_gas=0)
    if tx.ty == 6:
        moved = FUNDING
        code = bytes(sender_code)
    else:
        # The sender holds its balance less the fees taken up front, and
        # calls itself with the transaction's data.
        gas_limit = 1_000_000
        blob_gas = fork.blob_gas_per_blob() * len(
            tx.blob_versioned_hashes or ()
        )
        moved = (
            FUNDING
            - gas_limit * effective_gas_price(tx, BASE_FEE)
            - blob_gas * fork.blob_gas_price_calculator()(excess_blob_gas=0)
        )
        assert tx.sender is not None
        tx = tx.copy(
            to=tx.sender,
            gas_limit=gas_limit,
            expected_receipt=TransactionReceipt(
                logs=[transfer_log(tx.sender, beneficiary, moved)]
            ),
        )
        code = bytes(Spec7702.delegation_designation(code_account))

    state_test(
        env=env,
        pre=pre,
        tx=tx,
        post={
            tx.sender: Account(nonce=2, code=code, storage={SLOT: 1}),
            beneficiary: Account(balance=1 + moved),
        },
    )
