"""Test fork covariant markers and their effect on test parametrization."""

from typing import List

import pytest

from execution_testing import FrameMode
from execution_testing.forks import Bogota


@pytest.mark.parametrize(
    "test_function,outcomes,error_string",
    [
        pytest.param(
            """
            import pytest
            @pytest.mark.with_all_tx_types()
            @pytest.mark.valid_from("Paris")
            @pytest.mark.valid_until("Paris")
            @pytest.mark.state_test_only
            def test_case(state_test, tx_type):
                pass
            """,
            {"passed": 3, "failed": 0, "skipped": 0, "errors": 0},
            None,
            id="with_all_tx_types",
        ),
        pytest.param(
            """
            import pytest
            @pytest.mark.with_all_tx_types(selector=lambda tx_type: tx_type != 0)
            @pytest.mark.valid_from("Paris")
            @pytest.mark.valid_until("Paris")
            @pytest.mark.state_test_only
            def test_case(state_test, tx_type):
                pass
            """,  # noqa: E501
            {"passed": 2, "failed": 0, "skipped": 0, "errors": 0},
            None,
            id="with_all_tx_types_with_selector",
        ),
        pytest.param(
            """
            import pytest
            @pytest.mark.with_all_tx_types(
                marks=lambda tx_type: pytest.mark.skip("incompatible") if tx_type == 1 else None,
            )
            @pytest.mark.valid_from("Paris")
            @pytest.mark.valid_until("Paris")
            @pytest.mark.state_test_only
            def test_case(state_test, tx_type):
                assert tx_type != 1
            """,  # noqa: E501
            {
                "passed": 2,
                "xpassed": 0,
                "failed": 0,
                "skipped": 1,
                "errors": 0,
            },
            None,
            id="with_all_tx_types_with_marks_lambda",
        ),
        pytest.param(
            """
            import pytest
            @pytest.mark.with_all_tx_types(marks=pytest.mark.skip("incompatible"))
            @pytest.mark.valid_from("Paris")
            @pytest.mark.valid_until("Paris")
            @pytest.mark.state_test_only
            def test_case(state_test, tx_type):
                assert False
            """,
            {
                "passed": 0,
                "xpassed": 0,
                "failed": 0,
                "skipped": 3,
                "errors": 0,
            },
            None,
            id="with_all_tx_types_with_marks_lambda",
        ),
        pytest.param(
            """
            import pytest
            @pytest.mark.with_all_tx_types(marks=[pytest.mark.skip("incompatible")])
            @pytest.mark.valid_from("Paris")
            @pytest.mark.valid_until("Paris")
            @pytest.mark.state_test_only
            def test_case(state_test, tx_type):
                assert False
            """,
            {
                "passed": 0,
                "xpassed": 0,
                "failed": 0,
                "skipped": 3,
                "errors": 0,
            },
            None,
            id="with_all_tx_types_with_marks_lambda",
        ),
        pytest.param(
            """
            import pytest
            @pytest.mark.with_all_tx_types(
                marks=(
                    lambda tx_type:
                        [pytest.mark.xfail, pytest.mark.slow]
                        if tx_type == 1 else None
                    ),
            )
            @pytest.mark.valid_from("Paris")
            @pytest.mark.valid_until("Paris")
            @pytest.mark.state_test_only
            def test_case(request, state_test, tx_type):
                mark_names = [mark.name for mark in request.node.iter_markers()]

                assert "state_test" in mark_names
                if tx_type == 1:
                    assert "slow" in mark_names
            """,  # noqa: E501
            {
                "passed": 2,
                "xpassed": 1,
                "failed": 0,
                "skipped": 0,
                "errors": 0,
            },
            None,
            id="with_all_tx_types_with_marks_lambda_multiple_marks",
        ),
        pytest.param(
            """
            import pytest
            @pytest.mark.with_all_tx_types()
            @pytest.mark.valid_from("Paris")
            @pytest.mark.valid_before("Shanghai")
            @pytest.mark.state_test_only
            def test_case(state_test, tx_type):
                pass
            """,
            {"passed": 3, "failed": 0, "skipped": 0, "errors": 0},
            None,
            id="with_all_tx_types_valid_before",
        ),
        pytest.param(
            """
            import pytest
            @pytest.mark.with_all_contract_creating_tx_types()
            @pytest.mark.valid_from("Paris")
            @pytest.mark.valid_until("Paris")
            @pytest.mark.state_test_only
            def test_case(state_test, tx_type):
                pass
            """,
            {"passed": 3, "failed": 0, "skipped": 0, "errors": 0},
            None,
            id="with_all_contract_creating_tx_types",
        ),
        pytest.param(
            """
            import pytest
            @pytest.mark.with_all_contract_creating_tx_types()
            @pytest.mark.valid_from("Cancun")
            @pytest.mark.valid_until("Cancun")
            @pytest.mark.state_test_only
            def test_case(state_test, tx_type):
                pass
            """,
            {"passed": 3, "failed": 0, "skipped": 0, "errors": 0},
            None,
            id="with_all_contract_creating_tx_types",
        ),
        pytest.param(
            """
            import pytest
            @pytest.mark.with_all_precompiles()
            @pytest.mark.valid_from("Cancun")
            @pytest.mark.valid_until("Cancun")
            @pytest.mark.state_test_only
            def test_case(state_test, precompile):
                pass
            """,
            {"passed": 10, "failed": 0, "skipped": 0, "errors": 0},
            None,
            id="with_all_precompiles",
        ),
        pytest.param(
            """
            import pytest
            @pytest.mark.with_all_call_opcodes()
            @pytest.mark.valid_from("Cancun")
            @pytest.mark.valid_until("Cancun")
            @pytest.mark.state_test_only
            def test_case(state_test, call_opcode):
                pass
            """,
            {"passed": 4, "failed": 0, "skipped": 0, "errors": 0},
            None,
            id="with_all_call_opcodes",
        ),
        pytest.param(
            """
            import pytest
            from execution_testing import Op
            @pytest.mark.with_all_call_opcodes(selector=lambda call_opcode: call_opcode == Op.CALL)
            @pytest.mark.valid_from("Cancun")
            @pytest.mark.valid_until("Cancun")
            @pytest.mark.state_test_only
            def test_case(state_test, call_opcode):
                pass
            """,  # noqa: E501
            {"passed": 1, "failed": 0, "skipped": 0, "errors": 0},
            None,
            id="with_all_call_opcodes_with_selector",
        ),
        pytest.param(
            """
            import pytest
            @pytest.mark.with_all_create_opcodes()
            @pytest.mark.valid_from("Cancun")
            @pytest.mark.valid_until("Cancun")
            @pytest.mark.state_test_only
            def test_case(state_test, create_opcode):
                pass
            """,
            {"passed": 2, "failed": 0, "skipped": 0, "errors": 0},
            None,
            id="with_all_create_opcodes",
        ),
        pytest.param(
            """
            import pytest
            @pytest.mark.with_all_call_opcodes()
            @pytest.mark.with_all_precompiles()
            @pytest.mark.valid_from("Cancun")
            @pytest.mark.valid_until("Cancun")
            @pytest.mark.state_test_only
            def test_case(state_test, call_opcode, precompile):
                pass
            """,
            {"passed": 4 * 10, "failed": 0, "skipped": 0, "errors": 0},
            None,
            id="with_all_call_opcodes_and_precompiles",
        ),
        pytest.param(
            """
            import pytest
            @pytest.mark.with_all_call_opcodes()
            @pytest.mark.with_all_create_opcodes()
            @pytest.mark.valid_from("Cancun")
            @pytest.mark.valid_until("Cancun")
            @pytest.mark.state_test_only
            def test_case(state_test, call_opcode, create_opcode):
                pass
            """,
            {"passed": 2 * 4, "failed": 0, "skipped": 0, "errors": 0},
            None,
            id="with_all_call_opcodes_and_create_opcodes",
        ),
        pytest.param(
            """
            import pytest
            @pytest.mark.with_all_system_contracts()
            @pytest.mark.valid_from("Cancun")
            @pytest.mark.valid_until("Cancun")
            @pytest.mark.state_test_only
            def test_case(state_test, system_contract):
                pass
            """,
            {"passed": 1, "failed": 0, "skipped": 0, "errors": 0},
            None,
            id="with_all_system_contracts",
        ),
        pytest.param(
            """
            import pytest
            @pytest.mark.with_all_system_contract_request_types()
            @pytest.mark.valid_from("Prague")
            @pytest.mark.valid_until("Prague")
            @pytest.mark.state_test_only
            def test_case(state_test, request_class):
                pass
            """,
            {"passed": 3, "failed": 0, "skipped": 0, "errors": 0},
            None,
            id="with_all_system_contract_request_types",
        ),
        pytest.param(
            """
            import pytest
            from execution_testing import  Transaction
            @pytest.mark.with_all_typed_transactions
            @pytest.mark.valid_from("Berlin")
            @pytest.mark.valid_until("Berlin")
            @pytest.mark.state_test_only
            def test_case(state_test, typed_transaction):
                assert isinstance(typed_transaction, Transaction)
                assert typed_transaction.ty in [0, 1]  # Berlin supports types 0 and 1
            """,  # noqa: E501
            {"passed": 2, "failed": 0, "skipped": 0, "errors": 0},
            None,
            id="with_all_typed_transactions_berlin",
        ),
        pytest.param(
            """
            import pytest
            from execution_testing import  Transaction
            @pytest.mark.with_all_typed_transactions()
            @pytest.mark.valid_from("London")
            @pytest.mark.valid_until("London")
            @pytest.mark.state_test_only
            def test_case(state_test, typed_transaction, pre):
                assert isinstance(typed_transaction, Transaction)
                assert typed_transaction.ty in [0, 1, 2]  # London supports types 0, 1, 2
            """,  # noqa: E501
            {"passed": 3, "failed": 0, "skipped": 0, "errors": 0},
            None,
            id="with_all_typed_transactions_london",
        ),
        pytest.param(
            """
            import pytest
            from execution_testing import  Transaction
            from execution_testing.base_types import AccessList

            # Override the type 3 transaction fixture
            @pytest.fixture
            def type_3_default_transaction(pre):
                sender = pre.fund_eoa()

                return Transaction(
                    ty=3,
                    sender=sender,
                    max_fee_per_gas=10**10,
                    max_priority_fee_per_gas=10**9,
                    max_fee_per_blob_gas=10**8,
                    gas_limit=300_000,
                    data=b"\\xFF" * 50,
                    access_list=[
                        AccessList(address=0x1111, storage_keys=[10, 20]),
                    ],
                    blob_versioned_hashes=[
                        0x0111111111111111111111111111111111111111111111111111111111111111,
                    ],
                )

            @pytest.mark.with_all_typed_transactions()
            @pytest.mark.valid_at("Cancun")
            @pytest.mark.state_test_only
            def test_case(state_test, typed_transaction, pre):
                assert isinstance(typed_transaction, Transaction)
                if typed_transaction.ty == 3:
                    # Verify our override worked
                    assert typed_transaction.data == b"\\xFF" * 50
                    assert len(typed_transaction.blob_versioned_hashes) == 1
            """,
            {"passed": 4, "failed": 0, "skipped": 0, "errors": 0},
            None,
            id="with_all_typed_transactions_with_override",
        ),
        pytest.param(
            """
            import pytest
            @pytest.mark.with_all_tx_types(invalid_parameter="invalid")
            @pytest.mark.valid_from("Paris")
            @pytest.mark.valid_until("Paris")
            @pytest.mark.state_test_only
            def test_case(state_test, tx_type):
                pass
            """,
            {"passed": 0, "failed": 0, "skipped": 0, "errors": 1},
            "Unknown arguments to with_all_tx_types",
            id="invalid_covariant_marker_parameter",
        ),
        pytest.param(
            """
            import pytest
            @pytest.mark.with_all_tx_types(selector=None)
            @pytest.mark.valid_from("Paris")
            @pytest.mark.valid_until("Paris")
            @pytest.mark.state_test_only
            def test_case(state_test, tx_type):
                pass
            """,
            {"passed": 0, "failed": 0, "skipped": 0, "errors": 1},
            "selector must be a function",
            id="invalid_selector",
        ),
        pytest.param(
            """
            import pytest
            @pytest.mark.with_all_tx_types(lambda tx_type: tx_type != 0)
            @pytest.mark.valid_from("Paris")
            @pytest.mark.valid_until("Paris")
            @pytest.mark.state_test_only
            def test_case(state_test, tx_type):
                pass
            """,
            {"passed": 0, "failed": 0, "skipped": 0, "errors": 1},
            "Only keyword arguments are supported",
            id="selector_as_positional_argument",
        ),
        pytest.param(
            """
            import pytest

            def covariant_function(fork):
                return [1, 2] if fork.name() == "Paris" else [3, 4, 5]

            @pytest.mark.parametrize_by_fork(
                argnames=["test_parameter"],
                fn=covariant_function,
            )
            @pytest.mark.valid_from("Paris")
            @pytest.mark.valid_until("Shanghai")
            @pytest.mark.state_test_only
            def test_case(state_test, test_parameter):
                pass
            """,
            {"passed": 5, "failed": 0, "skipped": 0, "errors": 0},
            None,
            id="custom_covariant_marker",
        ),
        pytest.param(
            """
            import pytest

            def covariant_function(fork):
                return [[1, 2], [3, 4]] if fork.name() == "Paris" else [[4, 5], [5, 6], [6, 7]]

            @pytest.mark.parametrize_by_fork("test_parameter,test_parameter_2", covariant_function)
            @pytest.mark.valid_from("Paris")
            @pytest.mark.valid_until("Shanghai")
            @pytest.mark.state_test_only
            def test_case(state_test, test_parameter, test_parameter_2):
                pass
            """,  # noqa: E501
            {"passed": 5, "failed": 0, "skipped": 0, "errors": 0},
            None,
            id="multi_parameter_custom_covariant_marker",
        ),
        pytest.param(
            """
            import pytest

            def covariant_function(fork):
                return [
                    pytest.param(1, id="first_value"),
                    2,
                ] if fork.name() == "Paris" else [
                    pytest.param(3, id="third_value"),
                    4,
                    5,
                ]

            @pytest.mark.parametrize_by_fork("test_parameter",covariant_function)
            @pytest.mark.valid_from("Paris")
            @pytest.mark.valid_until("Shanghai")
            @pytest.mark.state_test_only
            def test_case(state_test, test_parameter):
                pass
            """,
            {"passed": 5, "failed": 0, "skipped": 0, "errors": 0},
            None,
            id="custom_covariant_marker_pytest_param_id",
        ),
        pytest.param(
            """
            import pytest

            def covariant_function(fork):
                return [
                    pytest.param(1, 2, id="first_test"),
                    pytest.param(3, 4, id="second_test"),
                ] if fork.name() == "Paris" else [
                    pytest.param(4, 5, id="fourth_test"),
                    pytest.param(5, 6, id="fifth_test"),
                    pytest.param(6, 7, id="sixth_test"),
                ]

            @pytest.mark.parametrize_by_fork(argnames=[
                "test_parameter", "test_parameter_2"
            ], fn=covariant_function)
            @pytest.mark.valid_from("Paris")
            @pytest.mark.valid_until("Shanghai")
            @pytest.mark.state_test_only
            def test_case(state_test, test_parameter, test_parameter_2):
                pass
            """,
            {"passed": 5, "failed": 0, "skipped": 0, "errors": 0},
            None,
            id="multi_parameter_custom_covariant_marker_pytest_param_id",
        ),
    ],
)
def test_fork_covariant_markers(
    pytester: pytest.Pytester,
    test_function: str,
    outcomes: dict,
    error_string: str | None,
) -> None:
    """
    Test fork covariant markers in an isolated test session, i.e., in
    a `fill` execution.

    In the case of an error, check that the expected error string is in the
    console output.
    """
    pytester.makepyfile(test_function)
    pytester.copy_example(
        name="src/execution_testing/cli/pytest_commands/pytest_ini_files/pytest-fill.ini"
    )
    result = pytester.runpytest("-c", "pytest-fill.ini")
    result.assert_outcomes(**outcomes)
    if outcomes.get("errors"):
        assert error_string is not None
        assert error_string in "\n".join(result.stdout.lines)


