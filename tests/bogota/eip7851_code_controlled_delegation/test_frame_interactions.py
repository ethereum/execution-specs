"""
Tests of `SETSELFDELEGATE` and of ECDSA-disabled accounts in the frame
transactions of [EIP-8141](https://eips.ethereum.org/EIPS/eip-8141), under
[EIP-7851: Code-Controlled EOA Delegation](https://eips.ethereum.org/EIPS/eip-7851).
"""

import pytest
from execution_testing import (
    SECP256K1_VERIFIER,
    Account,
    Alloc,
    BalAccountExpectation,
    BalCodeChange,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    Bytecode,
    Conditional,
    DelegationDesignation,
    Frame,
    FrameFlag,
    Hash,
    Op,
    StateTestFiller,
    Transaction,
)

from .spec import ref_spec_7851
from .test_migration import RECORDER, SIG_HASH, require
from .test_setselfdelegate import PROBE, disable_ecdsa

REFERENCE_SPEC_GIT_PATH = ref_spec_7851.git_path
REFERENCE_SPEC_VERSION = ref_spec_7851.version

pytestmark = pytest.mark.valid_from("EIP7851")

APPROVE_ALL = Op.APPROVE(
    0, 0, FrameFlag.APPROVE_EXECUTION | FrameFlag.APPROVE_PAYMENT
)
"""Approve execution and payment."""

BUDGET = {"gas_limit": 300_000, "state_gas_limit": 500_000}
"""Execution and state gas limits of a frame."""


def wallet(otherwise: Bytecode) -> Bytecode:
    """
    Return delegate code that runs the instruction for a one-word input,
    from any caller, and runs `otherwise` for any other input.
    """
    return Conditional(
        condition=Op.EQ(Op.CALLDATASIZE, 32),
        if_true=PROBE,
        if_false=otherwise,
    )


def test_a_failed_batch_undoes_only_its_own_write(
    blockchain_test: BlockchainTestFiller, pre: Alloc
) -> None:
    """
    Undo the indicator that a frame of an atomic batch wrote when a later
    frame of the batch fails, and keep the one that a frame before the
    batch wrote: the account holds the indicator it had when the batch
    began, and the block access list records that one as its code change.
    """
    first = pre.deploy_contract(code=PROBE)
    second = pre.deploy_contract(code=PROBE)
    third = pre.deploy_contract(code=Op.STOP)
    fails = pre.deploy_contract(code=Op.REVERT(0, 0))
    account = pre.fund_eoa(delegation=first)
    relayer = pre.fund_eoa()
    kept = DelegationDesignation.ECDSA_DISABLED + second
    tx = Transaction(
        sender=relayer,
        frames=[
            Frame.proof(relayer),
            Frame.verify(gas_limit=60_000),
            Frame.sender(
                target=account,
                data=Hash(second, left_padding=True),
                **BUDGET,
            ),
            Frame.sender(
                target=account,
                data=Hash(third, left_padding=True),
                flags=FrameFlag.ATOMIC_BATCH,
                **BUDGET,
            ),
            Frame.sender(target=fails, **BUDGET),
        ],
    )
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        account: BalAccountExpectation(
                            code_changes=[
                                BalCodeChange(
                                    block_access_index=1, new_code=kept
                                )
                            ]
                        ),
                    }
                ),
            )
        ],
        post={account: Account(code=kept)},
    )


@pytest.mark.parametrize("signers", ["every_account", "all_but_the_last"])
def test_one_transaction_retires_several_accounts(
    blockchain_test: BlockchainTestFiller, pre: Alloc, signers: str
) -> None:
    """
    Disable the keys of three accounts from one frame transaction of a
    third party, each in a `DEFAULT` frame of one atomic batch, where each
    account's delegate requires that the transaction proves the account's
    own secp256k1 claim. Without the last account's proof its frame
    reverts and the batch leaves every account as it was. The block
    access list records one code change for each account, or none.
    """
    custodial = pre.deploy_contract(
        code=Conditional(
            condition=Op.EQ(Op.CALLDATASIZE, 32),
            if_true=require(
                Op.HASCLAIM(SECP256K1_VERIFIER, Op.ADDRESS, SIG_HASH)
            )
            + PROBE,
            if_false=Op.REVERT(0, 0),
        )
    )
    new_wallet = pre.deploy_contract(code=Op.STOP)
    accounts = [pre.fund_eoa(delegation=custodial) for _ in range(3)]
    custodian = pre.fund_eoa()
    if signers == "every_account":
        proving = accounts
        code = DelegationDesignation.ECDSA_DISABLED + new_wallet
        code_changes = [BalCodeChange(block_access_index=1, new_code=code)]
    elif signers == "all_but_the_last":
        proving = accounts[:2]
        code = DelegationDesignation.ECDSA_ENABLED + custodial
        code_changes = []
    else:
        raise ValueError(signers)
    frames = [Frame.proof(custodian), *(Frame.proof(a) for a in proving)]
    frames.append(Frame.verify(gas_limit=60_000))
    for i, account in enumerate(accounts):
        frames.append(
            Frame.default(
                target=account,
                data=Hash(new_wallet, left_padding=True),
                flags=FrameFlag.ATOMIC_BATCH if i < 2 else FrameFlag(0),
                **BUDGET,
            )
        )
    tx = Transaction(sender=custodian, frames=frames)
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations=dict.fromkeys(
                        accounts,
                        BalAccountExpectation(code_changes=code_changes),
                    )
                ),
            )
        ],
        post=dict.fromkeys(accounts, Account(code=code)),
    )


