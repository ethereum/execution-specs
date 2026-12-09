"""
Tests BLS12_PAIRING precompile.

Tests the BLS12_PAIRING precompile implementation from
[EIP-2537: Precompile for BLS12-381 curve operations](https://eips.ethereum.org/EIPS/eip-2537).
"""

from typing import Tuple

import pytest
from execution_testing import (
    EOA,
    Address,
    Alloc,
    Environment,
    Fork,
    Op,
    StateTestFiller,
    Transaction,
)

from .conftest import (
    G1_POINTS_NOT_IN_SUBGROUP,
    G1_POINTS_NOT_ON_CURVE,
    G2_POINTS_NOT_IN_SUBGROUP,
    G2_POINTS_NOT_ON_CURVE,
)
from .helpers import vectors_from_file
from .spec import PointG1, PointG2, Spec, pairing_gas, ref_spec_2537

REFERENCE_SPEC_GIT_PATH = ref_spec_2537.git_path
REFERENCE_SPEC_VERSION = ref_spec_2537.version

pytestmark = [
    pytest.mark.valid_from("Prague"),
    pytest.mark.parametrize("precompile_address", [Spec.PAIRING], ids=[""]),
]


@pytest.mark.parametrize(
    "input_data,expected_output,vector_gas_value",
    # Test vectors from the reference spec (from the cryptography team)
    vectors_from_file("pairing_check_bls.json")
    + [
        pytest.param(
            Spec.G1 + Spec.INF_G2,
            Spec.PAIRING_TRUE,
            None,
            id="generator_with_inf_g2",
        ),
        pytest.param(
            Spec.INF_G1 + Spec.G2,
            Spec.PAIRING_TRUE,
            None,
            id="inf_g1_with_generator",
        ),
        pytest.param(  # e(inf, inf) == 1
            Spec.INF_G1 + Spec.INF_G2,
            Spec.PAIRING_TRUE,
            None,
            id="inf_pair",
        ),
        pytest.param(  # e(P, Q) . e(P, −Q) == 1 (inverse pair, factors cancel)
            Spec.G1 + Spec.G2 + Spec.G1 + (-Spec.G2),
            Spec.PAIRING_TRUE,
            None,
            id="g1_g2_and_inverse",
        ),
        pytest.param(  # e(P,Q) · e(P,−Q) · e(−P,Q) · e(−P,−Q) == 1
            Spec.G1
            + Spec.G2
            + Spec.G1
            + (-Spec.G2)
            + (-Spec.G1)
            + Spec.G2
            + (-Spec.G1)
            + (-Spec.G2),
            Spec.PAIRING_TRUE,
            None,
            id="full_sign_cancellation",
        ),
        pytest.param(  # 127 × e(inf, inf) . e(P, Q) + e(P, −Q) == 1
            (Spec.INF_G1 + Spec.INF_G2) * 127
            + Spec.G1
            + Spec.G2
            + Spec.G1
            + (-Spec.G2),
            Spec.PAIRING_TRUE,
            None,
            id="large_input_with_cancellation",
        ),
        pytest.param(  # e(P, Q) . e(−P, −Q) =  e(P, Q)^2
            Spec.G1 + Spec.G2 + (-Spec.G1) + (-Spec.G2),
            Spec.PAIRING_FALSE,
            None,
            id="negated_both_pairs",
        ),
        pytest.param(  # e(inf, inf) . e(P, −Q)
            (Spec.INF_G1 + Spec.INF_G2) + (Spec.G1 + (-Spec.G2)),
            Spec.PAIRING_FALSE,
            None,
            id="multi_inf_g1_neg_g2",
        ),
        pytest.param(
            (Spec.G1 + (-Spec.G2)) + (Spec.INF_G1 + Spec.INF_G2),
            Spec.PAIRING_FALSE,
            None,
            id="g1_neg_g2_multi_inf",
        ),
        pytest.param(
            Spec.G1 + Spec.G2,
            Spec.PAIRING_FALSE,
            None,
            id="single_generator_pair",
        ),
        pytest.param(
            (Spec.INF_G1 + Spec.INF_G2) + (Spec.G1 + Spec.G2),
            Spec.PAIRING_FALSE,
            None,
            id="inf_plus_generator_pair",
        ),
        pytest.param(  # e(P, Q) . e(P, −Q) . e(−P, Q)
            Spec.G1 + Spec.G2 + Spec.G1 + (-Spec.G2) + (-Spec.G1) + Spec.G2,
            Spec.PAIRING_FALSE,
            None,
            id="partial_sign_cancellation",
        ),
        pytest.param(  # e(P, Q)^9 · e(P, −Q)^9 == 1 (18 pairs)
            (Spec.G1 + Spec.G2) * 9 + (Spec.G1 + (-Spec.G2)) * 9,
            Spec.PAIRING_TRUE,
            None,
            id="many_pairs_cancellation",
        ),
        pytest.param(  # e(P, Q)^9 · e(P, −Q)^9 · e(inf, −Q) == 1
            (Spec.G1 + Spec.G2) * 9
            + (Spec.G1 + (-Spec.G2)) * 9
            + (Spec.INF_G1 + (-Spec.G2)),
            Spec.PAIRING_TRUE,
            None,
            id="many_pairs_cancellation_last_g1_inf",
        ),
        pytest.param(  # e(P, Q)^9 · e(inf, Q) · e(P, −Q)^9 == 1
            (Spec.G1 + Spec.G2) * 9
            + (Spec.INF_G1 + Spec.G2)
            + (Spec.G1 + (-Spec.G2)) * 9,
            Spec.PAIRING_TRUE,
            None,
            id="many_pairs_cancellation_middle_g1_inf",
        ),
    ],
)
@pytest.mark.eels_base_coverage
def test_valid(
    state_test: StateTestFiller,
    pre: Alloc,
    post: dict,
    tx: Transaction,
) -> None:
    """Test the BLS12_PAIRING precompile."""
    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post=post,
    )