def test_with_all_protocol_verifiers(pytester: pytest.Pytester) -> None:
    """
    Test that `with_all_protocol_verifiers` yields one case for each
    protocol verifier of the fork, and none of the fork's precompiles.
    """
    pytester.makepyfile(
        """
        import pytest
        @pytest.mark.with_all_protocol_verifiers()
        @pytest.mark.valid_from("Bogota")
        @pytest.mark.valid_until("Bogota")
        @pytest.mark.state_test_only
        def test_case(state_test, fork, protocol_verifier):
            assert protocol_verifier in fork.protocol_verifiers()
            assert protocol_verifier not in fork.precompiles()
        """
    )
    pytester.copy_example(
        name="src/execution_testing/cli/pytest_commands/pytest_ini_files/pytest-fill.ini"
    )
    result = pytester.runpytest("-c", "pytest-fill.ini", "--fork", "Bogota")
    # `--fork Bogota` also selects the transition fork into Bogota, which
    # is parametrized with the same verifiers.
    result.assert_outcomes(passed=2 * len(Bogota.protocol_verifiers()))


@pytest.mark.parametrize(
    "marker,expected_modes",
    [
        pytest.param(
            "with_all_frame_modes()",
            Bogota.frame_modes(),
            id="all_modes",
        ),
        pytest.param(
            "with_all_frame_modes("
            "selector=lambda frame_mode: frame_mode != FrameMode.PROOF)",
            [m for m in Bogota.frame_modes() if m != FrameMode.PROOF],
            id="selector_without_proof",
        ),
    ],
)
def test_with_all_frame_modes(
    pytester: pytest.Pytester, marker: str, expected_modes: List[FrameMode]
) -> None:
    """
    Test that `with_all_frame_modes` yields one case for each frame mode
    of the fork, named after the mode, and that a selector narrows them.
    """
    pytester.makepyfile(
        f"""
        import pytest
        from execution_testing import FrameMode
        @pytest.mark.{marker}
        @pytest.mark.valid_from("Bogota")
        @pytest.mark.valid_until("Bogota")
        @pytest.mark.state_test_only
        def test_case(state_test, fork, frame_mode):
            assert isinstance(frame_mode, FrameMode)
            assert frame_mode in fork.frame_modes()
        """
    )
    pytester.copy_example(
        name="src/execution_testing/cli/pytest_commands/pytest_ini_files/pytest-fill.ini"
    )
    result = pytester.runpytest(
        "-c", "pytest-fill.ini", "--fork", "Bogota", "-v"
    )
    # `--fork Bogota` also selects the transition fork into Bogota, which
    # is parametrized with the same modes.
    result.assert_outcomes(passed=2 * len(expected_modes))
    result.stdout.fnmatch_lines_random(
        [f"*fork_Bogota-frame_mode_{mode.name}*" for mode in expected_modes]
    )


