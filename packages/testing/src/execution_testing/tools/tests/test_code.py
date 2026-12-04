"""Test suite for `ethereum_test.code` module."""

from typing import Mapping

import pytest

from execution_testing.base_types import (
    Address,
    Hash,
    TestAddress,
    TestPrivateKey,
)
from execution_testing.client_clis import TransitionTool
from execution_testing.fixtures import BlockchainFixture
from execution_testing.forks import (
    Cancun,
)
from execution_testing.specs import StateTest
from execution_testing.test_types import (
    Account,
    Alloc,
    Environment,
    Transaction,
)
from execution_testing.vm import Bytecode, Op

from ..tools_code import (
    CalldataCase,
    Case,
    Conditional,
    Initcode,
    Operands,
    Switch,
)


@pytest.mark.parametrize(
    "initcode,bytecode",
    [
        pytest.param(
            Initcode(),
            bytes(
                [
                    0x61,
                    0x00,
                    0x00,
                    0x60,
                    0x00,
                    0x81,
                    0x60,
                    0x0B,
                    0x82,
                    0x39,
                    0xF3,
                ]
            ),
            id="empty-deployed-code",
        ),
        pytest.param(
            Initcode(initcode_prefix=Op.STOP),
            bytes(
                [
                    0x00,
                    0x61,
                    0x00,
                    0x00,
                    0x60,
                    0x00,
                    0x81,
                    0x60,
                    0x0C,
                    0x82,
                    0x39,
                    0xF3,
                ]
            ),
            id="empty-deployed-code-with-prefix",
        ),
        pytest.param(
            Initcode(initcode_length=20),
            bytes(
                [
                    0x61,
                    0x00,
                    0x00,
                    0x60,
                    0x00,
                    0x81,
                    0x60,
                    0x0B,
                    0x82,
                    0x39,
                    0xF3,
                ]
                + [0x00] * 9  # padding
            ),
            id="empty-deployed-code-with-padding",
        ),
        pytest.param(
            Initcode(deploy_code=Op.STOP, initcode_length=20),
            bytes(
                [
                    0x61,
                    0x00,
                    0x01,
                    0x60,
                    0x00,
                    0x81,
                    0x60,
                    0x0B,
                    0x82,
                    0x39,
                    0xF3,
                ]
                + [0x00]  # deployed code
                + [0x00] * 8  # padding
            ),
            id="single-byte-deployed-code-with-padding",
        ),
        pytest.param(
            Initcode(
                deploy_code=Op.STOP,
                initcode_prefix=Op.SSTORE(0, 1),
                initcode_length=20,
            ),
            bytes(
                [
                    0x60,
                    0x01,
                    0x60,
                    0x00,
                    0x55,
                    0x61,
                    0x00,
                    0x01,
                    0x60,
                    0x00,
                    0x81,
                    0x60,
                    0x10,
                    0x82,
                    0x39,
                    0xF3,
                ]
                + [0x00]  # deployed code
                + [0x00] * 3  # padding
            ),
            id="single-byte-deployed-code-with-padding-and-prefix",
        ),
    ],
)
def test_initcode(initcode: Initcode, bytecode: bytes) -> None:  # noqa: D103
    assert bytes(initcode) == bytecode


@pytest.mark.parametrize(
    "prefix_length,deploy_code,length_push,offset_push",
    [
        pytest.param(
            244,
            Op.SSTORE(0, 1) + Op.STOP,
            Op.PUSH2(6),
            Op.PUSH1(0xFF),
            id="offset-fits-push1",
        ),
        pytest.param(
            245,
            Op.SSTORE(0, 1) + Op.STOP,
            Op.PUSH2(6),
            Op.PUSH2(0x0101),
            id="offset-needs-push2",
        ),
        pytest.param(
            3000,
            Op.SSTORE(0, 1) + Op.STOP,
            Op.PUSH2(6),
            Op.PUSH2(3000 + 12),
            id="execute-sized-prefix",
        ),
        pytest.param(
            65524,
            Op.SSTORE(0, 1) + Op.STOP,
            Op.PUSH2(6),
            Op.PUSH3(65537),
            id="widened-offset-needs-push3",
        ),
        pytest.param(
            243,
            Op.STOP * 65536,
            Op.PUSH3(65536),
            Op.PUSH1(0xFF),
            id="long-code-offset-fits-push1",
        ),
        pytest.param(
            244,
            Op.STOP * 65536,
            Op.PUSH3(65536),
            Op.PUSH2(0x0101),
            id="long-code-offset-needs-push2",
        ),
    ],
)
def test_initcode_long_prefix(
    prefix_length: int,
    deploy_code: Bytecode,
    length_push: Bytecode,
    offset_push: Bytecode,
) -> None:
    """
    Test that a long prefix widens the push of the deploy code offset, and
    that the offset still points at the deploy code.
    """
    prefix = Op.JUMPDEST * prefix_length
    header = (
        prefix
        + length_push
        + Op.PUSH1(0)
        + Op.DUP2
        + offset_push
        + Op.DUP3
        + Op.CODECOPY
        + Op.RETURN
    )
    assert int.from_bytes(bytes(offset_push)[1:]) == len(header)
    initcode = Initcode(deploy_code=deploy_code, initcode_prefix=prefix)
    assert bytes(initcode) == bytes(header + deploy_code)