def binary_search(
    *,
    fork: Fork,
    max_gas_limit: int,
    iteration_data: bytes,
    suffix_data: bytes = b"",
    extra_gas: int = 100_000,
) -> Tuple[int, bytes]:
    """
    Calculate the optimal transaction gas limit and input data to stay below
    the maximum gas limit.
    """
    intrinsic_gas_cost_calculator = (
        fork.transaction_intrinsic_cost_calculator()
    )
    memory_expansion_gas_calculator = fork.memory_expansion_gas_calculator()
    len_iteration_data = len(iteration_data)
    len_prefix_data = len(suffix_data)

    def calc_tx_gas_limit(n: int) -> int:
        return (
            extra_gas
            + intrinsic_gas_cost_calculator(
                calldata=(iteration_data * n) + suffix_data
            )
            + memory_expansion_gas_calculator(
                new_bytes=(len_iteration_data * n) + len_prefix_data,
            )
            + pairing_gas((len_iteration_data * n) + len_prefix_data)
        )

    low = 1
    high = 2

    while calc_tx_gas_limit(high) < max_gas_limit:
        low = high
        high *= 2

    # Binary search for exact fit
    while low < high:
        mid = (low + high) // 2
        if calc_tx_gas_limit(mid) > max_gas_limit:
            high = mid
        else:
            low = mid + 1

    best_iterations = low - 1
    return (
        calc_tx_gas_limit(best_iterations),
        (iteration_data * best_iterations) + suffix_data,
    )


@pytest.mark.slow
@pytest.mark.parametrize("precompile_gas", [None], ids=[""])
@pytest.mark.parametrize("expected_output", [Spec.PAIRING_TRUE], ids=[""])
def test_valid_multi_inf(
    state_test: StateTestFiller,
    pre: Alloc,
    call_contract_address: Address,
    sender: EOA,
    fork: Fork,
    post: dict,
) -> None:
    """
    Test maximum input given the current environment gas limit for the
    BLS12_PAIRING precompile.
    """
    gas_costs = fork.gas_costs()
    extra_gas = 70_000 + gas_costs.STORAGE_SET + gas_costs.COLD_STORAGE_ACCESS

    max_gas_limit = fork.transaction_gas_limit_cap() or Environment().gas_limit

    inf_data = Spec.INF_G1 + Spec.INF_G2

    gas_limit, input_data = binary_search(
        fork=fork,
        max_gas_limit=max_gas_limit,
        iteration_data=inf_data,
        extra_gas=extra_gas,
    )

    tx = Transaction(
        gas_limit=gas_limit,
        data=input_data,
        to=call_contract_address,
        sender=sender,
    )
    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post=post,
    )


