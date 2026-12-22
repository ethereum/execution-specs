"""Helpers shared by the EIP-8483 tests."""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest
from execution_testing import (
    Address,
    Alloc,
    BuilderPQRegistrationRequest,
    Bytecode,
    FeeSystemContractRequest,
    Op,
    Storage,
    TransactionLog,
    ValidatorPQRegistrationRequest,
    keccak256,
)

from ...amsterdam.eip7708_eth_transfer_logs.spec import transfer_log

PQRequest = ValidatorPQRegistrationRequest | BuilderPQRegistrationRequest
"""Either PQ registration request instance."""

PQRequestClass = (
    type[ValidatorPQRegistrationRequest] | type[BuilderPQRegistrationRequest]
)
"""Either request class, both of which build requests from a proof."""

POP_DOMAINS: dict[PQRequestClass, bytes] = {
    ValidatorPQRegistrationRequest: bytes(
        keccak256(b"leanXMSS validator registration proof of possession v1")
    ),
    BuilderPQRegistrationRequest: bytes(
        keccak256(b"leanXMSS builder registration proof of possession v1")
    ),
}
"""Domain separator each role hashes into its proof-of-possession message."""

VERIFY_SELECTOR = bytes(keccak256(b"verify(bytes,bytes,bytes)"))[:4]
"""Solidity ABI selector for the standalone leanXMSS verifier."""

VERIFIER_CALLDATA_SIZE = 2596
"""Canonical ABI-padded calldata size sent to the standalone verifier."""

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


def verifier_calldata(request: PQRequest, *, chain_id: int = 1) -> bytes:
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
    m0 = bytes(
        keccak256(
            POP_DOMAINS[type(request)]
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


def record_storage(
    record: FeeSystemContractRequest, queue_index: int
) -> dict[int, int]:
    """
    Return the slots the predeploy writes for `record` at `queue_index`.

    For validators, slot 0 packs `sweep_threshold (2 B, big-endian) ++
    0x00 * 10 ++ source_address (20 B)` and slots 1..4 pack
    `validator_pubkey ++ pq_data` (128 B across 4 full slots). For builders,
    slot 0 holds `source_address` right-aligned and slots 1..3 pack
    `builder_pubkey ++ pq_data` (88 B, right-padded with 8 zero bytes in slot
    3). The proof of possession is never stored.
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
    request_class: type[FeeSystemContractRequest], count: int
) -> list[FeeSystemContractRequest]:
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
    records: Sequence[FeeSystemContractRequest], *, head: int = 0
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


def log_data(record: FeeSystemContractRequest) -> bytes:
    """
    Return the data of the log the predeploy emits for `record`: the record
    as dequeued, but with a validator's `sweep_threshold` big-endian.
    """
    if isinstance(record, ValidatorPQRegistrationRequest):
        return bytes(record)[:-2] + record.sweep_threshold.to_bytes(2, "big")
    return bytes(record)


def registration_logs(
    predeploy: Address, *records: FeeSystemContractRequest
) -> list[TransactionLog]:
    """
    Return the logs of queuing `records`, each sent by its `source_address`
    with its fee: the fee's transfer (EIP-7708), then the anonymous log of
    the record, which leaves the proof out.
    """
    logs: list[TransactionLog] = []
    for record in records:
        if record.value:
            logs.append(
                transfer_log(record.source_address, predeploy, record.value)
            )
        logs.append(
            TransactionLog(address=predeploy, topics=[], data=log_data(record))
        )
    return logs


@dataclass(frozen=True)
class RelayCall:
    """
    A call that a relay makes to a predeploy, and how it has to end.

    A call with `fee` set is a fee query: it must return that fee. Any other
    call must return no data, whether it succeeds or reverts.
    """

    data: bytes
    value: int
    success: bool
    fee: int | None = None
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
    whether it succeeded, the size of its return data and, for a fee query,
    the fee it returned.
    """
    storage = Storage()
    code = Bytecode()
    offset = 0
    for call in calls:
        size = len(call.data)
        gas = Op.GAS if call.gas is None else call.gas
        success = int(call.success)
        if call.fee is None:
            code += Op.CALLDATACOPY(0, offset, size) + Op.SSTORE(
                storage.store_next(success),
                Op.CALL(gas, predeploy, call.value, 0, size, 0, 0),
            )
            return_size = 0
        else:
            assert size == 0, "a fee query has no calldata"
            code += Op.MSTORE(0, 0) + Op.SSTORE(
                storage.store_next(success),
                Op.CALL(gas, predeploy, call.value, 0, 0, 0, 32),
            )
            return_size = 32 if call.success else 0
        code += Op.SSTORE(storage.store_next(return_size), Op.RETURNDATASIZE)
        if call.fee is not None:
            code += Op.SSTORE(
                storage.store_next(call.fee if call.success else 0),
                Op.MLOAD(0),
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
