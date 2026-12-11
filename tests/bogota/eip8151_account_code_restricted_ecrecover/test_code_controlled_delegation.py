"""
Tests for ecrecover of an account that
[EIP-7851: Code-Controlled EOA Delegation](https://eips.ethereum.org/EIPS/eip-7851)
moves to an ECDSA-disabled delegation, under
[EIP-8151: Account Code Restricted ecRecover](https://eips.ethereum.org/EIPS/eip-8151).

`SETSELFDELEGATE` only records the new indicator, and the account's code
changes when the top-level frame ends. ecrecover reads the account's code,
so it returns the signer until that write and withholds it afterwards,
unless the account vouches for the signature from its delegate code.
"""

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    Bytecode,
    DelegationDesignation,
    Fork,
    Frame,
    Hash,
    Op,
    StateTestFiller,
    Storage,
    Transaction,
)

from .helpers import (
    INPUT_SIZE,
    SENTINEL,
    VOUCH_ARGS_OFFSET,
    VOUCH_CODE,
    signed_input,
    store_recovery,
    vouch_slot,
    write_vouch,
)
from .spec import ref_spec_8151

REFERENCE_SPEC_GIT_PATH = ref_spec_8151.git_path
REFERENCE_SPEC_VERSION = ref_spec_8151.version

# Both EIPs activate in the same fork.
pytestmark = pytest.mark.valid_from("EIP8151")

LOAD_INPUT = Op.CALLDATACOPY(0, 0, INPUT_SIZE)
"""Copy the ecrecover input that the call data starts with into memory."""

SET_DELEGATE = Op.SETSELFDELEGATE(Op.CALLDATALOAD(0))
"""Delegate code that runs the instruction with its first call data word."""

DELEGATE_OFFSET = VOUCH_ARGS_OFFSET
"""Memory word, past the input and the output, holding the new delegate."""


def run_instruction(account: Address, new_delegate: Address) -> Bytecode:
    """
    Call `account`, whose delegate code is `SET_DELEGATE`, with
    `new_delegate`, leaving whether the call succeeded on the stack.
    """
    return Op.MSTORE(DELEGATE_OFFSET, new_delegate) + Op.CALL(
        address=account, args_offset=DELEGATE_OFFSET, args_size=32
    )


def test_signer_returned_until_the_indicator_is_written(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that ecrecover still returns an account that has run
    `SETSELFDELEGATE`, for as long as the transaction's frame has not ended
    and written the ECDSA-disabled indicator.
    """
    signer = pre.fund_eoa(
        delegation=pre.deploy_contract(SET_DELEGATE),
        delegation_designation=DelegationDesignation.ECDSA_ENABLED,
    )
    new_delegate = pre.deploy_contract(Op.STOP)

    storage = Storage()
    caller = pre.deploy_contract(
        LOAD_INPUT
        + store_recovery(storage, signer, label="before_instruction")
        + Op.SSTORE(
            storage.store_next(1, "instruction_call"),
            run_instruction(signer, new_delegate),
        )
        + store_recovery(storage, signer, label="after_instruction"),
        storage=storage.canary(),
    )

    tx = Transaction(
        to=caller, data=signed_input(signer), sender=pre.fund_eoa()
    )

    state_test(
        pre=pre,
        post={
            caller: Account(storage=storage),
            # The indicator written when the transaction ends shows that
            # the instruction recorded it before the second recovery.
            signer: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(
                    new_delegate
                )
            ),
        },
        tx=tx,
    )


def test_signer_withheld_from_the_next_frame(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Test that, within one frame transaction, ecrecover returns an account
    in the frame where it runs `SETSELFDELEGATE` and withholds it in the
    next frame, which follows the write of the ECDSA-disabled indicator.
    """
    signer = pre.fund_eoa(
        delegation=pre.deploy_contract(SET_DELEGATE),
        delegation_designation=DelegationDesignation.ECDSA_ENABLED,
    )
    new_delegate = pre.deploy_contract(Op.STOP)
    sender = pre.fund_eoa()

    writing_storage = Storage()
    writing_probe = pre.deploy_contract(
        LOAD_INPUT
        + Op.SSTORE(
            writing_storage.store_next(1, "instruction_call"),
            run_instruction(signer, new_delegate),
        )
        + store_recovery(writing_storage, signer, label="before_write"),
        storage=writing_storage.canary(),
    )
    later_storage = Storage()
    later_probe = pre.deploy_contract(
        LOAD_INPUT
        + store_recovery(later_storage, SENTINEL, label="after_write"),
        storage=later_storage.canary(),
    )

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.verify(),
            Frame.default(target=writing_probe, data=signed_input(signer)),
            Frame.default(target=later_probe, data=signed_input(signer)),
        ],
    )

    state_test(
        pre=pre,
        post={
            writing_probe: Account(storage=writing_storage),
            later_probe: Account(storage=later_storage),
            signer: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(
                    new_delegate
                )
            ),
        },
        tx=tx,
    )


@pytest.mark.parametrize(
    "disabled_in",
    [
        pytest.param(
            "pre_state",
            # On a live network the pre-state's delegation is set by an
            # authorization, which cannot write the ECDSA-disabled
            # designation.
            marks=pytest.mark.execute(
                pytest.mark.skip(reason="Requires an ECDSA-disabled pre-state")
            ),
        ),
        "earlier_frame",
    ],
)
def test_disabled_account_vouches_from_delegate_code(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    disabled_in: str,
) -> None:
    """
    Test that ecrecover withholds an ECDSA-disabled account until its
    delegate code, running as the account, vouches for the signature,
    whether the account starts out disabled or an earlier frame of the
    transaction disables it.
    """
    vouch_delegate = pre.deploy_contract(VOUCH_CODE)
    if disabled_in == "pre_state":
        signer = pre.fund_eoa(
            delegation=vouch_delegate,
            delegation_designation=DelegationDesignation.ECDSA_DISABLED,
        )
    elif disabled_in == "earlier_frame":
        signer = pre.fund_eoa(
            delegation=pre.deploy_contract(SET_DELEGATE),
            delegation_designation=DelegationDesignation.ECDSA_ENABLED,
        )
    else:
        raise ValueError(f"unknown case: {disabled_in}")
    slot = vouch_slot(signed_input(signer))

    storage = Storage()
    code = (
        LOAD_INPUT
        + store_recovery(storage, SENTINEL, label="unvouched")
        + Op.SSTORE(
            storage.store_next(1, "vouch_call"), write_vouch(signer, slot)
        )
        + store_recovery(storage, signer, label="vouched")
    )
    caller = pre.deploy_contract(code, storage=storage.canary())

    sender = pre.fund_eoa()
    if disabled_in == "pre_state":
        tx = Transaction(to=caller, data=signed_input(signer), sender=sender)
    else:
        tx = Transaction(
            sender=sender,
            frames=[
                Frame.proof(sender),
                Frame.verify(),
                # The account runs the instruction, and the end of this
                # frame writes the indicator that the next frame meets.
                Frame.default(
                    target=signer,
                    data=Hash(vouch_delegate, left_padding=True),
                ),
                # The witnesses are more new slots than a frame's default
                # state gas pays for.
                Frame.default(
                    target=caller,
                    data=signed_input(signer),
                    state_gas_limit=code.state_cost(fork),
                ),
            ],
        )

    state_test(
        pre=pre,
        post={
            caller: Account(storage=storage),
            signer: Account(
                code=DelegationDesignation.ECDSA_DISABLED.designate(
                    vouch_delegate
                )
            ),
        },
        tx=tx,
    )
