"""
Registration tests for
[EIP-8483: Post-Quantum Material Registration](https://eips.ethereum.org/EIPS/eip-8483).
"""

from collections.abc import Callable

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
    Bytecode,
    CodeGasMeasure,
    Conditional,
    EIPChecklist,
    Environment,
    Fork,
    Header,
    Op,
    ParameterSet,
    QueuedSystemContractRequest,
    Requests,
    Storage,
    SystemContractInteractionBase,
    SystemContractInteractionContract,
    SystemContractInteractionTransaction,
    Transaction,
    TransactionException,
    TransactionReceipt,
    ValidatorPQRegistrationRequest,
    keccak256,
)

from ...amsterdam.eip7708_eth_transfer_logs.spec import transfer_log
from .helpers import (
    PQ_REQUEST_CLASSES,
    REJECTED_ETH_VALUES,
    PQRequestClass,
    RelayCall,
    cross_role_calldata,
    deploy_relay,
    log_data,
    queue_storage,
    record_storage,
    registration_logs,
    relay,
    seeded_records,
    verifier_calldata,
    with_both_registrations,
    wrong_chain_request,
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
    request_class: type[QueuedSystemContractRequest], *indices: int
) -> SystemContractInteractionBase:
    """Return one transaction per request, all from one EOA."""
    return SystemContractInteractionTransaction(
        requests=[request_class.from_index(i) for i in indices]
    )


def from_contract(
    request_class: type[QueuedSystemContractRequest], *indices: int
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
def test_registrations(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    blocks: list[Block],
    request_class: PQRequestClass,
) -> None:
    """
    The system call returns the queued registrations in queue order, with
    `source_address` set to each caller, and the predeploy holds zero balance.
    `test_backlog_drains_first` covers the per-block maximum.
    """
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
        post={request_class.system_contract_address: Account(balance=0)},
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
            "cross_role_proof_replay",
            marks=EIPChecklist.SystemContract.Test.Inputs.Invalid.Checks(),
        ),
        pytest.param(
            "wrong_chain_id",
            marks=EIPChecklist.SystemContract.Test.Inputs.Invalid.Checks(),
        ),
        pytest.param(
            "request_of_other_contract",
            marks=EIPChecklist.SystemContract.Test.Inputs.Invalid.Checks(),
        ),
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
    data and leaves no storage or log behind; the same relay's valid
    registration is then stored as the queue's first item.
    """
    predeploy = request_class.system_contract_address
    accepted = request_class.from_index(0)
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
    elif case == "cross_role_proof_replay":
        # Valid proof signed under the other contract's PoP domain, reframed
        # to this contract's exact registration calldata length.
        rejected = cross_role_calldata(request_class, index=0)
    elif case == "wrong_chain_id":
        # Valid proof signed for chain ID 2 under this contract's PoP domain.
        rejected = wrong_chain_request(request_class).calldata
    elif case == "request_of_other_contract":
        (other_class,) = (
            cls for cls in PQ_REQUEST_CLASSES if cls is not request_class
        )
        rejected = other_class.from_index(0).calldata
    else:
        raise ValueError(f"unknown case {case}")
    assert rejected != data
    address, made = deploy_relay(
        pre,
        predeploy,
        RelayCall(rejected, 0, success=False),
        RelayCall(accepted.calldata, 0, success=True),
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
            address: Account(storage=made.storage, balance=0),
            predeploy: Account(balance=0, storage=record_storage(record, 0)),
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
    A call whose calldata is not an accepted request length reverts with no
    data, with zero or non-zero value, and leaves no storage, log or balance
    behind; the same relay's valid zero-value registration is then queued.
    """
    predeploy = request_class.system_contract_address
    accepted = request_class.from_index(0)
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
        RelayCall(rejected, 0, success=False),
        RelayCall(rejected, 1, success=False),
        RelayCall(accepted.calldata, 0, success=True),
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
            predeploy: Account(balance=0, storage=record_storage(record, 0)),
        },
    )


