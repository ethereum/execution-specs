"""
Transaction-level gas settlement tests for
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

A frame transaction's payer-facing `gas_used` is the post-refund execution
usage held to the EIP-7976 calldata floor plus final attributed state gas.
Block accounting keeps the same state dimension but counts execution before
storage refunds, as required by EIP-7778.

A storage refill that a frame rollback returns to its owner — by an
atomic batch unroll or by the refilling frame's own revert — lands back
in the spent gas, not only in the restored per-frame receipt. The
state-dimension halves of those rollback scenarios are pinned in
`test_state_gas.py`.
"""

from typing import Any, Dict, List, Optional

import ethereum_rlp as rlp
import pytest
from ethereum_types.numeric import Uint
from execution_testing import (
    Account,
    Address,
    Alloc,
    Bytecode,
    Conditional,
    Fork,
    Frame,
    FrameOutcome,
    Header,
    Op,
    StateTestFiller,
    Transaction,
)

from tests.amsterdam.eip7708_eth_transfer_logs.spec import transfer_log

from .helpers import (
    APPROVE_ALL,
    blob_versioned_hashes,
    floor_binding_padding,
    floor_boundary_tx,
    floor_padding_code,
)
from .proof_helpers import DIGEST, protocol_verifier_proof, signed_digest
from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")

SLOT_CREATED = 0x01
"""
Storage slot the worker contract creates, clears, or returns to its
transaction-start value.
"""

SLOT_OWNER_USED = 0x06
"""Probe slot recording the creating frame's restored state gas attribution."""

SLOT_STATUS = 0x08
"""
Probe slot recording the rolled-back frame's receipt status, plus one so
the expected `FAILURE` readback is distinguishable from a slot never
written.
"""


@pytest.mark.parametrize(
    "with_state_write",
    [
        pytest.param(True, id="state_write"),
        pytest.param(False, id="no_state_write"),
    ],
)
@pytest.mark.parametrize(
    "floor_bound", [True, False], ids=["floor", "below_floor"]
)
@pytest.mark.parametrize(
    "sender_kind",
    [
        pytest.param("eoa", id="eoa_sender"),
        pytest.param("contract", id="contract_sender"),
    ],
)
def test_calldata_floor_with_state_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    with_state_write: bool,
    floor_bound: bool,
    sender_kind: str,
) -> None:
    """
    Bind the calldata floor on a transaction that also grows state.

    The floor is compared against the execution dimension alone, so a
    floor-bound transaction pays the floor plus its state gas in full:
    state growth never rides free under the data floor. The frame data
    is the fewest bytes that bind the floor, or one byte less in
    `below_floor`, where the execution dimension binds again. An EOA
    sender's proof frame counts toward the floor, while a contract
    sender carries none.
    """
    sender: Address
    if sender_kind == "eoa":
        sender = pre.fund_eoa()
        nonce = 0
        # The default code approves without drawing execution gas.
        verify_code = Bytecode()
    else:
        verify_code = Op.APPROVE(0, 0, Spec.APPROVE_EXECUTION_AND_PAYMENT)
        sender = pre.deploy_contract(code=verify_code, balance=10**18)
        nonce = 1
    write = Op.SSTORE(
        SLOT_CREATED, 1, key_warm=False, original_value=0, new_value=1
    )
    # Pad execution so the proof frame's bytes alone never bind the
    # floor. The sender seeds the warm set, so its balance reads are warm.
    padding = Op.POP(Op.BALANCE(address=sender, address_warm=True)) * 100
    worker_code = (
        padding + (write if with_state_write else Bytecode()) + Op.STOP
    )
    worker = pre.deploy_contract(code=worker_code)

    def build(data_length: int) -> Transaction:
        """Return the transaction carrying `data_length` padding bytes."""
        return Transaction(
            sender=sender,
            nonce=nonce,
            # Each frame is budgeted exactly what it spends, so the
            # execution dimension is known to the byte.
            frames=[
                Frame.verify(
                    code=verify_code,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                ),
                Frame.default(
                    target=worker,
                    code=worker_code,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                    data=bytes(data_length),
                ),
            ],
        ).resolve_frames(fork)

    tx = floor_boundary_tx(fork, floor_bound, build)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=nonce + 1),
            worker: Account(
                storage={SLOT_CREATED: 1 if with_state_write else 0}
            ),
        },
    )


