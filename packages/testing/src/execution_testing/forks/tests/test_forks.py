"""Test fork utilities."""

import dataclasses
from typing import Any, Dict, Iterator, List, Tuple, Type

import pytest
from ethereum.forks.bogota.vm.protocol_verifiers.mapping import (
    PROTOCOL_VERIFIERS,
)
from pydantic import BaseModel

from execution_testing.base_types import (
    LEANSPHINCS_VERIFIER,
    SECP256K1_VERIFIER,
    BlobSchedule,
    FrameMode,
)
from execution_testing.vm import Opcodes

from ..base_fork import BaseFork, BaseForkMeta, GasDimension, SystemCallPhase
from ..forks.eips.paris.eip_3675 import EIP3675
from ..forks.forks import (
    BPO1,
    BPO2,
    BPO3,
    BPO4,
    BPO5,
    BPO_SCENARIOS,
    Amsterdam,
    Berlin,
    Bogota,
    Cancun,
    Frontier,
    Homestead,
    Istanbul,
    London,
    Osaka,
    Paris,
    Prague,
    Shanghai,
    TangerineWhistle,
    add_bpo_scenarios,
    first_free_bpo_slot,
)
from ..forks.transition import (
    AmsterdamToBogotaAtTime15k,
    BerlinToLondonAt5,
    BPO1ToBPO2AtTime15k,
    BPO2ToAmsterdamAtTime15k,
    BPO2ToBPO3AtTime15k,
    BPO3ToBPO4AtTime15k,
    CancunToPragueAtTime15k,
    OsakaToBPO1AtTime15k,
    ParisToShanghaiAtTime15k,
    PragueToOsakaAtTime15k,
    ShanghaiToCancunAtTime15k,
)
from ..helpers import (
    ALL_FORKS,
    BPO_SCENARIO_FORKS,
    Fork,
    ForkAdapter,
    ForkOrNoneAdapter,
    ForkSetAdapter,
    TransitionFork,
    forks_from,
    forks_from_until,
    get_deployed_forks,
    get_forks,
    get_selected_fork_set,
    transition_fork_from_to,
    transition_fork_to,
)
from ..requests import FeeSystemContractRequest
from ..transition_base_fork import TransitionBaseClass, transition_fork

FIRST_DEPLOYED = Frontier
LAST_DEPLOYED = Osaka
LAST_DEVELOPMENT = Bogota
DEVELOPMENT_FORKS = [Amsterdam, Bogota]


def test_transition_forks() -> None:
    """Test transition fork utilities."""
    assert transition_fork_from_to(Berlin, London) == BerlinToLondonAt5
    assert transition_fork_from_to(Berlin, Paris) is None
    assert transition_fork_to(Shanghai) == {ParisToShanghaiAtTime15k}
    assert (
        transition_fork_from_to(Amsterdam, Bogota)
        == AmsterdamToBogotaAtTime15k
    )
    assert transition_fork_from_to(BPO2, Amsterdam) == BPO2ToAmsterdamAtTime15k
    assert transition_fork_to(BPO3) == {BPO2ToBPO3AtTime15k}
    assert transition_fork_to(BPO4) == {BPO3ToBPO4AtTime15k}

    # Test forks transitioned to and from
    assert BerlinToLondonAt5.transitions_to() == London
    assert BerlinToLondonAt5.transitions_from() == Berlin

    assert (
        BerlinToLondonAt5.fork_at(
            block_number=4, timestamp=0
        ).transition_tool_name()
        == "Berlin"
    )
    assert (
        BerlinToLondonAt5.fork_at(
            block_number=5, timestamp=0
        ).transition_tool_name()
        == "London"
    )

    assert (
        ParisToShanghaiAtTime15k.fork_at(
            block_number=0, timestamp=14_999
        ).transition_tool_name()
        == "Merge"
    )
    assert (
        ParisToShanghaiAtTime15k.fork_at(
            block_number=0, timestamp=15_000
        ).transition_tool_name()
        == "Shanghai"
    )

    assert (
        BerlinToLondonAt5.fork_at(
            block_number=4, timestamp=0
        ).header_base_fee_required()
        is False
    )
    assert (
        BerlinToLondonAt5.fork_at(
            block_number=5, timestamp=0
        ).header_base_fee_required()
        is True
    )

    assert (
        ParisToShanghaiAtTime15k.fork_at(
            block_number=0, timestamp=14_999
        ).header_withdrawals_required()
        is False
    )
    assert (
        ParisToShanghaiAtTime15k.fork_at(
            block_number=0, timestamp=15_000
        ).header_withdrawals_required()
        is True
    )

    assert (
        ParisToShanghaiAtTime15k.fork_at(
            block_number=0, timestamp=14_999
        ).engine_new_payload_version()
        == 1
    )
    assert (
        ParisToShanghaiAtTime15k.fork_at(
            block_number=0, timestamp=15_000
        ).engine_new_payload_version()
        == 2
    )

    assert BerlinToLondonAt5.fork_at(block_number=4, timestamp=0) is Berlin
    assert BerlinToLondonAt5.fork_at(block_number=5, timestamp=0) is London
    assert (
        ParisToShanghaiAtTime15k.fork_at(block_number=0, timestamp=14_999)
        is Paris
    )
    assert (
        ParisToShanghaiAtTime15k.fork_at(block_number=0, timestamp=15_000)
        is Shanghai
    )
    assert ParisToShanghaiAtTime15k.fork_at() is Paris
    assert (
        ParisToShanghaiAtTime15k.fork_at(
            block_number=10_000_000, timestamp=14_999
        )
        is Paris
    )


def test_forks_from() -> None:  # noqa: D103
    assert forks_from(Paris)[0] == Paris
    assert forks_from(Paris)[-1] == LAST_DEPLOYED
    assert forks_from(Paris, deployed_only=True)[0] == Paris
    assert forks_from(Paris, deployed_only=True)[-1] == LAST_DEPLOYED
    assert forks_from(Paris, deployed_only=False)[0] == Paris
    # Too flaky
    # assert forks_from(Paris, deployed_only=False)[-1] == LAST_DEVELOPMENT


