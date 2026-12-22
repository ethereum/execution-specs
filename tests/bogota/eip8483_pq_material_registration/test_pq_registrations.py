"""
Registration tests for
[EIP-8483: Post-Quantum Material Registration](https://eips.ethereum.org/EIPS/eip-8483).
"""

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    BalAccountExpectation,
    BalStorageSlot,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    BuilderPQRegistrationRequest,
    EIPChecklist,
    Environment,
    FeeSystemContractRequest,
    Fork,
    Header,
    Op,
    ParameterSet,
    Requests,
    SystemContractInteractionBase,
    SystemContractInteractionContract,
    SystemContractInteractionTransaction,
    Transaction,
    TransactionException,
    TransactionReceipt,
    ValidatorPQRegistrationRequest,
)

from .helpers import (
    PQ_REQUEST_CLASSES,
    PQRequestClass,
    RelayCall,
    deploy_relay,
    queue_storage,
    record_storage,
    registration_logs,
    relay,
    seeded_records,
    with_both_registrations,
)
from .spec import Spec, ref_spec_8483

REFERENCE_SPEC_GIT_PATH = ref_spec_8483.git_path
REFERENCE_SPEC_VERSION = ref_spec_8483.version

pytestmark = [
    pytest.mark.valid_from("Bogota"),
    # The cases assume the predeploys at their genesis state: no balance,
    # an empty queue and the inhibitor cleared.
    pytest.mark.execute(
        pytest.mark.skip(reason="Assumes the predeploys' genesis state")
    ),
]

# A bound on the regular gas of a registration (intrinsic plus leanXMSS
# verification), with headroom for verifier updates while staying below the
# state gas of one record.
REGISTRATION_GAS_BOUND = 300_000


def from_eoa(
    request_class: type[FeeSystemContractRequest], *indices: int
) -> SystemContractInteractionBase:
    """Return one transaction per request, all from one EOA."""
    return SystemContractInteractionTransaction(
        requests=[request_class.from_index(i) for i in indices]
    )


def from_contract(
    request_class: type[FeeSystemContractRequest], *indices: int
) -> SystemContractInteractionBase:
    """Return one transaction that makes every request from a relay."""
    return SystemContractInteractionContract(
        requests=[request_class.from_index(i) for i in indices]
    )


def registration_scenarios() -> list[ParameterSet]:
    """
    Return the queueing scenarios for both request classes, each a list of
    blocks of interactions.
    """
    scenarios: list[ParameterSet] = []
    for cls, name in (
        (ValidatorPQRegistrationRequest, "validator"),
        (BuilderPQRegistrationRequest, "builder"),
    ):
        cases = {
            "multiple_from_same_eoa": [[from_eoa(cls, 0, 1, 2)]],
            "multiple_from_different_eoas": [
                [from_eoa(cls, 0), from_eoa(cls, 1)]
            ],
            "multiple_from_contract": [[from_contract(cls, 0, 1, 2)]],
            "from_nested_calls": [
                [
                    SystemContractInteractionContract(
                        requests=[cls.from_index(0), cls.from_index(1)],
                        call_depth=8,
                    )
                ]
            ],
            "eoas_and_contract_interleaved": [
                [from_eoa(cls, 0), from_contract(cls, 1, 2), from_eoa(cls, 3)]
            ],
            "multiple_blocks": [
                [from_eoa(cls, 0)],
                [],
                [from_contract(cls, 1, 2)],
            ],
        }
        call_contexts = EIPChecklist.SystemContract.Test.CallContexts
        marks = {
            "multiple_from_same_eoa": call_contexts.TxEntry(),
            "multiple_from_contract": call_contexts.Normal(),
        }
        scenarios += [
            pytest.param(
                cls,
                interactions,
                id=f"{name}-{case}",
                marks=marks.get(case, ()),
            )
            for case, interactions in cases.items()
        ]
    return scenarios


@pytest.mark.parametrize(
    "request_class,system_contract_interactions_per_block",
    registration_scenarios(),
)
@EIPChecklist.SystemContract.Test.Inputs.Valid()
@EIPChecklist.SystemContract.Test.InputLengths.Static.Correct()
@EIPChecklist.SystemContract.Test.ValueTransfer.Fee.Exact()
def test_registrations(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    blocks: list[Block],
    included_requests: list[list[FeeSystemContractRequest]],
    request_class: PQRequestClass,
) -> None:
    """
    The system call returns the queued registrations in queue order, with
    `source_address` set to each caller, and the predeploy keeps exactly
    their fees. `test_backlog_drains_first` covers the per-block maximum.
    """
    accepted_value = sum(
        request.value for block in included_requests for request in block
    )
    # Verify the first three proof vectors span leaf 0, the big-endian
    # interior leaf 0xa5c37e19, and the maximum leaf (2**32 - 1), so
    # registrations exercise any-leaf proofs and pin big-endian decoding.
    first_leaves = []
    for i in range(3):
        sig = request_class.from_index(i).signature
        assert sig is not None
        first_leaves.append(int.from_bytes(bytes(sig)[:4], "big"))
    assert first_leaves == [0, 0xA5C37E19, 2**32 - 1]
    blockchain_test(
        pre=pre,
        blocks=blocks,
        post={
            request_class.system_contract_address: Account(
                balance=accepted_value
            )
        },
    )