@pytest.mark.parametrize(
    "unsigned,sweep_threshold",
    [
        pytest.param(bytes(40), 0x0000, id="all_zeros"),
        pytest.param(
            b"\xff" * 40,
            0xFFFF,
            id="all_ones",
            marks=EIPChecklist.SystemContract.Test.Inputs.MaxValues(),
        ),
        pytest.param(b"\x80" + bytes(39), 0x8000, id="first_bit"),
        pytest.param(bytes(39) + b"\x01", 0x0001, id="last_bit"),
        pytest.param(bytes(range(40)), 0x1234, id="asymmetric_sweep"),
        pytest.param(bytes(reversed(range(40))), 32, id="32_eth_sweep"),
    ],
)
def test_unsigned_validator_pq_data(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    unsigned: bytes,
    sweep_threshold: int,
) -> None:
    """
    The proof of possession signs neither `pq_data[40:80]` nor the 2-byte
    `sweep_threshold`: any values register, pack big-endian `sweep_threshold`
    into the record's first slot (`4 + 5 * i`) bits 240..255, emit big-endian
    `sweep_threshold` in the 150-byte `LOG0`, and dequeue little-endian
    `sweep_threshold` (SSZ `uint16`) in the 150-byte EIP-7685 record.
    """
    request_class = ValidatorPQRegistrationRequest
    predeploy = request_class.system_contract_address
    signed = request_class.from_index(0)
    request = signed.copy(
        pq_data=bytes(signed.pq_data)[:40] + unsigned,
        sweep_threshold=sweep_threshold,
    )
    sender = pre.fund_eoa()
    record = request.with_source_address(sender)

    # Pin big-endian vs little-endian bytes across all four surfaces.
    expected_be = sweep_threshold.to_bytes(2, "big")
    expected_le = sweep_threshold.to_bytes(2, "little")
    assert request.calldata[128:130] == expected_be
    stored = record_storage(record, 0)
    assert stored[request_class.queue_offset] >> 240 == sweep_threshold
    assert log_data(record)[148:150] == expected_be
    assert bytes(record)[148:150] == expected_le

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=sender,
                        to=predeploy,
                        value=0,
                        data=request.calldata,
                        expected_receipt=TransactionReceipt(
                            logs=registration_logs(predeploy, record)
                        ),
                    )
                ],
                header_verify=Header(requests_hash=Requests(record)),
            )
        ],
        post={predeploy: Account(balance=0, storage=stored)},
    )


@pytest.mark.parametrize(
    "case",
    [
        "eoa_distinct_target",
        "via_contract",
        "self_consolidation",
        "zero_target",
        "max_target",
        pytest.param(
            "all_zeros",
            marks=EIPChecklist.SystemContract.Test.Inputs.AllZeros(),
        ),
    ],
)
def test_validator_consolidations(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    case: str,
) -> None:
    """
    A 128-byte PoP-less validator consolidation (`pubkey ++ 0x00*32 ++
    target_pubkey`) requires zero value, skips the leanXMSS verifier, records
    `sweep_threshold = 0x0000` in the record's first slot and in the 150-byte
    `LOG0`/dequeue record, and accepts arbitrary keys including all-zero,
    self-, zero-target, and max-value targets.
    """
    request_class = ValidatorPQRegistrationRequest
    predeploy = request_class.system_contract_address
    base = request_class.consolidation_from_index(0)

    if case == "eoa_distinct_target":
        consolidation = base
        via_contract = False
    elif case == "via_contract":
        consolidation = base
        via_contract = True
    elif case == "self_consolidation":
        consolidation = request_class.consolidation(
            validator_pubkey=base.validator_pubkey,
            target_pubkey=base.validator_pubkey,
        )
        via_contract = False
    elif case == "zero_target":
        consolidation = request_class.consolidation(
            validator_pubkey=base.validator_pubkey,
            target_pubkey=bytes(48),
        )
        via_contract = False
    elif case == "max_target":
        consolidation = request_class.consolidation(
            validator_pubkey=base.validator_pubkey,
            target_pubkey=b"\xff" * 48,
        )
        via_contract = False
    elif case == "all_zeros":
        consolidation = request_class.consolidation(
            validator_pubkey=bytes(48),
            target_pubkey=bytes(48),
        )
        assert consolidation.calldata == bytes(128)
        via_contract = False
    else:
        raise ValueError(f"unknown case {case}")

    assert len(consolidation.calldata) == 128
    post: dict[Address, Account] = {}
    if via_contract:
        caller, made = deploy_relay(
            pre,
            predeploy,
            RelayCall(consolidation.calldata, 0, success=True),
        )
        tx_to = caller
        tx_data = made.calldata
        tx_sender = pre.fund_eoa()
        post[caller] = Account(storage=made.storage, balance=0)
    else:
        caller = pre.fund_eoa()
        tx_to = predeploy
        tx_data = consolidation.calldata
        tx_sender = caller

    record = consolidation.with_source_address(caller)
    assert bytes(record)[148:150] == bytes(2)
    assert log_data(record)[148:150] == bytes(2)
    expected_storage = record_storage(record, 0)
    assert expected_storage[request_class.queue_offset] == int.from_bytes(
        bytes(caller), "big"
    )
    post[predeploy] = Account(
        balance=0,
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
                        value=0,
                        data=tx_data,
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
        post=post,
    )


