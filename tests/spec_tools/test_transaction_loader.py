"""
Tests for loading frame transactions from t8n JSON.
"""

from copy import deepcopy
from typing import Any, Callable, Dict

import pytest
from execution_testing.client_clis.clis.execution_specs import (
    ExecutionSpecsExceptionMapper,
)
from execution_testing.exceptions import TransactionException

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

MALFORMED: Dict[str, Edit] = {
    "proofs_missing": lambda tx: tx.pop("proofs"),
    "proofs_null": lambda tx: tx.update(proofs=None),
    "proof_not_string": lambda tx: tx.update(proofs=[1]),
    "proof_not_hex": lambda tx: tx.update(proofs=["0xzz"]),
    "proof_length_missing": lambda tx: proof_frame(tx).pop("proofLength"),
    "proof_length_null": lambda tx: proof_frame(tx).update(proofLength=None),
    "target_missing": lambda tx: proof_frame(tx).pop("target"),
    "target_empty": lambda tx: proof_frame(tx).update(target=""),
    "target_0x": lambda tx: proof_frame(tx).update(target="0x"),
    "claim_null": lambda tx: proof_frame(tx).update(claim=None),
    "claim_key_missing": lambda tx: proof_frame(tx)["claim"].pop("key"),
    "claim_msg_missing": lambda tx: proof_frame(tx)["claim"].pop("msg"),
}
"""JSON no encoding of a frame transaction can produce."""

INVALID: Dict[str, Edit] = {
    "undefined_mode": lambda tx: proof_frame(tx).update(mode="0x4"),
    "reserved_flag": lambda tx: proof_frame(tx).update(flags="0x8"),
    "gas_limit_overflow": lambda tx: proof_frame(tx).update(
        gasLimit=hex(2**64)
    ),
}
"""Field values a frame transaction's decoding rejects."""


def load(tx: Dict[str, Any]) -> Any:
    """Load a frame transaction from its t8n JSON at Bogota."""
    fork = ForkLoad(Hardfork.by_short_name("bogota"))
    return TransactionLoad(tx, fork).read()


def mapped(edit: Edit) -> Any:
    """Return what EELS's exception mapper makes of the edit's error."""
    tx = deepcopy(FRAME_TX)
    edit(tx)
    with pytest.raises(UnsupportedTxError) as e:
        load(tx)
    return ExecutionSpecsExceptionMapper().message_to_exception(
        str(e.value.args[-1])
    )


def test_frame_tx_loads() -> None:
    """The unedited transaction loads, so each edit alone makes it fail."""
    load(deepcopy(FRAME_TX))


@pytest.mark.parametrize("edit", MALFORMED.values(), ids=MALFORMED.keys())
def test_malformed_frame_json_maps_to_no_exception(edit: Edit) -> None:
    """
    Malformed JSON is a fault of whatever wrote it, so it must not pass
    an exception test expecting a format error.
    """
    assert not isinstance(mapped(edit), list)


@pytest.mark.parametrize("edit", INVALID.values(), ids=INVALID.keys())
def test_invalid_frame_field_maps_to_format_error(edit: Edit) -> None:
    """An invalid field value maps to the frame format error."""
    assert mapped(edit) == [TransactionException.TYPE_6_INVALID_FRAME_FORMAT]