RLP_PREFIXED_BYTE_MIN = 0x80
"""The smallest byte RLP encodes behind a prefix rather than as itself."""

FILLER_BYTE = b"\xff"
"""
The byte that pads frame data to a length: non-zero, and leading no
operation of the default code in a `SENDER` frame at the sender.
"""

RLP_PREFIX_EDGES = (55, 255, 65535)
"""
The longest payloads, of a string or a list, that RLP encodes behind a
one-, two- and three-byte prefix.
"""

RLP_EDGE_PAYLOADS = tuple(
    length for edge in RLP_PREFIX_EDGES for length in (edge, edge + 1)
)
"""The payload lengths on each side of every RLP prefix edge."""

RLP_INTEGER_EDGES = (RLP_PREFIXED_BYTE_MIN - 1, 0xFF, 0xFFFF)
"""
The largest integers RLP encodes as a single byte, and behind a prefix
in one and two bytes.
"""

RLP_EDGE_INTEGERS = tuple(
    value for edge in RLP_INTEGER_EDGES for value in (edge, edge + 1)
)
"""The integers on each side of every RLP integer width edge."""

PROBE_FIELDS_LENGTH = 7
"""Encoded length of the probe frame's fields other than its data."""

TX_FRAMES_FIELD = 4
"""Position of the frame list in a frame transaction's encoded fields."""

FRAME_GAS_LIMITS_FIELD = 3
"""Position of the execution and state gas limits in a frame's fields."""

FRAME_VALUE_FIELD = 4
"""Position of the value in a frame's encoded fields."""

FRAME_DATA_FIELD = 5
"""Position of the data in a frame's encoded fields."""


def rlp_prefix_length(payload_length: int) -> int:
    """Return the length of the RLP prefix of a long string or a list."""
    return 1 + sum(payload_length > edge for edge in RLP_PREFIX_EDGES)


def rlp_list_payload_length(encoded: bytes) -> int:
    """Return the payload length of an RLP list, counted item by item."""
    items = rlp.decode(encoded)
    assert isinstance(items, list)
    return sum(len(rlp.encode(item)) for item in items)


def sent_frames(tx: Transaction) -> Any:
    """Return the frame list decoded from `tx` as sent."""
    fields: Any = rlp.decode(tx.rlp()[1:])
    return fields[TX_FRAMES_FIELD]


# The premise of the edge tables: each value encodes as its edge says.
assert rlp.encode(bytes([RLP_PREFIXED_BYTE_MIN - 1])) == b"\x7f"
assert rlp.encode(bytes([RLP_PREFIXED_BYTE_MIN])) == b"\x81\x80"
for _length in RLP_EDGE_PAYLOADS:
    _encoded_length = _length + rlp_prefix_length(_length)
    assert len(rlp.encode(bytes(_length))) == _encoded_length
    # A one-byte string encodes as itself, so the list payload is length.
    assert len(rlp.encode([b"\x01"] * _length)) == _encoded_length
for _edge in RLP_INTEGER_EDGES:
    assert len(rlp.encode(Uint(_edge + 1))) == len(rlp.encode(Uint(_edge))) + 1


