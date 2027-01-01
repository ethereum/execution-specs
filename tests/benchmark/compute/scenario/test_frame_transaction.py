"""
Benchmark [EIP-8141](https://eips.ethereum.org/EIPS/eip-8141) frame
transactions.

A transaction occupies the larger of its two EIP-8037 gas dimensions,
`block_header_gas_used`, while its payer is charged their sum after
refunds, `payer_gas_used`. Senders are contracts approving from their
own code, so no proof frame proves the sender, unless a test signs.
"""

from typing import List

import pytest
from execution_testing import (
    Address,
    Alloc,
    BenchmarkTestFiller,
    Bytecode,
    Environment,
    Fork,
    Frame,
    Hash,
    Op,
    P256Signer,
    Transaction,
)
from execution_testing.test_types import TransactionDefaults

from tests.amsterdam.eip7708_eth_transfer_logs.spec import transfer_log
from tests.bogota.eip8141_frame_transactions.helpers import (
    APPROVE_ALL,
    expiry_verifier_gas,
)
from tests.bogota.eip8141_frame_transactions.proof_helpers import DIGEST
from tests.bogota.eip8141_frame_transactions.spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")


@pytest.mark.parametrize("distinct_senders", [True, False])
@pytest.mark.parametrize("distinct_targets", [True, False])
@pytest.mark.parametrize(
    "frame_count",
    [2, 8, 32, pytest.param(Spec.MAX_FRAMES, id="frame_count_max")],
)
def test_frame_count(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    frame_count: int,
    distinct_targets: bool,
    distinct_senders: bool,
) -> None:
    """Fill a block with transactions carrying `frame_count` frames."""
    shared_sender = pre.deploy_contract(code=APPROVE_ALL, balance=10**24)
    shared_target = pre.deploy_contract(code=Op.STOP)

    def transaction() -> Transaction:
        frames: List[Frame] = [
            Frame.verify(
                code=APPROVE_ALL, gas_limit_delta=0, state_gas_limit_delta=0
            )
        ]
        for index in range(len(frames), frame_count):
            frames.append(
                Frame.sender(
                    target=(
                        pre.deploy_contract(code=Op.STOP)
                        if distinct_targets
                        else shared_target
                    ),
                    code=Op.STOP,
                    warm=not distinct_targets and index > 1,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                )
            )
        sender = (
            pre.deploy_contract(code=APPROVE_ALL, balance=10**24)
            if distinct_senders
            else shared_sender
        )
        return Transaction(sender=sender, nonce=1, frames=frames)

    benchmark_test(pre=pre, tx=transaction)


@pytest.mark.repricing
def test_signature_entries(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
) -> None:
    """
    Fill a block with proof frames that a contract verifier accepts
    unchecked, the control for the protocol verifiers of
    `test_signature_batch_size`.
    """
    sender = pre.deploy_contract(code=APPROVE_ALL, balance=10**24)
    target = pre.deploy_contract(code=Op.STOP)
    accepting_verifier = pre.deploy_contract(code=Op.STOP)

    def proof(index: int) -> Frame:
        # Sized like a P256 signature.
        return Frame.proof(
            target=accepting_verifier,
            key=Hash(index + 1),
            msg=DIGEST,
            proof=b"\xff" * P256Signer.signature_length,
            code=Op.STOP,
            gas_limit_delta=0,
        )

    benchmark_test(
        pre=pre,
        tx=Transaction(
            sender=sender,
            nonce=1,
            frames=[
                # Proof frames lead, filling every frame the others leave.
                *(proof(index) for index in range(Spec.MAX_FRAMES - 2)),
                Frame.verify(
                    code=APPROVE_ALL,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                ),
                Frame.sender(
                    target=target,
                    code=Op.STOP,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                ),
            ],
        ),
    )


@pytest.mark.repricing
@pytest.mark.parametrize("zero_byte", [True, False])
def test_block_full_frame_data(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    zero_byte: bool,
) -> None:
    """
    Fill a block with frame data that no frame reads.

    The floor prices every byte alike, so the cases differ only in how
    well the block body compresses.
    """
    sender = pre.deploy_contract(code=APPROVE_ALL, balance=10**24)
    target = pre.deploy_contract(code=Op.STOP)
    byte = b"\x00" if zero_byte else b"\xff"

    benchmark_test(
        pre=pre,
        tx=Transaction(
            sender=sender,
            nonce=1,
            frames=[
                Frame.verify(
                    code=APPROVE_ALL,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                ),
                Frame.default(
                    target=target,
                    code=Op.STOP,
                    data=byte * (64 * 1024),
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                ),
            ],
        ),
    )


