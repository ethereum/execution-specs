"""Test suite for the transaction spec test generation."""

import json
from os.path import realpath
from pathlib import Path
from typing import Any, Dict

import pytest
from ethereum.forks.bogota.transactions import decode_transaction
from ethereum.forks.bogota.transactions.frame_transaction import (
    MAX_NONCE_SEQ,
    FrameTransaction,
    calculate_frame_transaction_intrinsic_cost,
)

from execution_testing import TestAddress, TestPrivateKey
from execution_testing.fixtures import TransactionFixture
from execution_testing.forks import (
    Amsterdam,
    Bogota,
    Fork,
    Frontier,
    Shanghai,
)
from execution_testing.test_types import EOA, Frame, Transaction

from ..transaction import TransactionTest
from .helpers import remove_info_metadata

CURRENT_FOLDER = Path(realpath(__file__)).parent
FIXTURES_FOLDER = CURRENT_FOLDER / "fixtures"


@pytest.mark.parametrize(
    "name, tx, fork",
    [
        pytest.param("simple_type_0", Transaction(gas_limit=0x5208), Shanghai),
    ],
)
def test_transaction_test_filling(
    name: str, tx: Transaction, fork: Fork
) -> None:
    """Test the transaction test filling."""
    generated_fixture = (
        TransactionTest(
            tx=tx.with_signature_and_sender(),
            fork=fork,
        )
        .generate(
            t8n=None,  # type: ignore
            fixture_format=TransactionFixture,
        )
        .fixture
    )
    assert generated_fixture.__class__ == TransactionFixture
    fixture_json_dict = generated_fixture.json_dict_with_info()
    fixture = {
        "fixture": fixture_json_dict,
    }

    expected_json_file = f"tx_{name}_{fork.name().lower()}.json"

    expected = json.loads((FIXTURES_FOLDER / expected_json_file).read_text())
    remove_info_metadata(expected)

    remove_info_metadata(fixture)
    assert fixture == expected


def test_transaction_test_signs_unprotected_before_eip155() -> None:
    """
    Test that an unsigned legacy transaction test fills unprotected on a
    fork without EIP-155, with its hash and sender taken from that same
    signed transaction.
    """
    tx = Transaction(gas_limit=0x5208)
    fixture = (
        TransactionTest(tx=tx, fork=Frontier)
        .generate(
            t8n=None,  # type: ignore
            fixture_format=TransactionFixture,
        )
        .fixture
    )
    assert isinstance(fixture, TransactionFixture)
    unprotected = tx.copy(protected=False).with_signature_and_sender()
    assert unprotected.v in (27, 28)
    assert fixture.transaction == unprotected.rlp()
    result = fixture.result[Frontier]
    assert result.hash == unprotected.hash
    assert result.sender == unprotected.sender


@pytest.mark.parametrize(
    "tx,expected_intrinsic_gas",
    [
        pytest.param(
            Transaction(gas_limit=100_000),
            15_000,
            id="non_value_transfer",
        ),
        pytest.param(
            Transaction(gas_limit=100_000, value=1),
            21_000,
            id="value_transfer",
        ),
        pytest.param(
            Transaction(gas_limit=100_000, to=TestAddress),
            12_000,
            id="self_transfer",
        ),
    ],
)
def test_amsterdam_transaction_fixture_intrinsic_gas(
    tx: Transaction,
    expected_intrinsic_gas: int,
) -> None:
    """Calculate Amsterdam intrinsic gas from transaction context."""
    fixture = (
        TransactionTest(
            tx=tx.with_signature_and_sender(),
            fork=Amsterdam,
        )
        .generate(
            t8n=None,  # type: ignore
            fixture_format=TransactionFixture,
        )
        .fixture
    )
    assert isinstance(fixture, TransactionFixture)
    result = next(iter(fixture.result.values()))
    assert result.intrinsic_gas == expected_intrinsic_gas


@pytest.mark.parametrize(
    "nonce_fields",
    [
        pytest.param({"nonce": 2**32}, id="account_nonce"),
        pytest.param({"nonce_keys": [1], "nonce": 2**32}, id="one_key"),
        pytest.param({"nonce_keys": [1, 2**255]}, id="two_keys"),
        pytest.param(
            {"nonce_keys": [1], "nonce": int(MAX_NONCE_SEQ)},
            id="single_use_key",
        ),
    ],
)
def test_bogota_frame_transaction_fixture_intrinsic_gas(
    nonce_fields: Dict[str, Any],
) -> None:
    """
    The fixture of a frame transaction gives the intrinsic gas that the
    spec derives from the encoded transaction, which prices the nonce
    keys and the nonce sequence.
    """
    fixture = (
        TransactionTest(
            tx=Transaction(
                sender=EOA(key=TestPrivateKey),
                frames=[Frame.verify(), Frame.sender()],
                **nonce_fields,
            ),
            fork=Bogota,
        )
        .generate(
            t8n=None,  # type: ignore
            fixture_format=TransactionFixture,
        )
        .fixture
    )
    assert isinstance(fixture, TransactionFixture)
    spec_tx = decode_transaction(bytes(fixture.transaction))
    assert isinstance(spec_tx, FrameTransaction)
    assert fixture.result[Bogota].intrinsic_gas == int(
        calculate_frame_transaction_intrinsic_cost(spec_tx).execution
    )