@pytest.mark.parametrize(
    "initcode,reference",
    [
        pytest.param(
            Initcode(),
            Initcode(),
            id="empty-deployed-code",
        ),
        pytest.param(
            # Both initcodes deploy code of the same size, but the execution
            # cost of the deployed codes differ, make sure that `gas_cost`
            # is not influenced by the deployed code's execution cost.
            Initcode(deploy_code=Op.MSTORE(0, 0, new_memory_size=0)),
            Initcode(deploy_code=Op.MSTORE(0xFF, 0, new_memory_size=0xFF)),
            id="non-empty-deployed-code",
        ),
    ],
)
def test_initcode_gas_cost(initcode: Initcode, reference: Initcode) -> None:
    """
    Test that the gas cost of the initcode is calculated correctly.
    """
    assert initcode.gas_cost(Cancun) == reference.gas_cost(Cancun)
    if initcode.deploy_code != reference.deploy_code:
        initcode_deploy_code = initcode.deploy_code
        assert isinstance(initcode_deploy_code, Bytecode)
        reference_deploy_code = reference.deploy_code
        assert isinstance(reference_deploy_code, Bytecode)
        assert initcode_deploy_code.gas_cost(
            Cancun
        ) != reference_deploy_code.gas_cost(Cancun)


@pytest.mark.parametrize(
    "conditional_bytecode,expected",
    [
        (
            Conditional(
                condition=Op.CALLDATALOAD(0),
                if_true=Op.MSTORE(0, Op.SLOAD(0)) + Op.RETURN(0, 32),
                if_false=Op.SSTORE(0, 69),
            ),
            bytes.fromhex(
                "600035600d5801576045600055600f5801565b60005460005260206000f35b"
            ),
        ),
    ],
)
def test_opcodes_if(conditional_bytecode: bytes, expected: bytes) -> None:
    """
    Test that the if opcode macro is transformed into bytecode as expected.
    """
    assert bytes(conditional_bytecode) == expected


CONDITION_BYTECODE = (
    Op.PUSH1[0] + Op.CALLDATALOAD + Op.PUSH1[0x0E] + Op.PC + Op.ADD + Op.JUMPI
)
"""
`Op.CALLDATALOAD(0)` followed by the jump that a conditional takes to
its true branch, fourteen bytes ahead of the program counter.
"""


@pytest.mark.parametrize(
    "condition,expected",
    [
        pytest.param(
            True,
            CONDITION_BYTECODE
            + Op.JUMPDEST
            + Op.PUSH1[1]
            + Op.PUSH1[0]
            + Op.SSTORE
            + Op.STOP,
            id="true",
        ),
        pytest.param(
            False,
            CONDITION_BYTECODE
            + Op.PUSH1[1]
            + Op.PUSH1[1]
            + Op.SSTORE
            + Op.STOP,
            id="false",
        ),
    ],
)
def test_conditional_branch_of_terminating_bodies(
    condition: bool, expected: Bytecode
) -> None:
    """
    Take the branch of a conditional whose bodies both terminate.

    Neither body returns, so the jump closing the false branch and the
    jumpdest rejoining the two paths are never reached, and pricing
    the branch must leave them out.
    """
    conditional = Conditional(
        condition=Op.CALLDATALOAD(0),
        if_true=Op.SSTORE(0, 1) + Op.STOP,
        if_false=Op.SSTORE(1, 1) + Op.STOP,
    )
    branch = conditional.branch(condition=condition)
    assert bytes(branch) == bytes(expected)
    assert not bytes(branch).endswith(bytes(Op.JUMPDEST))