@pytest.mark.parametrize(
    "input_data",
    # Test vectors from the reference spec (from the cryptography team)
    vectors_from_file("fail-pairing_check_bls.json")
    + [
        # Coordinate equal to p (modulus) in G1
        pytest.param(
            PointG1(Spec.P, 0) + Spec.INF_G2,
            id="g1_p_g2_inf_1",
        ),
        pytest.param(
            PointG1(0, Spec.P) + Spec.INF_G2,
            id="g1_p_g2_inf_2",
        ),
        # Coordinate equal to p (modulus) in G2
        pytest.param(
            Spec.INF_G1 + PointG2((Spec.P, 0), (0, 0)),
            id="g1_inf_g2_p_1",
        ),
        pytest.param(
            Spec.INF_G1 + PointG2((0, Spec.P), (0, 0)),
            id="g1_inf_g2_p_2",
        ),
        pytest.param(
            Spec.INF_G1 + PointG2((0, 0), (Spec.P, 0)),
            id="g1_inf_g2_p_3",
        ),
        pytest.param(
            Spec.INF_G1 + PointG2((0, 0), (0, Spec.P)),
            id="g1_inf_g2_p_4",
        ),
        pytest.param(
            b"\x80" + bytes(Spec.INF_G1)[1:] + Spec.INF_G2,
            id="invalid_encoding_g1",
        ),
        pytest.param(
            Spec.INF_G1 + b"\x80" + bytes(Spec.INF_G2)[1:],
            id="invalid_encoding_g2",
        ),
        pytest.param(
            Spec.P1_NOT_IN_SUBGROUP + Spec.INF_G2,
            id="p1_not_in_subgroup",
        ),
        pytest.param(
            Spec.INF_G1 + Spec.P2_NOT_IN_SUBGROUP,
            id="p2_not_in_subgroup",
        ),
        pytest.param(
            Spec.G1 + Spec.G2 + Spec.P1_NOT_IN_SUBGROUP + Spec.G2,
            id="p1_not_in_subgroup_pos_1",
        ),
        pytest.param(
            Spec.G1 + Spec.G2 + Spec.G1 + Spec.P2_NOT_IN_SUBGROUP,
            id="p2_not_in_subgroup_pos_1",
        ),
        # Points not in the subgroup or not on the curve randomly generated.
        pytest.param(
            G1_POINTS_NOT_ON_CURVE[0] + Spec.INF_G2,
            id="rand_not_on_curve_g1_0_plus_inf",
        ),
        pytest.param(
            G1_POINTS_NOT_ON_CURVE[1] + Spec.G2,
            id="rand_not_on_curve_g1_1_plus_g2",
        ),
        pytest.param(
            G1_POINTS_NOT_IN_SUBGROUP[0] + Spec.G2,
            id="rand_not_in_subgroup_g1_0_plus_g2",
        ),
        pytest.param(
            G1_POINTS_NOT_IN_SUBGROUP[1] + Spec.INF_G2,
            id="rand_not_in_subgroup_g1_1_plus_inf",
        ),
        pytest.param(
            Spec.INF_G1 + G2_POINTS_NOT_ON_CURVE[0],
            id="inf_plus_rand_not_on_curve_g2_0",
        ),
        pytest.param(
            Spec.G1 + G2_POINTS_NOT_ON_CURVE[1],
            id="g1_plus_rand_not_on_curve_g2_1",
        ),
        pytest.param(
            Spec.INF_G1 + G2_POINTS_NOT_IN_SUBGROUP[0],
            id="inf_plus_rand_not_in_subgroup_g2_0",
        ),
        pytest.param(
            Spec.G1 + G2_POINTS_NOT_IN_SUBGROUP[1],
            id="g1_plus_rand_not_in_subgroup_g2_1",
        ),
        # Coordinates above modulus p cases.
        pytest.param(
            PointG1(Spec.P1.x + Spec.P, Spec.P1.y) + Spec.INF_G2,
            id="g1_x_above_p_with_inf_g2",
        ),
        pytest.param(
            PointG1(Spec.P1.x, Spec.P1.y + Spec.P) + Spec.INF_G2,
            id="g1_y_above_p_with_inf_g2",
        ),
        pytest.param(
            Spec.INF_G1
            + PointG2((Spec.P2.x[0] + Spec.P, Spec.P2.x[1]), Spec.P2.y),
            id="inf_g1_with_g2_x_c0_above_p",
        ),
        pytest.param(
            Spec.INF_G1
            + PointG2((Spec.P2.x[0], Spec.P2.x[1] + Spec.P), Spec.P2.y),
            id="inf_g1_with_g2_x_c1_above_p",
        ),
        pytest.param(
            Spec.INF_G1
            + PointG2(Spec.P2.x, (Spec.P2.y[0] + Spec.P, Spec.P2.y[1])),
            id="inf_g1_with_g2_y_c0_above_p",
        ),
        pytest.param(
            Spec.INF_G1
            + PointG2(Spec.P2.x, (Spec.P2.y[0], Spec.P2.y[1] + Spec.P)),
            id="inf_g1_with_g2_y_c1_above_p",
        ),
        # BLS serialization flag byte in coordinate: values >= p whose first
        # coordinate byte has BLS flag bits set.
        # See: https://github.com/lambdaclass/ethrex/pull/6287
        pytest.param(
            PointG1(0x40 << (47 * 8), 0) + Spec.INF_G2,
            id="g1_x_bls_infinity_flag",
        ),
        # Non-zero byte 16 boundary violation test cases.
        pytest.param(
            PointG1(Spec.G1.x | Spec.MAX_FP_BIT_SET, Spec.G1.y) + Spec.INF_G2,
            id="non_zero_byte_16_boundary_violation_g1_x",
        ),
        pytest.param(
            PointG1(Spec.G1.x, Spec.G1.y | Spec.MAX_FP_BIT_SET) + Spec.INF_G2,
            id="non_zero_byte_16_boundary_violation_g1_y",
        ),
        pytest.param(
            Spec.INF_G1
            + PointG2(
                (Spec.G2.x[0] | Spec.MAX_FP_BIT_SET, Spec.G2.x[1]), Spec.G2.y
            ),
            id="non_zero_byte_16_boundary_violation_g1_x1",
        ),
        pytest.param(
            Spec.INF_G1
            + PointG2(
                (Spec.G2.x[0], Spec.G2.x[1] | Spec.MAX_FP_BIT_SET), Spec.G2.y
            ),
            id="non_zero_byte_16_boundary_violation_g1_x2",
        ),
        pytest.param(
            Spec.INF_G1
            + PointG2(
                Spec.G2.x, (Spec.G2.y[0] | Spec.MAX_FP_BIT_SET, Spec.G2.y[1])
            ),
            id="non_zero_byte_16_boundary_violation_g1_y1",
        ),
        pytest.param(
            Spec.INF_G1
            + PointG2(
                Spec.G2.x, (Spec.G2.y[0], Spec.G2.y[1] | Spec.MAX_FP_BIT_SET)
            ),
            id="non_zero_byte_16_boundary_violation_g1_y2",
        ),
    ],
)
@pytest.mark.parametrize("expected_output", [Spec.INVALID], ids=[""])
@pytest.mark.eels_base_coverage
def test_invalid(
    state_test: StateTestFiller,
    pre: Alloc,
    post: dict,
    tx: Transaction,
) -> None:
    """Negative tests for the BLS12_PAIRING precompile."""
    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post=post,
    )