def test_forks() -> None:
    """Test fork utilities."""
    assert forks_from_until(Berlin, Berlin) == [Berlin]
    assert forks_from_until(Berlin, London) == [Berlin, London]
    assert forks_from_until(Berlin, Paris) == [
        Berlin,
        London,
        Paris,
    ]

    # Test fork names
    assert London.name() == "London"
    assert ParisToShanghaiAtTime15k.name() == "ParisToShanghaiAtTime15k"
    assert f"{London}" == "London"
    assert f"{ParisToShanghaiAtTime15k}" == "ParisToShanghaiAtTime15k"

    # Merge name will be changed to paris, but we need to check the inheriting
    # fork name is still the default
    assert Paris.transition_tool_name() == "Merge"
    assert Shanghai.transition_tool_name() == "Shanghai"
    assert f"{Paris}" == "Paris"
    assert f"{Shanghai}" == "Shanghai"
    assert f"{ParisToShanghaiAtTime15k}" == "ParisToShanghaiAtTime15k"

    # Test some fork properties
    assert Berlin.header_base_fee_required() is False
    assert London.header_base_fee_required() is True
    assert Paris.header_base_fee_required() is True
    # Default values of normal forks if the genesis block
    assert Paris.header_base_fee_required() is True

    # Transition forks too
    assert (
        BerlinToLondonAt5.fork_at(
            block_number=4, timestamp=0
        ).header_base_fee_required()
        is False
    )
    assert (
        BerlinToLondonAt5.fork_at(
            block_number=5, timestamp=0
        ).header_base_fee_required()
        is True
    )
    assert (
        ParisToShanghaiAtTime15k.fork_at(
            block_number=0, timestamp=14_999
        ).header_withdrawals_required()
        is False
    )
    assert (
        ParisToShanghaiAtTime15k.fork_at(
            block_number=0, timestamp=15_000
        ).header_withdrawals_required()
        is True
    )
    assert (
        ParisToShanghaiAtTime15k.fork_at().header_withdrawals_required()
        is False
    )


class ForkInPydanticModel(BaseModel):
    """Fork in pydantic model."""

    fork_1: Fork | TransitionFork
    fork_2: Fork | TransitionFork
    fork_3: Fork | TransitionFork | None


def test_fork_in_pydantic_model() -> None:
    """Test fork in pydantic model."""
    model = ForkInPydanticModel(
        fork_1=Paris, fork_2=ParisToShanghaiAtTime15k, fork_3=None
    )
    assert model.model_dump() == {
        "fork_1": "Paris",
        "fork_2": "ParisToShanghaiAtTime15k",
        "fork_3": None,
    }
    assert model.model_dump_json() == (
        '{"fork_1":"Paris","fork_2":"ParisToShanghaiAtTime15k","fork_3":null}'
    )
    model = ForkInPydanticModel.model_validate_json(
        '{"fork_1": "Paris", "fork_2": "ParisToShanghaiAtTime15k", '
        '"fork_3": null}'
    )
    assert model.fork_1 is Paris
    assert model.fork_2 is ParisToShanghaiAtTime15k
    assert model.fork_3 is None


def test_fork_comparison() -> None:
    """Test fork comparison operators."""
    # Test fork comparison
    assert Paris > Berlin
    assert not Berlin > Paris
    assert Berlin < Paris
    assert not Paris < Berlin

    assert Paris >= Berlin
    assert not Berlin >= Paris
    assert Berlin <= Paris
    assert not Paris <= Berlin

    assert London > Berlin
    assert not Berlin > London
    assert Berlin < London
    assert not London < Berlin

    assert London >= Berlin
    assert not Berlin >= London
    assert Berlin <= London
    assert not London <= Berlin

    assert Berlin >= Berlin
    assert Berlin <= Berlin
    assert not Berlin > Berlin
    assert not Berlin < Berlin

    fork = Berlin
    assert fork >= Berlin
    assert fork <= Berlin
    assert not fork > Berlin
    assert not fork < Berlin
    assert fork == Berlin


def test_transition_fork_comparison() -> None:
    """
    Test comparing to a transition fork.

    The comparison logic is based on the logic we use to generate the tests.

    E.g. given transition fork A->B, when filling, and given the from/until
    markers, we expect the following logic:

    Marker    Comparison   A->B Included
    --------- ------------ ---------------
    From A    fork >= A    True
    Until A   fork <= A    False
    From B    fork >= B    True
    Until B   fork <= B    True
    """
    assert BerlinToLondonAt5 >= Berlin
    assert not BerlinToLondonAt5 <= Berlin
    assert BerlinToLondonAt5 >= London
    assert BerlinToLondonAt5 <= London

    # Comparisons between transition forks is done against the `transitions_to`
    # fork
    assert BerlinToLondonAt5 < ParisToShanghaiAtTime15k
    assert ParisToShanghaiAtTime15k > BerlinToLondonAt5
    assert BerlinToLondonAt5 == BerlinToLondonAt5
    assert BerlinToLondonAt5 != ParisToShanghaiAtTime15k
    assert BerlinToLondonAt5 <= ParisToShanghaiAtTime15k
    assert ParisToShanghaiAtTime15k >= BerlinToLondonAt5

    assert sorted(
        {
            PragueToOsakaAtTime15k,
            CancunToPragueAtTime15k,
            ParisToShanghaiAtTime15k,
            ShanghaiToCancunAtTime15k,
            BerlinToLondonAt5,
        }
    ) == [
        BerlinToLondonAt5,
        ParisToShanghaiAtTime15k,
        ShanghaiToCancunAtTime15k,
        CancunToPragueAtTime15k,
        PragueToOsakaAtTime15k,
    ]


def test_get_forks() -> None:  # noqa: D103
    all_forks = get_forks()
    assert all_forks[0] == FIRST_DEPLOYED
    # assert all_forks[-1] == LAST_DEVELOPMENT  # Too flaky


def test_deployed_forks() -> None:  # noqa: D103
    deployed_forks = get_deployed_forks()
    assert deployed_forks[0] == FIRST_DEPLOYED
    assert deployed_forks[-1] == LAST_DEPLOYED


class PrePreAllocFork(Shanghai):
    """Dummy fork used for testing."""

    @classmethod
    def pre_allocation(cls) -> Dict:
        """Return some starting point for allocation."""
        return {"test": "test"}


class PreAllocFork(PrePreAllocFork):
    """Dummy fork used for testing."""

    @classmethod
    def pre_allocation(cls) -> Dict:
        """Add allocation to the pre-existing one from previous fork."""
        return {"test2": "test2"} | super(PreAllocFork, cls).pre_allocation()


@transition_fork(
    to_fork=PreAllocFork, from_fork=PrePreAllocFork, at_timestamp=15_000
)
class PreAllocTransitionFork(TransitionBaseClass):
    """PrePreAllocFork to PreAllocFork transition at Timestamp 15k."""

    pass


def test_pre_alloc() -> None:  # noqa: D103
    assert PrePreAllocFork.pre_allocation() == {"test": "test"}
    assert PreAllocFork.pre_allocation() == {"test": "test", "test2": "test2"}
    assert PreAllocTransitionFork.transitions_to().pre_allocation() == {
        "test": "test",
        "test2": "test2",
    }
    assert PreAllocTransitionFork.transitions_from().pre_allocation() == {
        "test": "test",
    }


def test_precompiles() -> None:  # noqa: D103
    assert sorted(Cancun.precompiles()) == list(range(1, 11))


def test_protocol_verifiers() -> None:
    """
    The protocol verifiers arrive with EIP-8141, and none of them is a
    precompile.
    """
    assert Amsterdam.protocol_verifiers() == []
    assert Bogota.protocol_verifiers() == [
        SECP256K1_VERIFIER,
        LEANSPHINCS_VERIFIER,
    ]
    assert not set(Bogota.protocol_verifiers()) & set(Bogota.precompiles())


