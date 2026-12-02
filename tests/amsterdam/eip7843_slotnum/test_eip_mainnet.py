"""
Mainnet marked execute checklist tests for
[EIP-7843: SLOTNUM](https://eips.ethereum.org/EIPS/eip-7843).
"""

import pytest
from execution_testing import (
    Account,
    Alloc,
    Environment,
    Fork,
    Op,
    StateTestFiller,
    Transaction,
)

from .spec import ref_spec_7843

REFERENCE_SPEC_GIT_PATH = ref_spec_7843.git_path
REFERENCE_SPEC_VERSION = ref_spec_7843.version

pytestmark = [pytest.mark.valid_at("EIP7843"), pytest.mark.mainnet]


def test_slotnum_mainnet(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Test that SLOTNUM pushes a nonzero slot number.

    Stores `ISZERO(ISZERO(SLOTNUM))` rather than the slot value itself,
    so the test remains valid when `execute`-ed against a live network,
    where the slot number is whatever the consensus layer transmits and
    cannot be controlled by the test, but is never zero.
    """
    code = Op.SSTORE(
        0,
        Op.ISZERO(Op.ISZERO(Op.SLOTNUM)),
        # gas accounting
        original_value=0xDEADBEEF,
    )
    contract = pre.deploy_contract(
        code=code,
        storage={"0x00": "0xdeadbeef"},
    )

    gas_limit = fork.transaction_intrinsic_cost_calculator()() + code.gas_cost(
        fork
    )

    tx = Transaction(
        to=contract,
        sender=pre.fund_eoa(),
        gas_limit=gas_limit,
    )
    post = {contract: Account(storage={"0x00": 1})}

    state_test(
        env=Environment(slot_number=1),
        pre=pre,
        tx=tx,
        post=post,
    )
