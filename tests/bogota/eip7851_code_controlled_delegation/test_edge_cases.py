"""
Tests of edge cases of `SETSELFDELEGATE` and of the ECDSA-disabled
delegation of
[EIP-7851: Code-Controlled EOA Delegation](https://eips.ethereum.org/EIPS/eip-7851):
reverts of the calling frame, inherited static contexts, the account the
instruction acts on when a delegation is followed from another account,
failed inner creations, skipped authorities in the block access list, and
codes that resemble an ECDSA-disabled indicator.
"""

from typing import Callable, Dict

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    AuthorizationTuple,
    BalAccountExpectation,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    DelegationDesignation,
    Hash,
    Op,
    StateTestFiller,
    Storage,
    Transaction,
    TransactionException,
    compute_create_address,
)

from .spec import ref_spec_7851
from .test_setselfdelegate import (
    PROBE,
    WALLET,
    batching_wallet,
    disable_ecdsa,
)

REFERENCE_SPEC_GIT_PATH = ref_spec_7851.git_path
REFERENCE_SPEC_VERSION = ref_spec_7851.version

pytestmark = pytest.mark.valid_from("EIP7851")


def test_a_revert_of_the_caller_drops_the_pending_delegation(
    state_test: StateTestFiller, pre: Alloc
) -> None:
    """
    Drop the indicator that a frame recorded, and ended with `STOP` in,
    when its caller then reverts: a revert restores the pending indicators
    of every frame below it. The caller's revert data holds the result of
    its call to the account, which succeeded, and the transaction
    succeeds.
    """
    wallet = pre.deploy_contract(code=WALLET)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    reverts = pre.deploy_contract(
        code=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + Op.MSTORE(0, Op.CALL(gas=200_000, address=account, args_size=32))
        + Op.REVERT(0, 32)
    )
    storage = Storage()
    entry = pre.deploy_contract(
        code=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + Op.SSTORE(
            storage.store_next(0, "caller reverts"),
            Op.CALL(
                gas=400_000,
                address=reverts,
                args_size=32,
                ret_offset=0,
                ret_size=32,
            ),
        )
        + Op.SSTORE(
            storage.store_next(1, "call to the account succeeded"),
            Op.MLOAD(0),
        )
    )
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=entry,
        data=Hash(new_delegate, left_padding=True),
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            entry: Account(storage=storage),
            account: Account(
                code=DelegationDesignation.ECDSA_ENABLED + wallet, storage={}
            ),
        },
    )


@pytest.mark.parametrize("outer", [Op.STATICCALL, Op.CALL])
def test_halts_in_a_call_made_under_a_static_call(
    state_test: StateTestFiller, pre: Alloc, outer: Op
) -> None:
    """
    Halt in a delegated account reached by a plain `CALL` from a frame
    that a `STATICCALL` entered, since the call inherits the static
    context. Under a plain `CALL` the same path writes the indicator.
    """
    wallet = pre.deploy_contract(code=PROBE)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    inner = pre.deploy_contract(
        code=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + Op.MSTORE(0, Op.CALL(gas=100_000, address=account, args_size=32))
        + Op.RETURN(0, 32)
    )
    entry = pre.deploy_contract(
        code=Op.MSTORE(0, Op.CALLDATALOAD(0))
        + Op.POP(
            outer(
                gas=300_000,
                address=inner,
                args_size=32,
                ret_offset=0,
                ret_size=32,
            )
        )
        + Op.SSTORE(0, Op.MLOAD(0))
        + Op.SSTORE(1, 1)
    )
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=entry,
        data=Hash(new_delegate, left_padding=True),
    )
    if outer == Op.STATICCALL:
        succeeded = 0
        code = DelegationDesignation.ECDSA_ENABLED + wallet
    else:
        succeeded = 1
        code = DelegationDesignation.ECDSA_DISABLED + new_delegate
    state_test(
        pre=pre,
        tx=tx,
        post={
            entry: Account(storage={0: succeeded, 1: 1}),
            account: Account(code=code),
        },
    )


@pytest.mark.parametrize("call", [Op.DELEGATECALL, Op.CALLCODE])
def test_redelegates_the_account_that_runs_another_delegated_account(
    state_test: StateTestFiller, pre: Alloc, call: Op
) -> None:
    """
    Redelegate the account whose context the code runs in when a delegated
    account runs the code of another delegated account through
    `DELEGATECALL` or `CALLCODE`, and leave the account whose delegation
    the call followed as it was.
    """
    wallet = pre.deploy_contract(code=batching_wallet(call))
    other_wallet = pre.deploy_contract(code=PROBE)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    other = pre.fund_eoa(delegation=other_wallet)
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=account,
        data=Hash(other, left_padding=True)
        + Hash(new_delegate, left_padding=True),
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED + new_delegate,
                storage={2: 1, 3: 1},
            ),
            other: Account(
                code=DelegationDesignation.ECDSA_ENABLED + other_wallet
            ),
        },
    )