def test_frame_modes() -> None:
    """
    The frame modes arrive with EIP-8141, which defines all four.
    """
    assert Amsterdam.frame_modes() == []
    assert Bogota.frame_modes() == list(FrameMode)


def test_protocol_verifier_addresses() -> None:
    """
    Each protocol verifier has an address of its own where EIP-8141 says
    the final addresses must lie: inside the range EIP-1352 reserves for
    precompiles and outside the range EIP-7587 reserves for RIPs. The
    fork lists the verifiers that the specification evaluates.
    """
    verifiers = Bogota.protocol_verifiers()
    assert len(set(verifiers)) == len(verifiers)
    for verifier in verifiers:
        address = int.from_bytes(verifier, "big")
        assert 0 < address <= 0xFFFF
        assert address not in range(0x100, 0x200)
    assert {bytes(verifier) for verifier in verifiers} == {
        bytes(verifier) for verifier in PROTOCOL_VERIFIERS
    }


@pytest.mark.parametrize(
    "fork,recovered,address_warm,expected_gas",
    [
        pytest.param(Frontier, True, False, 3_000, id="Frontier-recovered"),
        pytest.param(Amsterdam, False, False, 3_000, id="Amsterdam-failed"),
        pytest.param(Amsterdam, True, False, 3_000, id="Amsterdam-cold"),
        pytest.param(Amsterdam, True, True, 3_000, id="Amsterdam-warm"),
        pytest.param(Bogota, False, False, 2_800, id="Bogota-failed"),
        pytest.param(Bogota, False, True, 2_800, id="Bogota-failed-warm"),
        pytest.param(Bogota, True, False, 5_900, id="Bogota-cold"),
        pytest.param(Bogota, True, True, 3_000, id="Bogota-warm"),
    ],
)
def test_ecrecover_gas(
    fork: Fork, recovered: bool, address_warm: bool, expected_gas: int
) -> None:
    """
    Test that only a recovered address adds an account access and a code
    read to the ecrecover fee, and only once the restriction is enabled.
    """
    assert (
        fork.ecrecover_gas(recovered=recovered, address_warm=address_warm)
        == expected_gas
    )


def test_ecrecover_gas_at_transition() -> None:
    """Test that the ecrecover gas switches at the transition."""
    fork = AmsterdamToBogotaAtTime15k
    before = fork.fork_at(timestamp=14_999)
    after = fork.fork_at(timestamp=15_000)
    assert not before.is_eip_enabled(8151)
    assert after.is_eip_enabled(8151)
    assert before.ecrecover_gas(recovered=True, address_warm=False) == 3_000
    assert after.ecrecover_gas(recovered=True, address_warm=False) == 5_900
    assert before.ecrecover_gas(recovered=False, address_warm=False) == 3_000
    assert after.ecrecover_gas(recovered=False, address_warm=False) == 2_800
    # The signature recovery priced into an authorization does not move.
    assert (
        before.gas_costs().EXECUTION_PER_AUTH_BASE_COST
        == after.gas_costs().EXECUTION_PER_AUTH_BASE_COST
    )


def test_setselfdelegate_starts_at_the_transition() -> None:
    """
    `SETSELFDELEGATE` is valid, and charges its EIP-7851 access and write
    costs, only once EIP-7851 is enabled.
    """
    fork = AmsterdamToBogotaAtTime15k
    before = fork.fork_at(timestamp=14_999)
    after = fork.fork_at(timestamp=15_000)
    assert not before.is_eip_enabled(7851)
    assert after.is_eip_enabled(7851)
    assert Opcodes.SETSELFDELEGATE not in before.valid_opcodes()
    assert Opcodes.SETSELFDELEGATE in after.valid_opcodes()
    assert before.gas_costs().OPCODE_SETSELFDELEGATE_ACCESS == 0
    assert before.gas_costs().OPCODE_SETSELFDELEGATE_WRITE == 0
    # SETSELFDELEGATE_ACCESS_GAS and SETSELFDELEGATE_WRITE_GAS of EIP-7851.
    assert after.gas_costs().OPCODE_SETSELFDELEGATE_ACCESS == 100
    assert after.gas_costs().OPCODE_SETSELFDELEGATE_WRITE == 9_000
    assert Opcodes.SETSELFDELEGATE.terminating


@pytest.mark.parametrize("fork", sorted(ALL_FORKS, key=str), ids=str)
def test_system_contract_request_types(fork: Fork) -> None:
    """
    Every request type is a request class whose system contract is one of
    the fork's system contracts.
    """
    request_classes = fork.system_contract_request_types()
    assert sorted(cls.type for cls in request_classes) == list(
        range(0, fork.max_request_type() + 1)
    )
    assert {cls.system_contract_address for cls in request_classes} <= set(
        fork.system_contracts()
    )


@pytest.mark.parametrize("fork", sorted(ALL_FORKS, key=str), ids=str)
def test_system_contract_call_phases(fork: Fork) -> None:
    """
    Every system contract declares when the block calls it, and every
    queued request predeploy is called after the transactions.
    """
    phases = fork.system_contract_call_phases()
    assert set(phases) == set(fork.system_contracts())
    for request_class in fork.system_contract_request_types():
        if issubclass(request_class, FeeSystemContractRequest):
            assert (
                phases[request_class.system_contract_address]
                is SystemCallPhase.AFTER_TRANSACTIONS
            )


def test_tx_types() -> None:  # noqa: D103
    assert Cancun.tx_types() == list(reversed(range(4)))


@pytest.mark.parametrize(
    "fork",
    [
        pytest.param(Shanghai, id="Shanghai"),
        pytest.param(Berlin, id="Berlin"),
        pytest.param(Istanbul, id="Istanbul"),
        pytest.param(Homestead, id="Homestead"),
        pytest.param(Frontier, id="Frontier"),
    ],
)
@pytest.mark.parametrize(
    "calldata",
    [
        pytest.param(b"\0", id="zero-data"),
        pytest.param(b"\1", id="non-zero-data"),
    ],
)
@pytest.mark.parametrize(
    "create_tx",
    [False, True],
)
def test_tx_intrinsic_gas_functions(  # noqa: D103
    fork: Fork, calldata: bytes, create_tx: bool
) -> None:
    intrinsic_gas = 21_000
    if calldata == b"\0":
        intrinsic_gas += 4
    else:
        if fork >= Istanbul:
            intrinsic_gas += 16
        else:
            intrinsic_gas += 68

    if create_tx:
        if fork >= Homestead:
            intrinsic_gas += 32000
        if fork >= Shanghai:
            intrinsic_gas += 2
    assert (
        fork.transaction_intrinsic_cost_calculator()(
            calldata=calldata,
            contract_creation=create_tx,
        )
        == intrinsic_gas
    )