@pytest.mark.parametrize(
    "case",
    [
        "nonzero_value_1_wei",
        "nonzero_value_1_eth",
        "non_zero_prefix_first_byte",
        "non_zero_prefix_middle_byte",
        "non_zero_prefix_last_byte",
        "127_bytes",
        "129_bytes",
        "130_bytes_zero_sweep",
        "130_bytes_nonzero_sweep",
        pytest.param("256_bytes_long", marks=TOO_LONG),
        pytest.param("65536_bytes_long", marks=TOO_LONG),
        pytest.param("2392_without_sweep", marks=TOO_SHORT),
        "registration_with_zero_prefix",
    ],
)
def test_validator_consolidation_rejected(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    case: str,
) -> None:
    """
    A validator consolidation that fails its zero-value, zero-prefix, or
    128-byte length check (or a 2,392-byte registration omitting
    `sweep_threshold`, or a 2,394-byte registration carrying the zero
    consolidation prefix) reverts before calling the verifier and leaves no
    state behind; a valid zero-value consolidation from the same relay is then
    queued at index 0.
    """
    request_class = ValidatorPQRegistrationRequest
    predeploy = request_class.system_contract_address
    accepted = request_class.consolidation_from_index(0)
    cons_data = accepted.calldata
    assert len(cons_data) == 128

    def flip_cons(offset: int) -> bytes:
        return (
            cons_data[:offset]
            + bytes([cons_data[offset] ^ 1])
            + cons_data[offset + 1 :]
        )

    rejected_value = 0
    if case == "nonzero_value_1_wei":
        rejected = cons_data
        rejected_value = 1
    elif case == "nonzero_value_1_eth":
        rejected = cons_data
        rejected_value = REJECTED_ETH_VALUES[-1]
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
        rejected = cons_data + b"\x12\x34"
    elif case == "256_bytes_long":
        # Equal to 128 in its low byte.
        rejected = cons_data + bytes(256)
    elif case == "65536_bytes_long":
        # Equal to 128 in its low two bytes.
        rejected = cons_data + bytes(65536)
    elif case == "2392_without_sweep":
        # Omit `sweep_threshold` (calldata[128:130]) while keeping the rest of
        # the registration intact: the 2,394-byte length check must reject it
        # before calling the verifier.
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
        RelayCall(accepted.calldata, 0, success=True),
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
            predeploy: Account(balance=0, storage=record_storage(record, 0)),
        },
    )