@pytest.mark.parametrize("new_recipients", [True, False])
@pytest.mark.parametrize(
    "transfers_per_transaction",
    [1, 8, pytest.param(Spec.MAX_FRAMES - 1, id="transfers_max")],
)
def test_value_transfer_frames(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    new_recipients: bool,
    transfers_per_transaction: int,
) -> None:
    """Fill a block with `SENDER` frames transferring value."""
    sender = pre.deploy_contract(code=APPROVE_ALL, balance=10**24)
    transfer_value = 1
    account_creation = fork.gas_costs().NEW_ACCOUNT if new_recipients else 0

    def frames(transfers: int) -> List[Frame]:
        frame_list: List[Frame] = [
            Frame.verify(
                code=APPROVE_ALL,
                gas_limit_delta=0,
                state_gas_limit_delta=0,
                logs=[],
            )
        ]
        for _ in range(transfers):
            recipient = pre.fund_eoa(amount=0 if new_recipients else 1)
            frame_list.append(
                Frame.sender(
                    target=recipient,
                    value=transfer_value,
                    logs=[transfer_log(sender, recipient, transfer_value)],
                    gas_limit_delta=0,
                    state_gas_limit=account_creation,
                    state_gas_used=account_creation,
                )
            )
        return frame_list

    benchmark_test(
        pre=pre,
        tx=lambda: Transaction(
            sender=sender, nonce=1, frames=frames(transfers_per_transaction)
        ),
    )


def test_sponsored_frame_transactions(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
) -> None:
    """Fill a block with sponsored frame transactions."""
    sender = pre.deploy_contract(
        code=Op.APPROVE(0, 0, Spec.APPROVE_EXECUTION), balance=10**24
    )
    payer = pre.deploy_contract(
        code=Op.APPROVE(0, 0, Spec.APPROVE_PAYMENT), balance=10**24
    )
    target = pre.deploy_contract(code=Op.STOP)

    benchmark_test(
        pre=pre,
        payer=payer,
        tx=Transaction(
            sender=sender,
            nonce=1,
            frames=[
                Frame.verify(
                    flags=Spec.APPROVE_EXECUTION,
                    code=Op.APPROVE(0, 0, Spec.APPROVE_EXECUTION),
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                ),
                Frame.verify(
                    flags=Spec.APPROVE_PAYMENT,
                    target=payer,
                    code=Op.APPROVE(0, 0, Spec.APPROVE_PAYMENT),
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                ),
                Frame.sender(
                    target=target,
                    code=Op.STOP,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                ),
            ],
        ),
    )


def test_expiry_verifier_frames(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """Fill a block with expiry verifier frames, one per transaction."""
    sender = pre.deploy_contract(code=APPROVE_ALL, balance=10**24)
    target = pre.deploy_contract(code=Op.STOP)

    benchmark_test(
        pre=pre,
        tx=Transaction(
            sender=sender,
            nonce=1,
            frames=[
                Frame.verify(
                    code=APPROVE_ALL,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                ),
                # The verifier's state budget must stay zero.
                Frame.expiry(
                    execution_gas=expiry_verifier_gas(fork),
                    gas_limit_delta=0,
                ),
                Frame.sender(
                    target=target,
                    code=Op.STOP,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                ),
            ],
        ),
    )


@pytest.mark.repricing
def test_gas_cost_transaction_intrinsic(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
) -> None:
    """Fill a block with the cheapest frame transaction there is."""
    sender = pre.deploy_contract(code=APPROVE_ALL, balance=10**24)

    benchmark_test(
        pre=pre,
        tx=Transaction(
            sender=sender,
            nonce=1,
            frames=[
                Frame.verify(
                    code=APPROVE_ALL,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                )
            ],
        ),
    )


@pytest.mark.repricing
@pytest.mark.parametrize(
    "paid_by", ["sender", "shared_sponsor", "new_sponsor"]
)
def test_gas_cost_transaction_settlement(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    gas_benchmark_value: int,
    paid_by: str,
) -> None:
    """
    Fill a block with the cheapest frame transactions, each from a new
    sender, paid by the sender, by one sponsor, or by a new sponsor each.
    """
    approve_execution = Op.APPROVE(0, 0, Spec.APPROVE_EXECUTION)
    approve_payment = Op.APPROVE(0, 0, Spec.APPROVE_PAYMENT)
    # A payer is charged at most a transaction's `max_fee`, so it holds
    # that much for each transaction it pays for. Each sponsored
    # transaction uses at least the intrinsic gas of two frames.
    fee_budget = TransactionDefaults.max_fee
    sponsored_count = (
        gas_benchmark_value
        // fork.frame_transaction_intrinsic_cost_calculator()(
            frames=2, return_cost_deducted_prior_execution=True
        )
    )
    shared_sponsor = (
        pre.deploy_contract(
            code=approve_payment, balance=fee_budget * sponsored_count
        )
        if paid_by == "shared_sponsor"
        else None
    )

    def self_paid() -> Transaction:
        return Transaction(
            sender=pre.deploy_contract(code=APPROVE_ALL, balance=fee_budget),
            nonce=1,
            frames=[
                Frame.verify(
                    code=APPROVE_ALL,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                )
            ],
        )

    def sponsored() -> Transaction:
        sponsor = (
            shared_sponsor
            if shared_sponsor is not None
            else pre.deploy_contract(code=approve_payment, balance=fee_budget)
        )
        return Transaction(
            sender=pre.deploy_contract(code=approve_execution),
            nonce=1,
            frames=[
                Frame.verify(
                    flags=Spec.APPROVE_EXECUTION,
                    code=approve_execution,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                ),
                Frame.verify(
                    flags=Spec.APPROVE_PAYMENT,
                    target=sponsor,
                    code=approve_payment,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                ),
            ],
        )

    def sponsor_of(tx: Transaction) -> Address:
        assert tx.frames is not None and tx.frames[-1].target is not None
        return Address(tx.frames[-1].target)

    if paid_by == "sender":
        benchmark_test(pre=pre, tx=self_paid)
    else:
        benchmark_test(pre=pre, tx=sponsored, payer=sponsor_of)