@with_both_registrations
@pytest.mark.parametrize(
    "case",
    [
        "bls_key_of_another_request",
        "xmss_key_of_another_request",
        "proof_of_another_request",
        "bit_in_bls_key",
        "bit_in_key_parameter",
        "bit_in_key_root",
        "swapped_key_halves",
        "bit_in_proof_leaf",
        "little_endian_leaf_index",
        "bit_in_proof_randomizer",
        "bit_in_first_chain_value",
        "bit_in_first_sibling",
        "bit_in_last_proof_byte",
        pytest.param(
            "request_of_other_contract",
            marks=EIPChecklist.SystemContract.Test.Inputs.Invalid.Checks(),
        ),
        "proof_of_other_role",
    ],
)
@EIPChecklist.SystemContract.Test.Inputs.Invalid(exact=True)
@EIPChecklist.SystemContract.Test.Inputs.Invalid.Crypto()
@EIPChecklist.SystemContract.Test.Inputs.Invalid.Corrupted()
def test_invalid_request_rejected(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
    case: str,
) -> None:
    """
    A registration that one check of the predeploy rejects reverts with no
    data and leaves no storage, log or fee behind; the same relay's valid
    registration is then stored as the queue's first item.
    """
    predeploy = request_class.system_contract_address
    fee = request_class.get_fee(0)
    accepted = request_class.from_index(0).copy(fee=fee)
    data = accepted.calldata
    other = request_class.from_index(1).calldata
    # BLS key, then leanXMSS key (a 20-byte parameter and a 20-byte root),
    # then for validators the 40 unsigned bytes and 2-byte sweep threshold,
    # then the 2,264-byte signature.
    key_parameter, key_root = 48, 48 + 20
    assert accepted.signature is not None
    proof = len(data) - len(accepted.signature)

    def flip(index: int) -> bytes:
        return data[:index] + bytes([data[index] ^ 1]) + data[index + 1 :]

    if case == "bls_key_of_another_request":
        rejected = other[:48] + data[48:]
    elif case == "xmss_key_of_another_request":
        rejected = data[:48] + other[48:88] + data[88:]
    elif case == "proof_of_another_request":
        rejected = data[:proof] + other[proof:]
    elif case == "bit_in_bls_key":
        rejected = flip(0)
    elif case == "bit_in_key_parameter":
        rejected = flip(key_parameter)
    elif case == "bit_in_key_root":
        rejected = flip(key_root)
    elif case == "swapped_key_halves":
        # Swap the 20-byte parameter and 20-byte root halves (P || root ->
        # root || P), pinning public key byte order.
        rejected = (
            data[:key_parameter]
            + data[key_root : key_root + 20]
            + data[key_parameter:key_root]
            + data[key_root + 20 :]
        )
    elif case == "bit_in_proof_leaf":
        # The 4-byte big-endian leaf index comes first in the signature;
        # flipping a bit changes the digest and Merkle path so verification
        # fails.
        rejected = flip(proof)
    elif case == "little_endian_leaf_index":
        # Reverse the 4-byte big-endian leaf index of request 1 (leaf
        # 0xa5c37e19 has four distinct bytes, pinning big-endian decoding).
        rejected = (
            other[:proof] + other[proof : proof + 4][::-1] + other[proof + 4 :]
        )
        assert rejected != other
    elif case == "bit_in_proof_randomizer":
        rejected = flip(proof + 4)
    elif case == "bit_in_first_chain_value":
        rejected = flip(proof + 24)
    elif case == "bit_in_first_sibling":
        rejected = flip(proof + 1624)
    elif case == "bit_in_last_proof_byte":
        # The verifier runs in full and only then misses the root.
        rejected = flip(len(data) - 1)
    elif case == "request_of_other_contract":
        (other_class,) = (
            cls for cls in PQ_REQUEST_CLASSES if cls is not request_class
        )
        rejected = other_class.from_index(0).calldata
    elif case == "proof_of_other_role":
        # A valid proof of the other role in this role's layout: only its
        # domain separator is wrong.
        (other_class,) = (
            cls for cls in PQ_REQUEST_CLASSES if cls is not request_class
        )
        other_role = other_class.from_index(0)
        assert other_role.signature is not None
        rejected = (
            other_role.calldata[:88]
            + data[88:proof]
            + bytes(other_role.signature)
        )
        assert len(rejected) == len(data)
    else:
        raise ValueError(f"unknown case {case}")
    assert rejected != data
    address, made = deploy_relay(
        pre,
        predeploy,
        RelayCall(rejected, fee, success=False),
        RelayCall(accepted.calldata, fee, success=True),
    )
    record = accepted.with_source_address(address)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=pre.fund_eoa(),
                        to=address,
                        data=made.calldata,
                        expected_receipt=TransactionReceipt(
                            logs=registration_logs(predeploy, record)
                        ),
                    )
                ],
                header_verify=Header(requests_hash=Requests(record)),
            )
        ],
        post={
            address: Account(storage=made.storage, balance=made.kept),
            predeploy: Account(balance=fee, storage=record_storage(record, 0)),
        },
    )


TOO_SHORT = EIPChecklist.SystemContract.Test.InputLengths.Static.TooShort()
TOO_LONG = EIPChecklist.SystemContract.Test.InputLengths.Static.TooLong()