@pytest.mark.slow
@pytest.mark.parametrize("precompile_gas", [None], ids=[""])
@pytest.mark.parametrize("expected_output", [Spec.INVALID], ids=[""])
def test_invalid_multi_inf(
    state_test: StateTestFiller,
    pre: Alloc,
    call_contract_address: Address,
    sender: EOA,
    fork: Fork,
    post: dict,
) -> None:
    """
    Test maximum input given the current environment gas limit for the
    BLS12_PAIRING precompile and an invalid tail.
    """
    gas_costs = fork.gas_costs()
    extra_gas = 70_000 + gas_costs.STORAGE_SET + gas_costs.COLD_STORAGE_ACCESS

    max_gas_limit = fork.transaction_gas_limit_cap() or Environment().gas_limit

    inf_data = Spec.INF_G1 + Spec.INF_G2
    invalid_data = PointG1(Spec.P, 0) + Spec.INF_G2

    gas_limit, input_data = binary_search(
        fork=fork,
        max_gas_limit=max_gas_limit,
        iteration_data=inf_data,
        suffix_data=invalid_data,
        extra_gas=extra_gas,
    )

    tx = Transaction(
        gas_limit=gas_limit,
        data=input_data,
        to=call_contract_address,
        sender=sender,
    )
    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post=post,
    )


@pytest.mark.parametrize(
    "input_data,expected_output,precompile_gas_modifier",
    [
        pytest.param(
            Spec.INF_G1 + Spec.INF_G2,
            Spec.PAIRING_TRUE,
            1,
            id="extra_gas",
        ),
        pytest.param(
            Spec.INF_G1 + Spec.INF_G2,
            Spec.INVALID,
            -1,
            id="insufficient_gas",
        ),
    ],
)
def test_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    post: dict,
    tx: Transaction,
) -> None:
    """Test the BLS12_PAIRING precompile gas requirements."""
    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post=post,
    )


@pytest.mark.parametrize(
    "call_opcode",  # Note `Op.CALL` is used for all the `test_valid` cases.
    [
        Op.STATICCALL,
        Op.DELEGATECALL,
        Op.CALLCODE,
    ],
)
@pytest.mark.parametrize(
    "input_data,expected_output",
    [
        pytest.param(
            Spec.INF_G1 + Spec.INF_G2,
            Spec.PAIRING_TRUE,
            id="inf_pair",
        ),
    ],
)
def test_call_types(
    state_test: StateTestFiller,
    pre: Alloc,
    post: dict,
    tx: Transaction,
) -> None:
    """Test the BLS12_PAIRING precompile using different call types."""
    state_test(
        env=Environment(),
        pre=pre,
        tx=tx,
        post=post,
    )
