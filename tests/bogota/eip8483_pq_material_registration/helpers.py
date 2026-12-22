"""Helpers shared by the EIP-8483 tests."""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest
from execution_testing import (
    Address,
    Alloc,
    BuilderPQRegistrationRequest,
    Bytecode,
    Op,
    QueuedSystemContractRequest,
    Storage,
    TransactionLog,
    ValidatorPQRegistrationRequest,
    keccak256,
)

PQRequest = ValidatorPQRegistrationRequest | BuilderPQRegistrationRequest
"""Either PQ registration request instance."""

PQRequestClass = (
    type[ValidatorPQRegistrationRequest] | type[BuilderPQRegistrationRequest]
)
"""Either request class, both of which build requests from a proof."""

VALIDATOR_POP_DOMAIN = bytes(
    keccak256(b"leanXMSS validator registration proof of possession v1")
)
"""Domain separator hashed into validator proof-of-possession messages."""

BUILDER_POP_DOMAIN = bytes(
    keccak256(b"leanXMSS builder registration proof of possession v1")
)
"""Domain separator hashed into builder proof-of-possession messages."""

LEGACY_POP_DOMAIN = bytes(
    keccak256(b"leanXMSS registration proof of possession v1")
)
"""Former devnet-1 shared PoP domain separator, now rejected by both queues."""

VERIFY_SELECTOR = bytes(keccak256(b"verify(bytes,bytes,bytes)"))[:4]
"""Solidity ABI selector for the standalone leanXMSS verifier."""

VERIFIER_CALLDATA_SIZE = 2596
"""Canonical ABI-padded calldata size sent to the standalone verifier."""

# Former devnet-1 fixed fee (0.0005 ETH), retained as a concrete non-zero
# value in negative tests that reject ETH transfers.
REJECTED_ETH_VALUES: tuple[int, ...] = (1, 500_000_000_000_000, 10**18)

PQ_REQUEST_CLASSES: tuple[PQRequestClass, ...] = (
    ValidatorPQRegistrationRequest,
    BuilderPQRegistrationRequest,
)
"""The request classes of the two registration predeploys."""

with_both_registrations = pytest.mark.with_all_system_contract_request_types(
    selector=lambda request_class: request_class in PQ_REQUEST_CLASSES
)
"""Parametrize a test with the validator and the builder request classes."""

FACTORY_DEPLOYMENT_NAMES: dict[PQRequestClass, str] = {
    ValidatorPQRegistrationRequest: "validator_pq_registration",
    BuilderPQRegistrationRequest: "builder_pq_registration",
}
"""The prefix of each predeploy's `*_factory_deploy.json` file."""


def pop_domain(request_class: PQRequestClass) -> bytes:
    """Return the role-specific proof-of-possession domain for a contract."""
    if request_class is ValidatorPQRegistrationRequest:
        return VALIDATOR_POP_DOMAIN
    if request_class is BuilderPQRegistrationRequest:
        return BUILDER_POP_DOMAIN
    raise TypeError(f"unsupported request class {request_class}")


def factory_deployment_path(request_class: PQRequestClass) -> Path:
    """
    Return the file with the EIP-7997 factory deployment of
    `request_class`'s predeploy, which has the init code of sys-asm.
    """
    name = FACTORY_DEPLOYMENT_NAMES[request_class]
    return Path(__file__).parent / f"{name}_factory_deploy.json"


def leanxmss_verifier_factory_deployment_path() -> Path:
    """
    Return the file with the EIP-7997 factory deployment of the standalone
    leanXMSS verifier.
    """
    return Path(__file__).parent / "leanxmss_verifier_factory_deploy.json"


def cross_role_calldata(
    request_class: PQRequestClass, index: int = 0
) -> bytes:
    """
    Reframe a valid proof of the opposite role into `request_class`'s exact
    registration calldata length so it reaches `LEANXMSS_VERIFIER` and fails
    on domain separation rather than calldata length.
    """
    if request_class is ValidatorPQRegistrationRequest:
        builder_req = BuilderPQRegistrationRequest.from_index(index)
        assert bytes(builder_req.pq_data)[:32] != bytes(32)
        payload = (
            bytes(builder_req.builder_pubkey)
            + bytes(builder_req.pq_data)
            + bytes(40)
            + (0x1234).to_bytes(2, "big")
            + bytes(builder_req.signature)
        )
        assert len(payload) == 2394
        return payload
    if request_class is BuilderPQRegistrationRequest:
        val_req = ValidatorPQRegistrationRequest.from_index(index)
        assert val_req.signature is not None
        payload = (
            bytes(val_req.validator_pubkey)
            + bytes(val_req.pq_data)[:40]
            + bytes(val_req.signature)
        )
        assert len(payload) == 2352
        return payload
    raise TypeError(f"unsupported request class {request_class}")