@pytest.mark.parametrize(
    "floor_bound", [True, False], ids=["floor", "below_floor"]
)
@pytest.mark.parametrize(
    "shape,size",
    [
        *(
            pytest.param(shape, 0, id=shape)
            for shape in (
                "no_target",
                "explicit_target",
                "value_full_word",
                "value_to_other_account",
                "unused_budgets",
                "data_one_low_byte",
                "data_one_high_byte",
                "blob_hashes",
            )
        ),
        *(
            pytest.param(shape, value, id=f"{shape}_{value:#x}")
            for shape in ("value", "gas_limit", "state_gas_limit")
            for value in RLP_EDGE_INTEGERS
        ),
        *(
            pytest.param(shape, length, id=f"{shape}_{length}_bytes")
            for shape in ("data", "frame_payload")
            for length in RLP_EDGE_PAYLOADS
        ),
    ],
)
def test_calldata_floor_prices_encoded_frames(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    shape: str,
    size: int,
    floor_bound: bool,
) -> None:
    """
    Bind the calldata floor by its last byte, or fall one byte short, on
    a transaction whose last frame varies one field's encoding. The floor
    prices every encoded frame byte and nothing else: the per-frame and
    value transfer costs and the blob versioned hashes stay out of it.
    """
    sender = pre.fund_eoa()
    # Every candidate transaction is built with the same nonce.
    nonce = int(sender.nonce)
    post = {sender: Account(nonce=nonce + 1)}
    blob_hashes = None
    probe: Dict[str, Any] = {}
    # The encoded length of the probe frame sent, where its shape puts
    # the frame itself on an RLP prefix edge.
    frame_length: Optional[int] = None
    if shape == "no_target":
        pass
    elif shape == "explicit_target":
        probe = {"target": sender}
    elif shape == "value":
        probe = {"value": size}
    elif shape == "value_full_word":
        # No sender can cover it, so the frame reverts at entry; the
        # floor prices its encoding all the same.
        probe = {"value": 1 << 255, "outcome": FrameOutcome.REVERT}
    elif shape == "value_to_other_account":
        recipient = pre.fund_eoa(amount=1)
        probe = {
            "target": recipient,
            "value": 1,
            "logs": [transfer_log(sender, recipient, 1)],
        }
        post[recipient] = Account(balance_change=1)
    elif shape == "unused_budgets":
        # Unused budgets are refunded, so their bytes cost only the floor.
        probe = {"gas_limit_delta": 1 << 20, "state_gas_limit_delta": 1 << 20}
    elif shape == "gas_limit":
        # The probe's entry access fits the smallest limit, refunded
        # beyond it.
        probe = {"gas_limit": size}
    elif shape == "state_gas_limit":
        # The probe spends no state gas, so its limit is the delta alone.
        probe = {"state_gas_limit_delta": size}
    elif shape == "data_one_low_byte":
        probe = {"data": bytes([RLP_PREFIXED_BYTE_MIN - 1])}
    elif shape == "data_one_high_byte":
        probe = {"data": bytes([RLP_PREFIXED_BYTE_MIN])}
    elif shape == "data":
        probe = {"data": FILLER_BYTE * size}
    elif shape == "frame_payload":
        # The longest data that fills the frame's payload to that length.
        data_length = next(
            length
            for length in range(size, 0, -1)
            if PROBE_FIELDS_LENGTH + length + rlp_prefix_length(length) == size
        )
        probe = {"data": FILLER_BYTE * data_length}
        frame_length = size + rlp_prefix_length(size)
    elif shape == "blob_hashes":
        blob_hashes = blob_versioned_hashes(fork.max_blobs_per_tx())
    else:
        raise ValueError(f"unknown probe shape: {shape}")
    # The probe pays an account without code, so only its entry access.
    probe = {
        "logs": [],
        "state_gas_limit_delta": 0,
        **({} if "gas_limit" in probe else {"gas_limit_delta": 0}),
        **probe,
    }

    def frames(
        worker: Address, worker_code: Bytecode, data_length: int
    ) -> List[Frame]:
        # Each frame is budgeted exactly what it spends, so the execution
        # dimension is known to the byte.
        return [
            Frame.proof(sender),
            # The default code approves without drawing execution gas.
            Frame.verify(
                code=Bytecode(), gas_limit_delta=0, state_gas_limit_delta=0
            ),
            Frame.default(
                target=worker,
                code=worker_code,
                gas_limit_delta=0,
                state_gas_limit_delta=0,
                data=bytes(data_length),
            ),
            Frame.sender(**probe),
        ]

    # Any address stands in for the worker: all encode to the same size.
    worker_code = floor_padding_code(fork, frames(sender, Bytecode(), 0))
    worker = pre.deploy_contract(code=worker_code)

    def build(data_length: int) -> Transaction:
        return Transaction(
            sender=sender,
            nonce=nonce,
            blob_versioned_hashes=blob_hashes,
            frames=frames(worker, worker_code, data_length),
        ).resolve_frames(fork)

    tx = floor_boundary_tx(fork, floor_bound, build)
    # The probe frame as sent sits on the edge its case names.
    sent = sent_frames(tx)[-1]
    sent_value = int.from_bytes(sent[FRAME_VALUE_FIELD], "big")
    sent_limit, sent_state_limit = (
        int.from_bytes(limit, "big") for limit in sent[FRAME_GAS_LIMITS_FIELD]
    )
    if shape == "value":
        assert sent_value == size
    elif shape == "gas_limit":
        assert sent_limit == size
    elif shape == "state_gas_limit":
        assert sent_state_limit == size
    elif shape == "data":
        assert len(sent[FRAME_DATA_FIELD]) == size
    elif shape == "frame_payload":
        assert len(rlp.encode(sent)) == frame_length

    state_test(pre=pre, tx=tx, post=post)


