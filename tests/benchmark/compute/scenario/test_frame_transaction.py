"""
Benchmark [EIP-8141](https://eips.ethereum.org/EIPS/eip-8141) frame
transactions.

A transaction occupies the larger of its two EIP-8037 gas dimensions,
`block_header_gas_used`, while its payer is charged their sum after
refunds, `payer_gas_used`. Senders are contracts that approve
unconditionally, unless a test says a proof frame proves its senders.
"""

import itertools
from typing import List

import pytest
from execution_testing import (
    EOA,
    Address,
    Alloc,
    BenchmarkTestFiller,
    Bytecode,
    DelegationDesignation,
    Environment,
    Fork,
    Frame,
    Hash,
    LeanSphincsKey,
    Op,
    P256Signer,
    Signer,
    Storage,
    Transaction,
)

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


def transfer_frame(
    pre: Alloc,
    fork: Fork,
    sender: Address,
    *,
    new_recipient: bool,
    recipient: Address | None = None,
) -> Frame:
    """
    Return a `SENDER` frame paying one wei to `recipient`, or to a fresh
    account when none is given. `new_recipient` says the payment creates
    the account.
    """
    transfer_value = 1
    if recipient is None:
        recipient = pre.fund_eoa(amount=0 if new_recipient else 1)
    account_creation = fork.gas_costs().NEW_ACCOUNT if new_recipient else 0
    return Frame.sender(
        target=recipient,
        value=transfer_value,
        logs=[transfer_log(sender, recipient, transfer_value)],
        gas_limit_delta=0,
        state_gas_limit=account_creation,
        state_gas_used=account_creation,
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
            frame_list.append(
                transfer_frame(pre, fork, sender, new_recipient=new_recipients)
            )
        return frame_list

    benchmark_test(
        pre=pre,
        tx=lambda: Transaction(
            sender=sender, nonce=1, frames=frames(transfers_per_transaction)
        ),
    )


def approval_on_claim(verifier: Address, key: Bytecode | bytes) -> Bytecode:
    """
    Return code that approves the transaction once a proof frame proves
    `key` signed it for `verifier`.
    """
    # Without the claim the scope is zero, which `APPROVE` refuses.
    return Op.APPROVE(
        0,
        0,
        Op.MUL(
            Spec.APPROVE_EXECUTION_AND_PAYMENT,
            Op.HASCLAIM(verifier, key, Op.TXPARAM(Spec.TXPARAM_SIG_HASH)),
        ),
    )


def shared_recipient(pre: Alloc, recipients: str) -> Address | None:
    """Return the account every transfer pays, if they all pay one."""
    if recipients == "shared":
        return pre.fund_eoa(amount=1)
    elif recipients in ("new", "existing"):
        return None
    else:
        raise ValueError(f"unknown recipients: {recipients}")


def proved_transfer(
    sender: EOA | Address,
    nonce: int,
    owner: Signer,
    approval: Bytecode,
    transfer: Frame,
    *,
    delegated: bool = False,
) -> Transaction:
    """
    Return a transaction that proves `owner` signed it, runs `sender`'s
    `approval` code, then makes `transfer`.
    """
    return Transaction(
        sender=sender,
        nonce=nonce,
        frames=[
            Frame.proof(owner),
            Frame.verify(
                code=approval,
                delegated=delegated,
                gas_limit_delta=0,
                state_gas_limit_delta=0,
                logs=[],
            ),
            transfer,
        ],
    )


@pytest.mark.repricing
@pytest.mark.with_all_protocol_verifiers
@pytest.mark.parametrize("recipients", ["new", "existing", "shared"])
def test_value_transfers_from_proved_senders(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    recipients: str,
) -> None:
    """
    Fill a block with value transfers, each from its own account, which
    approves the transaction once a proof frame proves its owner signed
    it.
    """
    owner_seeds = itertools.count(1)
    recipient = shared_recipient(pre, recipients)

    def transaction() -> Transaction:
        owner: Signer
        sender: EOA | Address
        nonce: int
        if protocol_verifier == EOA.proof_verifier:
            # The default code approves on the account's own key's claim.
            owner = sender = pre.fund_eoa()
            approval = Bytecode()
            nonce = sender.nonce
        elif protocol_verifier == LeanSphincsKey.proof_verifier:
            owner = LeanSphincsKey(Hash(next(owner_seeds)))
            approval = approval_on_claim(protocol_verifier, bytes(owner))
            # `execute` pays this balance once per transaction.
            sender = pre.deploy_contract(code=approval, balance=10**18)
            nonce = 1
        else:
            raise ValueError(f"no account for {protocol_verifier}")
        return proved_transfer(
            sender,
            nonce,
            owner,
            approval,
            transfer_frame(
                pre,
                fork,
                sender,
                new_recipient=recipients == "new",
                recipient=recipient,
            ),
        )

    benchmark_test(pre=pre, tx=transaction)


@pytest.mark.repricing
@pytest.mark.with_all_protocol_verifiers
@pytest.mark.with_all_delegation_designations(
    # A live network sets a delegation only through an authorization,
    # which cannot write the ECDSA-disabled designation.
    marks=lambda delegation_designation: (
        pytest.mark.execute(
            pytest.mark.skip(reason="Requires an ECDSA-disabled pre-state")
        )
        if delegation_designation == DelegationDesignation.ECDSA_DISABLED
        else None
    )
)
@pytest.mark.parametrize("recipients", ["new", "existing", "shared"])
def test_value_transfers_from_wallets(
    benchmark_test: BenchmarkTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    recipients: str,
) -> None:
    """
    Fill a block with value transfers, each from its own account, which
    delegates to a wallet that approves the transaction once a proof
    frame proves the key in the account's storage signed it.
    """
    key_slot = 1
    approval = approval_on_claim(protocol_verifier, Op.SLOAD(key_slot))
    wallet = pre.deploy_contract(code=approval)
    owner_seeds = itertools.count(1)
    recipient = shared_recipient(pre, recipients)

    def transaction() -> Transaction:
        owner: Signer
        if protocol_verifier == EOA.proof_verifier:
            owner = pre.fund_eoa(amount=0)
        elif protocol_verifier == LeanSphincsKey.proof_verifier:
            owner = LeanSphincsKey(Hash(next(owner_seeds)))
        else:
            raise ValueError(f"no owner for {protocol_verifier}")
        sender = pre.fund_eoa(
            delegation=wallet,
            storage=Storage.model_validate({key_slot: owner}),
        )
        return proved_transfer(
            sender,
            sender.nonce,
            owner,
            approval,
            transfer_frame(
                pre,
                fork,
                sender,
                new_recipient=recipients == "new",
                recipient=recipient,
            ),
            delegated=True,
        )

    benchmark_test(pre=pre, tx=transaction)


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