def _load_negative_request(
    request_class: PQRequestClass, key: str
) -> PQRequest:
    """Build a registration request from a vector in `negative_pop_vectors`."""
    raw = json.loads(
        (Path(__file__).parent / "negative_pop_vectors.json").read_text()
    )[key]
    bls_pubkey = bytes.fromhex(raw["blsPubkey"].removeprefix("0x"))
    xmss_pubkey = bytes.fromhex(raw["xmssPubkey"].removeprefix("0x"))
    signature = bytes.fromhex(raw["signature"].removeprefix("0x"))
    if request_class is ValidatorPQRegistrationRequest:
        return ValidatorPQRegistrationRequest(
            validator_pubkey=bls_pubkey,
            pq_data=xmss_pubkey + bytes(40),
            sweep_threshold=0x1234,
            signature=signature,
        )
    if request_class is BuilderPQRegistrationRequest:
        return BuilderPQRegistrationRequest(
            builder_pubkey=bls_pubkey,
            pq_data=xmss_pubkey,
            signature=signature,
        )
    raise TypeError(f"unsupported request class {request_class}")


def legacy_shared_domain_request(request_class: PQRequestClass) -> PQRequest:
    """
    Build a registration request carrying a chain-1 proof signed under the
    former devnet-1 shared `LEGACY_POP_DOMAIN`, framed to `request_class`'s
    exact calldata length.
    """
    return _load_negative_request(request_class, "legacySharedDomainChain1")


def wrong_chain_request(request_class: PQRequestClass) -> PQRequest:
    """
    Build a registration request carrying a valid role-domain proof signed for
    chain ID 2 (rejected on chain ID 1).
    """
    key = (
        "validatorChain2"
        if request_class is ValidatorPQRegistrationRequest
        else "builderChain2"
    )
    return _load_negative_request(request_class, key)


def verifier_calldata(
    request: PQRequest, *, chain_id: int = 1, domain: bytes | None = None
) -> bytes:
    """
    Return the canonical 2,596-byte ABI payload the registration predeploys
    send to the standalone leanXMSS verifier for `request`.
    """
    assert request.signature is not None, (
        "consolidations do not invoke the leanXMSS verifier"
    )
    raw = request.calldata
    bls_pubkey = raw[:48]
    xmss_pubkey = raw[48:88]
    sig = bytes(request.signature)
    assert len(sig) == 2264
    active_domain = pop_domain(type(request)) if domain is None else domain
    m0 = bytes(
        keccak256(
            active_domain
            + chain_id.to_bytes(32, "big")
            + bls_pubkey
            + xmss_pubkey
        )
    )
    message = m0 + bytes(8)
    payload = (
        VERIFY_SELECTOR
        + (0x60).to_bytes(32, "big")
        + (0xC0).to_bytes(32, "big")
        + (0x120).to_bytes(32, "big")
        + len(xmss_pubkey).to_bytes(32, "big")
        + xmss_pubkey
        + bytes(24)
        + len(message).to_bytes(32, "big")
        + message
        + bytes(24)
        + len(sig).to_bytes(32, "big")
        + sig
        + bytes(8)
    )
    assert len(payload) == VERIFIER_CALLDATA_SIZE
    return payload


def log_data(record: QueuedSystemContractRequest) -> bytes:
    """
    Return the `LOG0` payload emitted when `record` is queued.

    Validator registrations emit `sweep_threshold` big-endian (matching
    calldata and storage), whereas `bytes(record)` encodes it little-endian
    (matching the SSZ `uint16` dequeue output).
    """
    if isinstance(record, ValidatorPQRegistrationRequest):
        return (
            bytes(record.source_address)
            + bytes(record.validator_pubkey)
            + bytes(record.pq_data)
            + record.sweep_threshold.to_bytes(2, "big")
        )
    if isinstance(record, BuilderPQRegistrationRequest):
        return bytes(record)
    raise TypeError(f"unsupported request type {type(record)}")


