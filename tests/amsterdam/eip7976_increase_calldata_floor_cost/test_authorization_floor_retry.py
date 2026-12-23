"""Test authorization rollback and retry at the EIP-7976 calldata floor."""

import pytest
from execution_testing import (
    AccessList,
    Account,
    Alloc,
    AuthorizationTuple,
    BalAccountExpectation,
    BalCodeChange,
    BalNonceChange,
    BalStorageChange,
    BalStorageSlot,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    Bytecode,
    EIPChecklist,
    Fork,
    Hash,
    Op,
    Transaction,
    TransactionLog,
    TransactionReceipt,
)

from ...prague.eip7702_set_code_tx.spec import Spec as Spec7702
from .helpers import find_floor_cost_threshold
from .spec import ref_spec_7976

REFERENCE_SPEC_GIT_PATH = ref_spec_7976.git_path
REFERENCE_SPEC_VERSION = ref_spec_7976.version

pytestmark = pytest.mark.valid_from("EIP7976")


@pytest.mark.parametrize(
    "fresh_first", [False, True], ids=["funded_first", "fresh_first"]
)
@pytest.mark.parametrize(
    "short_suffix,exact_suffix",
    [
        pytest.param(b"", b"\x01", id="append_nonzero"),
        # At the same length, only the standard cost changes.
        pytest.param(
            b"\x00" * 3 + b"\x01", b"\x00" * 4, id="replace_with_zero"
        ),
    ],
)
@pytest.mark.parametrize(
    "recipient_code,retry_status,floor_binds",
    [
        pytest.param(Op.STOP, 1, False, id="stop"),
        pytest.param(Op.JUMPDEST, 0, False, id="execution_oog"),
        pytest.param(Op.STOP, 1, True, id="stop_floor"),
    ],
)
@EIPChecklist.GasCostChanges.Test.GasUpdatesMeasurement()
def test_authorization_floor_retry(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    fresh_first: bool,
    short_suffix: bytes,
    exact_suffix: bytes,
    recipient_code: Bytecode,
    retry_status: int,
    floor_binds: bool,
) -> None:
    """
    Retry both authorizations after the second runs out of gas.

    Preparation must roll back even the first authority's nonce so
    that the same signatures still work in the next block. Once applied,
    both delegations survive even if the recipient runs out of gas.
    """
    sender = pre.fund_eoa()
    to = pre.deploy_contract(recipient_code)
    target = pre.deploy_contract(Op.SSTORE(0, Op.ADDRESS) + Op.LOG0(0, 0))
    funded = pre.fund_eoa(amount=1)
    fresh = pre.fund_eoa(amount=0)
    authorities = (funded, fresh)
    auths = [
        AuthorizationTuple(
            signer=authority,
            address=target,
            nonce=0,
            creates_account=authority == fresh,
        )
        for authority in authorities
    ]
    if fresh_first:
        auths.reverse()

    # One address and one key let both suffixes reach exact equality.
    access_list = [AccessList(address=to, storage_keys=[Hash(0)])]
    intrinsic = fork.transaction_intrinsic_cost_calculator()
    floor_cost = fork.transaction_data_floor_cost_calculator()
    top_frame = fork.transaction_top_frame_gas_calculator()

    def floor(data: bytes) -> int:
        return floor_cost(data=data, access_list=access_list)

    def budget(data: bytes) -> int:
        """Return gas left for authorizations at the calldata floor."""
        return floor(data) - intrinsic(
            calldata=data,
            access_list=access_list,
            authorization_list_or_count=auths,
            return_cost_deducted_prior_execution=True,
        )

    first_cost = top_frame(authorizations=auths[:1])
    total_cost = top_frame(authorizations=auths)
    size = find_floor_cost_threshold(
        lambda n: budget(b"\x01" * n + exact_suffix), lambda _: total_cost
    )
    prefix = b"\x01" * size
    short, exact = prefix + short_suffix, prefix + exact_suffix
    # At equality STOP succeeds and JUMPDEST falls one gas short.
    assert budget(exact) == total_cost
    assert recipient_code.gas_cost(fork) == (0 if retry_status else 1)

    retry_data = exact
    extra_gas = 0
    if floor_binds:
        # Zero another byte to lower the standard cost at the same floor.
        # Give both attempts one gas above it. Only the failure burns it.
        retry_data = b"\x00" + exact[1:]
        assert floor(retry_data) == floor(exact)
        assert budget(retry_data) > total_cost
        extra_gas = 1
    assert first_cost <= budget(short) + extra_gas < total_cost

    def authorization_tx(data: bytes, *, applied: bool) -> Transaction:
        """Use the same signed authorizations for both attempts."""
        gas_limit = floor(data) + extra_gas
        return Transaction(
            sender=sender,
            to=to,
            data=data,
            authorization_list=auths,
            access_list=access_list,
            gas_limit=gas_limit,
            expected_receipt=TransactionReceipt(
                status=retry_status if applied else 0,
                gas_used=floor(data) if applied else gas_limit,
                logs=[],
            ),
        )

    def probes(*, applied: bool) -> list[Transaction]:
        """Call both authorities in a fixed order to check delegation."""
        txs = []
        for authority in authorities:
            log = TransactionLog(address=authority, topics=[], data=b"")
            txs.append(
                Transaction(
                    sender=pre.fund_eoa(),
                    to=authority,
                    expected_receipt=TransactionReceipt(
                        status=1, logs=[log] if applied else []
                    ),
                )
            )
        return txs

    empty = BalAccountExpectation.empty()
    # Only the failed attempt may contribute authority reads to this BAL.
    failed = Block(
        txs=[authorization_tx(short, applied=False)],
        expected_post_state={
            sender: Account(nonce=1),
            funded: Account(nonce=0, balance=1, code=b"", storage={}),
            fresh: Account.NONEXISTENT,
        },
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                to: None,
                target: None,
                funded: empty,
                fresh: empty,
            }
        ),
    )
    before_retry = probes(applied=False)
    retry_index = len(before_retry) + 1
    code = Spec7702.delegation_designation(target)
    changes = {to: empty, target: empty}
    post = {sender: Account(nonce=2), target: Account(storage={})}
    for index, authority in enumerate(authorities, start=retry_index + 1):
        post[authority] = Account(
            nonce=1,
            code=code,
            balance=1 if authority == funded else 0,
            storage={0: authority},
        )
        changes[authority] = BalAccountExpectation(
            nonce_changes=[
                BalNonceChange(block_access_index=retry_index, post_nonce=1)
            ],
            code_changes=[
                BalCodeChange(block_access_index=retry_index, new_code=code)
            ],
            storage_changes=[
                BalStorageSlot(
                    slot=0,
                    slot_changes=[
                        BalStorageChange(
                            block_access_index=index,
                            post_value=authority,
                        )
                    ],
                )
            ],
        )
    retry = Block(
        txs=[
            *before_retry,
            authorization_tx(retry_data, applied=True),
            *probes(applied=True),
        ],
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations=changes
        ),
    )
    blockchain_test(pre=pre, blocks=[failed, retry], post=post)