class FutureFork(Osaka):
    """
    Dummy fork used for testing.

    Contains no changes to the blob parameters from the parent fork in order to
    confirm that it's added to the blob schedule even if it doesn't have any
    changes.
    """

    pass


@pytest.mark.parametrize(
    "fork,expected_schedule",
    [
        pytest.param(Frontier, None, id="Frontier"),
        pytest.param(
            Cancun,
            {
                "Cancun": {
                    "target_blobs_per_block": 3,
                    "max_blobs_per_block": 6,
                    "baseFeeUpdateFraction": 3338477,
                },
            },
            id="Cancun",
        ),
        pytest.param(
            Prague,
            {
                "Cancun": {
                    "target_blobs_per_block": 3,
                    "max_blobs_per_block": 6,
                    "baseFeeUpdateFraction": 3338477,
                },
                "Prague": {
                    "target_blobs_per_block": 6,
                    "max_blobs_per_block": 9,
                    "baseFeeUpdateFraction": 5007716,
                },
            },
            id="Prague",
        ),
        pytest.param(
            Osaka,
            {
                "Cancun": {
                    "target_blobs_per_block": 3,
                    "max_blobs_per_block": 6,
                    "baseFeeUpdateFraction": 3338477,
                },
                "Prague": {
                    "target_blobs_per_block": 6,
                    "max_blobs_per_block": 9,
                    "baseFeeUpdateFraction": 5007716,
                },
                "Osaka": {
                    "target_blobs_per_block": 6,
                    "max_blobs_per_block": 9,
                    "baseFeeUpdateFraction": 5007716,
                },
            },
            id="Osaka",
        ),
        pytest.param(
            CancunToPragueAtTime15k,
            {
                "Cancun": {
                    "target_blobs_per_block": 3,
                    "max_blobs_per_block": 6,
                    "baseFeeUpdateFraction": 3338477,
                },
                "Prague": {
                    "target_blobs_per_block": 6,
                    "max_blobs_per_block": 9,
                    "baseFeeUpdateFraction": 5007716,
                },
            },
            id="CancunToPragueAtTime15k",
        ),
        pytest.param(
            PragueToOsakaAtTime15k,
            {
                "Cancun": {
                    "target_blobs_per_block": 3,
                    "max_blobs_per_block": 6,
                    "baseFeeUpdateFraction": 3338477,
                },
                "Prague": {
                    "target_blobs_per_block": 6,
                    "max_blobs_per_block": 9,
                    "baseFeeUpdateFraction": 5007716,
                },
                "Osaka": {
                    "target_blobs_per_block": 6,
                    "max_blobs_per_block": 9,
                    "baseFeeUpdateFraction": 5007716,
                },
            },
            id="PragueToOsakaAtTime15k",
        ),
        pytest.param(
            FutureFork,
            {
                "Cancun": {
                    "target_blobs_per_block": 3,
                    "max_blobs_per_block": 6,
                    "baseFeeUpdateFraction": 3338477,
                },
                "Prague": {
                    "target_blobs_per_block": 6,
                    "max_blobs_per_block": 9,
                    "baseFeeUpdateFraction": 5007716,
                },
                "Osaka": {
                    "target_blobs_per_block": 6,
                    "max_blobs_per_block": 9,
                    "baseFeeUpdateFraction": 5007716,
                },
                "FutureFork": {
                    "target_blobs_per_block": 6,
                    "max_blobs_per_block": 9,
                    "baseFeeUpdateFraction": 5007716,
                },
            },
            id="FutureFork",
        ),
    ],
)
def test_blob_schedules(
    fork: Fork | TransitionFork, expected_schedule: Dict | None
) -> None:
    """Test blob schedules for different forks."""
    if expected_schedule is None:
        assert fork.transitions_to().blob_schedule() is None
    else:
        assert fork.transitions_to().blob_schedule() == BlobSchedule(
            **expected_schedule
        )


@pytest.mark.parametrize("fork", [London, Amsterdam])
@pytest.mark.parametrize(
    "parent_base_fee_per_gas", [20, 7 * 10**8, 10**9, 10**9 + 7]
)
def test_base_fee_change_calculator_round_trip(
    fork: Fork, parent_base_fee_per_gas: int
) -> None:
    """
    Test that the gas returned for a reachable base fee yields that base
    fee, for increases and decreases, including exact divisions.
    """
    gas_limit = 30_000_000
    base_fee_per_gas = fork.base_fee_per_gas_calculator()
    gas_for_base_fee = fork.base_fee_change_calculator()
    for parent_gas_used in range(0, gas_limit + 1, 250_000):
        required = base_fee_per_gas(
            parent_base_fee_per_gas=parent_base_fee_per_gas,
            parent_gas_used=parent_gas_used,
            parent_gas_limit=gas_limit,
        )
        gas_used = gas_for_base_fee(
            parent_base_fee_per_gas=parent_base_fee_per_gas,
            parent_gas_limit=gas_limit,
            required_base_fee_per_gas=required,
        )
        assert (
            base_fee_per_gas(
                parent_base_fee_per_gas=parent_base_fee_per_gas,
                parent_gas_used=gas_used,
                parent_gas_limit=gas_limit,
            )
            == required
        )


@pytest.mark.parametrize("fork", [London, Amsterdam])
@pytest.mark.parametrize("parent_base_fee_per_gas", [1, 7, 8])
def test_base_fee_change_calculator_minimum_increase(
    fork: Fork, parent_base_fee_per_gas: int
) -> None:
    """
    Test that the gas returned for the minimum base fee increase fits in
    the parent gas limit, including base fees too small for the regular
    increase to reach one wei.
    """
    gas_limit = 30_000_000
    base_fee_per_gas = fork.base_fee_per_gas_calculator()
    gas_for_base_fee = fork.base_fee_change_calculator()
    required = parent_base_fee_per_gas + 1
    gas_used = gas_for_base_fee(
        parent_base_fee_per_gas=parent_base_fee_per_gas,
        parent_gas_limit=gas_limit,
        required_base_fee_per_gas=required,
    )
    assert gas_used <= gas_limit
    assert (
        base_fee_per_gas(
            parent_base_fee_per_gas=parent_base_fee_per_gas,
            parent_gas_used=gas_used,
            parent_gas_limit=gas_limit,
        )
        == required
    )


@pytest.mark.parametrize("fork", [London, Amsterdam])
@pytest.mark.parametrize("parent_base_fee_per_gas", [7, 100])
@pytest.mark.parametrize(
    "full_block", [False, True], ids=["decrease", "increase"]
)
def test_base_fee_change_calculator_unreachable(
    fork: Fork, parent_base_fee_per_gas: int, full_block: bool
) -> None:
    """
    Test that a base fee one step past what an empty or full block reaches
    raises instead of returning gas outside the block.
    """
    gas_limit = 30_000_000
    base_fee_per_gas = fork.base_fee_per_gas_calculator()
    gas_for_base_fee = fork.base_fee_change_calculator()
    reachable = base_fee_per_gas(
        parent_base_fee_per_gas=parent_base_fee_per_gas,
        parent_gas_used=gas_limit if full_block else 0,
        parent_gas_limit=gas_limit,
    )
    with pytest.raises(AssertionError):
        gas_for_base_fee(
            parent_base_fee_per_gas=parent_base_fee_per_gas,
            parent_gas_limit=gas_limit,
            required_base_fee_per_gas=(
                reachable + 1 if full_block else reachable - 1
            ),
        )