def test_a_frame_that_approves_also_writes(
    state_test: StateTestFiller, pre: Alloc
) -> None:
    """
    Write the indicator recorded by a `DEFAULT` frame that then approves
    the transaction, since `APPROVE` ends the frame successfully. The next
    frame runs as the approved sender.
    """
    approving = pre.deploy_contract(
        code=Op.SETSELFDELEGATE(Op.CALLDATALOAD(0)) + APPROVE_ALL
    )
    second = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=approving)
    recorder = pre.deploy_contract(code=RECORDER)
    tx = Transaction(
        sender=account,
        frames=[
            Frame.default(
                target=account,
                flags=FrameFlag.APPROVE_EXECUTION | FrameFlag.APPROVE_PAYMENT,
                data=Hash(second, left_padding=True),
                **BUDGET,
            ),
            Frame.sender(target=recorder, **BUDGET),
        ],
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED + second
            ),
            recorder: Account(storage={0: account}),
        },
    )


@pytest.mark.parametrize("tested_by", ["its_own_delegate", "a_paymaster"])
def test_the_secp256k1_claim_of_a_disabled_account_still_holds(
    blockchain_test: BlockchainTestFiller, pre: Alloc, tested_by: str
) -> None:
    """
    Prove the secp256k1 claim of an account after it disabled its ECDSA
    key: the instruction disables the key for transactions of other types
    and for authorizations, and `HASCLAIM` tests the claim alone. A
    delegate that approves on the account's own claim keeps approving on
    the retired key's proof, and a paymaster that pays on its owner's
    claim keeps paying.
    """
    recorder = pre.deploy_contract(code=RECORDER)
    if tested_by == "its_own_delegate":
        delegate = pre.deploy_contract(
            code=wallet(
                require(Op.HASCLAIM(SECP256K1_VERIFIER, Op.ADDRESS, SIG_HASH))
                + APPROVE_ALL
            )
        )
        account = pre.fund_eoa(delegation=delegate)
        sender = account
        tx = Transaction(
            sender=account,
            frames=[
                Frame.proof(account),
                Frame.verify(gas_limit=60_000),
                Frame.sender(target=recorder, **BUDGET),
            ],
        )
        paid_by_another = {}
    elif tested_by == "a_paymaster":
        delegate = pre.deploy_contract(code=wallet(Op.STOP))
        account = pre.fund_eoa(delegation=delegate)
        paymaster = pre.deploy_contract(
            code=require(Op.HASCLAIM(SECP256K1_VERIFIER, account, SIG_HASH))
            + Op.APPROVE(0, 0, FrameFlag.APPROVE_PAYMENT),
            balance=10**18,
        )
        sender = pre.fund_eoa()
        tx = Transaction(
            sender=sender,
            frames=[
                Frame.proof(sender),
                Frame.proof(account),
                Frame.verify(
                    flags=FrameFlag.APPROVE_EXECUTION, gas_limit=60_000
                ),
                Frame.verify(
                    flags=FrameFlag.APPROVE_PAYMENT,
                    target=paymaster,
                    gas_limit=60_000,
                ),
                Frame.sender(target=recorder, **BUDGET),
            ],
        )
        paid_by_another = {sender: Account(nonce=1, balance_change=0)}
    else:
        raise ValueError(tested_by)
    blockchain_test(
        pre=pre,
        blocks=[
            Block(txs=[disable_ecdsa(pre.fund_eoa(), account, delegate)]),
            Block(txs=[tx]),
        ],
        post={
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED + delegate
            ),
            recorder: Account(storage={0: sender}),
            **paid_by_another,
        },
    )
