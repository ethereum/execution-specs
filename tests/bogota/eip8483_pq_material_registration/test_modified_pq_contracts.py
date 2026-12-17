"""
Tests of blocks whose registration predeploys have other code, for
[EIP-8483: Post-Quantum Material Registration](https://eips.ethereum.org/EIPS/eip-8483).
"""

import pytest
from execution_testing import (
    Account,
    Alloc,
    BalAccountExpectation,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    BuilderPQRegistrationRequest,
    Bytes,
    EIPChecklist,
    FeeSystemContractRequest,
    Header,
    Op,
    Requests,
    Transaction,
    TransactionReceipt,
    ValidatorPQRegistrationRequest,
    generate_system_contract_error_test,
    keccak256,
)

from .helpers import (
    PQ_REQUEST_CLASSES,
    PQRequestClass,
    RelayCall,
    deploy_relay,
    record_storage,
    registration_logs,
    verifier_calldata,
    with_both_registrations,
)
from .spec import Spec, ref_spec_8483

REFERENCE_SPEC_GIT_PATH = ref_spec_8483.git_path
REFERENCE_SPEC_VERSION = ref_spec_8483.version

pytestmark = [
    pytest.mark.valid_from("Bogota"),
    pytest.mark.pre_alloc_mutable,
]


@pytest.mark.with_all_system_contracts(
    selector=lambda system_contract: (
        system_contract
        in {cls.system_contract_address for cls in PQ_REQUEST_CLASSES}
    )
)
@EIPChecklist.SystemContract.Test.ContractSubstitution.RaisesException()
@EIPChecklist.SystemContract.Test.ContractSubstitution.GasLimitSuccess()
@EIPChecklist.SystemContract.Test.ContractSubstitution.GasLimitFailure()
@EIPChecklist.SystemContract.Test.ExcessiveGas.SystemCall()
@generate_system_contract_error_test()  # type: ignore[arg-type]
@pytest.mark.eels_base_coverage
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


@with_both_registrations
def test_missing_leanxmss_verifier(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
) -> None:
    """
    Without code at the standalone verifier address, empty-block system calls
    and the fee getter still succeed without touching the verifier, while a
    registration reverts with empty return data and records the verifier in
    the block access list.
    """
    del pre[Spec.LEANXMSS_VERIFIER]
    predeploy = request_class.system_contract_address
    fee = request_class.fixed_fee
    request = request_class.from_index(1).copy(fee=fee)

    fee_relay, fee_made = deploy_relay(
        pre, predeploy, RelayCall(b"", 0, success=True, fee=fee)
    )
    reg_relay, reg_made = deploy_relay(
        pre, predeploy, RelayCall(request.calldata, fee, success=False)
    )
    sender = pre.fund_eoa()

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=sender,
                        to=fee_relay,
                        data=fee_made.calldata,
                        expected_receipt=TransactionReceipt(logs=[]),
                    )
                ],
                header_verify=Header(requests_hash=Requests()),
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={Spec.LEANXMSS_VERIFIER: None}
                ),
            ),
            Block(
                txs=[
                    Transaction(
                        sender=sender,
                        to=reg_relay,
                        data=reg_made.calldata,
                        expected_receipt=TransactionReceipt(logs=[]),
                    )
                ],
                header_verify=Header(requests_hash=Requests()),
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        predeploy: BalAccountExpectation(
                            balance_changes=[],
                            storage_changes=[],
                        ),
                        Spec.LEANXMSS_VERIFIER: BalAccountExpectation.empty(),
                    }
                ),
            ),
        ],
        post={
            fee_relay: Account(storage=fee_made.storage, balance=0),
            reg_relay: Account(
                storage=reg_made.storage, balance=reg_made.kept
            ),
            predeploy: Account(balance=0, storage={}),
            Spec.LEANXMSS_VERIFIER: Account.NONEXISTENT,
        },
    )


