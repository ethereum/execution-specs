"""Verify the EIP-8141 calldata floor against the encoded frames."""

import pytest

from execution_testing import (
    EOA,
    Address,
    Frame,
    LeanSphincsKey,
    P256Signer,
)
from execution_testing.forks import Bogota


@pytest.mark.parametrize(
    "frame",
    [
        pytest.param(Frame.default(), id="no_target"),
        pytest.param(Frame.default(target=Address(0x100)), id="target"),
        pytest.param(Frame.sender(value=0x7F), id="value_one_byte"),
        pytest.param(Frame.sender(value=1 << 255), id="value_full_word"),
        pytest.param(
            Frame.default(gas_limit=0, state_gas_limit=0), id="zero_budgets"
        ),
        pytest.param(Frame.default(data=b"\x7f"), id="data_one_low_byte"),
        pytest.param(Frame.default(data=b"\x80"), id="data_one_high_byte"),
        pytest.param(Frame.default(data=bytes(55)), id="data_55_bytes"),
        pytest.param(Frame.default(data=bytes(56)), id="data_56_bytes"),
        pytest.param(Frame.default(data=bytes(1 << 16)), id="data_64_kib"),
        pytest.param(
            Frame.proof(P256Signer(1), target=Address(0xC0DE)),
            id="unsigned_p256_proof",
        ),
        pytest.param(
            Frame.proof(EOA(key=1), target=Address(0xC0DE)),
            id="secp256k1_proof_to_contract_verifier",
        ),
        pytest.param(
            Frame.proof(EOA(key=1), target=None),
            id="secp256k1_proof_without_target",
        ),
    ],
)
def test_floor_prices_each_encoded_frame_byte(frame: Frame) -> None:
    """Price every byte of the frame's payload encoding at the floor rate."""
    fork = Bogota
    costs = fork.gas_costs()
    floor = fork.frame_transaction_data_floor_cost_calculator()
    floor_per_byte = 4 * costs.TX_DATA_TOKEN_FLOOR
    expected = costs.TX_FRAME_INTRINSIC + len(frame.rlp()) * floor_per_byte
    assert floor(frames=[frame]) == expected


@pytest.mark.parametrize(
    "frame",
    [
        pytest.param(Frame.proof(EOA(key=1)), id="unsigned_secp256k1_proof"),
        pytest.param(
            Frame.proof(LeanSphincsKey(b"\x11" * 32)),
            id="unsigned_leansphincs_proof",
        ),
    ],
)
def test_floor_prices_protocol_verifier_proofs_at_proof_rate(
    frame: Frame,
) -> None:
    """
    Price the proof a proof frame hands a protocol verifier at the proof
    floor rate, and the rest of the frame at the floor rate.
    """
    fork = Bogota
    costs = fork.gas_costs()
    floor = fork.frame_transaction_data_floor_cost_calculator()
    floor_per_byte = 4 * costs.TX_DATA_TOKEN_FLOOR
    proof_bytes = len(frame.proof_bytes)
    assert proof_bytes > 0
    expected = (
        costs.TX_FRAME_INTRINSIC
        + (len(frame.rlp()) - proof_bytes) * floor_per_byte
        + proof_bytes * costs.TX_FRAME_PROOF_FLOOR_PER_BYTE
    )
    assert floor(frames=[frame]) == expected


def test_floor_leaves_out_value_transfer_cost() -> None:
    """
    Charge the value transfer cost on the standard side only: a frame
    paying another account costs its encoded bytes at the floor.
    """
    fork = Bogota
    costs = fork.gas_costs()
    sender = Address(0x200)
    paying_other = [Frame.sender(target=Address(0x100), value=1)]
    paying_sender = [Frame.sender(target=sender, value=1)]
    floor = fork.frame_transaction_data_floor_cost_calculator()
    intrinsic = fork.frame_transaction_intrinsic_cost_calculator()
    floor_per_byte = 4 * costs.TX_DATA_TOKEN_FLOOR
    encoded_bytes = len(paying_other[0].rlp())
    assert (
        floor(frames=paying_other)
        == costs.TX_FRAME_INTRINSIC + encoded_bytes * floor_per_byte
    )
    assert (
        intrinsic(
            frames=paying_other,
            sender=sender,
            return_cost_deducted_prior_execution=True,
        )
        - intrinsic(
            frames=paying_sender,
            sender=sender,
            return_cost_deducted_prior_execution=True,
        )
        == costs.TX_VALUE_COST
    )


@pytest.mark.parametrize("floor_binds", [True, False])
def test_max_gas_compares_floor_with_both_budgets(floor_binds: bool) -> None:
    """
    Derive `max_gas` from the larger of the floor and the intrinsic cost
    plus the frames' budgets in both dimensions.
    """
    fork = Bogota
    data = bytes(1000)
    floor = fork.frame_transaction_data_floor_cost_calculator()(
        frames=[Frame.default(gas_limit=0, state_gas_limit=0, data=data)]
    )
    intrinsic = fork.frame_transaction_intrinsic_cost_calculator()
    state_gas_limit = 1 if floor_binds else floor
    frames = [
        Frame.default(gas_limit=0, state_gas_limit=state_gas_limit, data=data)
    ]
    standard = state_gas_limit + intrinsic(
        frames=frames, return_cost_deducted_prior_execution=True
    )
    floor = fork.frame_transaction_data_floor_cost_calculator()(frames=frames)
    assert (floor > standard) == floor_binds
    assert intrinsic(frames=frames) == max(floor, standard)


def test_frame_count_stands_for_empty_default_frames() -> None:
    """Price a frame count as that many empty `DEFAULT` frames."""
    fork = Bogota
    intrinsic = fork.frame_transaction_intrinsic_cost_calculator()
    empty = [Frame.default(gas_limit=0, state_gas_limit=0)] * 3
    # The premise: the floor binds, so the count is priced as encoded.
    assert fork.frame_transaction_data_floor_cost_calculator()(
        frames=empty
    ) > intrinsic(frames=empty, return_cost_deducted_prior_execution=True)
    assert intrinsic(frames=3) == intrinsic(frames=empty)