@with_both_registrations
@pytest.mark.parametrize(
    "case",
    [
        *(
            pytest.param(case, marks=TOO_SHORT)
            for case in (
                "one_byte",
                "two_bytes",
                "31_bytes",
                "32_bytes",
                "33_bytes",
                "64_bytes",
                "input_without_proof",
                "proof_without_input",
                "32_bytes_short",
                "one_byte_short",
            )
        ),
        *(
            pytest.param(case, marks=TOO_LONG)
            for case in (
                "one_byte_long",
                "32_bytes_long",
                "64_bytes_long",
                "256_bytes_long",
                "65536_bytes_long",
                "selector_prefix",
                "two_requests",
            )
        ),
    ],
)
def test_wrong_size_rejected(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
    case: str,
) -> None:
    """
    A call whose calldata is neither empty nor an accepted request reverts
    with no data, with or without the fee attached, and leaves no storage,
    log or fee behind; the same relay's valid registration is then queued.
    """
    predeploy = request_class.system_contract_address
    fee = request_class.get_fee(0)
    accepted = request_class.from_index(0).copy(fee=fee)
    data = accepted.calldata
    assert accepted.signature is not None
    proof = len(data) - len(accepted.signature)
    if case == "one_byte":
        rejected = data[:1]
    elif case == "two_bytes":
        rejected = data[:2]
    elif case == "31_bytes":
        rejected = data[:31]
    elif case == "32_bytes":
        rejected = data[:32]
    elif case == "33_bytes":
        rejected = data[:33]
    elif case == "64_bytes":
        rejected = data[:64]
    elif case == "input_without_proof":
        rejected = data[:proof]
    elif case == "proof_without_input":
        rejected = data[proof:]
    elif case == "32_bytes_short":
        rejected = data[:-32]
    elif case == "one_byte_short":
        rejected = data[:-1]
    elif case == "one_byte_long":
        rejected = data + bytes(1)
    elif case == "32_bytes_long":
        rejected = data + bytes(32)
    elif case == "64_bytes_long":
        rejected = data + bytes(64)
    elif case == "256_bytes_long":
        # Equal to the right size in its low byte.
        rejected = data + bytes(256)
    elif case == "65536_bytes_long":
        # Equal to the right size in its low two bytes.
        rejected = data + bytes(65536)
    elif case == "selector_prefix":
        rejected = bytes.fromhex("deadbeef") + data
    elif case == "two_requests":
        rejected = data + data
    else:
        raise ValueError(f"unknown case {case}")
    assert len(rejected) not in (0, len(data))
    address, made = deploy_relay(
        pre,
        predeploy,
        RelayCall(rejected, fee, success=False),
        RelayCall(rejected, 0, success=False),
        RelayCall(accepted.calldata, fee, success=True),
    )
    record = accepted.with_source_address(address)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=pre.fund_eoa(),
                        to=address,
                        data=made.calldata,
                        expected_receipt=TransactionReceipt(
                            logs=registration_logs(predeploy, record)
                        ),
                    )
                ],
                header_verify=Header(requests_hash=Requests(record)),
            )
        ],
        post={
            address: Account(storage=made.storage, balance=made.kept),
            predeploy: Account(balance=fee, storage=record_storage(record, 0)),
        },
    )


@pytest.mark.parametrize(
    "unsigned,sweep_threshold",
    [
        pytest.param(
            bytes(40),
            0,
            id="all_zeros",
            marks=EIPChecklist.SystemContract.Test.Inputs.AllZeros(),
        ),
        pytest.param(
            b"\xff" * 40,
            0xFFFF,
            id="all_ones",
            marks=EIPChecklist.SystemContract.Test.Inputs.MaxValues(),
        ),
        pytest.param(b"\x80" + bytes(39), 0x8000, id="first_bit"),
        pytest.param(bytes(39) + b"\x01", 0x0001, id="last_bit"),
        pytest.param(bytes(range(40)), 0x1234, id="asymmetric_sweep"),
    ],
)
def test_unsigned_validator_pq_data(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    unsigned: bytes,
    sweep_threshold: int,
) -> None:
    """
    The proof of possession signs neither `pq_data[40:80]` nor
    `sweep_threshold`, so any values there register. The sweep threshold is
    big-endian in the calldata, in the top of the record's first slot and in
    the `LOG0` record, and little-endian in the dequeued record.
    """
    request_class = ValidatorPQRegistrationRequest
    predeploy = request_class.system_contract_address
    fee = request_class.get_fee(0)
    signed = request_class.from_index(0)
    request = signed.copy(
        pq_data=bytes(signed.pq_data)[:40] + unsigned,
        sweep_threshold=sweep_threshold,
        fee=fee,
    )
    sender = pre.fund_eoa()
    record = request.with_source_address(sender)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=sender,
                        to=predeploy,
                        value=fee,
                        data=request.calldata,
                        expected_receipt=TransactionReceipt(
                            logs=registration_logs(predeploy, record)
                        ),
                    )
                ],
                header_verify=Header(requests_hash=Requests(record)),
            )
        ],
        post={
            predeploy: Account(balance=fee, storage=record_storage(record, 0))
        },
    )


@pytest.mark.parametrize(
    "case",
    [
        "eoa_distinct_target",
        "contract_distinct_target",
        "self_consolidation",
        "zero_target",
        "max_target",
    ],
)
def test_validator_consolidations(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    case: str,
) -> None:
    """
    A 128-byte PoP-less validator consolidation (`pubkey ++ 0x00*32 ++
    target_pubkey`) pays the fixed fee, records
    `sweep_threshold = 0x0000` in slot 0 and in the 150-byte `LOG0`/dequeue
    record, and accepts arbitrary target public keys including self-, zero-,
    and max-value targets.
    """
    request_class = ValidatorPQRegistrationRequest
    predeploy = request_class.system_contract_address
    fee = request_class.fixed_fee
    base = request_class.consolidation_from_index(0)

    if case == "eoa_distinct_target":
        consolidation = base.copy(fee=fee)
        via_contract = False
    elif case == "contract_distinct_target":
        consolidation = base.copy(fee=fee)
        via_contract = True
    elif case == "self_consolidation":
        consolidation = request_class.consolidation(
            validator_pubkey=base.validator_pubkey,
            target_pubkey=base.validator_pubkey,
        ).copy(fee=fee)
        via_contract = False
    elif case == "zero_target":
        consolidation = request_class.consolidation(
            validator_pubkey=base.validator_pubkey,
            target_pubkey=bytes(48),
        ).copy(fee=fee)
        via_contract = False
    elif case == "max_target":
        consolidation = request_class.consolidation(
            validator_pubkey=base.validator_pubkey,
            target_pubkey=b"\xff" * 48,
        ).copy(fee=fee)
        via_contract = False
    else:
        raise ValueError(f"unknown case {case}")

    assert len(consolidation.calldata) == 128
    post: dict[Address, Account] = {}
    if via_contract:
        caller, made = deploy_relay(
            pre,
            predeploy,
            RelayCall(
                consolidation.calldata, consolidation.value, success=True
            ),
        )
        tx_to = caller
        tx_value = 0
        tx_data = made.calldata
        tx_sender = pre.fund_eoa()
        post[caller] = Account(storage=made.storage, balance=0)
    else:
        caller = pre.fund_eoa()
        tx_to = predeploy
        tx_value = consolidation.value
        tx_data = consolidation.calldata
        tx_sender = caller

    record = consolidation.with_source_address(caller)
    assert bytes(record)[148:150] == bytes(2)
    expected_storage = record_storage(record, 0)
    assert expected_storage[request_class.queue_offset] == int.from_bytes(
        bytes(caller), "big"
    )
    post[predeploy] = Account(
        balance=consolidation.value,
        storage={k: v for k, v in expected_storage.items() if v != 0},
    )

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=tx_sender,
                        to=tx_to,
                        value=tx_value,
                        data=tx_data,
                        expected_receipt=TransactionReceipt(
                            logs=registration_logs(predeploy, record)
                        ),
                    )
                ],
                header_verify=Header(requests_hash=Requests(record)),
            )
        ],
        post=post,
    )