@pytest.mark.repricing
@pytest.mark.parametrize("distinct_senders", [True, False])
def test_gas_cost_transaction_signed(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    distinct_senders: bool,
) -> None:
    """
    Fill a block with the cheapest frame transactions an EOA signs, its
    signature checked by the secp256k1 protocol verifier.
    """
    shared_sender = None if distinct_senders else pre.fund_eoa()

    def transaction() -> Transaction:
        sender = shared_sender if shared_sender is not None else pre.fund_eoa()
        return Transaction(
            sender=sender,
            frames=[
                Frame.proof(sender),
                Frame.verify(gas_limit_delta=0, state_gas_limit_delta=0),
            ],
        )

    benchmark_test(pre=pre, tx=transaction)


@pytest.mark.repricing
def test_gas_cost_per_frame(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
) -> None:
    """Fill a block with the cheapest frames a transaction can carry."""
    sender = pre.deploy_contract(code=APPROVE_ALL, balance=10**24)
    benchmark_test(
        pre=pre,
        tx=Transaction(
            sender=sender,
            nonce=1,
            frames=[
                Frame.verify(
                    code=APPROVE_ALL,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                )
            ]
            + [
                # The coinbase is warm and codeless; an empty target would
                # resolve to the sender and rerun its approval.
                Frame.sender(
                    target=Environment().fee_recipient,
                    code=Bytecode(),
                    warm=True,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                )
                for _ in range(Spec.MAX_FRAMES - 1)
            ],
        ),
    )


@pytest.mark.repricing
@pytest.mark.parametrize("delegated", [True, False])
def test_gas_cost_frame_entry(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    delegated: bool,
) -> None:
    """Fill a block with frames entering accounts cold to each transaction."""
    sender = pre.deploy_contract(code=APPROVE_ALL, balance=10**24)
    delegate = pre.deploy_contract(code=Op.STOP)
    targets = [
        pre.fund_eoa(amount=0, delegation=delegate)
        if delegated
        else pre.deploy_contract(code=Op.STOP)
        for _ in range(Spec.MAX_FRAMES - 1)
    ]

    benchmark_test(
        pre=pre,
        tx=Transaction(
            sender=sender,
            nonce=1,
            frames=[
                Frame.verify(
                    code=APPROVE_ALL,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                )
            ]
            + [
                Frame.sender(
                    target=target,
                    code=Op.STOP,
                    delegated=delegated,
                    delegation_warm=delegated and index > 0,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                )
                for index, target in enumerate(targets)
            ],
        ),
    )


@pytest.mark.repricing
def test_gas_cost_value_transfer(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
) -> None:
    """Fill a block with frames paying accounts that already exist."""
    sender = pre.deploy_contract(code=APPROVE_ALL, balance=10**24)
    recipients = [pre.fund_eoa(amount=1) for _ in range(Spec.MAX_FRAMES - 1)]

    benchmark_test(
        pre=pre,
        tx=Transaction(
            sender=sender,
            nonce=1,
            frames=[
                Frame.verify(
                    code=APPROVE_ALL,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                    logs=[],
                )
            ]
            + [
                Frame.sender(
                    target=recipient,
                    value=1,
                    logs=[transfer_log(sender, recipient, 1)],
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                )
                for recipient in recipients
            ],
        ),
    )