@pytest.mark.parametrize(
    "payload_length",
    # Every container here already spans the 55 edge.
    [
        length
        for length in RLP_EDGE_PAYLOADS
        if length > RLP_PREFIX_EDGES[0] + 1
    ],
)
@pytest.mark.parametrize(
    "container", ["frames", "proof_frame", "proof_data", "transaction"]
)
def test_calldata_floor_prices_frame_list_edges(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    container: str,
    payload_length: int,
) -> None:
    """
    Bind the calldata floor on a transaction whose frame list, contract
    verified proof frame, proof data or own list has a payload on an RLP
    prefix edge. Only the frames count toward the floor, but a client may
    size them from any of these.
    """
    sender = pre.fund_eoa()
    verifier = pre.deploy_contract(code=Op.STOP)
    pads_proof = container in ("proof_frame", "proof_data")

    def build(padding: int) -> Transaction:
        frames = [Frame.proof(sender)]
        if pads_proof:
            frames.append(
                Frame.proof(
                    key=verifier,
                    msg=DIGEST,
                    proof=bytes(padding),
                    target=verifier,
                    # A contract verifier is always charged cold.
                    gas_limit=Op.BALANCE.with_metadata(
                        address_warm=False
                    ).gas_cost(fork),
                )
            )
        frames += [
            Frame.verify(
                code=Bytecode(), gas_limit_delta=0, state_gas_limit_delta=0
            ),
            Frame.sender(data=b"" if pads_proof else FILLER_BYTE * padding),
        ]
        # Every candidate transaction is built with the same nonce.
        return Transaction(
            sender=sender, nonce=0, frames=frames
        ).resolve_frames(fork)

    def measured(tx: Transaction) -> int:
        # Each container is read from the transaction as sent, past its
        # type byte.
        sent = tx.rlp()[1:]
        frames = sent_frames(tx)
        if container == "frames":
            return rlp_list_payload_length(rlp.encode(frames))
        elif container == "proof_frame":
            return rlp_list_payload_length(rlp.encode(frames[1]))
        elif container == "proof_data":
            return len(frames[1][FRAME_DATA_FIELD])
        elif container == "transaction":
            return rlp_list_payload_length(sent)
        raise ValueError(f"unknown container: {container}")

    # The same monotone search the floor boundary uses.
    padding = floor_binding_padding(
        lambda length: measured(build(length)) >= payload_length,
        upper_bound=payload_length,
    )
    tx = build(padding)
    assert measured(tx) == payload_length
    assert tx.frames is not None
    if pads_proof:
        assert sent_frames(tx)[1][FRAME_DATA_FIELD] == tx.frames[1].data
    # The framework's own encoding agrees with the decoded measure.
    encoded_length = payload_length + rlp_prefix_length(payload_length)
    if container == "proof_frame":
        assert len(tx.frames[1].rlp()) == encoded_length
    elif container == "proof_data":
        assert len(tx.frames[1].data) == payload_length
    elif container == "transaction":
        assert len(tx.rlp()) == 1 + encoded_length
    settlement = tx.frame_settlement(fork)
    assert settlement.floor_binds()
    if container == "frames":
        # The frame list's payload is exactly what the floor prices: the
        # sender's proof frame, whose proof costs the proof floor rate,
        # and every byte past it at the full rate.
        floor = fork.frame_transaction_data_floor_cost_calculator()
        sender_proof = tx.frames[0]
        assert settlement.calldata_floor == floor(
            frames=[sender_proof]
        ) + fork.calldata_gas_calculator()(
            data=bytes(payload_length - len(sender_proof.rlp())), floor=True
        )

    state_test(pre=pre, tx=tx, post={sender: Account(nonce=1)})