@pytest.mark.parametrize(
    "case",
    [
        "zero_fee",
        "underpaid_fee",
        "overpaid_fee",
        "non_zero_prefix_first_byte",
        "non_zero_prefix_middle_byte",
        "non_zero_prefix_last_byte",
        "127_bytes",
        "129_bytes",
        "130_bytes_zero_sweep",
        "130_bytes_nonzero_sweep",
        pytest.param("legacy_2392_without_sweep", marks=TOO_SHORT),
        "registration_with_zero_prefix",
    ],
)
def test_validator_consolidation_rejected(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    case: str,
) -> None:
    """
    A validator consolidation that fails its fee, zero-prefix, or 128-byte
    length check—or a legacy 2,392-byte registration omitting `sweep_threshold`
    or a 2,394-byte registration carrying the zero consolidation prefix—reverts
    before calling the verifier and leaves no state behind; a valid
    consolidation from the same relay is then queued at index 0.
    """
    request_class = ValidatorPQRegistrationRequest
    predeploy = request_class.system_contract_address
    fee = request_class.fixed_fee
    accepted = request_class.consolidation_from_index(0).copy(fee=fee)
    cons_data = accepted.calldata
    assert len(cons_data) == 128

    def flip_cons(offset: int) -> bytes:
        return (
            cons_data[:offset]
            + bytes([cons_data[offset] ^ 1])
            + cons_data[offset + 1 :]
        )

    rejected_value = fee
    if case == "zero_fee":
        rejected = cons_data
        rejected_value = 0
    elif case == "underpaid_fee":
        rejected = cons_data
        rejected_value = fee - 1
    elif case == "overpaid_fee":
        rejected = cons_data
        rejected_value = fee + 1
    elif case == "non_zero_prefix_first_byte":
        rejected = flip_cons(48)
    elif case == "non_zero_prefix_middle_byte":
        rejected = flip_cons(63)
    elif case == "non_zero_prefix_last_byte":
        rejected = flip_cons(79)
    elif case == "127_bytes":
        rejected = cons_data[:127]
    elif case == "129_bytes":
        rejected = cons_data + bytes(1)
    elif case == "130_bytes_zero_sweep":
        rejected = cons_data + bytes(2)
    elif case == "130_bytes_nonzero_sweep":
        rejected = cons_data + b"\x34\x12"
    elif case == "legacy_2392_without_sweep":
        # Omit `sweep_threshold` (calldata[128:130]) while keeping the entire
        # valid signature intact, so a legacy 2,392-byte contract would accept
        # it while the updated contract rejects it before calling the verifier.
        reg_data = request_class.from_index(0).calldata
        rejected = reg_data[:128] + reg_data[130:]
        assert len(rejected) == 2392
    elif case == "registration_with_zero_prefix":
        reg = request_class.from_index(0)
        assert reg.signature is not None
        rejected = (
            bytes(reg.validator_pubkey)
            + bytes(32)
            + bytes(reg.pq_data)[32:]
            + reg.sweep_threshold.to_bytes(2, "big")
            + bytes(reg.signature)
        )
        assert len(rejected) == len(reg.calldata)
    else:
        raise ValueError(f"unknown case {case}")

    address, made = deploy_relay(
        pre,
        predeploy,
        RelayCall(rejected, rejected_value, success=False),
        RelayCall(accepted.calldata, fee, success=True),
    )
    record = accepted.with_source_address(address)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=pre.fund_eoa(),
                        to=address,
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
            address: Account(storage=made.storage, balance=made.kept),
            predeploy: Account(balance=fee, storage=record_storage(record, 0)),
        },
    )


@TOO_SHORT
def test_builder_rejects_consolidation(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    The builder predeploy has no consolidation path: a 128-byte validator
    consolidation payload reverts with or without the fee attached, and a
    subsequent valid builder registration is queued at index 0.
    """
    builder_class = BuilderPQRegistrationRequest
    predeploy = builder_class.system_contract_address
    fee = builder_class.fixed_fee
    consolidation = ValidatorPQRegistrationRequest.consolidation_from_index(0)
    accepted = builder_class.from_index(0).copy(fee=fee)

    address, made = deploy_relay(
        pre,
        predeploy,
        RelayCall(consolidation.calldata, fee, success=False),
        RelayCall(consolidation.calldata, 0, success=False),
        RelayCall(accepted.calldata, fee, success=True),
    )
    record = accepted.with_source_address(address)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=pre.fund_eoa(),
                        to=address,
                        data=made.calldata,
                        expected_receipt=TransactionReceipt(
                            logs=registration_logs(predeploy, record)
                        ),
                    )
                ],
                header_verify=Header(requests_hash=Requests(record)),
            )
        ],
        post={
            address: Account(storage=made.storage, balance=made.kept),
            predeploy: Account(balance=fee, storage=record_storage(record, 0)),
        },
    )


@pytest.mark.pre_alloc_mutable
def test_validator_consolidation_inhibited(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    While the validator queue inhibitor is set, a 128-byte consolidation
    reverts even when paying the fee; the system call clears the inhibitor
    and the consolidation succeeds in the next block.
    """
    request_class = ValidatorPQRegistrationRequest
    predeploy = request_class.system_contract_address
    pre.update_account(
        predeploy,
        storage={request_class.inhibitor_slot: Spec.INHIBITOR},
    )
    fee = request_class.fixed_fee
    consolidation = request_class.consolidation_from_index(0).copy(fee=fee)
    inhibited_relay, inhibited = deploy_relay(
        pre,
        predeploy,
        RelayCall(consolidation.calldata, fee, success=False),
    )
    cleared_relay, cleared = deploy_relay(
        pre, predeploy, RelayCall(consolidation.calldata, fee, success=True)
    )
    record = consolidation.with_source_address(cleared_relay)
    sender = pre.fund_eoa()

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=sender,
                        to=inhibited_relay,
                        data=inhibited.calldata,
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
                        to=cleared_relay,
                        data=cleared.calldata,
                        expected_receipt=TransactionReceipt(
                            logs=registration_logs(predeploy, record)
                        ),
                    )
                ],
                header_verify=Header(requests_hash=Requests(record)),
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={Spec.LEANXMSS_VERIFIER: None}
                ),
            ),
        ],
        post={
            inhibited_relay: Account(
                storage=inhibited.storage, balance=inhibited.kept
            ),
            cleared_relay: Account(storage=cleared.storage, balance=0),
            predeploy: Account(balance=fee, storage=record_storage(record, 0)),
        },
    )


