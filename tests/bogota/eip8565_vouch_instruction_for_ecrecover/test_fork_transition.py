"""
Tests for the activation of
[EIP-8565: VOUCH Instruction for ecRecover](https://eips.ethereum.org/EIPS/eip-8565).

Before the fork, `0xa5` is an undefined instruction, and ecrecover returns
any signer. From the fork on, `VOUCH` writes to the vouch storage for a
flat fee, and ecrecover returns a signer with code only while the signer
vouches for the input.
"""

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    Block,
    BlockchainTestFiller,
    Fork,
    Op,
    Storage,
    Transaction,
)

from ..eip8151_account_code_restricted_ecrecover.helpers import (
    SENTINEL,
    signed_input,
)
from .helpers import (
    HALTING_CALL_GAS,
    LOAD_INPUT,
    VOUCH_CODE,
    store_metered_call,
    store_recovery,
    vouch_key,
    write_vouch,
)
from .spec import Spec, ref_spec_8565

REFERENCE_SPEC_GIT_PATH = ref_spec_8565.git_path
REFERENCE_SPEC_VERSION = ref_spec_8565.version

pytestmark = pytest.mark.valid_at_transition_to("EIP8565")

FORK_TIMESTAMP = 15_000


# Giving an account code is a pre-state only a filled test can hold.
@pytest.mark.pre_alloc_mutable
def test_vouch_at_transition(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Test that `VOUCH` is an undefined instruction until the fork, halting
    the call that executes it, and that exactly from the fork on it costs
    `VOUCH_GAS` and a signer with code needs its vouch to be recovered.
    Before the fork the signer is returned with or without a vouch.
    """
    signer = pre.fund_eoa(code=VOUCH_CODE)
    key = vouch_key(signed_input(signer))
    sender = pre.fund_eoa()
    operands = Op.CALLDATALOAD(32) + Op.CALLDATALOAD(0)

    blocks: list[Block] = []
    post: dict[Address, Account] = {}
    for timestamp in (FORK_TIMESTAMP - 1, FORK_TIMESTAMP, FORK_TIMESTAMP + 1):
        block_fork = fork.fork_at(timestamp=timestamp)
        activated = timestamp >= FORK_TIMESTAMP
        if activated:
            vouch_gas = operands.gas_cost(block_fork) + Spec.VOUCH_GAS
        else:
            # The undefined instruction burns all the call was given.
            vouch_gas = HALTING_CALL_GAS

        storage = Storage()
        caller = pre.deploy_contract(
            LOAD_INPUT
            # Warm the signer on both sides of the fork for the metered
            # call: only from the fork on does a recovery warm it.
            + Op.POP(Op.BALANCE(signer))
            + store_recovery(
                storage, SENTINEL if activated else signer, label="unvouched"
            )
            + store_metered_call(
                storage,
                block_fork,
                write_vouch(
                    signer,
                    key,
                    call_opcode=Op.CALL.with_metadata(address_warm=True),
                    gas=HALTING_CALL_GAS,
                ),
                gas_consumed=vouch_gas,
                success=activated,
                label="vouch",
            )
            + store_recovery(storage, signer, label="vouched"),
            storage=storage.canary(),
        )
        blocks.append(
            Block(
                timestamp=timestamp,
                txs=[
                    Transaction(
                        to=caller, data=signed_input(signer), sender=sender
                    )
                ],
            )
        )
        post[caller] = Account(storage=storage)

    blockchain_test(pre=pre, blocks=blocks, post=post)
