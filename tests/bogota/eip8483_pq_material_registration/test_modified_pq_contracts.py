"""
Tests of blocks whose registration predeploys have other code, for
[EIP-8483: Post-Quantum Material Registration](https://eips.ethereum.org/EIPS/eip-8483).
"""

import pytest
from execution_testing import (
    Account,
    Alloc,
    Block,
    BlockchainTestFiller,
    BuilderPQRegistrationRequest,
    Bytes,
    EIPChecklist,
    FeeSystemContractRequest,
    Header,
    Op,
    Requests,
    ValidatorPQRegistrationRequest,
    generate_system_contract_error_test,
)

from .helpers import with_both_registrations
from .spec import ref_spec_8483

REFERENCE_SPEC_GIT_PATH = ref_spec_8483.git_path
REFERENCE_SPEC_VERSION = ref_spec_8483.version

pytestmark = [
    pytest.mark.valid_from("Bogota"),
    pytest.mark.pre_alloc_mutable,
]


@pytest.mark.parametrize(
    "system_contract",
    [
        pytest.param(
            ValidatorPQRegistrationRequest.system_contract_address,
            id="validator",
        ),
        pytest.param(
            BuilderPQRegistrationRequest.system_contract_address,
            id="builder",
        ),
    ],
)
@EIPChecklist.SystemContract.Test.ContractSubstitution.RaisesException()
@EIPChecklist.SystemContract.Test.ContractSubstitution.GasLimitSuccess()
@EIPChecklist.SystemContract.Test.ContractSubstitution.GasLimitFailure()
@EIPChecklist.SystemContract.Test.ExcessiveGas.SystemCall()
@generate_system_contract_error_test()  # type: ignore[arg-type]
def test_system_contract_errors() -> None:
    """
    A registration predeploy that runs out of gas, reverts or throws in the
    system call makes the block invalid, and one that uses up to the system
    call's gas limit doesn't.

    See `generate_system_contract_error_test` for the generated cases.
    """
    pass


@with_both_registrations
@EIPChecklist.SystemContract.Test.ContractSubstitution.ReturnLengths()
def test_more_records_than_max_per_block(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: type[FeeSystemContractRequest],
) -> None:
    """
    The block's requests are what the system call returns, even when a
    replaced predeploy returns more records than its per-block maximum.
    """
    record_size = len(bytes(request_class.from_index(0)))
    total_size = (request_class.max_per_block + 1) * record_size
    # Mark the first and last 32-byte words so the requests hash pins the
    # full buffer past `max_per_block` without embedding a huge code blob.
    payload = bytearray(total_size)
    payload[:32] = (1).to_bytes(32, "big")
    payload[-32:] = (2).to_bytes(32, "big")
    pre[request_class.system_contract_address] = Account(
        code=(
            Op.MSTORE(0, 1)
            + Op.MSTORE(total_size - 32, 2)
            + Op.RETURN(0, total_size)
        ),
        nonce=1,
    )
    expected = Requests(
        requests_lists=[Bytes(bytes([request_class.type]) + bytes(payload))]
    )

    blockchain_test(
        pre=pre,
        blocks=[Block(header_verify=Header(requests_hash=expected))],
        post={},
    )


def test_system_call_order(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    The validator PQ registration predeploy is called before the builder PQ
    registration predeploy at the end of the block.
    """
    counter = pre.deploy_contract(
        Op.MSTORE(0, Op.ADD(Op.SLOAD(0), 1))
        + Op.SSTORE(0, Op.MLOAD(0))
        + Op.RETURN(0, 32)
    )
    caller_code = Op.POP(Op.CALL(Op.GAS, counter, 0, 0, 0, 0, 32)) + Op.RETURN(
        0, 32
    )
    for request_class in (
        ValidatorPQRegistrationRequest,
        BuilderPQRegistrationRequest,
    ):
        pre[request_class.system_contract_address] = Account(
            code=caller_code, nonce=1
        )
    expected = Requests(
        requests_lists=[
            Bytes(
                bytes([ValidatorPQRegistrationRequest.type])
                + (1).to_bytes(32, "big")
            ),
            Bytes(
                bytes([BuilderPQRegistrationRequest.type])
                + (2).to_bytes(32, "big")
            ),
        ]
    )

    blockchain_test(
        pre=pre,
        blocks=[Block(header_verify=Header(requests_hash=expected))],
        post={counter: Account(storage={0: 2})},
    )
