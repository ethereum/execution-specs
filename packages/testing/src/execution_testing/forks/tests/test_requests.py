"""Test the request classes each fork defines."""

import pytest
from pydantic import ValidationError

from execution_testing.base_types import Address
from execution_testing.vm import Op

from ..forks.eips.amsterdam.eip_8282 import (
    BuilderDepositRequest,
    BuilderExitRequest,
)
from ..forks.eips.bogota.eip_8483 import (
    CONSOLIDATION_PREFIX,
    LEANXMSS_VERIFIER_PREDEPLOY_ADDRESS,
    LEANXMSS_VERIFIER_PREDEPLOY_BYTECODE,
    BuilderPQRegistrationRequest,
    ValidatorPQRegistrationRequest,
)
from ..forks.eips.prague.eip_7002 import WithdrawalRequest
from ..forks.eips.prague.eip_7251 import ConsolidationRequest
from ..forks.forks import Bogota
from ..helpers import ALL_FORKS, get_forks
from ..requests import (
    FeeSystemContractRequest,
    QueuedSystemContractRequest,
    SystemContractRequest,
)

REQUEST_CLASSES: list[type[SystemContractRequest]] = sorted(
    {
        cls
        for fork in ALL_FORKS
        for cls in fork.system_contract_request_types()
    },
    key=lambda cls: cls.type,
)
QUEUED_REQUEST_CLASSES: list[type[QueuedSystemContractRequest]] = [
    cls
    for cls in REQUEST_CLASSES
    if issubclass(cls, QueuedSystemContractRequest)
]
FEE_REQUEST_CLASSES: list[type[FeeSystemContractRequest]] = [
    cls
    for cls in QUEUED_REQUEST_CLASSES
    if issubclass(cls, FeeSystemContractRequest)
]
FEELESS_QUEUED_REQUEST_CLASSES: list[type[QueuedSystemContractRequest]] = [
    cls
    for cls in QUEUED_REQUEST_CLASSES
    if not issubclass(cls, FeeSystemContractRequest)
]


def test_request_types_are_unique() -> None:
    """Each request class owns one request type byte."""
    types = [cls.type for cls in REQUEST_CLASSES]
    assert types == sorted(types) and len(set(types)) == len(types)


def test_latest_fork_lists_every_request_class() -> None:
    """The newest fork lists every request class any fork defines."""
    assert set(get_forks()[-1].system_contract_request_types()) == set(
        REQUEST_CLASSES
    )


def test_queued_request_classes_partition_into_fee_and_feeless() -> None:
    """Every queued request class either charges a fee or is fee-less."""
    assert set(FEE_REQUEST_CLASSES) == {
        WithdrawalRequest,
        ConsolidationRequest,
        BuilderDepositRequest,
        BuilderExitRequest,
    }
    assert set(FEELESS_QUEUED_REQUEST_CLASSES) == {
        ValidatorPQRegistrationRequest,
        BuilderPQRegistrationRequest,
    }
    assert set(FEE_REQUEST_CLASSES) | set(FEELESS_QUEUED_REQUEST_CLASSES) == (
        set(QUEUED_REQUEST_CLASSES)
    )
    assert not (set(FEE_REQUEST_CLASSES) & set(FEELESS_QUEUED_REQUEST_CLASSES))


@pytest.mark.parametrize("request_class", QUEUED_REQUEST_CLASSES)
def test_from_index_request_serializes(
    request_class: type[QueuedSystemContractRequest],
) -> None:
    """A request built from an index has calldata and request bytes."""
    request = request_class.from_index(1)
    assert len(bytes(request)) > 0
    assert len(request.calldata) > 0
    if isinstance(request, FeeSystemContractRequest):
        assert request.value >= request.fee
    else:
        assert request.value == 0


@pytest.mark.parametrize("request_class", QUEUED_REQUEST_CLASSES)
def test_record_slots_follow_the_queue_layout(
    request_class: type[QueuedSystemContractRequest],
) -> None:
    """Records occupy consecutive slot runs from the queue offset."""
    width = request_class.slots_per_request
    assert request_class.record_slots(0, 1) == list(range(4, 4 + width))
    assert request_class.record_slots(2, 2) == list(
        range(4 + 2 * width, 4 + 4 * width)
    )


