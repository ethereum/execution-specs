"""Test the request classes each fork defines."""

import pytest

from ..forks.eips.bogota.eip_8483 import (
    PROOFS_OF_POSSESSION,
    PQBuilderRegistrationRequest,
    PQValidatorRegistrationRequest,
    ProofOfPossession,
)
from ..helpers import ALL_FORKS, get_forks
from ..requests import FeeSystemContractRequest, SystemContractRequest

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


def test_request_types_are_unique() -> None:
    """Each request class owns one request type byte."""
    types = [cls.type for cls in REQUEST_CLASSES]
    assert types == sorted(types) and len(set(types)) == len(types)


def test_latest_fork_lists_every_request_class() -> None:
    """The newest fork lists every request class any fork defines."""
    assert set(get_forks()[-1].system_contract_request_types()) == set(
        REQUEST_CLASSES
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
    assert request_class.empty_block_bal_item_count() == 5


@pytest.mark.parametrize("request_class", QUEUED_REQUEST_CLASSES)
def test_enqueue_fees_by_processing_mode(
    request_class: type[FeeSystemContractRequest],
) -> None:
    """Fees rise within a block only for call-processed queues."""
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


@pytest.mark.parametrize(
    "request_class,calldata_size,record_size",
    [
        pytest.param(
            PQValidatorRegistrationRequest, 1668, 132, id="validator"
        ),
        pytest.param(PQBuilderRegistrationRequest, 1636, 100, id="builder"),
    ],
)
def test_pq_registration_sizes(
    request_class: type[FeeSystemContractRequest],
    calldata_size: int,
    record_size: int,
) -> None:
    """A registration has the calldata and record sizes of its contract."""
    request = request_class.from_index(0)
    assert len(request.calldata) == calldata_size
    assert len(bytes(request)) == record_size


def test_pq_registrations_from_index_differ() -> None:
    """
    Validator registrations from different indices differ, since the index
    is the unsigned part of `pq_data`. Builder registrations differ until the
    proofs repeat.
    """
    proof_count = len(PROOFS_OF_POSSESSION.proofs)
    validators = {
        bytes(PQValidatorRegistrationRequest.from_index(i))
        for i in range(2 * proof_count)
    }
    assert len(validators) == 2 * proof_count
    builders = {
        bytes(PQBuilderRegistrationRequest.from_index(i))
        for i in range(proof_count)
    }
    assert len(builders) == proof_count


def test_proofs_of_possession() -> None:
    """
    The proofs are for chain 1, where the tests run, and each is the entry
    of the file that its field says: the valid ones are at leaf 0 and the
    last of them ends in zeros, and of the four that the contracts reject
    only the one at leaf 1 isn't at leaf 0.
    """
    vectors = PROOFS_OF_POSSESSION

    def leaf_index(proof: ProofOfPossession) -> int:
        return int.from_bytes(bytes(proof.signature)[:4], "little")

    assert vectors.chain_id == 1
    # The fee tests queue 16 builder registrations that all differ.
    assert len(vectors.proofs) >= 16
    assert all(leaf_index(proof) == 0 for proof in vectors.proofs)
    assert bytes(vectors.proofs[-1].signature)[-16:] == bytes(16)
    assert leaf_index(vectors.wrong_leaf) == 1
    for rejected in (
        vectors.other_chain,
        vectors.not_codeword,
        vectors.wrong_root,
    ):
        assert leaf_index(rejected) == 0