def test_bpo_fork() -> None:  # noqa: D103
    assert Osaka.bpo_fork() is False
    assert BPO1.bpo_fork() is True
    assert BPO2.bpo_fork() is True
    assert BPO3.bpo_fork() is True
    assert BPO4.bpo_fork() is True
    assert OsakaToBPO1AtTime15k.fork_at().bpo_fork() is False
    assert BPO1ToBPO2AtTime15k.fork_at().bpo_fork() is True
    assert BPO2ToBPO3AtTime15k.fork_at().bpo_fork() is True
    assert BPO3ToBPO4AtTime15k.fork_at().bpo_fork() is True


def test_selfdestruct_burns_balance() -> None:
    """SELFDESTRUCT can burn ether until EIP-8246."""
    assert Frontier.selfdestruct_burns_balance() is True
    assert BPO2.selfdestruct_burns_balance() is True
    assert Amsterdam.selfdestruct_burns_balance() is False
    assert Bogota.selfdestruct_burns_balance() is False
    transition = BPO2ToAmsterdamAtTime15k
    assert transition.fork_at(timestamp=14_999).selfdestruct_burns_balance()
    assert not transition.fork_at(
        timestamp=15_000
    ).selfdestruct_burns_balance()


def test_selfdestruct_deletes_existing_accounts() -> None:
    """SELFDESTRUCT deletes any account until EIP-6780."""
    assert Frontier.selfdestruct_deletes_existing_accounts() is True
    assert Shanghai.selfdestruct_deletes_existing_accounts() is True
    assert Cancun.selfdestruct_deletes_existing_accounts() is False
    assert BPO2.selfdestruct_deletes_existing_accounts() is False
    assert Amsterdam.selfdestruct_deletes_existing_accounts() is False
    transition = ShanghaiToCancunAtTime15k
    assert transition.fork_at(
        timestamp=14_999
    ).selfdestruct_deletes_existing_accounts()
    assert not transition.fork_at(
        timestamp=15_000
    ).selfdestruct_deletes_existing_accounts()


def test_block_gas_used_includes_refunds() -> None:
    """The header's gas used counts refunds from EIP-7778."""
    assert Frontier.block_gas_used_includes_refunds() is False
    assert BPO2.block_gas_used_includes_refunds() is False
    assert Amsterdam.block_gas_used_includes_refunds() is True
    assert Bogota.block_gas_used_includes_refunds() is True
    transition = BPO2ToAmsterdamAtTime15k
    assert not transition.fork_at(
        timestamp=14_999
    ).block_gas_used_includes_refunds()
    assert transition.fork_at(
        timestamp=15_000
    ).block_gas_used_includes_refunds()


def test_block_gas_dimensions() -> None:
    """EIP-8037 meters state gas apart from execution gas."""
    execution = frozenset({GasDimension.EXECUTION})
    both = frozenset({GasDimension.EXECUTION, GasDimension.STATE})
    assert Frontier.block_gas_dimensions() == execution
    assert BPO2.block_gas_dimensions() == execution
    assert Amsterdam.block_gas_dimensions() == both
    assert Bogota.block_gas_dimensions() == both
    transition = BPO2ToAmsterdamAtTime15k
    before = transition.fork_at(timestamp=14_999)
    after = transition.fork_at(timestamp=15_000)
    assert before.block_gas_dimensions() == execution
    assert after.block_gas_dimensions() == both


def test_fork_adapters() -> None:  # noqa: D103
    assert Osaka == ForkAdapter.validate_python("Osaka")
    assert Osaka == ForkOrNoneAdapter.validate_python("Osaka")
    assert ForkOrNoneAdapter.validate_python(None) is None
    assert {Osaka, Prague} == ForkSetAdapter.validate_python("Osaka, Prague")
    assert {Osaka, Prague} == ForkSetAdapter.validate_python("osaka, Prague")
    assert {Osaka, Prague} == ForkSetAdapter.validate_python(
        {"osaka", "Prague"}
    )
    assert {Osaka} == ForkSetAdapter.validate_python("Osaka")
    assert {Osaka} == ForkSetAdapter.validate_python({Osaka})
    assert set() == ForkSetAdapter.validate_python("")