def test_with_all_delegation_designations_sets_the_pre_default(
    pytester: pytest.Pytester,
) -> None:
    """
    Test that `with_all_delegation_designations` makes each designation of
    the fork the default of `pre.fund_eoa` in its own case, that an
    explicit designation overrides it, and that an unmarked test keeps the
    EIP-7702 designation.
    """
    # A second designation for Prague, standing in for one a future fork
    # adds: with only one, every case would write the default anyway.
    pytester.makeconftest(
        """
        from execution_testing import Bytes
        from execution_testing.forks import Prague


        class OtherDesignation(Bytes):
            def designate(self, address):
                return Bytes(self + address)

            def __str__(self):
                return "other"


        OTHER = OtherDesignation(b"\\xef\\x01\\x7f")
        _designations = Prague.delegation_designations.__func__
        Prague.delegation_designations = classmethod(
            lambda cls: _designations(cls) + [OTHER]
        )
        """
    )
    pytester.makepyfile(
        """
        import pytest
        from execution_testing import Address, DelegationDesignation

        DELEGATE = Address(0x1234)


        @pytest.mark.with_all_delegation_designations()
        @pytest.mark.valid_from("Prague")
        @pytest.mark.valid_until("Prague")
        @pytest.mark.state_test_only
        def test_marked(state_test, pre, fork, delegation_designation):
            assert delegation_designation in fork.delegation_designations()
            eoa = pre.fund_eoa(delegation=DELEGATE)
            assert pre[eoa].code == delegation_designation.designate(DELEGATE)
            own = pre.fund_eoa(delegation="Self")
            assert pre[own].code == delegation_designation.designate(own)
            # A designation without a delegation has nothing to designate.
            with pytest.raises(ValueError):
                pre.fund_eoa(delegation_designation=delegation_designation)
            # An explicit designation overrides the parametrized default.
            explicit = pre.fund_eoa(
                delegation=DELEGATE,
                delegation_designation=DelegationDesignation.ECDSA_ENABLED,
            )
            assert pre[explicit].code == (
                DelegationDesignation.ECDSA_ENABLED.designate(DELEGATE)
            )


        @pytest.mark.valid_from("Prague")
        @pytest.mark.valid_until("Prague")
        @pytest.mark.state_test_only
        def test_unmarked(state_test, pre):
            eoa = pre.fund_eoa(delegation=DELEGATE)
            assert pre[eoa].code == (
                DelegationDesignation.ECDSA_ENABLED.designate(DELEGATE)
            )
        """
    )
    pytester.copy_example(
        name="src/execution_testing/cli/pytest_commands/pytest_ini_files/pytest-fill.ini"
    )
    # In a subprocess: the conftest patches the `Prague` class, which would
    # otherwise leak into the rest of this session.
    result = pytester.runpytest_subprocess(
        "-c", "pytest-fill.ini", "--fork", "Prague", "-v"
    )
    result.assert_outcomes(passed=3)
    # The marker filled a case for the stand-in designation too.
    result.stdout.fnmatch_lines(
        [
            "*::test_marked?*delegation_designation_ecdsa_enabled*",
            "*::test_marked?*delegation_designation_other*",
            "*::test_unmarked?*",
        ]
    )