def test_consolidation_reuses_drained_registration_slot(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    When a consolidation reuses slot 0 of a drained registration whose
    `sweep_threshold` was `0xffff`, the upper two bytes of slot 0 are
    overwritten with `0x0000` and no stale `sweep_threshold` leaks into
    storage, the `LOG0` record, or the dequeued record.
    """
    request_class = ValidatorPQRegistrationRequest
    predeploy = request_class.system_contract_address
    fee = request_class.fixed_fee
    reg_sender = pre.fund_eoa()
    cons_sender = pre.fund_eoa()

    registration = (
        request_class.from_index(1)
        .copy(sweep_threshold=0xFFFF, fee=fee)
        .with_source_address(reg_sender)
    )
    consolidation = (
        request_class.consolidation_from_index(0)
        .copy(fee=fee)
        .with_source_address(cons_sender)
    )
    assert (
        record_storage(registration, 0)[request_class.queue_offset] >> 240
        == 0xFFFF
    )
    assert record_storage(consolidation, 0)[
        request_class.queue_offset
    ] == int.from_bytes(bytes(cons_sender), "big")

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=reg_sender,
                        to=predeploy,
                        value=fee,
                        data=registration.calldata,
                        expected_receipt=TransactionReceipt(
                            logs=registration_logs(predeploy, registration)
                        ),
                    )
                ],
                header_verify=Header(requests_hash=Requests(registration)),
                # Confirm draining resets head/tail while leaving slot 0's
                # packed `0xffff` sweep_threshold in place before block 2.
                expected_post_state={
                    predeploy: Account(
                        balance=fee, storage=record_storage(registration, 0)
                    )
                },
            ),
            Block(
                txs=[
                    Transaction(
                        sender=cons_sender,
                        to=predeploy,
                        value=fee,
                        data=consolidation.calldata,
                        expected_receipt=TransactionReceipt(
                            logs=registration_logs(predeploy, consolidation)
                        ),
                    )
                ],
                header_verify=Header(requests_hash=Requests(consolidation)),
            ),
        ],
        post={
            predeploy: Account(
                balance=2 * fee,
                storage=record_storage(consolidation, 0),
            )
        },
    )


@pytest.mark.pre_alloc_mutable
def test_mixed_registrations_and_consolidations(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Validator registrations and consolidations share the same 5-slot queue:
    an interleaved backlog above `max_per_block` plus new mixed requests
    dequeues in strict FIFO order across blocks and resets head and tail once
    empty.
    """
    request_class = ValidatorPQRegistrationRequest
    predeploy = request_class.system_contract_address
    max_per_block = request_class.max_per_block
    fee = request_class.fixed_fee

    backlog: list[ValidatorPQRegistrationRequest] = [
        (
            request_class.consolidation_from_index(i)
            if i % 3 == 0
            else request_class.from_index(i)
        ).with_source_address(Address(0x5EED0000 + i))
        for i in range(max_per_block + 5)
    ]
    pre.update_account(predeploy, storage=queue_storage(backlog))

    relay_requests = [
        request_class.consolidation_from_index(max_per_block + 5).copy(
            fee=fee
        ),
        request_class.from_index(1).copy(sweep_threshold=0xABCD, fee=fee),
    ]
    interaction = SystemContractInteractionContract(
        requests=relay_requests
    ).update_pre(pre)
    relay_addr = interaction.request_source_address
    assert relay_addr is not None
    relay_records = [
        req.with_source_address(relay_addr) for req in relay_requests
    ]

    eoa_sender = pre.fund_eoa()
    eoa_consolidation = request_class.consolidation_from_index(
        max_per_block + 6
    ).copy(fee=fee)
    eoa_record = eoa_consolidation.with_source_address(eoa_sender)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=interaction.transactions(),
                header_verify=Header(
                    requests_hash=Requests(*backlog[:max_per_block])
                ),
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        predeploy: BalAccountExpectation(
                            storage_changes=[
                                BalStorageSlot.from_changes(
                                    request_class.queue_head_slot,
                                    (2, max_per_block),
                                ),
                                BalStorageSlot.from_changes(
                                    request_class.queue_tail_slot,
                                    (1, len(backlog) + len(relay_requests)),
                                ),
                            ]
                        )
                    }
                ),
            ),
            Block(
                txs=[
                    Transaction(
                        sender=eoa_sender,
                        to=predeploy,
                        value=fee,
                        data=eoa_consolidation.calldata,
                    )
                ],
                header_verify=Header(
                    requests_hash=Requests(
                        *backlog[max_per_block:], *relay_records, eoa_record
                    )
                ),
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        predeploy: BalAccountExpectation(
                            storage_changes=[
                                BalStorageSlot.from_changes(
                                    request_class.queue_head_slot, (2, 0)
                                ),
                                BalStorageSlot.from_changes(
                                    request_class.queue_tail_slot, (2, 0)
                                ),
                            ]
                        ),
                        Spec.LEANXMSS_VERIFIER: None,
                    }
                ),
            ),
            Block(header_verify=Header(requests_hash=Requests())),
        ],
        post={
            predeploy: Account(
                balance=sum(req.value for req in relay_requests) + fee
            )
        },
    )