class TestSelectedForkSetWithTransitionBoundaries:
    """Test `get_selected_fork_set` with transition fork boundaries."""

    @staticmethod
    def _normal_forks(fork_set: set) -> set:
        """Return the set of normal (non-transition) forks."""
        return {f for f in fork_set if not issubclass(f, TransitionBaseClass)}

    @staticmethod
    def _transition_forks(fork_set: set) -> set:
        """Return the set of transition forks."""
        return {f for f in fork_set if issubclass(f, TransitionBaseClass)}

    def test_transition_from_and_until(self) -> None:
        """Test range with transition forks as both boundaries."""
        result = get_selected_fork_set(
            single_fork=set(),
            forks_from={OsakaToBPO1AtTime15k},  # type: ignore[arg-type]
            forks_until={BPO2ToAmsterdamAtTime15k},  # type: ignore[arg-type]
        )
        assert self._normal_forks(result) == {BPO1, BPO2}
        assert self._transition_forks(result) == {
            OsakaToBPO1AtTime15k,
            BPO1ToBPO2AtTime15k,
            BPO2ToAmsterdamAtTime15k,
        }

    def test_transition_until_excludes_target(self) -> None:
        """Transition fork `--until` must not include `transitions_to()`."""
        result = get_selected_fork_set(
            single_fork=set(),
            forks_from={OsakaToBPO1AtTime15k},  # type: ignore[arg-type]
            forks_until={BPO2ToAmsterdamAtTime15k},  # type: ignore[arg-type]
        )
        assert Amsterdam not in result

    def test_non_bpo_transition_boundaries(self) -> None:
        """Test non-BPO transition fork boundaries."""
        result = get_selected_fork_set(
            single_fork=set(),
            forks_from={CancunToPragueAtTime15k},  # type: ignore[arg-type]
            forks_until={PragueToOsakaAtTime15k},  # type: ignore[arg-type]
        )
        assert self._normal_forks(result) == {Prague}
        assert self._transition_forks(result) == {
            CancunToPragueAtTime15k,
            PragueToOsakaAtTime15k,
        }
        assert Osaka not in result

    def test_normal_boundaries_unchanged(self) -> None:
        """Normal fork boundaries still work as before."""
        result = get_selected_fork_set(
            single_fork=set(),
            forks_from={Prague},
            forks_until={Osaka},
        )
        assert self._normal_forks(result) == {Prague, Osaka}
        assert CancunToPragueAtTime15k in result
        assert PragueToOsakaAtTime15k in result

    def test_transition_from_normal_until(self) -> None:
        """Test transition `--from` with normal `--until`."""
        result = get_selected_fork_set(
            single_fork=set(),
            forks_from={OsakaToBPO1AtTime15k},  # type: ignore[arg-type]
            forks_until={BPO2},
        )
        assert self._normal_forks(result) == {BPO1, BPO2}
        assert OsakaToBPO1AtTime15k in result
        assert BPO1ToBPO2AtTime15k in result
        assert BPO2ToAmsterdamAtTime15k not in result

    def test_until_amsterdam_excludes_bpo_siblings(self) -> None:
        """Keep speculative BPO siblings out of Amsterdam generation."""
        result = get_selected_fork_set(
            single_fork=set(),
            forks_from=set(),
            forks_until={Amsterdam},
        )
        normal = self._normal_forks(result)
        assert {BPO1, BPO2, Amsterdam} <= normal
        assert not ({BPO3, BPO4, BPO5} & normal)
        increase, decrease = BPO_SCENARIOS[Amsterdam]
        assert {
            fork
            for fork in self._transition_forks(result)
            if fork.transitions_from() >= BPO2
        } == {
            BPO2ToAmsterdamAtTime15k,
            transition_fork_from_to(Amsterdam, increase),
            transition_fork_from_to(Amsterdam, decrease),
        }

    def test_from_osaka_until_amsterdam_follows_ancestry(self) -> None:
        """
        Include only BPO ancestors and Amsterdam's own BPO scenarios in the
        Osaka-to-Amsterdam range.
        """
        result = get_selected_fork_set(
            single_fork=set(),
            forks_from={Osaka},
            forks_until={Amsterdam},
        )
        assert self._normal_forks(result) == {
            Osaka,
            BPO1,
            BPO2,
            Amsterdam,
            *BPO_SCENARIOS[Amsterdam],
        }

    @pytest.mark.parametrize("fork", [BPO3, BPO4, BPO5])
    def test_explicit_bpo_selection(self, fork: Fork) -> None:
        """Retain explicit selection of speculative BPO forks."""
        result = get_selected_fork_set(
            single_fork={fork},
            forks_from=set(),
            forks_until=set(),
        )
        assert self._normal_forks(result) == {fork}

    def test_until_bpo2_excludes_later_bpo_siblings(self) -> None:
        """`--until=BPO2` must not pull in the later BPO branch."""
        result = get_selected_fork_set(
            single_fork=set(),
            forks_from=set(),
            forks_until={BPO2},
        )
        normal = self._normal_forks(result)
        assert {BPO1, BPO2} <= normal
        assert not ({BPO3, BPO4, BPO5} & normal)

    def test_from_amsterdam_until_amsterdam_excludes_bpos(self) -> None:
        """
        `--from=Amsterdam --until=Amsterdam` adds only Amsterdam's own BPO
        scenarios.
        """
        result = get_selected_fork_set(
            single_fork=set(),
            forks_from={Amsterdam},
            forks_until={Amsterdam},
        )
        assert self._normal_forks(result) == {
            Amsterdam,
            *BPO_SCENARIOS[Amsterdam],
        }


def test_blob_constants() -> None:  # noqa: D103
    assert Osaka.get_blob_constant("AMOUNT_CELL_PROOFS") == 128


def test_method_versions() -> None:  # noqa: D103
    assert London.engine_get_blobs_version() is None
    assert London.engine_get_payload_version() is None
    assert London.engine_new_payload_version() is None
    assert London.engine_forkchoice_updated_version() is None

    assert Paris.engine_get_blobs_version() is None
    assert Paris.engine_get_payload_version() == 1
    assert Paris.engine_new_payload_version() == 1
    assert Paris.engine_forkchoice_updated_version() == 1

    assert Shanghai.engine_get_blobs_version() is None
    assert Shanghai.engine_get_payload_version() == 2
    assert Shanghai.engine_new_payload_version() == 2
    assert Shanghai.engine_forkchoice_updated_version() == 2

    assert Cancun.engine_get_blobs_version() == 1
    assert Cancun.engine_get_payload_version() == 3
    assert Cancun.engine_new_payload_version() == 3
    assert Cancun.engine_forkchoice_updated_version() == 3

    assert Prague.engine_get_blobs_version() == 1
    assert Prague.engine_get_payload_version() == 4
    assert Prague.engine_new_payload_version() == 4
    assert Prague.engine_forkchoice_updated_version() == 3

    assert Osaka.engine_get_blobs_version() == 2
    assert Osaka.engine_get_payload_version() == 5
    assert Osaka.engine_new_payload_version() == 4
    assert Osaka.engine_forkchoice_updated_version() == 3

    assert Amsterdam.engine_get_payload_version() == 6
    assert Amsterdam.engine_new_payload_version() == 5

    assert Bogota.engine_get_payload_version() == 6
    assert Bogota.engine_new_payload_version() == 5


def test_eips() -> None:  # noqa: D103
    assert EIP3675.enabling_forks() == {Paris}
    assert Paris.is_eip_enabled(3675)
    assert Paris.is_eip_enabled(3675, 1559)
    assert Shanghai.is_eip_enabled(3675)
    assert not Paris.is_eip_enabled(3855)
    assert not Paris.is_eip_enabled(3675, 3855)
    assert not Paris.is_eip_enabled(3855, 3675)
    assert Shanghai.is_eip_enabled(3855)


def test_oog_budget_lift() -> None:
    """
    `Fork.oog_budget_lift` returns zero pre-EIP-8037 and the cumulative
    SSTORE-set + CREATE + code-deposit state-gas spill on Amsterdam.
    """
    # Pre-EIP-8037: state_gas helpers are 0, so any lift is 0.
    assert Cancun.oog_budget_lift(sstores_before_oog=1) == 0
    assert Cancun.oog_budget_lift(creates_before_oog=1) == 0
    assert (
        Cancun.oog_budget_lift(
            sstores_before_oog=3, creates_before_oog=2, deploy_code_size=64
        )
        == 0
    )
    # Amsterdam: lift composes the three state-gas helpers.
    sstore = Opcodes.SSTORE(new_value=1).state_cost(Amsterdam)
    create = Amsterdam.create_state_gas()
    code_64 = Amsterdam.code_deposit_state_gas(code_size=64)
    assert Amsterdam.oog_budget_lift() == 0
    assert Amsterdam.oog_budget_lift(sstores_before_oog=1) == sstore
    assert Amsterdam.oog_budget_lift(creates_before_oog=1) == create
    assert Amsterdam.oog_budget_lift(deploy_code_size=64) == code_64
    assert (
        Amsterdam.oog_budget_lift(
            sstores_before_oog=3,
            creates_before_oog=2,
            deploy_code_size=64,
        )
        == 3 * sstore + 2 * create + code_64
    )


