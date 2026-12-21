"""
Tests for vouches and the system calls of block processing under
[EIP-8565: VOUCH Instruction for ecRecover](https://eips.ethereum.org/EIPS/eip-8565).

Every value of the vouch storage is zero when a transaction or a system
call begins. A system contract whose code the pre-state replaces calls a
signer to vouch, or calls ecrecover, in the call the protocol makes to it.
"""

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    Block,
    BlockchainTestFiller,
    Op,
    Storage,
    Transaction,
    WithdrawalRequest,
)
from execution_testing import (
    Macros as Om,
)

from ...cancun.eip4788_beacon_root.spec import Spec as Spec4788
from ...prague.eip2935_historical_block_hashes_from_state.spec import (
    Spec as Spec2935,
)
from ..eip8151_account_code_restricted_ecrecover.helpers import (
    SENTINEL,
    signed_input,
)
from .helpers import (
    LOAD_INPUT,
    VOUCH_CODE,
    store_recovery,
    vouch_key,
    write_vouch,
)
from .spec import ref_spec_8565

REFERENCE_SPEC_GIT_PATH = ref_spec_8565.git_path
REFERENCE_SPEC_VERSION = ref_spec_8565.version

pytestmark = pytest.mark.valid_from("EIP8565")

BEACON_ROOTS = Address(Spec4788.BEACON_ROOTS_ADDRESS)
"""Called by the protocol first, before the transactions of a block."""

HISTORY_STORAGE = Address(Spec2935.HISTORY_STORAGE_ADDRESS)
"""Called by the protocol second, before the transactions of a block."""

WITHDRAWAL_REQUESTS = Address(WithdrawalRequest.system_contract_address)
"""Called by the protocol after the transactions of a block."""


@pytest.mark.parametrize(
    "vouching,recovering",
    [
        # The last system call before the transactions, so that no other
        # system call resets the vouch storage in between.
        pytest.param("history-storage", "transaction", id="system-call-to-tx"),
        pytest.param(
            "beacon-roots", "history-storage", id="system-call-to-system-call"
        ),
        pytest.param(
            "transaction", "withdrawal-requests", id="tx-to-system-call"
        ),
        pytest.param(
            "beacon-roots",
            "withdrawal-requests",
            id="system-call-to-end-of-block-system-call",
        ),
    ],
)
# Giving an account code, and replacing a system contract's, is a
# pre-state only a filled test can hold.
@pytest.mark.pre_alloc_mutable
def test_vouch_reset_around_system_call(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    vouching: str,
    recovering: str,
) -> None:
    """
    Test that a vouch written in a system call or a transaction serves
    ecrecover within that call or transaction, and is gone in the next
    transaction or system call of the same block.
    """
    signer = pre.fund_eoa(code=VOUCH_CODE)
    signed = signed_input(signer)
    key = vouch_key(signed)

    # A system call carries the protocol's call data, so the system
    # contracts build the input in memory themselves.
    vouching_storage = Storage()
    vouching_code = (
        Op.SSTORE(
            vouching_storage.store_next(1, "vouch_call"),
            write_vouch(signer, key),
        )
        # The vouch serves the call or transaction that wrote it.
        + store_recovery(vouching_storage, signer, label="vouched")
    )
    recovering_storage = Storage()
    recovering_code = store_recovery(
        recovering_storage, SENTINEL, label="later"
    )

    system_contracts = {
        "beacon-roots": BEACON_ROOTS,
        "history-storage": HISTORY_STORAGE,
        "withdrawal-requests": WITHDRAWAL_REQUESTS,
    }
    txs = []
    post: dict[Address, Account] = {}
    for where, code, storage in (
        (vouching, vouching_code, vouching_storage),
        (recovering, recovering_code, recovering_storage),
    ):
        if where == "transaction":
            contract = pre.deploy_contract(LOAD_INPUT + code)
            txs.append(
                Transaction(to=contract, data=signed, sender=pre.fund_eoa())
            )
        else:
            # Returning nothing, the withdrawal contract reports no
            # requests.
            contract = system_contracts[where]
            pre[contract] = Account(
                code=Om.MSTORE(bytes(signed), 0) + code + Op.STOP,
                nonce=1,
            )
        post[contract] = Account(storage=storage)

    blockchain_test(pre=pre, blocks=[Block(txs=txs)], post=post)