@with_both_registrations
@pytest.mark.parametrize(
    "case",
    [
        "canonical_abi_control",
        "return_size_33_starting_with_one",
        "revert_with_word_one",
        "return_word_two",
        "state_write_under_staticcall",
    ],
)
def test_substituted_leanxmss_verifier(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
    case: str,
) -> None:
    """
    Isolate each STATICCALL check against the standalone leanXMSS verifier:
    canonical 2,596-byte ABI delegation succeeds even on a mutated proof,
    while wrong return length, revert carrying word 1, non-canonical return
    word 2, and state writes under STATICCALL all revert cleanly.
    """
    predeploy = request_class.system_contract_address
    fee = request_class.fixed_fee
    request = request_class.from_index(1).copy(fee=fee)

    call_gas: int | None = None
    if case == "canonical_abi_control":
        # Mutate the proof so the real verifier would reject it, proving the
        # queue delegates to Spec.LEANXMSS_VERIFIER with the exact ABI payload.
        assert request.signature is not None
        sig_bytes = bytearray(bytes(request.signature))
        sig_bytes[-1] ^= 1
        request = request.copy(signature=bytes(sig_bytes))
        expected_cd = verifier_calldata(request)
        expected_hash = int.from_bytes(keccak256(expected_cd), "big")
        verifier_code = (
            Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
            + Op.MSTORE(
                0,
                Op.AND(
                    Op.EQ(Op.CALLDATASIZE, len(expected_cd)),
                    Op.EQ(Op.SHA3(0, Op.CALLDATASIZE), expected_hash),
                ),
            )
            + Op.RETURN(0, 32)
        )
        accepted = True
    elif case == "return_size_33_starting_with_one":
        # Isolates returndatasize == 32: call succeeds and first word is 1.
        verifier_code = Op.MSTORE(0, 1) + Op.RETURN(0, 33)
        accepted = False
    elif case == "revert_with_word_one":
        # Isolates call success: returndatasize == 32 and word is 1.
        verifier_code = Op.MSTORE(0, 1) + Op.REVERT(0, 32)
        accepted = False
    elif case == "return_word_two":
        # Isolates strict boolean == 1: call succeeds and returndatasize == 32.
        verifier_code = Op.MSTORE(0, 2) + Op.RETURN(0, 32)
        accepted = False
    elif case == "state_write_under_staticcall":
        # Isolates STATICCALL: SSTORE traps before the verifier can return 1.
        # Bound the subcall gas above a successful enqueue so the trap leaves
        # predictable headroom for the relay's witness writes.
        verifier_code = Op.SSTORE(0, 1) + Op.MSTORE(0, 1) + Op.RETURN(0, 32)
        accepted = False
        call_gas = 1_000_000
    else:
        raise ValueError(f"unknown case {case}")

    pre[Spec.LEANXMSS_VERIFIER] = Account(code=verifier_code, nonce=1)
    relay_addr, made = deploy_relay(
        pre,
        predeploy,
        RelayCall(request.calldata, fee, success=accepted, gas=call_gas),
    )
    if accepted:
        record = request.with_source_address(relay_addr)
        expected_logs = registration_logs(predeploy, record)
        expected_requests = Requests(record)
        predeploy_post = Account(
            balance=fee, storage=record_storage(record, 0)
        )
    else:
        expected_logs = []
        expected_requests = Requests()
        predeploy_post = Account(balance=0, storage={})

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=pre.fund_eoa(),
                        to=relay_addr,
                        data=made.calldata,
                        expected_receipt=TransactionReceipt(
                            logs=expected_logs
                        ),
                    )
                ],
                header_verify=Header(requests_hash=expected_requests),
            )
        ],
        post={
            relay_addr: Account(storage=made.storage, balance=made.kept),
            predeploy: predeploy_post,
            Spec.LEANXMSS_VERIFIER: Account(
                code=verifier_code, nonce=1, storage={}
            ),
        },
    )


@pytest.mark.parametrize("verifier_state", ["missing", "reverting"])
def test_validator_consolidation_skips_verifier(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    verifier_state: str,
) -> None:
    """
    A 128-byte validator consolidation never invokes the standalone leanXMSS
    verifier: it succeeds and records no verifier access even when the
    verifier account has no code or reverts unconditionally.
    """
    if verifier_state == "missing":
        del pre[Spec.LEANXMSS_VERIFIER]
        verifier_post: Account | None = Account.NONEXISTENT
    elif verifier_state == "reverting":
        reverting_code = Op.REVERT(0, 0)
        pre[Spec.LEANXMSS_VERIFIER] = Account(code=reverting_code, nonce=1)
        verifier_post = Account(code=reverting_code, nonce=1, storage={})
    else:
        raise ValueError(f"unknown verifier state {verifier_state}")

    request_class = ValidatorPQRegistrationRequest
    predeploy = request_class.system_contract_address
    fee = request_class.fixed_fee
    consolidation = request_class.consolidation_from_index(0).copy(fee=fee)
    relay_addr, made = deploy_relay(
        pre, predeploy, RelayCall(consolidation.calldata, fee, success=True)
    )
    record = consolidation.with_source_address(relay_addr)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=pre.fund_eoa(),
                        to=relay_addr,
                        data=made.calldata,
                        expected_receipt=TransactionReceipt(
                            logs=registration_logs(predeploy, record)
                        ),
                    )
                ],
                header_verify=Header(requests_hash=Requests(record)),
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={Spec.LEANXMSS_VERIFIER: None}
                ),
            )
        ],
        post={
            relay_addr: Account(storage=made.storage, balance=0),
            predeploy: Account(balance=fee, storage=record_storage(record, 0)),
            Spec.LEANXMSS_VERIFIER: verifier_post,
        },
    )