@with_both_registrations
@EIPChecklist.SystemContract.Test.ValueTransfer.Fee.Under()
@EIPChecklist.SystemContract.Test.ValueTransfer.Fee.Over()
def test_fixed_fee(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
) -> None:
    """
    Every registration pays exactly the fixed fee: any other value reverts,
    whether it is under or over the fee, and the exact fee succeeds for
    repeated requests in the same block. The fee getter returns the fixed fee
    and rejects any value.
    """
    predeploy = request_class.system_contract_address
    fixed_fee = request_class.fixed_fee
    requests = [
        request_class.from_index(index).copy(fee=fixed_fee)
        for index in range(2)
    ]
    # The last one equals the fee in its low 64 bits.
    wrong_fees = (
        0,
        1,
        fixed_fee - 1,
        fixed_fee + 1,
        2 * fixed_fee,
        10**18,
        2**64 + fixed_fee,
    )
    address, made = deploy_relay(
        pre,
        predeploy,
        RelayCall(b"", 0, success=True, fee=fixed_fee),
        *(
            RelayCall(b"", value, success=False, fee=0)
            for value in (1, 2, fixed_fee, 10**18)
        ),
        RelayCall(requests[0].calldata, fixed_fee, success=True),
        *(
            RelayCall(requests[1].calldata, value, success=False)
            for value in wrong_fees
        ),
        RelayCall(requests[1].calldata, fixed_fee, success=True),
    )
    records = [request.with_source_address(address) for request in requests]
    paid = sum(request.value for request in requests)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=pre.fund_eoa(),
                        to=address,
                        data=made.calldata,
                        expected_receipt=TransactionReceipt(
                            logs=registration_logs(predeploy, *records)
                        ),
                    )
                ],
                header_verify=Header(requests_hash=Requests(*records)),
            )
        ],
        post={
            address: Account(storage=made.storage, balance=made.kept),
            # The dequeue empties the queue and leaves the records' slots
            # behind.
            predeploy: Account(
                balance=paid,
                storage={
                    slot: value
                    for index, record in enumerate(records)
                    for slot, value in record_storage(record, index).items()
                },
            ),
        },
    )


@pytest.mark.pre_alloc_mutable
@with_both_registrations
def test_non_inhibitor_slot_value(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
) -> None:
    """
    Only exact `INHIBITOR` (`2**256 - 1`) in slot 0 disables the queue:
    `INHIBITOR - 1` still quotes and accepts registrations at the fixed fee,
    and the end-of-block system call resets slot 0 to zero.
    """
    predeploy = request_class.system_contract_address
    fee = request_class.fixed_fee
    pre.update_account(
        predeploy,
        storage={request_class.inhibitor_slot: Spec.INHIBITOR - 1},
    )
    request = request_class.from_index(0).copy(fee=fee)
    address, made = deploy_relay(
        pre,
        predeploy,
        RelayCall(b"", 0, success=True, fee=fee),
        RelayCall(request.calldata, fee, success=True),
    )
    record = request.with_source_address(address)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=pre.fund_eoa(),
                        to=address,
                        data=made.calldata,
                        expected_receipt=TransactionReceipt(
                            logs=registration_logs(predeploy, record)
                        ),
                    )
                ],
                header_verify=Header(requests_hash=Requests(record)),
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        predeploy: BalAccountExpectation(
                            storage_changes=[
                                BalStorageSlot.from_changes(
                                    request_class.inhibitor_slot, (2, 0)
                                )
                            ]
                        )
                    }
                ),
            )
        ],
        post={
            address: Account(storage=made.storage, balance=0),
            predeploy: Account(balance=fee, storage=record_storage(record, 0)),
        },
    )


@pytest.mark.pre_alloc_mutable
@with_both_registrations
def test_registration_inhibited(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
) -> None:
    """
    A registration to a predeploy whose queue is disabled reverts and queues
    nothing, even when it pays the fee; the end-of-block system call clears
    the inhibitor, and the same registration in the next block is queued and
    dequeued.
    """
    predeploy = request_class.system_contract_address
    pre.update_account(
        predeploy,
        storage={request_class.inhibitor_slot: Spec.INHIBITOR},
    )
    fee = request_class.fixed_fee
    request = request_class.from_index(0).copy(fee=fee)
    inhibited_relay, inhibited = deploy_relay(
        pre,
        predeploy,
        RelayCall(request.calldata, fee, success=False),
    )
    cleared_relay, cleared = deploy_relay(
        pre, predeploy, RelayCall(request.calldata, fee, success=True)
    )
    record = request.with_source_address(cleared_relay)
    sender = pre.fund_eoa()

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=sender,
                        to=inhibited_relay,
                        data=inhibited.calldata,
                        expected_receipt=TransactionReceipt(logs=[]),
                    )
                ],
                header_verify=Header(requests_hash=Requests()),
                # Reverts on the inhibitor check before calling the verifier.
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={Spec.LEANXMSS_VERIFIER: None}
                ),
            ),
            Block(
                txs=[
                    Transaction(
                        sender=sender,
                        to=cleared_relay,
                        data=cleared.calldata,
                        expected_receipt=TransactionReceipt(
                            logs=registration_logs(predeploy, record)
                        ),
                    )
                ],
                header_verify=Header(requests_hash=Requests(record)),
            ),
        ],
        post={
            # The reverted call keeps its value.
            inhibited_relay: Account(
                storage=inhibited.storage, balance=inhibited.kept
            ),
            cleared_relay: Account(storage=cleared.storage, balance=0),
            # The inhibitor is back to zero, and the dequeue leaves the
            # record's slots behind.
            predeploy: Account(balance=fee, storage=record_storage(record, 0)),
        },
    )