@pytest.fixture(scope="module")
def all_fork_classes() -> List[Type[BaseFork]]:
    """Return every concrete fork class, transition forks excluded."""
    return sorted(get_forks(), key=str)


def _memoized_caches(
    fork_classes: List[Type[BaseFork]],
) -> Iterator[Tuple[Type[Any], str, Any]]:
    """Yield ``(owner, method_name, cache)`` for every memoized override."""
    owners: set = set()
    for fork in fork_classes:
        owners.update(fork.__mro__)
    for owner in owners:
        for method_name in BaseForkMeta.MEMOIZED_FORK_METHODS:
            member = owner.__dict__.get(method_name)
            if not isinstance(member, classmethod):
                continue
            function = member.__func__
            if hasattr(function, "cache_clear"):
                yield owner, method_name, function


def test_memoized_fork_methods_are_installed(
    all_fork_classes: List[Type[BaseFork]],
) -> None:
    """Every fork must resolve each memoized name to a cached override."""
    for fork in all_fork_classes:
        for method_name in BaseForkMeta.MEMOIZED_FORK_METHODS:
            resolved = getattr(fork, method_name)
            assert hasattr(resolved.__func__, "cache_info"), (
                f"{fork}.{method_name} resolves to an uncached override"
            )


def test_memoized_fork_methods_are_computed_once_per_fork(
    all_fork_classes: List[Type[BaseFork]],
) -> None:
    """The first call per fork computes, and every later one is a hit."""
    for method_name in BaseForkMeta.MEMOIZED_FORK_METHODS:
        for _, _, function in _memoized_caches(all_fork_classes):
            function.cache_clear()
        for fork in all_fork_classes:
            cache = getattr(fork, method_name).__func__
            before = cache.cache_info()
            getattr(fork, method_name)()
            getattr(fork, method_name)()
            after = cache.cache_info()
            assert after.misses == before.misses + 1, (
                f"{fork}.{method_name} recomputed on a repeat call"
            )
            assert after.hits == before.hits + 1, (
                f"{fork}.{method_name} was not served from its cache"
            )


def test_memoized_fork_methods_are_not_shared_between_forks(
    all_fork_classes: List[Type[BaseFork]],
) -> None:
    """A cache is keyed on the fork, so no fork may serve another's value."""
    for method_name in BaseForkMeta.MEMOIZED_FORK_METHODS:
        warm = {
            str(fork): getattr(fork, method_name)()
            for fork in all_fork_classes
        }
        for _, _, function in _memoized_caches(all_fork_classes):
            function.cache_clear()
        for fork in reversed(all_fork_classes):
            assert getattr(fork, method_name)() == warm[str(fork)], (
                f"{fork}.{method_name} changed when recomputed in a "
                "different order"
            )

        assert Amsterdam.gas_costs() is not Cancun.gas_costs()
        assert Amsterdam.gas_costs() != Cancun.gas_costs()


def test_memoized_fork_methods_return_immutable_values() -> None:
    """Callers share one object, so a mutable value could be corrupted."""
    for method_name in BaseForkMeta.MEMOIZED_FORK_METHODS:
        value = getattr(Amsterdam, method_name)()
        assert dataclasses.is_dataclass(value)
        field_name = next(iter(dataclasses.fields(value))).name
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(value, field_name, 0)


def test_abstract_memoized_declarations_are_left_alone() -> None:
    """`abc` must still see `BaseFork`'s declarations as unimplemented."""
    for method_name in BaseForkMeta.MEMOIZED_FORK_METHODS:
        declaration = BaseFork.__dict__[method_name]
        assert getattr(declaration, "__isabstractmethod__", False)
        assert not hasattr(declaration.__func__, "cache_info")


def blob_schedule_of(fork: Type[BaseFork]) -> Tuple[int, int, int]:
    """Return the target, max and update fraction of `fork`."""
    return (
        fork.target_blobs_per_block(),
        fork.max_blobs_per_block(),
        fork.blob_base_fee_update_fraction(),
    )


def assert_bpo_scenarios_fit(
    fork: Type[BaseFork],
    increase: Type[BaseFork],
    decrease: Type[BaseFork],
    slot: int,
) -> None:
    """Check the BPO increase and decrease generated for `fork`."""
    target, max_blobs, fraction = blob_schedule_of(fork)
    for scenario in (increase, decrease):
        assert scenario.parent() is fork
        assert scenario.bpo_fork()
        assert not scenario.is_deployed()
        assert scenario.ruleset_name() == f"BPO{slot}"
        # Keep the rules of `fork`, only the blob schedule changes.
        assert scenario.non_bpo_ancestor() is fork.non_bpo_ancestor()
        assert scenario.transition_tool_name() == fork.transition_tool_name()
        assert (
            scenario.engine_new_payload_version()
            == fork.engine_new_payload_version()
        )
        scenario_target, scenario_max, scenario_fraction = blob_schedule_of(
            scenario
        )
        # Keep the ratio of max to target, rounded up.
        assert scenario_max * target >= max_blobs * scenario_target
        assert (scenario_max - 1) * target < max_blobs * scenario_target
        # Scale the update fraction with the target, as on mainnet.
        remainder = fraction * scenario_target - scenario_fraction * target
        assert 0 <= remainder < target
    assert all(
        raised > value
        for raised, value in zip(
            blob_schedule_of(increase), blob_schedule_of(fork), strict=True
        )
    )
    assert all(
        lowered < value
        for lowered, value in zip(
            blob_schedule_of(decrease), blob_schedule_of(fork), strict=True
        )
    )
    # A full blob transaction still fits a block after the decrease.
    assert decrease.max_blobs_per_block() >= fork.max_blobs_per_tx()


def test_every_fork_from_amsterdam_has_bpo_scenarios() -> None:
    """Give each fork from Amsterdam on, and only those, BPO scenarios."""
    assert set(BPO_SCENARIOS) == {
        fork
        for fork in ALL_FORKS
        if fork >= Amsterdam and fork not in BPO_SCENARIO_FORKS
    }
    assert {Amsterdam, Bogota} <= set(BPO_SCENARIOS)


@pytest.mark.parametrize(
    "fork", list(BPO_SCENARIOS), ids=lambda fork: fork.name()
)
def test_bpo_scenarios_follow_their_fork(fork: Type[BaseFork]) -> None:
    """Derive each BPO increase and decrease from the fork they follow."""
    increase, decrease = BPO_SCENARIOS[fork]
    assert increase.name() == f"{fork.name()}BPOIncrease"
    assert decrease.name() == f"{fork.name()}BPODecrease"
    assert_bpo_scenarios_fit(
        fork, increase, decrease, slot=first_free_bpo_slot(fork)
    )
    for scenario, kind in ((increase, "Increase"), (decrease, "Decrease")):
        transition = transition_fork_from_to(fork, scenario)
        assert transition is not None
        assert transition.name() == f"{fork.name()}ToBPO{kind}AtTime15k"
        assert transition.fork_at(timestamp=14_999) is fork
        assert transition.fork_at(timestamp=15_000) is scenario