@pytest.mark.parametrize(
    "request_class,prefix_case",
    [
        pytest.param(
            ValidatorPQRegistrationRequest,
            "zero_prefix",
            id="validator-zero_prefix_rejected",
        ),
        pytest.param(
            ValidatorPQRegistrationRequest,
            "first_byte_nonzero",
            id="validator-first_byte_nonzero_accepted",
        ),
        pytest.param(
            ValidatorPQRegistrationRequest,
            "last_byte_nonzero",
            id="validator-last_byte_nonzero_accepted",
        ),
        pytest.param(
            BuilderPQRegistrationRequest,
            "zero_prefix",
            id="builder-zero_prefix_accepted",
        ),
    ],
)
def test_zero_prefix_handling_with_accepting_verifier(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
    prefix_case: str,
) -> None:
    """
    With a substituted verifier that accepts canonical ABI payloads, a
    validator registration rejects an all-zero 32-byte `pq_data` prefix
    before calling the verifier while accepting a single non-zero bit at
    either end of that prefix; a builder registration has no prefix check and
    forwards an all-zero prefix to the verifier and succeeds.
    """
    predeploy = request_class.system_contract_address
    fee = request_class.fixed_fee
    base = request_class.from_index(1).copy(fee=fee)
    pq_bytes = bytearray(bytes(base.pq_data))
    pq_bytes[:32] = bytes(32)

    if prefix_case == "zero_prefix":
        accepted = request_class is BuilderPQRegistrationRequest
    elif prefix_case == "first_byte_nonzero":
        pq_bytes[0] = 0x80
        accepted = True
    elif prefix_case == "last_byte_nonzero":
        pq_bytes[31] = 0x01
        accepted = True
    else:
        raise ValueError(f"unknown prefix case {prefix_case}")

    request = base.copy(pq_data=bytes(pq_bytes), valid=accepted)
    expected_cd = verifier_calldata(request)
    expected_hash = int.from_bytes(keccak256(expected_cd), "big")
    verifier_code = (
        Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.MSTORE(
            0,
            Op.AND(
                Op.EQ(Op.CALLDATASIZE, len(expected_cd)),
                Op.EQ(Op.SHA3(0, Op.CALLDATASIZE), expected_hash),
            ),
        )
        + Op.RETURN(0, 32)
    )
    pre[Spec.LEANXMSS_VERIFIER] = Account(code=verifier_code, nonce=1)

    relay_addr, made = deploy_relay(
        pre, predeploy, RelayCall(request.calldata, fee, success=accepted)
    )
    if accepted:
        record = request.with_source_address(relay_addr)
        expected_logs = registration_logs(predeploy, record)
        expected_requests = Requests(record)
        predeploy_post = Account(
            balance=fee, storage=record_storage(record, 0)
        )
        verifier_bal: BalAccountExpectation | None = (
            BalAccountExpectation.empty()
        )
    else:
        expected_logs = []
        expected_requests = Requests()
        predeploy_post = Account(balance=0, storage={})
        verifier_bal = None

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=pre.fund_eoa(),
                        to=relay_addr,
                        data=made.calldata,
                        expected_receipt=TransactionReceipt(
                            logs=expected_logs
                        ),
                    )
                ],
                header_verify=Header(requests_hash=expected_requests),
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={Spec.LEANXMSS_VERIFIER: verifier_bal}
                ),
            )
        ],
        post={
            relay_addr: Account(storage=made.storage, balance=made.kept),
            predeploy: predeploy_post,
            Spec.LEANXMSS_VERIFIER: Account(
                code=verifier_code, nonce=1, storage={}
            ),
        },
    )