# -- filter_combinations marker tests --


@pytest.mark.parametrize(
    "test_function,expected_outcomes,error_string",
    [
        pytest.param(
            """
            import pytest
            from execution_testing import Op

            @pytest.mark.with_all_call_opcodes()
            @pytest.mark.parametrize("value", [0, 1])
            @pytest.mark.filter_combinations(
                lambda call_opcode, value, **_: (
                    "value" in call_opcode.kwargs or value == 0
                ),
                reason="opcode does not support value argument",
            )
            @pytest.mark.valid_from("Cancun")
            @pytest.mark.valid_until("Cancun")
            @pytest.mark.state_test_only
            def test_case(state_test, call_opcode, value):
                pass
            """,
            # 4 opcodes × 2 values = 8; STATICCALL and DELEGATECALL
            # lack "value" kwarg → 2 deselected (value=1 for each).
            {"passed": 6, "failed": 0, "deselected": 2},
            None,
            id="filter_combinations_covariant_cross_parametrize",
        ),
        pytest.param(
            """
            import pytest

            @pytest.mark.parametrize("a", [1, 2, 3])
            @pytest.mark.parametrize("b", [10, 20])
            @pytest.mark.filter_combinations(
                lambda a, b, **_: a + b != 12,
                reason="a + b must not equal 12",
            )
            @pytest.mark.valid_from("Cancun")
            @pytest.mark.valid_until("Cancun")
            @pytest.mark.state_test_only
            def test_case(state_test, a, b):
                pass
            """,
            # 3 × 2 = 6; (2, 10) rejected → 5 passed, 1 deselected.
            {"passed": 5, "failed": 0, "deselected": 1},
            None,
            id="filter_combinations_regular_parametrize_only",
        ),
        pytest.param(
            """
            import pytest

            @pytest.mark.parametrize("a", [1, 2, 3])
            @pytest.mark.filter_combinations(
                lambda a, **_: True,
                reason="keep all",
            )
            @pytest.mark.valid_from("Cancun")
            @pytest.mark.valid_until("Cancun")
            @pytest.mark.state_test_only
            def test_case(state_test, a):
                pass
            """,
            {"passed": 3, "failed": 0, "deselected": 0},
            None,
            id="filter_combinations_keeps_all",
        ),
        pytest.param(
            """
            import pytest

            @pytest.mark.parametrize("a", [1, 2, 3])
            @pytest.mark.parametrize("b", [10, 20])
            @pytest.mark.filter_combinations(
                lambda a, **_: a != 3,
                reason="exclude a=3",
            )
            @pytest.mark.filter_combinations(
                lambda b, **_: b != 20,
                reason="exclude b=20",
            )
            @pytest.mark.valid_from("Cancun")
            @pytest.mark.valid_until("Cancun")
            @pytest.mark.state_test_only
            def test_case(state_test, a, b):
                pass
            """,
            # 3 × 2 = 6; first marker removes a=3 (2 items),
            # second removes b=20 (2 of the remaining 4) → 2 passed.
            {"passed": 2, "failed": 0, "deselected": 4},
            None,
            id="filter_combinations_stacked_and_logic",
        ),
        pytest.param(
            """
            import pytest

            @pytest.mark.parametrize("a", [1, 2])
            @pytest.mark.filter_combinations(
                lambda a, **_: False,
                reason="reject everything",
            )
            @pytest.mark.valid_from("Cancun")
            @pytest.mark.valid_until("Cancun")
            @pytest.mark.state_test_only
            def test_case(state_test, a):
                pass
            """,
            {},
            "filter_combinations deselected all",
            id="filter_combinations_empty_set_error",
        ),
        pytest.param(
            """
            import pytest

            @pytest.mark.parametrize("a", [1, 2])
            @pytest.mark.filter_combinations(
                lambda nonexistent_param, **_: True,
                reason="predicate names a parameter that does not exist",
            )
            @pytest.mark.valid_from("Cancun")
            @pytest.mark.valid_until("Cancun")
            @pytest.mark.state_test_only
            def test_case(state_test, a):
                pass
            """,
            {},
            "cannot be called with the item's params",
            id="filter_combinations_bad_predicate_signature_error",
        ),
    ],
)
def test_filter_combinations(
    pytester: pytest.Pytester,
    test_function: str,
    expected_outcomes: dict,
    error_string: str | None,
) -> None:
    """Test the ``filter_combinations`` marker in an isolated fill session."""
    pytester.makepyfile(test_function)
    pytester.copy_example(
        name="src/execution_testing/cli/pytest_commands/"
        "pytest_ini_files/pytest-fill.ini"
    )
    result = pytester.runpytest("-c", "pytest-fill.ini")
    if error_string is not None:
        assert result.ret == pytest.ExitCode.USAGE_ERROR
        assert error_string in "\n".join(result.stdout.lines)
        return
    outcomes = result.parseoutcomes()
    for key, expected in expected_outcomes.items():
        assert outcomes.get(key, 0) == expected, (
            f"{key}: expected {expected}, got {outcomes.get(key, 0)}"
        )