def test_amsterdam_bpo_scenarios() -> None:
    """Raise Amsterdam's blob schedule by half, or lower it below."""
    increase, decrease = BPO_SCENARIOS[Amsterdam]
    assert blob_schedule_of(Amsterdam) == (14, 21, 11684671)
    assert blob_schedule_of(increase) == (21, 32, 17527006)
    assert blob_schedule_of(decrease) == (9, 14, 7511574)
    # BPO1 and BPO2 already take the first two client slots, so both
    # scenarios use the third.
    assert first_free_bpo_slot(Amsterdam) == 3


def test_bpo_scenarios_follow_a_new_fork() -> None:
    """Derive the scenarios of a new fork from its own blob schedule."""

    class NewFork(
        Bogota,
        deployed=False,
        update_blob_constants={
            "TARGET_BLOBS_PER_BLOCK": 12,
            "MAX_BLOBS_PER_BLOCK": 18,
            "BLOB_BASE_FEE_UPDATE_FRACTION": 12018519,
        },
    ):
        """Change the blob schedule at a new named fork."""

    try:
        increase, decrease = add_bpo_scenarios(NewFork)
        # A named fork with its own blob schedule takes no client BPO slot.
        slot = first_free_bpo_slot(Bogota)
        assert_bpo_scenarios_fit(NewFork, increase, decrease, slot=slot)
        assert blob_schedule_of(increase) == (18, 27, 18027778)
        assert blob_schedule_of(decrease) == (8, 12, 8012346)
    finally:
        Bogota._children.discard(NewFork)


def test_bpo_scenarios_follow_a_new_bpo_fork() -> None:
    """Move the scenarios of a new BPO fork onto the next client slots."""

    class NewBPO(
        Amsterdam,
        bpo_fork=True,
        deployed=False,
        update_blob_constants={
            "TARGET_BLOBS_PER_BLOCK": 16,
            "MAX_BLOBS_PER_BLOCK": 24,
            "BLOB_BASE_FEE_UPDATE_FRACTION": 13353910,
        },
    ):
        """Raise the blob schedule after Amsterdam."""

    try:
        increase, decrease = add_bpo_scenarios(NewBPO)
        # The new BPO fork takes the slot its parent left free, so its
        # scenarios use the next one.
        slot = first_free_bpo_slot(Amsterdam) + 1
        assert_bpo_scenarios_fit(NewBPO, increase, decrease, slot=slot)
        assert blob_schedule_of(increase) == (24, 36, 20030865)
        assert blob_schedule_of(decrease) == (10, 15, 8346193)
    finally:
        Amsterdam._children.discard(NewBPO)


@pytest.mark.parametrize("forks_until", [Amsterdam, Bogota])
def test_bpo_scenarios_are_selected_with_their_fork(
    forks_until: Type[BaseFork],
) -> None:
    """Select the scenarios of each fork in a range, not for a single fork."""
    expected: set = set()
    for fork in BPO_SCENARIOS:
        if not Amsterdam <= fork <= forks_until:
            continue
        increase, decrease = BPO_SCENARIOS[fork]
        expected |= {
            increase,
            decrease,
            transition_fork_from_to(fork, increase),
            transition_fork_from_to(fork, decrease),
        }

    def scenarios_in(selected: set) -> set:
        return {
            fork
            for fork in selected
            if (
                fork.transitions_to()
                if issubclass(fork, TransitionBaseClass)
                else fork
            )
            in BPO_SCENARIO_FORKS
        }

    selected = get_selected_fork_set(
        single_fork=set(),
        forks_from={Amsterdam},
        forks_until={forks_until},
    )
    assert scenarios_in(selected) == expected
    single = get_selected_fork_set(
        single_fork={forks_until}, forks_from=set(), forks_until=set()
    )
    assert scenarios_in(single) == set()


@pytest.mark.parametrize("fork", [Frontier, Homestead], ids=str)
@pytest.mark.parametrize("available_gas", [0, 63, 64, 100_000])
def test_max_call_gas_forwarded_before_eip150(
    fork: Type[BaseFork], available_gas: int
) -> None:
    """Test that a call can forward all the available gas before EIP-150."""
    assert fork.max_call_gas_forwarded(available_gas) == available_gas


@pytest.mark.parametrize(
    "fork", [TangerineWhistle, Berlin, Osaka, Bogota], ids=str
)
@pytest.mark.parametrize(
    "available_gas, forwarded",
    [
        (0, 0),
        (63, 63),
        (64, 63),
        (127, 126),
        (128, 126),
        # `available - available // 64`, not `available * 63 // 64`, which
        # is one less whenever `available` is not a multiple of 64.
        (100_000, 98_438),
    ],
)
def test_max_call_gas_forwarded_from_eip150(
    fork: Type[BaseFork], available_gas: int, forwarded: int
) -> None:
    """Test that a call withholds one 64th of the gas from EIP-150 on."""
    assert fork.max_call_gas_forwarded(available_gas) == forwarded


@pytest.mark.parametrize(
    "fork", [Frontier, Homestead, TangerineWhistle, Berlin, Bogota], ids=str
)
@pytest.mark.parametrize("gas", [0, 1, 62, 63, 64, 2300, 98_438, 1_000_003])
def test_min_gas_for_call_forward(fork: Type[BaseFork], gas: int) -> None:
    """Test that the least gas forwarding `gas` is exactly the boundary."""
    available_gas = fork.min_gas_for_call_forward(gas)
    assert fork.max_call_gas_forwarded(available_gas) >= gas
    if available_gas > 0:
        assert fork.max_call_gas_forwarded(available_gas - 1) < gas


def test_vouch_opcode_at_transition() -> None:
    """Test that VOUCH becomes a valid opcode, priced as TSTORE, at Bogota."""
    fork = AmsterdamToBogotaAtTime15k
    before = fork.fork_at(timestamp=14_999)
    after = fork.fork_at(timestamp=15_000)
    assert not before.is_eip_enabled(8565)
    assert after.is_eip_enabled(8565)
    assert Opcodes.VOUCH not in before.valid_opcodes()
    assert Opcodes.VOUCH in after.valid_opcodes()
    assert after.opcode_gas_map()[Opcodes.VOUCH] == 100
    assert after.gas_costs().OPCODE_VOUCH == after.gas_costs().OPCODE_TSTORE


def test_block_access_list_item_limit() -> None:
    """
    Test that Bogota allows a fixed number of items on top of those the gas
    limit pays for, so an empty block no longer sets the minimum gas limit.
    """
    assert Amsterdam.block_access_list_item_limit(60_000) == 30
    assert Bogota.block_access_list_item_limit(60_000) == 12_030
    assert Amsterdam.minimum_block_gas_limit() == (
        Amsterdam.empty_block_bal_item_count() * 2000
    )
    assert Bogota.minimum_block_gas_limit() == Osaka.minimum_block_gas_limit()
