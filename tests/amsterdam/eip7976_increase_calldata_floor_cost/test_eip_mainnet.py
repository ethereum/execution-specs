"""
Crafted tests for mainnet of [EIP-7976: Increase calldata floor cost](https://eips.ethereum.org/EIPS/eip-7976).
"""

from typing import List

import pytest
from execution_testing import (
    AccessList,
    Account,
    Address,
    Alloc,
    AuthorizationTuple,
    Fork,
    Hash,
    StateTestFiller,
    Transaction,
    add_kzg_version,
)

from ...osaka.eip7594_peerdas.spec import Spec as EIP_7594_Spec
from ...prague.eip7702_set_code_tx.spec import Spec as Spec7702
from .helpers import DataTestType
from .spec import ref_spec_7976

REFERENCE_SPEC_GIT_PATH = ref_spec_7976.git_path
REFERENCE_SPEC_VERSION = ref_spec_7976.version

pytestmark = [pytest.mark.valid_at("EIP7976"), pytest.mark.mainnet]


@pytest.fixture
def intrinsic_gas_data_floor_minimum_delta(
    fork: Fork,
    authorization_list: List[AuthorizationTuple] | None,
) -> int:
    """
    Raise the calldata floor above the authorizations' top-frame charges.

    Applying an authorization costs execution and state gas at the top
    frame, outside the intrinsic cost. The gas limit equals the floor, so
    the floor must also cover these charges, or the transaction runs out
    of gas before the authorization is applied.
    """
    if authorization_list is None:
        return 0
    return fork.transaction_top_frame_gas_calculator()(
        authorizations=authorization_list
    )


@pytest.mark.parametrize(
    "ty,protected,access_list,blob_versioned_hashes,authorization_list",
    [
        pytest.param(0, True, None, None, None, id="type_0_protected"),
        pytest.param(
            1,
            True,
            [AccessList(address=Address(1), storage_keys=[Hash(0)])],
            None,
            None,
            id="type_1",
        ),
        pytest.param(
            2,
            True,
            [AccessList(address=Address(1), storage_keys=[Hash(0)])],
            None,
            None,
            id="type_2",
        ),
        pytest.param(
            3,
            True,
            [AccessList(address=Address(1), storage_keys=[Hash(0)])],
            add_kzg_version(
                [Hash(x) for x in range(1)],
                EIP_7594_Spec.BLOB_COMMITMENT_VERSION_KZG,
            ),
            None,
            id="type_3",
            marks=pytest.mark.execute(
                pytest.mark.skip(reason="Blob txs not supported by execute")
            ),
        ),
        pytest.param(
            4,
            True,
            [AccessList(address=Address(1), storage_keys=[Hash(0)])],
            None,
            [Address(1)],
            id="type_4",
        ),
    ],
    indirect=["authorization_list"],
)
@pytest.mark.parametrize(
    "tx_gas_delta",
    [
        pytest.param(0, id=""),
    ],
)
@pytest.mark.parametrize(
    "to",
    [
        pytest.param("eoa", id=""),
    ],
    indirect=True,
)
@pytest.mark.parametrize(
    "data_test_type",
    [
        pytest.param(
            DataTestType.FLOOR_GAS_COST_GREATER_THAN_INTRINSIC_GAS,
            id="",
        ),
    ],
)
def test_eip_7976(
    state_test: StateTestFiller,
    pre: Alloc,
    tx: Transaction,
    authorization_list: List[AuthorizationTuple] | None,
) -> None:
    """
    Test transaction validity for transactions without access lists
    and contract creation.
    """
    # A transaction that runs out of gas at the top frame leaves its
    # authorities untouched, so check each delegation was applied.
    post = {
        auth.signer: Account(
            nonce=1,
            code=Spec7702.delegation_designation(auth.address),
        )
        for auth in authorization_list or []
    }
    state_test(
        pre=pre,
        post=post,
        tx=tx,
    )