@TOO_SHORT
def test_builder_rejects_consolidation(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    The builder predeploy has no consolidation path: a 128-byte validator
    consolidation payload reverts with zero or non-zero value, and a
    subsequent valid zero-value builder registration is queued at index 0.
    """
    builder_class = BuilderPQRegistrationRequest
    predeploy = builder_class.system_contract_address
    consolidation = ValidatorPQRegistrationRequest.consolidation_from_index(0)
    accepted = builder_class.from_index(0)

    address, made = deploy_relay(
        pre,
        predeploy,
        RelayCall(consolidation.calldata, 0, success=False),
        RelayCall(consolidation.calldata, 1, success=False),
        RelayCall(accepted.calldata, 0, success=True),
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
            predeploy: Account(balance=0, storage=record_storage(record, 0)),
        },
    )


@pytest.mark.pre_alloc_mutable
def test_validator_consolidation_inhibited(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    While the validator queue inhibitor is set, a 128-byte consolidation
    reverts with zero or non-zero value without calling the verifier; the
    system call clears the inhibitor and a zero-value consolidation succeeds
    in the next block while non-zero value still reverts.
    """
    request_class = ValidatorPQRegistrationRequest
    predeploy = request_class.system_contract_address
    pre.update_account(
        predeploy,
        storage={request_class.inhibitor_slot: Spec.INHIBITOR},
    )
    consolidation = request_class.consolidation_from_index(0)
    inhibited_relay, inhibited = deploy_relay(
        pre,
        predeploy,
        RelayCall(consolidation.calldata, 0, success=False),
        RelayCall(consolidation.calldata, 1, success=False),
    )
    cleared_relay, cleared = deploy_relay(
        pre,
        predeploy,
        RelayCall(consolidation.calldata, 1, success=False),
        RelayCall(consolidation.calldata, 0, success=True),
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
            cleared_relay: Account(
                storage=cleared.storage, balance=cleared.kept
            ),
            predeploy: Account(balance=0, storage=record_storage(record, 0)),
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
    reg_sender = pre.fund_eoa()
    cons_sender = pre.fund_eoa()

    registration = (
        request_class.from_index(1)
        .copy(sweep_threshold=0xFFFF)
        .with_source_address(reg_sender)
    )
    consolidation = request_class.consolidation_from_index(
        0
    ).with_source_address(cons_sender)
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
                        value=0,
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
                        balance=0, storage=record_storage(registration, 0)
                    )
                },
            ),
            Block(
                txs=[
                    Transaction(
                        sender=cons_sender,
                        to=predeploy,
                        value=0,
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
                balance=0,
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
        request_class.consolidation_from_index(max_per_block + 5),
        request_class.from_index(1).copy(sweep_threshold=0xABCD),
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
    )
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
                        value=0,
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
        post={predeploy: Account(balance=0)},
    )


@with_both_registrations
@EIPChecklist.SystemContract.Test.ValueTransfer.NoFee()
@EIPChecklist.SystemContract.Test.InputLengths.Zero()
def test_non_payable_and_empty_calldata_rejected(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
) -> None:
    """
    Both registration predeploys charge no fee and expose no fee getter:
    empty calldata reverts with zero or non-zero value, valid registrations
    with any non-zero value revert, and zero-value registrations succeed and
    leave the predeploy with zero balance.
    """
    predeploy = request_class.system_contract_address
    requests = [request_class.from_index(i) for i in range(3)]
    address, made = deploy_relay(
        pre,
        predeploy,
        RelayCall(b"", 0, success=False),
        *(
            RelayCall(b"", value, success=False)
            for value in REJECTED_ETH_VALUES
        ),
        *(
            RelayCall(requests[0].calldata, value, success=False)
            for value in REJECTED_ETH_VALUES
        ),
        *(RelayCall(req.calldata, 0, success=True) for req in requests),
    )
    records = [request.with_source_address(address) for request in requests]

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
                balance=0,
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
@pytest.mark.parametrize(
    "slot_value",
    [
        pytest.param(1, id="one"),
        pytest.param(2**255, id="high_bit"),
        pytest.param(Spec.INHIBITOR ^ (2**255), id="all_but_high_bit"),
        pytest.param(Spec.INHIBITOR - 1, id="inhibitor_minus_1"),
    ],
)
def test_non_inhibitor_slot_value(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
    slot_value: int,
) -> None:
    """
    Only exact `INHIBITOR` (`2**256 - 1`) in slot 0 disables the queue: other
    non-zero values still accept zero-value registrations (while rejecting
    empty calldata), and the end-of-block system call resets slot 0 to zero.
    """
    predeploy = request_class.system_contract_address
    pre.update_account(
        predeploy,
        storage={request_class.inhibitor_slot: slot_value},
    )
    request = request_class.from_index(0)
    address, made = deploy_relay(
        pre,
        predeploy,
        RelayCall(b"", 0, success=False),
        RelayCall(request.calldata, 0, success=True),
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
            predeploy: Account(balance=0, storage=record_storage(record, 0)),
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
    nothing (with zero or non-zero value, and empty calldata reverts too);
    the end-of-block system call clears the inhibitor, and the same
    zero-value registration in the next block is queued and dequeued while
    empty calldata and non-zero value still revert.
    """
    predeploy = request_class.system_contract_address
    pre.update_account(
        predeploy,
        storage={request_class.inhibitor_slot: Spec.INHIBITOR},
    )
    request = request_class.from_index(0)
    inhibited_relay, inhibited = deploy_relay(
        pre,
        predeploy,
        RelayCall(b"", 0, success=False),
        RelayCall(request.calldata, 0, success=False),
        RelayCall(request.calldata, 1, success=False),
    )
    cleared_relay, cleared = deploy_relay(
        pre,
        predeploy,
        RelayCall(b"", 0, success=False),
        RelayCall(request.calldata, 1, success=False),
        RelayCall(request.calldata, 0, success=True),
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
            inhibited_relay: Account(
                storage=inhibited.storage, balance=inhibited.kept
            ),
            cleared_relay: Account(
                storage=cleared.storage, balance=cleared.kept
            ),
            # The inhibitor is back to zero, and the dequeue leaves the
            # record's slots behind.
            predeploy: Account(balance=0, storage=record_storage(record, 0)),
        },
    )


@with_both_registrations
@pytest.mark.parametrize(
    "call_op,value",
    [
        pytest.param(Op.DELEGATECALL, 0, id="delegatecall_zero_value"),
        pytest.param(Op.DELEGATECALL, 1, id="delegatecall_nonzero_value"),
        pytest.param(Op.CALLCODE, 0, id="callcode_zero_value"),
        pytest.param(Op.CALLCODE, 1, id="callcode_nonzero_value"),
    ],
)
def test_delegatecall_and_callcode_exact_record(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
    call_op: Op,
    value: int,
) -> None:
    """
    `DELEGATECALL` (inheriting `msg.sender` and `msg.value`) and `CALLCODE`
    (setting `msg.sender = relay`) succeed at zero value and write the exact
    record and `LOG0` on the relay while leaving the predeploy untouched;
    either reverts with non-zero value and writes nothing.
    """
    predeploy = request_class.system_contract_address
    request = request_class.from_index(1)
    result_slot = 0x100
    value_arg = [value] if call_op == Op.CALLCODE else []
    code = Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE) + Op.SSTORE(
        result_slot,
        Op.ADD(
            call_op(
                Op.GAS,
                predeploy,
                *value_arg,
                0,
                Op.CALLDATASIZE,
                0,
                0,
            ),
            1,
        ),
    )
    sender = pre.fund_eoa()
    relay_init_balance = value if call_op == Op.CALLCODE else 0
    tx_value = value if call_op == Op.DELEGATECALL else 0
    relay_addr = pre.deploy_contract(code, balance=relay_init_balance)

    if value == 0:
        source = sender if call_op == Op.DELEGATECALL else relay_addr
        record = request.with_source_address(source)
        relay_storage = {
            result_slot: 2,
            request_class.queue_tail_slot: 1,
            **record_storage(record, 0),
        }
        expected_logs = registration_logs(relay_addr, record)
    else:
        relay_storage = {result_slot: 1}
        expected_logs = (
            [transfer_log(sender, relay_addr, tx_value)] if tx_value else []
        )

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=sender,
                        to=relay_addr,
                        value=tx_value,
                        data=request.calldata,
                        expected_receipt=TransactionReceipt(
                            logs=expected_logs
                        ),
                    )
                ],
                header_verify=Header(requests_hash=Requests()),
            )
        ],
        post={
            relay_addr: Account(balance=value, storage=relay_storage),
            predeploy: Account(balance=0, storage={}),
        },
    )


@EIPChecklist.SystemContract.Test.GasUsage.Dynamic.Oog()
@EIPChecklist.SystemContract.Test.GasUsage.Dynamic.Exact()
@pytest.mark.parametrize(
    "request_factory",
    [
        pytest.param(
            lambda: ValidatorPQRegistrationRequest.consolidation_from_index(0),
            id="validator_consolidation",
        ),
        pytest.param(
            lambda: ValidatorPQRegistrationRequest.from_index(2),
            id="validator_leaf_2",
        ),
        pytest.param(
            lambda: BuilderPQRegistrationRequest.from_index(2),
            id="builder_leaf_2",
        ),
    ],
)
def test_gas_boundary_consolidation_and_second_leaf(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    request_factory: Callable[[], QueuedSystemContractRequest],
) -> None:
    """
    Measure exact runtime gas and test exact vs one-gas-short OOG on both the
    PoP-less validator consolidation path and a second leanXMSS leaf index for
    each role. Issuing the starved call last and asserting `record_storage`
    for only the three accepted records proves the OOG call rolls back its
    record writes.
    """
    warm_sstore = Op.SSTORE(
        key_warm=True, original_value=0, current_value=1, new_value=2
    ).gas_cost(fork)
    sentry_margin = fork.call_value_stipend() - warm_sstore + 1

    request = request_factory()
    predeploy = request.system_contract_address
    cd = request.calldata
    measure_total_slot = max(0x400, (len(cd) + 31) // 32 * 32)
    measure_overhead_slot = measure_total_slot + 32

    def probe_call(gas_arg: Bytecode, dest_slot: int) -> Bytecode:
        return (
            Op.GAS
            + Op.CALL(gas_arg, predeploy, 0, 0, len(cd), 0, 0)
            + Op.POP
            + Op.GAS
            + Op.SWAP1
            + Op.SUB
            + Op.PUSH2(dest_slot)
            + Op.MSTORE
        )

    required_gas = Op.ADD(
        Op.SUB(Op.MLOAD(measure_total_slot), Op.MLOAD(measure_overhead_slot)),
        sentry_margin,
    )
    storage = Storage()
    code = (
        Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        # Pre-expand memory past both scratch slots so the two probes share
        # identical memory cost.
        + Op.MSTORE(measure_overhead_slot, 0)
        # 1. Warmup call: initializes queue tail (0 -> 1) and warms predeploy.
        + Op.POP(Op.CALL(Op.GAS, predeploy, 0, 0, len(cd), 0, 0))
        # 2. Measure warm call total cost (queue tail 1 -> 2) and CALL
        #    overhead with byte-identical PUSH4 opcodes.
        + probe_call(Op.PUSH4[0xFFFFFFFF], measure_total_slot)
        + probe_call(Op.PUSH4[0], measure_overhead_slot)
        # 3. Exact-gas call succeeds (queue tail 2 -> 3).
        + Op.SSTORE(
            storage.store_next(1),
            Op.CALL(required_gas, predeploy, 0, 0, len(cd), 0, 0),
        )
        # 4. Starved call runs last (1 gas short) so its rollback is verified
        #    by the absence of queue index 3 in predeploy post-state.
        + Op.SSTORE(
            storage.store_next(0),
            Op.CALL(Op.SUB(required_gas, 1), predeploy, 0, 0, len(cd), 0, 0),
        )
    )
    relay_addr = pre.deploy_contract(code, storage=storage.canary())
    accepted = [request.with_source_address(relay_addr) for _ in range(3)]
    expected_storage = {
        slot: value
        for index, rec in enumerate(accepted)
        for slot, value in record_storage(rec, index).items()
        if value != 0
    }

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=pre.fund_eoa(),
                        to=relay_addr,
                        data=cd,
                        gas_limit=5_000_000,
                        expected_receipt=TransactionReceipt(
                            logs=registration_logs(predeploy, *accepted)
                        ),
                    )
                ],
                header_verify=Header(requests_hash=Requests(*accepted)),
            )
        ],
        post={
            relay_addr: Account(balance=0, storage=storage),
            predeploy: Account(balance=0, storage=expected_storage),
        },
    )


@with_both_registrations
@pytest.mark.parametrize(
    "percent,verifier_accessed,uses_all_gas",
    [
        # Out of gas at the call to the verifier.
        pytest.param(20, False, True, id="percent_20"),
        # The verifier runs out of gas, then the predeploy does.
        pytest.param(33, True, True, id="percent_33"),
        # The verifier runs out of gas and the predeploy reverts.
        pytest.param(40, True, False, id="percent_40"),
        pytest.param(60, True, False, id="percent_60"),
        pytest.param(80, True, False, id="percent_80"),
        pytest.param(100, True, False, id="percent_100"),
    ],
)
def test_verifier_subcall_starved_out_of_gas(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    request_class: PQRequestClass,
    percent: int,
    verifier_accessed: bool,
    uses_all_gas: bool,
) -> None:
    """
    Give a registration too little gas for its call to `LEANXMSS_VERIFIER`:
    it runs out at the call, or the verifier runs out with or without gas
    left for the predeploy to revert. The registration fails and queues
    nothing, and the same calldata is accepted once it has enough gas.
    """
    predeploy = request_class.system_contract_address
    request = request_class.from_index(1)
    gas_slot = 0x100
    storage = Storage()
    gas_given = Op.MLOAD(Op.CALLDATASIZE)
    registration = Op.CALL(
        gas_given, predeploy, 0, 0, Op.CALLDATASIZE, 0, 0, address_warm=False
    )
    # The first call measures a cold verifier call, the same one that the
    # predeploy makes. The second gives the whole registration at most that
    # much gas, so the verifier cannot finish.
    code = Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE) + Conditional(
        condition=Op.SLOAD(gas_slot),
        if_true=Op.MSTORE(
            Op.CALLDATASIZE,
            Op.DIV(Op.MUL(Op.SLOAD(gas_slot), percent), 100),
        )
        + Op.GAS
        + registration
        + Op.GAS
        # Stack: gas after the call, the call's result, gas before the call.
        + Op.SSTORE(storage.store_next(0), Op.SWAP1)
        + Op.SSTORE(
            storage.store_next(uses_all_gas),
            Op.EQ(
                Op.ADD(gas_given, (registration + Op.GAS).gas_cost(fork)),
                Op.SWAP1 + Op.SUB,
            ),
        )
        + Op.SSTORE(storage.store_next(0), Op.RETURNDATASIZE)
        + Op.SSTORE(gas_slot, 0),
        if_false=CodeGasMeasure(
            code=Op.STATICCALL(
                Op.GAS, Spec.LEANXMSS_VERIFIER, 0, Op.CALLDATASIZE, 0, 0
            ),
            extra_stack_items=1,
            sstore_key=gas_slot,
        ),
    )
    relay_addr = pre.deploy_contract(code, storage=storage.canary())
    sender = pre.fund_eoa()
    record = request.with_source_address(sender)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=sender,
                        to=relay_addr,
                        data=verifier_calldata(request),
                    )
                ],
            ),
            Block(
                txs=[
                    Transaction(
                        sender=sender,
                        to=relay_addr,
                        data=request.calldata,
                        expected_receipt=TransactionReceipt(logs=[]),
                    )
                ],
                header_verify=Header(requests_hash=Requests()),
                # The verifier is listed only if the starved call reached it.
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        predeploy: BalAccountExpectation(
                            balance_changes=[],
                            storage_changes=[],
                        ),
                        Spec.LEANXMSS_VERIFIER: (
                            BalAccountExpectation.empty()
                            if verifier_accessed
                            else None
                        ),
                    }
                ),
            ),
            Block(
                txs=[
                    Transaction(
                        sender=sender,
                        to=predeploy,
                        data=request.calldata,
                        expected_receipt=TransactionReceipt(
                            logs=registration_logs(predeploy, record)
                        ),
                    )
                ],
                header_verify=Header(requests_hash=Requests(record)),
            ),
        ],
        post={
            relay_addr: Account(storage=storage),
            predeploy: Account(balance=0, storage=record_storage(record, 0)),
        },
    )


@pytest.mark.pre_alloc_mutable
@with_both_registrations
def test_system_call_accepts_value(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
) -> None:
    """
    The predeploy dispatches `SYSTEM_ADDRESS` before the non-system
    `CALLVALUE != 0` guard: a call from `SYSTEM_ADDRESS` carrying ETH succeeds
    both on the non-empty short-circuit path (setting `INHIBITOR` and
    preserving the queue) and on the empty dequeue path (clearing `INHIBITOR`
    and returning the encoded records).
    """
    predeploy = request_class.system_contract_address
    seeded = seeded_records(request_class, 2)
    expected_return = b"".join(bytes(r) for r in seeded)
    expected_hash = int.from_bytes(keccak256(expected_return), "big")
    pre.update_account(predeploy, storage=queue_storage(seeded))

    storage = Storage()
    code = Bytecode(
        # 1. Non-empty system call with value=1 short-circuits and sets
        # INHIBITOR without touching the queued records.
        Op.MSTORE8(0, 0x01)
        + Op.SSTORE(
            storage.store_next(1),
            Op.CALL(Op.GAS, predeploy, 1, 0, 1, 0, 0),
        )
        + Op.SSTORE(storage.store_next(0), Op.RETURNDATASIZE)
        # 2. Empty system call with value=2 clears INHIBITOR and returns the
        # two preserved records directly.
        + Op.SSTORE(
            storage.store_next(1),
            Op.CALL(Op.GAS, predeploy, 2, 0, 0, 0, 0),
        )
        + Op.SSTORE(
            storage.store_next(len(expected_return)), Op.RETURNDATASIZE
        )
        + Op.RETURNDATACOPY(0, 0, Op.RETURNDATASIZE)
        + Op.SSTORE(
            storage.store_next(expected_hash),
            Op.SHA3(0, Op.RETURNDATASIZE),
        )
    )
    sys_addr = Address(Spec.SYSTEM_ADDRESS)
    pre[sys_addr] = Account(code=code, balance=3, storage=storage.canary())

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=pre.fund_eoa(),
                        to=sys_addr,
                        expected_receipt=TransactionReceipt(
                            logs=[
                                transfer_log(sys_addr, predeploy, 1),
                                transfer_log(sys_addr, predeploy, 2),
                            ]
                        ),
                    )
                ],
                # The synthetic call already drained the queue, so the
                # end-of-block protocol call sees an empty queue.
                header_verify=Header(requests_hash=Requests()),
            )
        ],
        post={
            sys_addr: Account(storage=storage, balance=0),
            predeploy: Account(
                balance=3,
                storage={
                    slot: value
                    for slot, value in queue_storage(seeded).items()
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
def test_system_call_non_empty_calldata_short_circuits(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
) -> None:
    """
    A system call with non-empty calldata short-circuits before reading the
    queue: it sets `INHIBITOR`, returns empty data, preserves queued items
    and pointers, and blocks subsequent user registrations until the next
    empty system call clears `INHIBITOR` and dequeues the preserved items in
    FIFO order.
    """
    predeploy = request_class.system_contract_address
    head = 2
    seeded = seeded_records(request_class, 3)
    pre.update_account(predeploy, storage=queue_storage(seeded, head=head))

    # Relay placed at SYSTEM_ADDRESS issues two non-empty system calls in one
    # block (first 1 byte, then 128 bytes); both must return empty data.
    sys_relay_calls = (
        RelayCall(b"\x01", 0, success=True),
        RelayCall(bytes(128), 0, success=True),
    )
    sys_made = relay(predeploy, *sys_relay_calls)
    sys_addr = Address(Spec.SYSTEM_ADDRESS)
    pre[sys_addr] = Account(
        code=sys_made.code,
        storage=sys_made.storage.canary(),
    )

    # A user registration submitted after the short-circuit must revert on the
    # inhibitor without reaching the verifier.
    user_req = request_class.from_index(0)
    blocked_relay, blocked_made = deploy_relay(
        pre, predeploy, RelayCall(user_req.calldata, 0, success=False)
    )
    # After block 1's end-of-block empty system call clears the inhibitor and
    # drains the preserved backlog, block 2's registration queues at index 0.
    resumed_relay, resumed_made = deploy_relay(
        pre, predeploy, RelayCall(user_req.calldata, 0, success=True)
    )
    resumed_record = user_req.with_source_address(resumed_relay)
    sender = pre.fund_eoa()

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[
                    Transaction(
                        sender=sender,
                        to=sys_addr,
                        data=sys_made.calldata,
                        expected_receipt=TransactionReceipt(logs=[]),
                    ),
                    Transaction(
                        sender=sender,
                        to=blocked_relay,
                        data=blocked_made.calldata,
                        expected_receipt=TransactionReceipt(logs=[]),
                    ),
                ],
                # End-of-block empty system call (index 3) clears INHIBITOR
                # and dequeues the 3 preserved records.
                header_verify=Header(requests_hash=Requests(*seeded)),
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
                                    request_class.queue_head_slot,
                                    (3, 0),
                                ),
                                BalStorageSlot.from_changes(
                                    request_class.queue_tail_slot,
                                    (3, 0),
                                ),
                            ]
                        ),
                        Spec.LEANXMSS_VERIFIER: None,
                    }
                ),
            ),
            Block(
                txs=[
                    Transaction(
                        sender=sender,
                        to=resumed_relay,
                        data=resumed_made.calldata,
                        expected_receipt=TransactionReceipt(
                            logs=registration_logs(predeploy, resumed_record)
                        ),
                    )
                ],
                header_verify=Header(requests_hash=Requests(resumed_record)),
            ),
        ],
        post={
            sys_addr: Account(storage=sys_made.storage, balance=0),
            blocked_relay: Account(storage=blocked_made.storage, balance=0),
            resumed_relay: Account(storage=resumed_made.storage, balance=0),
            predeploy: Account(
                balance=0,
                storage={
                    slot: value
                    for slot, value in (
                        queue_storage(seeded, head=head)
                        | record_storage(resumed_record, 0)
                    ).items()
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
    The addresses on either side of the system address are ordinary callers:
    empty calldata and one-byte calls revert (neither dequeuing nor setting
    the inhibitor), and a zero-value registration is queued under the
    caller's address.
    """
    predeploy = request_class.system_contract_address
    request = request_class.from_index(0)
    made = relay(
        predeploy,
        RelayCall(b"", 0, success=False),
        RelayCall(b"", 1, success=False),
        RelayCall(b"\x01", 0, success=False),
        RelayCall(request.calldata, 0, success=True),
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
            caller: Account(storage=made.storage, balance=made.kept),
            predeploy: Account(balance=0, storage=record_storage(record, 0)),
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

    new_requests = [request_class.from_index(i) for i in range(2)]
    interaction = SystemContractInteractionContract(
        requests=new_requests
    ).update_pre(pre)
    relay_addr = interaction.request_source_address
    assert relay_addr is not None
    new_records = [
        request.with_source_address(relay_addr) for request in new_requests
    ]
    late_sender = pre.fund_eoa()
    late_request = request_class.from_index(2)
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
                        value=0,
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
        post={predeploy: Account(balance=0)},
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
    request_class: type[QueuedSystemContractRequest],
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
        request_class.from_index(i + 1).with_source_address(sender)
        for i in range(count + 1)
    ]
    for index, request in enumerate(requests):
        assert all(record_storage(request, index).values())
    txs = [
        Transaction(
            sender=sender,
            to=predeploy,
            value=0,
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
        post = {predeploy: Account(balance=0)}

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