@pytest.mark.parametrize("request_class", FEE_REQUEST_CLASSES)
def test_enqueue_fees_by_processing_mode(
    request_class: type[FeeSystemContractRequest],
) -> None:
    """Fees rise within a block only for call-processed queues."""
    assert request_class.header_slots() == [0, 1, 2, 3]
    assert request_class.empty_block_bal_item_count() == 5
    target = request_class.target_per_block
    fees = request_class.get_enqueue_fees(target + 3)
    if request_class.excess_fee_processing == "block":
        assert fees == [request_class.get_fee(0)] * (target + 3)
    elif request_class.excess_fee_processing == "call":
        assert fees[: target + 1] == [request_class.get_fee(0)] * (target + 1)
        assert fees[target + 1 :] == [
            request_class.get_fee(1),
            request_class.get_fee(2),
        ]
    else:
        raise ValueError(request_class.excess_fee_processing)


@pytest.mark.parametrize("request_class", FEE_REQUEST_CLASSES)
def test_enqueue_state_gas_counts_the_record(
    request_class: type[FeeSystemContractRequest],
) -> None:
    """
    `enqueue_state_gas` charges every record slot when no calldata word
    is zero, only the source slot when they all are, and two more for
    the first request of a block.
    """
    fork = get_forks()[-1]
    slot = Op.SSTORE(new_value=1).state_cost(fork)
    assert slot > 0
    full = request_class.from_index(1).copy(
        calldata_modifier=lambda data: b"\xff" * len(data)
    )
    blank = request_class.from_index(1).copy(
        calldata_modifier=lambda data: bytes(len(data))
    )
    records_source = "source_address" in request_class.model_fields
    assert full.enqueue_state_gas(fork, first_in_block=False) == (
        request_class.slots_per_request * slot
    )
    assert blank.enqueue_state_gas(fork, first_in_block=False) == (
        slot if records_source else 0
    )
    assert full.enqueue_state_gas(fork, first_in_block=True) == (
        (request_class.slots_per_request + 2) * slot
    )


@pytest.mark.parametrize("request_class", FEELESS_QUEUED_REQUEST_CLASSES)
def test_feeless_queued_header_and_value(
    request_class: type[QueuedSystemContractRequest],
) -> None:
    """A fee-less queue carries zero value and leaves slot 1 unused."""
    assert request_class.header_slots() == [0, 2, 3]
    assert request_class.empty_block_bal_item_count() == 4
    assert request_class.from_index(0).value == 0


def test_eip8483_leanxmss_verifier_pre_allocation() -> None:
    """
    Bogota pre-allocates the standalone leanXMSS verifier in both state and
    blockchain genesis maps, keeps the two queues blockchain-only, and does
    not register the verifier as a system-call contract.
    """
    state_alloc = Bogota.pre_allocation()
    blockchain_alloc = Bogota.pre_allocation_blockchain()
    verifier_account = {
        "nonce": 1,
        "code": LEANXMSS_VERIFIER_PREDEPLOY_BYTECODE,
    }
    assert state_alloc[LEANXMSS_VERIFIER_PREDEPLOY_ADDRESS] == verifier_account
    assert (
        blockchain_alloc[LEANXMSS_VERIFIER_PREDEPLOY_ADDRESS]
        == verifier_account
    )
    verifier = Address(LEANXMSS_VERIFIER_PREDEPLOY_ADDRESS)
    assert verifier not in Bogota.system_contracts()
    assert verifier not in Bogota.system_contract_call_phases()
    for request_class in (
        ValidatorPQRegistrationRequest,
        BuilderPQRegistrationRequest,
    ):
        addr_int = int.from_bytes(request_class.system_contract_address, "big")
        assert addr_int not in state_alloc
        assert addr_int in blockchain_alloc