def test_conditional_branch_of_returning_bodies() -> None:
    """
    Take the branch of a conditional whose bodies return.

    Both paths rejoin at the closing jumpdest, which the false branch
    reaches through the jump that skips the true branch.
    """
    conditional = Conditional(
        condition=Op.CALLDATALOAD(0),
        if_true=Op.POP(1),
        if_false=Op.POP(2),
    )
    for condition in (True, False):
        branch = conditional.branch(condition=condition)
        assert bytes(branch).endswith(bytes(Op.JUMPDEST))
    false_branch = conditional.branch(condition=False)
    assert bytes(Op.JUMP) in bytes(false_branch)


def test_conditional_branch_prices_one_path() -> None:
    """
    Price each branch of a conditional on its own.

    The whole bytecode holds both bodies, so its cost prices neither
    path; each branch carries the cost of the body it runs.
    """
    conditional = Conditional(
        condition=Op.CALLDATALOAD(0),
        if_true=Op.SSTORE(0, 1) + Op.STOP,
        if_false=Op.STOP,
    )
    taken = conditional.branch(condition=True)
    skipped = conditional.branch(condition=False)
    assert taken.gas_cost(Cancun) > skipped.gas_cost(Cancun)
    assert conditional.gas_cost(Cancun) > taken.gas_cost(Cancun)
    assert skipped.state_cost(Cancun) == 0
    assert taken.execution_cost(Cancun) == taken.gas_cost(
        Cancun
    ) - taken.state_cost(Cancun)


def test_switch_branch_tests_every_earlier_condition() -> None:
    """
    Take the branch of a switch, which tests each case in turn.

    A case runs only once every case before it has been tested and
    failed, so its branch carries those conditions; the default runs
    only once every case has failed.
    """
    switch = Switch(
        cases=[
            CalldataCase(value=0, action=Op.SSTORE(0, 1) + Op.STOP),
            CalldataCase(value=1, action=Op.SSTORE(1, 1) + Op.STOP),
        ],
        default_action=Op.STOP,
    )
    first = switch.branch(case=0)
    second = switch.branch(case=1)
    default = switch.branch(case=None)
    # The second case pays to test the first case's condition too.
    assert second.gas_cost(Cancun) > first.gas_cost(Cancun)
    # The default runs no action, yet paid for both conditions.
    assert default.gas_cost(Cancun) > Op.STOP.gas_cost(Cancun)
    assert first.state_cost(Cancun) == second.state_cost(Cancun)
    assert default.state_cost(Cancun) == 0


def test_switch_branch_of_terminating_actions() -> None:
    """
    Take the branch of a switch whose actions all terminate.

    No action returns, so the jump rejoining the cases and the jumpdest
    they rejoin at are never reached, and pricing a branch must leave
    them out.
    """
    switch = Switch(
        cases=[CalldataCase(value=0, action=Op.SSTORE(0, 1) + Op.STOP)],
        default_action=Op.STOP,
    )
    for case in (0, None):
        branch = switch.branch(case=case)
        assert bytes(branch).endswith(bytes(Op.STOP))
        assert not bytes(branch).endswith(bytes(Op.JUMPDEST))


def test_switch_branch_of_returning_actions() -> None:
    """
    Take the branch of a switch whose actions return.

    Every path rejoins at the closing jumpdest, reached through the
    jump that each action ends with.
    """
    switch = Switch(
        cases=[CalldataCase(value=0, action=Op.POP(1))],
        default_action=Op.POP(2),
    )
    for case in (0, None):
        branch = switch.branch(case=case)
        assert bytes(branch).endswith(bytes(Op.JUMPDEST))
        assert bytes(Op.JUMP) in bytes(branch)