@pytest.mark.pre_alloc_mutable
@with_both_registrations
@pytest.mark.parametrize("calldata", ["one_zero_byte", "request"])
def test_system_address_call_with_calldata(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
    calldata: str,
) -> None:
    """
    A call from the system address with calldata disables the queue: it
    returns no data and leaves the queue's head, tail and records as they
    are, whatever the calldata holds. The end-of-block system call has no
    calldata, so it enables the queue again and dequeues the kept records.
    """
    predeploy = request_class.system_contract_address
    fee = request_class.fixed_fee
    head = 3
    records = seeded_records(request_class, 2)
    storage = queue_storage(records, head=head)
    pre.update_account(predeploy, storage=storage)
    request = request_class.from_index(0).copy(fee=fee)
    if calldata == "one_zero_byte":
        data = bytes(1)
    elif calldata == "request":
        data = request.calldata
    else:
        raise ValueError(f"unknown calldata {calldata}")

    # No key controls the system address, so the relay is placed at it.
    system_address = Address(Spec.SYSTEM_ADDRESS)
    disabling = relay(predeploy, RelayCall(data, 0, success=True))
    pre[system_address] = Account(
        code=disabling.code, storage=disabling.storage.canary()
    )
    disabled_relay, disabled = deploy_relay(
        pre,
        predeploy,
        RelayCall(b"", 0, success=False, fee=0),
        RelayCall(request.calldata, fee, success=False),
    )
    sender = pre.fund_eoa()

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=sender,
                        to=to,
                        data=made.calldata,
                        expected_receipt=TransactionReceipt(logs=[]),
                    )
                    for to, made in (
                        (system_address, disabling),
                        (disabled_relay, disabled),
                    )
                ],
                header_verify=Header(requests_hash=Requests(*records)),
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        predeploy: BalAccountExpectation(
                            storage_changes=[
                                BalStorageSlot.from_changes(
                                    request_class.inhibitor_slot,
                                    (1, Spec.INHIBITOR),
                                    (3, 0),
                                ),
                                BalStorageSlot.from_changes(
                                    request_class.queue_head_slot, (3, 0)
                                ),
                                BalStorageSlot.from_changes(
                                    request_class.queue_tail_slot, (3, 0)
                                ),
                            ]
                        )
                    }
                ),
            ),
            Block(header_verify=Header(requests_hash=Requests())),
        ],
        post={
            system_address: Account(storage=disabling.storage),
            disabled_relay: Account(
                storage=disabled.storage, balance=disabled.kept
            ),
            # Dequeuing leaves the records' slots behind.
            predeploy: Account(
                balance=0,
                storage={
                    slot: value
                    for slot, value in storage.items()
                    if slot
                    not in (
                        request_class.queue_head_slot,
                        request_class.queue_tail_slot,
                    )
                },
            ),
        },
    )


@pytest.mark.pre_alloc_mutable
@with_both_registrations
@pytest.mark.parametrize(
    "caller",
    [
        pytest.param(
            Address(Spec.SYSTEM_ADDRESS + 1), id="above_system_address"
        ),
        pytest.param(
            Address(Spec.SYSTEM_ADDRESS - 1), id="below_system_address"
        ),
    ],
)
def test_callers_next_to_system_address(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
    caller: Address,
) -> None:
    """
    The addresses on either side of the system address are ordinary
    callers: the fee getter returns the fee, a one-byte call reverts, and a
    registration is queued under the caller's address.
    """
    predeploy = request_class.system_contract_address
    fee = request_class.get_fee(0)
    request = request_class.from_index(0).copy(fee=fee)
    made = relay(
        predeploy,
        RelayCall(b"", 0, success=True, fee=fee),
        RelayCall(b"\x01", 0, success=False),
        RelayCall(request.calldata, fee, success=True),
    )
    # No key controls these addresses, so the relay is placed at them.
    pre[caller] = Account(
        code=made.code, balance=made.funds, storage=made.storage.canary()
    )
    record = request.with_source_address(caller)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=pre.fund_eoa(),
                        to=caller,
                        data=made.calldata,
                        expected_receipt=TransactionReceipt(
                            logs=registration_logs(predeploy, record)
                        ),
                    )
                ],
                header_verify=Header(requests_hash=Requests(record)),
            )
        ],
        post={
            caller: Account(storage=made.storage, balance=0),
            predeploy: Account(balance=fee, storage=record_storage(record, 0)),
        },
    )


@pytest.mark.pre_alloc_mutable
@with_both_registrations
@EIPChecklist.SystemContract.Test.Inputs.Boundary()
def test_backlog_drains_first(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
) -> None:
    """
    A pre-fork queue holding one more record than the per-block maximum
    returns the maximum in the first block, then the last record and the
    registrations added meanwhile in the next, and resets its head and tail
    once empty.

    The backlog is seeded in pre-state since that many registrations don't
    fit in a block.
    """
    predeploy = request_class.system_contract_address
    max_per_block = request_class.max_per_block
    backlog = seeded_records(request_class, max_per_block + 1)
    pre.update_account(predeploy, storage=queue_storage(backlog))
    fee = request_class.fixed_fee

    new_requests = [
        request_class.from_index(i).copy(fee=fee) for i in range(2)
    ]
    interaction = SystemContractInteractionContract(
        requests=new_requests
    ).update_pre(pre)
    relay = interaction.request_source_address
    assert relay is not None
    new_records = [
        request.with_source_address(relay) for request in new_requests
    ]
    late_sender = pre.fund_eoa()
    late_request = request_class.from_index(2).copy(fee=fee)
    late_record = late_request.with_source_address(late_sender)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=interaction.transactions(),
                header_verify=Header(
                    requests_hash=Requests(*backlog[:max_per_block])
                ),
                # Block 1 appends two records and advances head past the cap.
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        predeploy: BalAccountExpectation(
                            storage_changes=[
                                BalStorageSlot.from_changes(
                                    request_class.queue_head_slot,
                                    (2, max_per_block),
                                ),
                                BalStorageSlot.from_changes(
                                    request_class.queue_tail_slot,
                                    (1, len(backlog) + len(new_requests)),
                                ),
                            ]
                        )
                    }
                ),
            ),
            Block(
                txs=[
                    Transaction(
                        sender=late_sender,
                        to=predeploy,
                        value=late_request.value,
                        data=late_request.calldata,
                    )
                ],
                header_verify=Header(
                    requests_hash=Requests(
                        *backlog[max_per_block:], *new_records, late_record
                    )
                ),
                # Draining the queue resets both head and tail to zero.
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        predeploy: BalAccountExpectation(
                            storage_changes=[
                                BalStorageSlot.from_changes(
                                    request_class.queue_head_slot, (2, 0)
                                ),
                                BalStorageSlot.from_changes(
                                    request_class.queue_tail_slot, (2, 0)
                                ),
                            ]
                        )
                    }
                ),
            ),
            Block(header_verify=Header(requests_hash=Requests())),
        ],
        post={
            predeploy: Account(
                balance=sum(request.value for request in new_requests)
                + late_request.value
            )
        },
    )