@pytest.mark.parametrize(
    "payload_length",
    # The lengths `test_calldata_floor_prices_frame_list_edges` leaves out.
    [
        length
        for length in RLP_EDGE_PAYLOADS
        if length <= RLP_PREFIX_EDGES[0] + 1
    ],
)
@pytest.mark.parametrize("container", ["frames", "transaction"])
def test_calldata_floor_prices_short_list_edges(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    container: str,
    payload_length: int,
) -> None:
    """
    Bind the calldata floor on a transaction whose frame list or own list
    has a payload on the edge of the one-byte RLP list prefix. An EOA
    sender's proof frame alone is longer than that, so a contract sender
    approves in the only frame, which also carries the padding.
    """
    verify_code = Op.APPROVE(0, 0, Spec.APPROVE_EXECUTION_AND_PAYMENT)
    sender = pre.deploy_contract(code=verify_code, balance=10**18)
    nonce = 1

    def build(padding: int) -> Transaction:
        # Every candidate transaction is built with the same nonce.
        return Transaction(
            sender=sender,
            nonce=nonce,
            frames=[
                Frame.verify(
                    code=verify_code,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                    data=bytes(padding),
                )
            ],
        ).resolve_frames(fork)

    def measured(tx: Transaction) -> int:
        # Each container is read from the transaction as sent, past its
        # type byte.
        if container == "frames":
            return rlp_list_payload_length(rlp.encode(sent_frames(tx)))
        elif container == "transaction":
            return rlp_list_payload_length(tx.rlp()[1:])
        raise ValueError(f"unknown container: {container}")

    # The same monotone search the floor boundary uses.
    padding = floor_binding_padding(
        lambda length: measured(build(length)) >= payload_length,
        upper_bound=payload_length,
    )
    tx = build(padding)
    assert measured(tx) == payload_length
    settlement = tx.frame_settlement(fork)
    assert settlement.floor_binds()
    if container == "frames":
        # The frame list's payload is exactly what the floor prices.
        floor = fork.frame_transaction_data_floor_cost_calculator()
        assert settlement.calldata_floor == floor(
            frames=[]
        ) + fork.calldata_gas_calculator()(
            data=bytes(payload_length), floor=True
        )

    state_test(pre=pre, tx=tx, post={sender: Account(nonce=nonce + 1)})


@pytest.mark.with_all_protocol_verifiers
@pytest.mark.parametrize(
    "floor_bound", [True, False], ids=["floor", "below_floor"]
)
def test_calldata_floor_prices_proof_frames(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    floor_bound: bool,
) -> None:
    """
    Bind the calldata floor by its last byte, or fall one byte short, on
    a transaction carrying a proof for each protocol verifier. The floor
    prices a proof frame's whole encoding, proof included, while the
    standard intrinsic prices the proof by its length.
    """
    sender = pre.fund_eoa()
    # Every candidate transaction is built with the same nonce.
    nonce = int(sender.nonce)

    def frames(
        worker: Address, worker_code: Bytecode, data_length: int
    ) -> List[Frame]:
        proofs = [Frame.proof(sender)]
        if protocol_verifier != sender.proof_verifier:
            # The default code needs the sender's own proof besides.
            proofs.append(
                protocol_verifier_proof(
                    protocol_verifier,
                    sender,
                    msg=signed_digest(protocol_verifier),
                )
            )
        return proofs + [
            # The default code approves without drawing execution gas.
            Frame.verify(
                code=Bytecode(), gas_limit_delta=0, state_gas_limit_delta=0
            ),
            Frame.default(
                target=worker,
                code=worker_code,
                gas_limit_delta=0,
                state_gas_limit_delta=0,
                data=bytes(data_length),
            ),
        ]

    # Any address stands in for the worker: all encode to the same size.
    worker_code = floor_padding_code(fork, frames(sender, Bytecode(), 0))
    worker = pre.deploy_contract(code=worker_code)

    def build(data_length: int) -> Transaction:
        return Transaction(
            sender=sender,
            nonce=nonce,
            frames=frames(worker, worker_code, data_length),
        ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=floor_boundary_tx(fork, floor_bound, build),
        post={sender: Account(nonce=nonce + 1)},
    )