@pytest.mark.parametrize(
    "tx_data,switch_bytecode,expected_storage",
    [
        pytest.param(
            Hash(1),
            Switch(
                cases=[
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 1),
                        action=Op.SSTORE(0, 1),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 2),
                        action=Op.SSTORE(0, 2),
                    ),
                ],
                default_action=None,
            ),
            {0: 1},
            id="no-default-action-condition-met",
        ),
        pytest.param(
            Hash(1),
            Switch(
                cases=[
                    CalldataCase(value=1, action=Op.SSTORE(0, 1)),
                    CalldataCase(value=2, action=Op.SSTORE(0, 2)),
                ],
                default_action=None,
            ),
            {0: 1},
            id="no-default-action-condition-met-calldata",
        ),
        pytest.param(
            Hash(0),
            Switch(
                cases=[
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 1),
                        action=Op.SSTORE(0, 1),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 2),
                        action=Op.SSTORE(0, 2),
                    ),
                ],
                default_action=None,
            ),
            {0: 0},
            id="no-default-action-no-condition-met",
        ),
        pytest.param(
            Hash(1),
            Switch(
                cases=[],
                default_action=Op.SSTORE(0, 3),
            ),
            {0: 3},
            id="no-cases",
        ),
        pytest.param(
            Hash(1),
            Switch(
                cases=[
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 1),
                        action=Op.SSTORE(0, 1),
                    )
                ],
                default_action=Op.SSTORE(0, 3),
            ),
            {0: 1},
            id="one-case-condition-met",
        ),
        pytest.param(
            Hash(0),
            Switch(
                cases=[
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 1),
                        action=Op.SSTORE(0, 1),
                    )
                ],
                default_action=Op.SSTORE(0, 3),
            ),
            {0: 3},
            id="one-case-condition-not-met",
        ),
        pytest.param(
            Hash(0),
            Switch(
                cases=[
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 1),
                        action=Op.SSTORE(0, 1),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 2),
                        action=Op.SSTORE(0, 2),
                    ),
                ],
                default_action=Op.SSTORE(0, 3),
            ),
            {0: 3},
            id="two-cases-no-condition-met",
        ),
        pytest.param(
            Hash(1),
            Switch(
                cases=[
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 1),
                        action=Op.SSTORE(0, 1),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 2),
                        action=Op.SSTORE(0, 2),
                    ),
                ],
                default_action=Op.SSTORE(0, 3),
            ),
            {0: 1},
            id="two-cases-first-condition-met",
        ),
        pytest.param(
            Hash(2),
            Switch(
                cases=[
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 1),
                        action=Op.SSTORE(0, 1),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 2),
                        action=Op.SSTORE(0, 2),
                    ),
                ],
                default_action=Op.SSTORE(0, 3),
            ),
            {0: 2},
            id="two-cases-second-condition-met",
        ),
        pytest.param(
            Hash(1),
            Switch(
                cases=[
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 1),
                        action=Op.SSTORE(0, 1),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 2),
                        action=Op.SSTORE(0, 2),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 3),
                        action=Op.SSTORE(0, 3),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 4),
                        action=Op.SSTORE(0, 4),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 5),
                        action=Op.SSTORE(0, 5),
                    ),
                ],
                default_action=Op.SSTORE(0, 6),
            ),
            {0: 1},
            id="five-cases-first-condition-met",
        ),
        pytest.param(
            Hash(1),
            Switch(
                cases=[
                    CalldataCase(value=1, action=Op.SSTORE(0, 1)),
                    CalldataCase(value=2, action=Op.SSTORE(0, 2)),
                    CalldataCase(value=3, action=Op.SSTORE(0, 3)),
                    CalldataCase(value=4, action=Op.SSTORE(0, 4)),
                    CalldataCase(value=5, action=Op.SSTORE(0, 5)),
                ],
                default_action=Op.SSTORE(0, 6),
            ),
            {0: 1},
            id="five-cases-first-condition-met-calldata",
        ),
        pytest.param(
            Hash(3),
            Switch(
                cases=[
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 1),
                        action=Op.SSTORE(0, 1),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 2),
                        action=Op.SSTORE(0, 2),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 3),
                        action=Op.SSTORE(0, 3),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 4),
                        action=Op.SSTORE(0, 4),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 5),
                        action=Op.SSTORE(0, 5),
                    ),
                ],
                default_action=Op.SSTORE(0, 6),
            ),
            {0: 3},
            id="five-cases-third-condition-met",
        ),
        pytest.param(
            Hash(3),
            Switch(
                cases=[
                    CalldataCase(value=1, action=Op.SSTORE(0, 1)),
                    CalldataCase(value=2, action=Op.SSTORE(0, 2)),
                    CalldataCase(value=3, action=Op.SSTORE(0, 3)),
                    CalldataCase(value=4, action=Op.SSTORE(0, 4)),
                    CalldataCase(value=5, action=Op.SSTORE(0, 5)),
                ],
                default_action=Op.SSTORE(0, 6),
            ),
            {0: 3},
            id="five-cases-third-condition-met-calldata",
        ),
        pytest.param(
            Hash(5),
            Switch(
                cases=[
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 1),
                        action=Op.SSTORE(0, 1),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 2),
                        action=Op.SSTORE(0, 2),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 3),
                        action=Op.SSTORE(0, 3),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 4),
                        action=Op.SSTORE(0, 4),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 5),
                        action=Op.SSTORE(0, 5),
                    ),
                ],
                default_action=Op.SSTORE(0, 6),
            ),
            {0: 5},
            id="five-cases-last-met",
        ),
        pytest.param(
            Hash(3),
            Switch(
                cases=[
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 1),
                        action=Op.SSTORE(0, 1),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 2),
                        action=Op.SSTORE(0, 2),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 3),
                        action=Op.SSTORE(0, 3),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 3),
                        action=Op.SSTORE(0, 4),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 3),
                        action=Op.SSTORE(0, 5),
                    ),
                ],
                default_action=Op.SSTORE(0, 6),
            ),
            {0: 3},
            # first in list should be evaluated
            id="five-cases-multiple-conditions-met",
        ),
        pytest.param(
            Hash(9),
            Switch(
                cases=[
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 1),
                        action=Op.SSTORE(0, 1),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 2),
                        action=Op.SSTORE(0, 2),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 3),
                        action=Op.SSTORE(0, 3),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 4),
                        action=Op.SSTORE(0, 4),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 5),
                        action=Op.SSTORE(0, 5),
                    ),
                ],
                default_action=Op.SSTORE(0, 6),
            ),
            {0: 6},
            id="five-cases-no-condition-met",
        ),
        pytest.param(
            Hash(0),
            Switch(
                cases=[
                    Case(condition=Op.EQ(1, 2), action=Op.SSTORE(0, 1)),
                    Case(condition=Op.EQ(1, 2), action=Op.SSTORE(0, 1)),
                    Case(condition=Op.EQ(1, 2), action=Op.SSTORE(0, 1)),
                    Case(condition=Op.EQ(1, 1), action=Op.SSTORE(0, 2)),
                    Case(condition=Op.EQ(1, 2), action=Op.SSTORE(0, 1)),
                ],
                default_action=None,
            ),
            {0: 2},
            id="no-calldataload-condition-met",
        ),
        pytest.param(
            Hash(0),
            Switch(
                cases=[
                    Case(condition=Op.EQ(1, 2), action=Op.SSTORE(0, 1)),
                    Case(condition=Op.EQ(1, 2), action=Op.SSTORE(0, 1)),
                    Case(
                        condition=Op.EQ(1, 2),
                        action=Op.SSTORE(0, 1)
                        + Op.SSTORE(1, 1)
                        + Op.SSTORE(2, 1),
                    ),
                    Case(
                        condition=Op.EQ(1, 1),
                        action=Op.SSTORE(0, 2) + Op.SSTORE(1, 2),
                    ),
                    Case(condition=Op.EQ(1, 2), action=Op.SSTORE(0, 1)),
                ],
                default_action=None,
            ),
            {0: 2, 1: 2},
            id="no-calldataload-condition-met-different-length-actions",
        ),
        pytest.param(
            Hash(0),
            Switch(
                cases=[
                    Case(
                        condition=Op.EQ(1, 2),
                        action=Op.SSTORE(0, 1),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 1),
                        action=Op.SSTORE(0, 1),
                    ),
                    Case(
                        condition=Op.EQ(1, 2),
                        action=Op.SSTORE(0, 1)
                        + Op.SSTORE(1, 1)
                        + Op.SSTORE(2, 1),
                    ),
                    Case(
                        condition=Op.EQ(1, 1),
                        action=Op.SSTORE(0, 2) + Op.SSTORE(1, 2),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 1),
                        action=Op.SSTORE(0, 1),
                    ),
                ],
                default_action=None,
            ),
            {0: 2, 1: 2},
            id="different-length-conditions-condition-met-different-length-actions",
        ),
        pytest.param(
            Hash(0),
            Op.SSTORE(0x10, 1)
            + Switch(
                cases=[
                    Case(
                        condition=Op.EQ(1, 2),
                        action=Op.SSTORE(0, 1),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 1),
                        action=Op.SSTORE(0, 1),
                    ),
                    Case(
                        condition=Op.EQ(1, 2),
                        action=Op.SSTORE(0, 1)
                        + Op.SSTORE(1, 1)
                        + Op.SSTORE(2, 1),
                    ),
                    Case(
                        condition=Op.EQ(1, 1),
                        action=Op.SSTORE(0, 2) + Op.SSTORE(1, 2),
                    ),
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 1),
                        action=Op.SSTORE(0, 1),
                    ),
                ],
                default_action=None,
            )
            + Op.SSTORE(0x11, 1),
            {0: 2, 1: 2, 0x10: 1, 0x11: 1},
            id="nested-within-bytecode",
        ),
        pytest.param(
            Hash(1),
            Switch(
                cases=[
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 1),
                        action=Op.SSTORE(0, 1),
                    )
                ],
                default_action=Op.PUSH32(2**256 - 1) * 8,
            ),
            {0: 1},
            id="jumpi-larger-than-1-byte",
        ),
        pytest.param(
            Hash(1),
            Switch(
                cases=[
                    Case(
                        condition=Op.EQ(Op.CALLDATALOAD(0), 1),
                        action=Op.SSTORE(0, 1),
                    )
                ],
                default_action=Op.PUSH32(2**256 - 1) * 2048,
            ),
            {0: 1},
            id="jumpi-larger-than-4-bytes",
        ),
    ],
)
def test_switch(
    tx_data: bytes,
    switch_bytecode: bytes,
    expected_storage: Mapping,
    default_t8n: TransitionTool,
) -> None:
    """
    Test that the switch opcode macro gets executed as using the t8n tool.
    """
    code_address = Address(0x1000)
    pre = Alloc(
        {
            code_address: Account(code=switch_bytecode),
            TestAddress: Account(balance=10_000_000),
        }
    )
    tx = Transaction(
        to=code_address,
        data=tx_data,
        gas_limit=1_000_000,
        secret_key=TestPrivateKey,
    )
    post = {
        TestAddress: Account(nonce=1),
        code_address: Account(storage=expected_storage),
    }
    state_test = StateTest(
        env=Environment(),
        fork=Cancun,
        pre=pre.with_genesis_accounts(),
        tx=tx,
        post=post,
    )
    state_test.generate(
        t8n=default_t8n,
        fixture_format=BlockchainFixture,
    )