@pytest.mark.pre_alloc_mutable
@with_both_registrations
@pytest.mark.parametrize(
    "beyond_max",
    [
        pytest.param(-1, id="max_minus_1"),
        pytest.param(0, id="max"),
        *(pytest.param(n, id=f"max_plus_{n}") for n in range(2, 9)),
    ],
)
def test_queue_around_max_per_block(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
    beyond_max: int,
) -> None:
    """
    A queue that doesn't start at slot zero returns at most the per-block
    maximum in a block, moving its head past those, and the rest in the
    next; it resets its head and tail once empty.
    """
    predeploy = request_class.system_contract_address
    max_per_block = request_class.max_per_block
    head = 3
    records = seeded_records(request_class, max_per_block + beyond_max)
    storage = queue_storage(records, head=head)
    pre.update_account(predeploy, storage=storage)
    first, rest = records[:max_per_block], records[max_per_block:]
    # Each block's system call is its only change.
    if rest:
        first_changes = [
            BalStorageSlot.from_changes(
                request_class.queue_head_slot, (1, head + max_per_block)
            )
        ]
    else:
        first_changes = [
            BalStorageSlot.from_changes(request_class.queue_head_slot, (1, 0)),
            BalStorageSlot.from_changes(request_class.queue_tail_slot, (1, 0)),
        ]

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                header_verify=Header(requests_hash=Requests(*first)),
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        predeploy: BalAccountExpectation(
                            storage_changes=first_changes
                        )
                    }
                ),
            ),
            Block(header_verify=Header(requests_hash=Requests(*rest))),
        ],
        post={
            # Dequeuing leaves the records' slots behind.
            predeploy: Account(
                storage={
                    slot: value
                    for slot, value in storage.items()
                    if slot
                    not in (
                        request_class.queue_head_slot,
                        request_class.queue_tail_slot,
                    )
                }
            )
        },
    )


@pytest.mark.parametrize(
    "extra_transaction",
    [
        pytest.param(False, id="full_block"),
        pytest.param(
            True, id="one_more_transaction", marks=pytest.mark.exception_test
        ),
    ],
)
@with_both_registrations
@EIPChecklist.SystemContract.Test.ExcessiveGas.BlockGas()
def test_registrations_exhaust_block_state_gas(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    request_class: type[FeeSystemContractRequest],
    extra_transaction: bool,
) -> None:
    """
    Fill a block with registrations into new slots until its state gas
    doesn't admit another. One more registration makes the block invalid.
    """
    predeploy = request_class.system_contract_address
    # Every word of a record is a slot first set from zero, as is the
    # queue's tail slot on the block's first registration.
    slot_state_gas = Op.SSTORE(
        original_value=0, current_value=0, new_value=1
    ).state_cost(fork)
    record_state_gas = request_class.slots_per_request * slot_state_gas
    first_state_gas = slot_state_gas
    regular_gas = REGISTRATION_GAS_BOUND
    gas_limit = regular_gas + record_state_gas
    # Size the block to admit four registrations exactly on state gas while
    # keeping enough regular gas capacity for a fifth, so only state gas
    # rejects the extra transaction.
    count = 4
    block_gas_limit = (
        first_state_gas + (count - 1) * record_state_gas + gas_limit
    )
    state_gas_used = first_state_gas + count * record_state_gas
    assert state_gas_used + gas_limit > block_gas_limit
    assert count * regular_gas + gas_limit <= block_gas_limit, (
        "state gas, not execution gas, must reject the extra transaction"
    )
    assert count <= request_class.max_per_block
    env = Environment(gas_limit=block_gas_limit)

    sender = pre.fund_eoa()
    # From index 1, since the last slot of the first validator request is
    # zero.
    requests = [
        request_class.from_index(i + 1)
        .copy(fee=fee)
        .with_source_address(sender)
        for i, fee in enumerate(request_class.get_enqueue_fees(count + 1))
    ]
    for index, request in enumerate(requests):
        assert all(record_storage(request, index).values())
    txs = [
        Transaction(
            sender=sender,
            to=predeploy,
            value=request.value,
            data=request.calldata,
            gas_limit=gas_limit + (first_state_gas if index == 0 else 0),
        )
        for index, request in enumerate(requests)
    ]
    header_verify: Header | None
    post: dict[Address, Account]
    error: TransactionException | None
    if extra_transaction:
        error = TransactionException.GAS_ALLOWANCE_EXCEEDED
        txs[-1].error = error
        header_verify = None
        post = {}
    else:
        error = None
        txs.pop()
        queued = requests[:count]
        header_verify = Header(
            requests_hash=Requests(*queued), gas_used=state_gas_used
        )
        post = {
            predeploy: Account(
                balance=sum(request.value for request in queued)
            )
        }

    blockchain_test(
        genesis_environment=env,
        pre=pre,
        blocks=[
            Block(
                txs=txs,
                # Nothing here asserts a receipt of the registrations; the
                # receipts root still commits to them.
                include_receipts_in_output=False,
                header_verify=header_verify,
                exception=error,
            )
        ],
        post=post,
    )