def test_eip8483_validator_registration_and_consolidation_layout() -> None:
    """
    Validator registrations carry 2,394-byte calldata with big-endian
    `sweep_threshold` and dequeue 150-byte records with little-endian
    `sweep_threshold`; consolidations carry 128-byte PoP-less calldata with a
    32-byte zero prefix and zero `sweep_threshold`.
    """
    reg = ValidatorPQRegistrationRequest.from_index(1)
    assert not reg.is_consolidation
    assert reg.value == 0
    assert len(reg.calldata) == 2394
    assert len(bytes(reg)) == 150
    assert reg.sweep_threshold == 0x1234
    assert reg.calldata[128:130] == b"\x12\x34"
    assert bytes(reg)[148:150] == b"\x34\x12"

    cons = ValidatorPQRegistrationRequest.consolidation_from_index(0)
    assert cons.is_consolidation
    assert cons.signature is None
    assert cons.value == 0
    assert len(cons.calldata) == 128
    assert cons.calldata[48:80] == CONSOLIDATION_PREFIX
    assert len(bytes(cons)) == 150
    assert bytes(cons)[148:150] == bytes(2)

    with pytest.raises(ValidationError):
        cons.copy(sweep_threshold=0x1234)

    # `sweep_threshold` is a uint16 (0..65535); reject bools, raw bytes, and
    # out-of-range integers.
    for bad in (-1, 0x10000, True, b"\x12\x34"):
        with pytest.raises(ValidationError):
            reg.copy(sweep_threshold=bad)

    for eth, expected_be, expected_le in (
        (0, b"\x00\x00", b"\x00\x00"),
        (1, b"\x00\x01", b"\x01\x00"),
        (32, b"\x00\x20", b"\x20\x00"),
        (0x1234, b"\x12\x34", b"\x34\x12"),
        (0xFFFF, b"\xff\xff", b"\xff\xff"),
    ):
        copied = reg.copy(sweep_threshold=eth)
        assert copied.calldata[128:130] == expected_be
        assert bytes(copied)[148:150] == expected_le
        assert copied.copy().sweep_threshold == eth

    # Direct assignment to frozen payload fields is rejected while keeping
    # `valid` and `source_address` mutable.
    with pytest.raises(ValidationError):
        cons.sweep_threshold = 1  # type: ignore[misc, assignment]
    assert cons.sweep_threshold == 0
    for bad in (-1, 0x10000, True, b"\x12\x34"):
        with pytest.raises(ValidationError):
            reg.sweep_threshold = bad  # type: ignore[misc, assignment]
    assert reg.sweep_threshold == 0x1234
    mutable = reg.copy()
    mutable.source_address = Address(1)
    mutable.valid = False
    assert mutable.source_address == Address(1) and not mutable.valid
    assert ValidatorPQRegistrationRequest.model_config.get("extra") == "forbid"

    # `from_index` always produces a non-zero, non-palindromic sweep_threshold.
    for idx in (*range(1024), 0xEDCD):
        threshold = int(
            ValidatorPQRegistrationRequest.from_index(idx).sweep_threshold
        )
        assert 1 <= threshold <= 0xFFFF
        assert (threshold >> 8) != (threshold & 0xFF)

    # Contradictory signature/prefix combinations are rejected when valid=True
    # and allowed when valid=False for explicit negative descriptors.
    with pytest.raises(ValidationError):
        ValidatorPQRegistrationRequest(
            validator_pubkey=reg.validator_pubkey,
            pq_data=reg.pq_data,
        )
    invalid_cons = ValidatorPQRegistrationRequest(
        validator_pubkey=reg.validator_pubkey,
        pq_data=reg.pq_data,
        valid=False,
    )
    assert len(invalid_cons.calldata) == 128

    zero_prefixed_pq = CONSOLIDATION_PREFIX + bytes(reg.pq_data)[32:]
    with pytest.raises(ValidationError):
        reg.copy(pq_data=zero_prefixed_pq)
    invalid_reg = reg.copy(pq_data=zero_prefixed_pq, valid=False)
    assert len(invalid_reg.calldata) == 2394

    builder_reg = BuilderPQRegistrationRequest.from_index(1)
    assert builder_reg.value == 0
    assert len(builder_reg.calldata) == 2352
    assert len(bytes(builder_reg)) == 108
    # Validator and builder proofs come from distinct role-separated keys.
    assert bytes(builder_reg.pq_data) != bytes(reg.pq_data)[:40]