@pytest.mark.with_all_protocol_verifiers
@pytest.mark.parametrize(
    "floor_bound", [True, False], ids=["floor", "below_floor"]
)
@pytest.mark.parametrize(
    "contract_target",
    [
        pytest.param(True, id="contract_verifier"),
        pytest.param(False, id="null_target"),
    ],
)
def test_calldata_floor_prices_contract_verifier_proofs(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    contract_target: bool,
    floor_bound: bool,
) -> None:
    """
    Bind the calldata floor by its last byte, or fall one byte short, on
    a transaction handing a protocol verifier's proof to a contract
    verifier, named or left to the empty target. Only the proof of a
    frame naming a protocol verifier is priced at the proof floor rate,
    so this one costs the full floor rate.
    """
    # Called with the claim, the sender accepts it, and called without
    # calldata, from its `VERIFY` frame, it approves.
    approve_path_length = len(
        Op.JUMPI(Op.PUSH1[0], Op.CALLDATASIZE) + APPROVE_ALL
    )
    approve_path = (
        Op.JUMPI(Op.PUSH1[approve_path_length], Op.CALLDATASIZE) + APPROVE_ALL
    )
    sender = pre.deploy_contract(
        code=approve_path + Op.JUMPDEST + Op.STOP, balance=10**18
    )
    target = pre.deploy_contract(code=Op.STOP) if contract_target else None
    signer = pre.fund_eoa(amount=0)

    def frames(
        worker: Address, worker_code: Bytecode, data_length: int
    ) -> List[Frame]:
        return [
            # A proof frame is charged its whole budget.
            protocol_verifier_proof(
                protocol_verifier, signer, target=target, gas_limit=100_000
            ),
            Frame.verify(
                code=approve_path, gas_limit_delta=0, state_gas_limit_delta=0
            ),
            Frame.default(
                target=worker,
                code=worker_code,
                gas_limit_delta=0,
                state_gas_limit_delta=0,
                data=bytes(data_length),
            ),
        ]

    # Any address stands in for the worker: all encode to the same size.
    worker_code = floor_padding_code(fork, frames(sender, Bytecode(), 0))
    worker = pre.deploy_contract(code=worker_code)

    def build(data_length: int) -> Transaction:
        return Transaction(
            sender=sender,
            nonce=1,
            frames=frames(worker, worker_code, data_length),
        ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=floor_boundary_tx(fork, floor_bound, build),
        post={sender: Account(nonce=2)},
    )


@pytest.mark.parametrize(
    "boundary,floor_side",
    [
        pytest.param(
            "post_refund", "below", id="floor_just_below_post_refund"
        ),
        pytest.param(
            "post_refund", "above", id="floor_just_above_post_refund"
        ),
        pytest.param("pre_refund", "below", id="floor_just_below_pre_refund"),
        pytest.param("pre_refund", "above", id="floor_just_above_pre_refund"),
    ],
)
def test_storage_refund_settlement(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    boundary: str,
    floor_side: str,
) -> None:
    """
    Settle a frame transaction that clears a pre-existing storage slot.

    The cases pin both settlement clamps around the calldata floor:
    payer-facing gas uses post-refund execution while block execution gas
    remains pre-refund under EIP-7778. The frame data is the fewest bytes
    that lift the floor above the post-refund or the pre-refund execution
    gas, or one byte less. Clearing durable state consumes no state gas,
    so the frame declares none.
    """
    sender = pre.fund_eoa()
    clear = Op.SSTORE(
        SLOT_CREATED,
        0,
        key_warm=False,
        original_value=1,
        current_value=1,
        new_value=0,
    )
    # Pad execution so the refund cap — a fifth of the pre-refund
    # usage — stays above the clearing refund and the refund applies
    # in full. The sender seeds the warm set, so its repeated balance
    # reads are warm accesses.
    padding = Op.POP(Op.BALANCE(address=sender, address_warm=True)) * 400
    worker_code = padding + clear + Op.STOP
    worker = pre.deploy_contract(code=worker_code, storage={SLOT_CREATED: 1})
    refund = worker_code.refund(fork)

    def build(data_length: int) -> Transaction:
        """Return the transaction carrying `data_length` padding bytes."""
        return Transaction(
            sender=sender,
            nonce=0,
            frames=[
                Frame.verify(),
                # The receipt reports pre-refund execution gas; the
                # refund applies only at transaction settlement.
                Frame.default(
                    target=worker,
                    code=worker_code,
                    state_gas_limit=0,
                    data=bytes(data_length),
                ),
            ],
        ).resolve_frames(fork, refund=refund)

    def floor_binds(data_length: int) -> bool:
        return (
            build(data_length)
            .frame_settlement(fork, refund=refund)
            .floor_binds(after_refund=boundary == "post_refund")
        )

    data_length = floor_binding_padding(floor_binds)
    if floor_side == "below":
        data_length -= 1
    tx = build(data_length)
    settlement = tx.frame_settlement(fork, refund=refund)
    # The premise of the test: the refund applies uncapped.
    assert 0 < settlement.effective_refund == refund
    gas_used_after_refund = settlement.gas_before_refund - refund
    # The premise of each case: the floor sits below the post-refund
    # gas, above the pre-refund gas, or between the two.
    if (boundary, floor_side) == ("post_refund", "below"):
        assert settlement.calldata_floor < gas_used_after_refund
    elif (boundary, floor_side) == ("pre_refund", "above"):
        assert settlement.gas_before_refund < settlement.calldata_floor
    else:
        assert (
            gas_used_after_refund
            < settlement.calldata_floor
            < settlement.gas_before_refund
        )

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            worker: Account(storage={SLOT_CREATED: 0}),
        },
        blockchain_test_header_verify=Header(
            gas_used=settlement.block_header_gas_used()
        ),
    )