@pytest.mark.with_all_create_opcodes
@pytest.mark.parametrize("deposit", ["succeeds", "fails"])
def test_a_failed_deposit_of_an_inner_creation_drops_the_pending_delegation(
    state_test: StateTestFiller, pre: Alloc, create_opcode: Op, deposit: str
) -> None:
    """
    Drop the indicator that an account recorded in a call from initcode
    when the creation then fails to deposit its code: the failed creation
    restores the pending indicators its frame was entered with, while the
    transaction that made it succeeds. A creation that deposits its code
    keeps the indicator.
    """
    wallet = pre.deploy_contract(code=PROBE)
    new_delegate = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    if deposit == "succeeds":
        first_byte = 0x00
    elif deposit == "fails":
        # Code that starts with 0xEF is not deposited (EIP-3541).
        first_byte = 0xEF
    else:
        raise ValueError(deposit)
    initcode = (
        Op.MSTORE(0, new_delegate)
        + Op.POP(Op.CALL(gas=100_000, address=account, args_size=32))
        + Op.MSTORE8(0, first_byte)
        + Op.RETURN(0, 1)
    )
    factory = pre.deploy_contract(
        code=Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.MSTORE(0, create_opcode(value=0, offset=0, size=Op.CALLDATASIZE))
        + Op.RETURN(0, 32)
    )
    created = Address(0)
    after = DelegationDesignation.ECDSA_ENABLED + wallet
    if deposit == "succeeds":
        created = compute_create_address(
            address=factory, nonce=1, initcode=initcode, opcode=create_opcode
        )
        after = DelegationDesignation.ECDSA_DISABLED + new_delegate
    storage = Storage()
    caller = pre.deploy_contract(
        code=Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.SSTORE(
            storage.store_next(1, "factory returns"),
            # Not all the gas: a failed deposit burns what the creation
            # was given.
            Op.CALL(
                gas=1_000_000,
                address=factory,
                args_size=Op.CALLDATASIZE,
                ret_offset=0,
                ret_size=32,
            ),
        )
        + Op.SSTORE(storage.store_next(created, "created"), Op.MLOAD(0))
    )
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=caller,
        data=bytes(initcode),
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            caller: Account(storage=storage),
            account: Account(code=after),
        },
    )


def test_a_skipped_authority_is_in_the_block_access_list(
    blockchain_test: BlockchainTestFiller, pre: Alloc
) -> None:
    """
    List the authority of an authorization skipped for its ECDSA-disabled
    indicator in the block access list, with no change: its account is
    loaded before its code is tested.
    """
    wallet = pre.deploy_contract(code=WALLET)
    other = pre.deploy_contract(code=Op.STOP)
    account = pre.fund_eoa(delegation=wallet)
    skipped = Transaction(
        sender=pre.fund_eoa(),
        to=other,
        authorization_list=[
            AuthorizationTuple(
                address=other, nonce=account.nonce, signer=account
            )
        ],
    )
    blockchain_test(
        pre=pre,
        blocks=[
            Block(txs=[disable_ecdsa(pre.fund_eoa(), account, wallet)]),
            Block(
                txs=[skipped],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        account: BalAccountExpectation.empty(),
                    }
                ),
            ),
        ],
        post={
            account: Account(
                code=DelegationDesignation.ECDSA_DISABLED + wallet,
                nonce=account.nonce,
                storage={1: 1},
            ),
        },
    )


NEAR_MISSES: Dict[str, Callable[[bytes], bytes]] = {
    "ef0101_22_bytes": lambda address: DelegationDesignation.ECDSA_DISABLED
    + address[:19],
    "ef0101_24_bytes": lambda address: DelegationDesignation.ECDSA_DISABLED
    + address
    + b"\0",
    "ef0102_23_bytes": lambda address: b"\xef\x01\x02" + address,
}
"""Codes that resemble a delegation indicator but are not one."""


@pytest.mark.pre_alloc_mutable()
@pytest.mark.parametrize(
    "shape",
    [
        *(
            pytest.param(shape, marks=pytest.mark.exception_test)
            for shape in NEAR_MISSES
        ),
        "ef0100_23_bytes",
    ],
)
def test_a_sender_with_a_near_miss_indicator_is_invalid(
    state_test: StateTestFiller, pre: Alloc, shape: str
) -> None:
    """
    Reject a transaction whose sender's code resembles a delegation
    indicator, as code that is not one. The same transaction is valid
    for a sender with an EIP-7702 delegation indicator.
    """
    target = pre.deploy_contract(code=Op.STOP)
    if shape == "ef0100_23_bytes":
        code = DelegationDesignation.ECDSA_ENABLED + bytes(target)
        error = None
    else:
        code = NEAR_MISSES[shape](bytes(target))
        error = TransactionException.SENDER_NOT_EOA
    sender = pre.fund_eoa(code=code)
    tx = Transaction(sender=sender, to=target, error=error)
    state_test(pre=pre, tx=tx, post={sender: Account(code=code)})


@pytest.mark.pre_alloc_mutable()
@pytest.mark.parametrize("shape", [*NEAR_MISSES, "ef0100_23_bytes"])
def test_an_authority_with_a_near_miss_indicator_is_skipped(
    state_test: StateTestFiller, pre: Alloc, shape: str
) -> None:
    """
    Skip an EIP-7702 authorization whose authority's code resembles a
    delegation indicator, as code that is not one, and apply it for an
    authority with an EIP-7702 delegation indicator.
    """
    target = pre.deploy_contract(code=Op.STOP)
    other = pre.deploy_contract(code=Op.STOP)
    if shape == "ef0100_23_bytes":
        code = DelegationDesignation.ECDSA_ENABLED + bytes(target)
    else:
        code = NEAR_MISSES[shape](bytes(target))
    authority = pre.fund_eoa(code=code)
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=other,
        authorization_list=[
            AuthorizationTuple(
                address=other, nonce=authority.nonce, signer=authority
            )
        ],
    )
    if shape == "ef0100_23_bytes":
        after = Account(
            code=DelegationDesignation.ECDSA_ENABLED + other,
            nonce=int(authority.nonce) + 1,
        )
    else:
        after = Account(code=code, nonce=authority.nonce)
    state_test(pre=pre, tx=tx, post={authority: after})
