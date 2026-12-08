"""
Tests for loading frame transactions from t8n JSON.
"""

from copy import deepcopy
from types import SimpleNamespace
from typing import Any, Callable, Dict, cast

import pytest
from execution_testing.client_clis.clis.execution_specs import (
    ExecutionSpecsExceptionMapper,
)
from execution_testing.evm_tools.t8n.result import record_rejected_tx
from execution_testing.exceptions import (
    ExceptionWithMessage,
    TransactionException,
    UndefinedException,
)

from ethereum_spec_tools.forks import Hardfork
from ethereum_spec_tools.loaders.fork_loader import ForkLoad
from ethereum_spec_tools.loaders.transaction_loader import (
    TransactionLoad,
    UnsupportedTxError,
)

SENDER = "0x0526399969db548fb8f3b5039e709e5210552b04"

FRAME_TX: Dict[str, Any] = {
    "type": "0x6",
    "chainId": "0x1",
    "nonceKeys": [],
    "nonce": "0x1",
    "maxPriorityFeePerGas": "0x0",
    "maxFee": "0xde0b6b3a7640000",
    "gas": "0x7270e00",
    "value": "0x0",
    "input": "0x",
    "accessList": [],
    "blobVersionedHashes": [],
    "proofs": ["0x"],
    "v": "0x0",
    "r": "0x0",
    "s": "0x0",
    "sender": SENDER,
    "frames": [
        {
            "mode": "0x3",
            "flags": "0x0",
            "target": SENDER,
            "gasLimit": "0xbcd",
            "stateGasLimit": "0x0",
            "value": "0x0",
            "data": "0x",
            "claim": {"key": "0x" + "00" * 31 + "01", "msg": "0x" + "01" * 32},
            "proofLength": 0,
        },
        {
            "mode": "0x1",
            "flags": "0x3",
            "gasLimit": "0x186a0",
            "stateGasLimit": "0x61a80",
            "value": "0x0",
            "data": "0x",
        },
    ],
}
"""A frame transaction with a proof frame and a verify frame."""


def proof_frame(tx: Dict[str, Any]) -> Dict[str, Any]:
    """Return the transaction's proof frame."""
    return tx["frames"][0]


Edit = Callable[[Dict[str, Any]], None]

MALFORMED = [
    pytest.param(
        lambda tx: tx.pop("proofs"), "without proofs", id="proofs_missing"
    ),
    pytest.param(
        lambda tx: tx.update(proofs=None),
        "proofs: 'NoneType'",
        id="proofs_null",
    ),
    pytest.param(
        lambda tx: tx.update(proofs=[1]),
        "proofs: 'int'",
        id="proof_not_string",
    ),
    pytest.param(
        lambda tx: tx.update(proofs=["0xzz"]),
        "proofs: non-hexadecimal",
        id="proof_not_hex",
    ),
    pytest.param(
        lambda tx: proof_frame(tx).pop("proofLength"),
        "KeyError('proofLength')",
        id="proof_length_missing",
    ),
    pytest.param(
        lambda tx: proof_frame(tx).update(proofLength=None),
        "int() argument",
        id="proof_length_null",
    ),
    pytest.param(
        lambda tx: proof_frame(tx).pop("target"),
        "KeyError('target')",
        id="target_missing",
    ),
    pytest.param(
        lambda tx: proof_frame(tx).update(target=""),
        "KeyError('target')",
        id="target_empty",
    ),
    pytest.param(
        lambda tx: proof_frame(tx).update(target="0x"),
        "KeyError('target')",
        id="target_0x",
    ),
    pytest.param(
        lambda tx: proof_frame(tx).update(claim=None),
        "not subscriptable",
        id="claim_null",
    ),
    pytest.param(
        lambda tx: proof_frame(tx)["claim"].pop("key"),
        "KeyError('key')",
        id="claim_key_missing",
    ),
    pytest.param(
        lambda tx: proof_frame(tx)["claim"].pop("msg"),
        "KeyError('msg')",
        id="claim_msg_missing",
    ),
]
"""
JSON no encoding of a frame transaction can produce, each with the part
of its error that says why it failed.
"""

INVALID = [
    pytest.param(
        lambda tx: proof_frame(tx).update(mode="0x4"),
        "valid FrameMode",
        id="undefined_mode",
    ),
    pytest.param(
        lambda tx: proof_frame(tx).update(flags="0x8"),
        "FrameFlag",
        id="reserved_flag",
    ),
    pytest.param(
        lambda tx: proof_frame(tx).update(gasLimit=hex(2**64)),
        "OverflowError",
        id="gas_limit_overflow",
    ),
    pytest.param(
        lambda tx: tx.update(nonce=hex(2**64)),
        "OverflowError",
        id="nonce_overflow",
    ),
]
"""Field values a frame transaction's decoding rejects."""


def load(tx: Dict[str, Any]) -> Any:
    """Load a frame transaction from its t8n JSON at Bogota."""
    fork = ForkLoad(Hardfork.by_short_name("bogota"))
    return TransactionLoad(tx, fork).read()


def rejection(edit: Edit) -> Any:
    """Return the error the t8n records for the edited transaction."""
    tx = deepcopy(FRAME_TX)
    edit(tx)
    with pytest.raises(UnsupportedTxError) as e:
        load(tx)
    t8n = SimpleNamespace(
        exception_mapper=ExecutionSpecsExceptionMapper(),
        rejected_transactions=[],
    )
    record_rejected_tx(cast(Any, t8n), 0, e.value)
    [rejected] = t8n.rejected_transactions
    return rejected.error


def test_frame_tx_loads() -> None:
    """The unedited transaction loads, so each edit alone makes it fail."""
    load(deepcopy(FRAME_TX))


@pytest.mark.parametrize("edit,cause", MALFORMED)
def test_malformed_frame_json_maps_to_no_exception(
    edit: Edit, cause: str
) -> None:
    """
    Malformed JSON is a fault of whatever wrote it, so it must not pass
    an exception test expecting a format error.
    """
    error = rejection(edit)
    assert isinstance(error, UndefinedException)
    assert error.mapper_name == "ExecutionSpecsExceptionMapper"
    assert cause in error


@pytest.mark.parametrize("edit,cause", INVALID)
def test_invalid_frame_field_maps_to_format_error(
    edit: Edit, cause: str
) -> None:
    """An invalid field value maps to the frame format error."""
    error = rejection(edit)
    assert isinstance(error, ExceptionWithMessage)
    assert cause in error.message
    assert error.exceptions == [
        TransactionException.TYPE_6_INVALID_FRAME_FORMAT
    ]