def test_batch_unroll_refill_restores_spent_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Settle a transaction whose atomic batch unroll restores a cross-frame
    refill.

    An earlier frame creates a slot; a batch frame returns it to its
    transaction-start value, refilling the creating frame's receipt; the
    batch's terminating frame reverts, unrolling the batch. The unroll
    restores the creating frame's full attribution and re-appends the
    batch frames' receipts with their state gas zeroed. A later frame reads
    the restored attribution back live, and the transaction's spent gas is
    settled from the restored receipts.
    """
    sender = pre.fund_eoa()
    fresh_write_state_cost = Op.SSTORE(SLOT_CREATED, 1).state_cost(fork)

    # A passive worker that writes whichever value its frame passes: the
    # creating frame passes one, the refilling frame passes zero.
    worker_code = Op.SSTORE(SLOT_CREATED, Op.CALLDATALOAD(0)) + Op.STOP
    worker = pre.deploy_contract(code=worker_code)
    reverter_code = Op.REVERT(0, 0)
    reverter = pre.deploy_contract(code=reverter_code)
    probe_code = (
        Op.SSTORE(
            SLOT_OWNER_USED,
            Op.FRAMEPARAM(2, Spec.FRAMEPARAM_STATE_GAS_USED),
        )
        + Op.SSTORE(
            SLOT_STATUS,
            Op.ADD(1, Op.FRAMEPARAM(4, Spec.FRAMEPARAM_STATUS)),
        )
        + Op.STOP
    )
    probe = pre.deploy_contract(code=probe_code)

    create_body = (
        Op.SSTORE(
            SLOT_CREATED,
            Op.CALLDATALOAD(0),
            key_warm=False,
            original_value=0,
            current_value=0,
            new_value=1,
        )
        + Op.STOP
    )
    refill_body = (
        Op.SSTORE(
            SLOT_CREATED,
            Op.CALLDATALOAD(0),
            key_warm=True,
            original_value=0,
            current_value=1,
            new_value=0,
        )
        + Op.STOP
    )

    # No refund survives to settlement: the only slot returned to its
    # start value is undone by the rollback under test.
    tx = Transaction(
        sender=sender,
        frames=[
            # Frame 1: approve execution and payment, after the proof frame.
            Frame.verify(),
            # Frame 2: create the slot (0 -> 1), keeping its full
            # attribution once the unroll undoes the refill applied to
            # this receipt.
            Frame.default(
                target=worker,
                code=create_body,
                data=(1).to_bytes(32, "big"),
            ),
            # Frame 3: open the batch and return the slot to its start
            # value (1 -> 0), refilling frame 2's receipt. The unroll
            # re-appends this receipt with its state gas zeroed.
            # Frame 2's success left the worker warm.
            Frame.default(
                flags=Spec.ATOMIC_BATCH_FLAG,
                target=worker,
                code=refill_body,
                warm=True,
                outcome=FrameOutcome.UNROLLED,
            ),
            # Frame 4: terminate the batch with a revert, unrolling it.
            Frame.default(
                target=reverter,
                code=reverter_code,
                outcome=FrameOutcome.REVERT,
            ),
            # Frame 5: read frame 2's restored attribution and frame 4's
            # status after the unroll.
            Frame.default(target=probe, code=probe_code),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            # The unroll undid the batch frame's clearing write, so the
            # created slot survives.
            worker: Account(storage={SLOT_CREATED: 1}),
            probe: Account(
                storage={
                    SLOT_OWNER_USED: fresh_write_state_cost,
                    SLOT_STATUS: 1,
                }
            ),
        },
    )


def test_frame_revert_refill_restores_spent_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Settle a transaction whose reverting frame restores a cross-frame
    refill.

    An earlier frame creates a slot; a later frame returns it to its
    transaction-start value, refilling the creating frame's receipt, and
    then reverts. The revert's rollback extends over the receipt edit,
    restoring the creating frame's attribution, and the reverting frame's
    own receipt reports zero state gas. A later frame reads the restored
    attribution back live, and the transaction's spent gas is settled from
    the restored receipts.
    """
    sender = pre.fund_eoa()
    fresh_write_state_cost = Op.SSTORE(SLOT_CREATED, 1).state_cost(fork)

    # A worker that writes whichever value its frame passes and then
    # reverts when called with empty data: the creating frame passes a
    # value word and stops, the refilling frame passes no data and reverts.
    worker_code = Op.SSTORE(SLOT_CREATED, Op.CALLDATALOAD(0)) + Conditional(
        condition=Op.ISZERO(Op.CALLDATASIZE),
        if_true=Op.REVERT(0, 0),
        if_false=Op.STOP,
    )
    worker = pre.deploy_contract(code=worker_code)
    probe_code = (
        Op.SSTORE(
            SLOT_OWNER_USED,
            Op.FRAMEPARAM(2, Spec.FRAMEPARAM_STATE_GAS_USED),
        )
        + Op.SSTORE(
            SLOT_STATUS,
            Op.ADD(1, Op.FRAMEPARAM(3, Spec.FRAMEPARAM_STATUS)),
        )
        + Op.STOP
    )
    probe = pre.deploy_contract(code=probe_code)

    # The worker's control flow after the store: evaluate the calldata
    # size, then branch. The branch is taken only on the reverting path.
    branch_control = (
        Op.CALLDATASIZE + Op.ISZERO + Op.PUSH1(0) + Op.PC + Op.ADD + Op.JUMPI
    ).execution_cost(fork)
    revert_tail = (
        Op.JUMPDEST + Op.PUSH1(0) + Op.PUSH1(0) + Op.REVERT
    ).execution_cost(fork)
    create_store = Op.SSTORE(
        SLOT_CREATED,
        Op.CALLDATALOAD(0),
        key_warm=False,
        original_value=0,
        current_value=0,
        new_value=1,
    )
    refill_store = Op.SSTORE(
        SLOT_CREATED,
        Op.CALLDATALOAD(0),
        key_warm=True,
        original_value=0,
        current_value=1,
        new_value=0,
    )

    # No refund survives to settlement: the only slot returned to its
    # start value is undone by the rollback under test.
    tx = Transaction(
        sender=sender,
        frames=[
            # Frame 1: approve execution and payment, after the proof frame.
            Frame.verify(),
            # Frame 2: create the slot (0 -> 1), storing, evaluating the
            # branch and falling through to the trailing stop. The
            # revert restores the refill applied to this receipt.
            Frame.default(
                target=worker,
                code=create_store,
                execution_gas=create_store.execution_cost(fork)
                + branch_control,
                data=(1).to_bytes(32, "big"),
            ),
            # Frame 3: return the slot to its start value (1 -> 0),
            # refilling frame 2's receipt, then take the branch into the
            # revert. Frame 2's success left the worker warm.
            Frame.default(
                target=worker,
                code=refill_store,
                execution_gas=refill_store.execution_cost(fork)
                + branch_control
                + revert_tail,
                warm=True,
                outcome=FrameOutcome.REVERT,
            ),
            # Frame 4: read frame 2's restored attribution and frame 3's
            # status after the revert.
            Frame.default(target=probe, code=probe_code),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            # The revert undid the clearing write, so the created slot
            # survives.
            worker: Account(storage={SLOT_CREATED: 1}),
            probe: Account(
                storage={
                    SLOT_OWNER_USED: fresh_write_state_cost,
                    SLOT_STATUS: 1,
                }
            ),
        },
    )