def record_storage(
    record: QueuedSystemContractRequest, queue_index: int
) -> dict[int, int]:
    """
    Return the slots the predeploy writes for `record` at `queue_index`.

    For validators, slot 0 packs `sweep_threshold (2 B BE) ++ 0x00 * 10 ++
    source_address (20 B)` and slots 1..4 pack `validator_pubkey ++ pq_data`
    (128 B across 4 full slots). For builders, slot 0 holds `source_address`
    right-aligned and slots 1..3 pack `builder_pubkey ++ pq_data` (88 B,
    right-padded with 8 zero bytes in slot 3). The proof of possession is
    never stored.
    """
    if isinstance(record, ValidatorPQRegistrationRequest):
        slot0 = int.from_bytes(
            record.sweep_threshold.to_bytes(2, "big")
            + bytes(10)
            + bytes(record.source_address),
            "big",
        )
        data = bytes(record.validator_pubkey) + bytes(record.pq_data)
    elif isinstance(record, BuilderPQRegistrationRequest):
        slot0 = int.from_bytes(bytes(record.source_address), "big")
        data = bytes(record.builder_pubkey) + bytes(record.pq_data)
    else:
        raise TypeError(f"unsupported request type {type(record)}")
    # Right-pad the final slot with zeros (`ljust` does not truncate,
    # so assert the payload fits in the remaining slots).
    data_width = 32 * (record.slots_per_request - 1)
    words = data.ljust(data_width, b"\0")
    assert len(words) == data_width
    values = [slot0] + [
        int.from_bytes(words[i : i + 32], "big")
        for i in range(0, len(words), 32)
    ]
    return dict(zip(record.record_slots(queue_index, 1), values, strict=True))


def seeded_records(
    request_class: type[QueuedSystemContractRequest], count: int
) -> list[QueuedSystemContractRequest]:
    """
    Return `count` records to put in a predeploy's pre-state, none of them
    from a source that registers in the tests. Each has a source of its own,
    so they all differ, even the builder ones that share a proof.
    """
    return [
        request_class.from_index(index).with_source_address(
            Address(0x5EED0000 + index)
        )
        for index in range(count)
    ]


def queue_storage(
    records: Sequence[QueuedSystemContractRequest], *, head: int = 0
) -> dict[int, int]:
    """
    Return the storage of a queue whose items from `head` on are `records`,
    leaving out the slots that hold zero.
    """
    request_class = type(records[0])
    storage = {
        request_class.queue_head_slot: head,
        request_class.queue_tail_slot: head + len(records),
    }
    for index, record in enumerate(records, start=head):
        storage |= record_storage(record, index)
    return {slot: value for slot, value in storage.items() if value != 0}


def registration_logs(
    predeploy: Address, *records: QueuedSystemContractRequest
) -> list[TransactionLog]:
    """
    Return the anonymous `LOG0` logs emitted when queuing `records` (each
    leaving the proof out and encoding validator `sweep_threshold` big-endian).
    """
    return [
        TransactionLog(address=predeploy, topics=[], data=log_data(record))
        for record in records
    ]


@dataclass(frozen=True)
class RelayCall:
    """
    A call that a relay makes to a predeploy, and how it has to end.

    Every non-system call returns empty data, whether it succeeds or reverts.
    """

    data: bytes
    value: int
    success: bool
    gas: int | None = None


@dataclass(frozen=True)
class Relay:
    """The code of a relay that makes `calls`, with what it stores."""

    code: Bytecode
    storage: Storage
    calldata: bytes
    calls: tuple[RelayCall, ...]

    @property
    def funds(self) -> int:
        """Return the value the relay needs to make every call."""
        return sum(call.value for call in self.calls)

    @property
    def kept(self) -> int:
        """Return the value of the failing calls, which the relay keeps."""
        return sum(call.value for call in self.calls if not call.success)


def relay(predeploy: Address, *calls: RelayCall) -> Relay:
    """
    Return a relay that makes `calls` to `predeploy` in order, each with its
    data read from the transaction's calldata, and stores how each ended:
    whether it succeeded and the size of its return data (always zero).
    """
    storage = Storage()
    code = Bytecode()
    offset = 0
    for call in calls:
        size = len(call.data)
        gas = Op.GAS if call.gas is None else call.gas
        code += (
            Op.CALLDATACOPY(0, offset, size)
            + Op.SSTORE(
                storage.store_next(int(call.success)),
                Op.CALL(gas, predeploy, call.value, 0, size, 0, 0),
            )
            + Op.SSTORE(storage.store_next(0), Op.RETURNDATASIZE)
        )
        offset += size
    calldata = b"".join(call.data for call in calls)
    return Relay(code, storage, calldata, tuple(calls))


def deploy_relay(
    pre: Alloc, predeploy: Address, *calls: RelayCall
) -> tuple[Address, Relay]:
    """
    Deploy a relay that makes `calls`, funded for them and with its storage
    pre-set so that a slot that stays zero tells a failure from no call.
    """
    made = relay(predeploy, *calls)
    address = pre.deploy_contract(
        made.code, balance=made.funds, storage=made.storage.canary()
    )
    return address, made
