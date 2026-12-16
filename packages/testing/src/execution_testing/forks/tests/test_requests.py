"""Test the request classes each fork defines."""

import pytest
from pydantic import ValidationError

from execution_testing.base_types import Address

from ..forks.eips.bogota.eip_8483 import (
    CONSOLIDATION_PREFIX,
    LEANXMSS_VERIFIER_PREDEPLOY_ADDRESS,
    LEANXMSS_VERIFIER_PREDEPLOY_BYTECODE,
    BuilderPQRegistrationRequest,
    SweepThreshold,
    ValidatorPQRegistrationRequest,
)
from ..forks.forks import Bogota
from ..helpers import ALL_FORKS, get_forks
from ..requests import (
    DynamicFeeSystemContractRequest,
    FeeSystemContractRequest,
    FixedFeeSystemContractRequest,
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
QUEUED_REQUEST_CLASSES: list[type[FeeSystemContractRequest]] = [
    cls for cls in REQUEST_CLASSES if issubclass(cls, FeeSystemContractRequest)
]
DYNAMIC_FEE_REQUEST_CLASSES: list[type[DynamicFeeSystemContractRequest]] = [
    cls
    for cls in QUEUED_REQUEST_CLASSES
    if issubclass(cls, DynamicFeeSystemContractRequest)
]
FIXED_FEE_REQUEST_CLASSES: list[type[FixedFeeSystemContractRequest]] = [
    cls
    for cls in QUEUED_REQUEST_CLASSES
    if issubclass(cls, FixedFeeSystemContractRequest)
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


def test_queued_request_classes_partition_into_dynamic_and_fixed() -> None:
    """Every queued request class is either dynamic-fee or fixed-fee."""
    assert set(DYNAMIC_FEE_REQUEST_CLASSES) | set(
        FIXED_FEE_REQUEST_CLASSES
    ) == set(QUEUED_REQUEST_CLASSES)
    assert not (
        set(DYNAMIC_FEE_REQUEST_CLASSES) & set(FIXED_FEE_REQUEST_CLASSES)
    )


@pytest.mark.parametrize("request_class", QUEUED_REQUEST_CLASSES)
def test_from_index_request_serializes(
    request_class: type[FeeSystemContractRequest],
) -> None:
    """A request built from an index has calldata and request bytes."""
    request = request_class.from_index(1)
    assert len(bytes(request)) > 0
    assert len(request.calldata) > 0
    assert request.value >= request.fee


@pytest.mark.parametrize("request_class", QUEUED_REQUEST_CLASSES)
def test_record_slots_follow_the_queue_layout(
    request_class: type[FeeSystemContractRequest],
) -> None:
    """Records occupy consecutive slot runs from the queue offset."""
    width = request_class.slots_per_request
    assert request_class.record_slots(0, 1) == list(range(4, 4 + width))
    assert request_class.record_slots(2, 2) == list(
        range(4 + 2 * width, 4 + 4 * width)
    )
    assert request_class.empty_block_bal_item_count() == (
        1 + len(request_class.header_slots())
    )


@pytest.mark.parametrize("request_class", DYNAMIC_FEE_REQUEST_CLASSES)
def test_enqueue_fees_by_processing_mode(
    request_class: type[DynamicFeeSystemContractRequest],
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


@pytest.mark.parametrize("request_class", FIXED_FEE_REQUEST_CLASSES)
def test_fixed_fee_ignores_excess_and_count(
    request_class: type[FixedFeeSystemContractRequest],
) -> None:
    """A fixed-fee queue charges one constant fee and leaves slot 1 unused."""
    fee = request_class.fixed_fee
    assert fee > 0
    assert request_class.header_slots() == [0, 2, 3]
    assert request_class.empty_block_bal_item_count() == 4
    assert request_class.get_fee(0) == fee
    assert request_class.get_fee(100) == fee
    assert request_class.get_enqueue_fee(0, 0) == fee
    assert request_class.get_enqueue_fee(100, 100) == fee
    assert request_class.get_enqueue_fees(5) == [fee] * 5
    assert request_class.get_excess(100, 100) == 0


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
    Validator registrations carry 2,394-byte calldata with sweep_threshold and
    signature; consolidations carry 128-byte PoP-less calldata with a 32-byte
    zero prefix and zero sweep_threshold; both serialize to 150-byte records.
    """
    reg = ValidatorPQRegistrationRequest.from_index(1)
    assert not reg.is_consolidation
    assert len(reg.calldata) == 2394
    assert len(bytes(reg)) == 150
    assert reg.calldata[128:130] == bytes(reg.sweep_threshold)
    assert bytes(reg)[148:150] == bytes(reg.sweep_threshold)
    assert bytes(reg.sweep_threshold) != bytes(2)

    cons = ValidatorPQRegistrationRequest.consolidation_from_index(0)
    assert cons.is_consolidation
    assert cons.signature is None
    assert "fee" not in cons.model_fields_set
    assert len(cons.calldata) == 128
    assert cons.calldata[48:80] == CONSOLIDATION_PREFIX
    assert len(bytes(cons)) == 150
    assert bytes(cons)[148:150] == bytes(2)

    with pytest.raises(ValidationError):
        cons.copy(sweep_threshold=b"\x34\x12")

    # SweepThreshold rejects bare integers to avoid big-endian ETH mistakes
    # and exposes explicit little-endian encoding via `from_eth`.
    with pytest.raises(ValueError):
        SweepThreshold(1)
    with pytest.raises(ValueError):
        SweepThreshold(True)
    with pytest.raises(ValidationError):
        reg.copy(sweep_threshold=1)
    with pytest.raises(ValueError):
        SweepThreshold.from_eth(-1)
    with pytest.raises(ValueError):
        SweepThreshold.from_eth(0x10000)
    with pytest.raises(TypeError):
        SweepThreshold.from_eth(True)

    assert SweepThreshold.from_eth(0) == b"\x00\x00"
    assert SweepThreshold.from_eth(1) == b"\x01\x00"
    assert SweepThreshold.from_eth(0x1234) == b"\x34\x12"
    assert SweepThreshold.from_eth(0xFFFF) == b"\xff\xff"
    assert SweepThreshold(b"\x00\x01") != 1
    assert SweepThreshold(b"\x01\x00") != 1
    copied_reg = reg.copy(sweep_threshold=SweepThreshold.from_eth(0x1234))
    assert bytes(copied_reg.sweep_threshold) == b"\x34\x12"
    assert copied_reg.copy().sweep_threshold == b"\x34\x12"
    # `from_index` never wraps sweep_threshold to zero.
    assert bytes(
        ValidatorPQRegistrationRequest.from_index(0xEDCC).sweep_threshold
    ) != bytes(2)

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
    assert len(builder_reg.calldata) == 2352
    assert len(bytes(builder_reg)) == 108