def test_operands_push() -> None:
    """Test that pushed operands are the values themselves, with no data."""
    operands = Operands.push()
    assert operands.source == Operands.Source.PUSH
    assert operands(0x1234) == 0x1234
    assert operands(7) == 7
    assert operands.data == b""


def test_operands_calldata() -> None:
    """Test that calldata operands load successive 32-byte words."""
    operands = Operands.calldata()
    assert operands.source == Operands.Source.CALLDATA
    assert operands(0x1234) == Op.CALLDATALOAD(0)
    assert operands(7) == Op.CALLDATALOAD(32)
    assert operands.data == (
        (0x1234).to_bytes(32, "big") + (7).to_bytes(32, "big")
    )


def test_operands_calldata_negative_value() -> None:
    """Test that a negative value is stored as its two's complement."""
    operands = Operands.calldata()
    operands(-1)
    assert operands.data == b"\xff" * 32


@pytest.mark.parametrize("source", list(Operands.Source), ids=str)
def test_operands_build_the_same_operation(source: Operands.Source) -> None:
    """Test that both sources feed the same values to an opcode."""
    operands = Operands(source)
    code = Op.SSTORE(0, Op.ADD(operands(2), operands(3)))
    if source == Operands.Source.PUSH:
        assert code == Op.SSTORE(0, Op.ADD(2, 3))
    else:
        assert code == Op.SSTORE(
            0, Op.ADD(Op.CALLDATALOAD(0), Op.CALLDATALOAD(32))
        )
