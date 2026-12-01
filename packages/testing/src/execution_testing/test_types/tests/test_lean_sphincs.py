"""
Test leanSPHINCS key generation, signing and verification against EthLib.

`lean_sphincs_vectors.json` holds every case of EthLib's
`tests/cryptography/sphincs` vectors at commit
`f0e41b61ed6349f7ae35e8a4528c7da847bf27a8`. Each `verify` signature is
stored as edits of a `sign` output, and every case is rebuilt into its
original `data.yaml` and checked against EthLib's `SHA256SUMS`.
"""

import copy
import hashlib
import json
import pickle
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import pytest
from ethereum.crypto import lean_sphincs

from execution_testing.base_types import LEANSPHINCS_VERIFIER, Hash

from ..account_types import LeanSphincsSigner
from ..lean_sphincs import encode_public_key, encode_signature, key_gen, sign
from ..transaction_types import Frame

VECTORS: Dict[str, List[Dict[str, Any]]] = json.loads(
    (Path(__file__).parent / "lean_sphincs_vectors.json").read_text()
)
SIGNATURES = {
    case["case"]: bytes.fromhex(case["output"][2:])
    for case in VECTORS["sign"]
    if case["output"] is not None
}
INPUTS = {
    "key_gen": ["seed"],
    "sign": ["seed", "message"],
    "verify": ["public_key", "message", "signature"],
}


def cases(handler: str) -> List[Any]:
    """Return the cases of `handler` with their inputs rebuilt."""
    return [
        pytest.param(handler, rebuild(case), id=case["case"])
        for case in VECTORS[handler]
    ]


def rebuild(case: Dict[str, Any]) -> Dict[str, Any]:
    """Rebuild a `verify` case's signature from the `sign` output it edits."""
    case = dict(case)
    edited = case.get("signature")
    if isinstance(edited, dict):
        signature = bytearray(SIGNATURES[edited["of"]])
        for offset, data in edited.get("edits", []):
            data = bytes.fromhex(data[2:])
            signature[offset : offset + len(data)] = data
        del signature[edited.get("length", len(signature)) :]
        case["signature"] = "0x" + signature.hex()
    return case


def data_yaml(handler: str, case: Dict[str, Any]) -> bytes:
    """Return the `data.yaml` of a case, as EthLib writes it."""
    lines = ["input:"]
    lines += [f"  {name}: '{case[name]}'" for name in INPUTS[handler]]
    output = case["output"]
    if output is None:
        lines.append("output: null")
    elif isinstance(output, bool):
        lines.append(f"output: {str(output).lower()}")
    else:
        lines.append(f"output: '{output}'")
    return ("\n".join(lines) + "\n").encode()


def hex_or_none(data: Optional[bytes]) -> Optional[str]:
    """Return `data` as `0x`-prefixed hex, or `None`."""
    return None if data is None else "0x" + data.hex()


def run(handler: str, case: Dict[str, Any]) -> Any:
    """Return the output of `handler` on `case`, `None` when rejected."""
    inputs = [bytes.fromhex(case[name][2:]) for name in INPUTS[handler]]
    try:
        if handler == "key_gen":
            return hex_or_none(encode_public_key(key_gen(*inputs)))
        if handler == "sign":
            return hex_or_none(encode_signature(sign(*inputs)))
        public_key, message, signature = inputs
        if len(message) != lean_sphincs.MESSAGE_LEN:
            raise ValueError("bad message size")
        return lean_sphincs.verify(
            lean_sphincs.decode_public_key(public_key),
            message,
            lean_sphincs.decode_signature(signature),
        )
    except ValueError:
        return None


@pytest.mark.parametrize(
    "handler,case", cases("key_gen") + cases("sign") + cases("verify")
)
def test_ethlib_vector(handler: str, case: Dict[str, Any]) -> None:
    """Each case is EthLib's, and gives EthLib's output."""
    digest = hashlib.sha256(data_yaml(handler, case)).hexdigest()
    assert digest == case["sha256"]
    assert run(handler, case) == case["output"]


def test_signer_proof_frame() -> None:
    """
    A leanSPHINCS signer's claim key is its public key, and its proofs are
    signatures that verify under it.
    """
    signer = LeanSphincsSigner(b"\x11" * 32)
    assert bytes(signer) == encode_public_key(key_gen(b"\x11" * 32))
    message = Hash(b"\x42" * 32)
    signature = signer.sign_message(message)
    assert len(signature) == LeanSphincsSigner.signature_length
    assert lean_sphincs.verify(
        lean_sphincs.decode_public_key(bytes(signer)),
        bytes(message),
        lean_sphincs.decode_signature(signature),
    )
    frame = Frame.proof(signer)
    assert frame.target == LEANSPHINCS_VERIFIER
    assert frame.data[:32] == bytes(signer)
    assert frame.signed_by is signer


@pytest.mark.parametrize(
    "duplicate",
    [
        pytest.param(copy.copy, id="copy"),
        pytest.param(copy.deepcopy, id="deepcopy"),
        pytest.param(
            lambda signer: pickle.loads(pickle.dumps(signer)), id="pickle"
        ),
    ],
)
def test_signer_duplicates(duplicate: Callable[[Any], Any]) -> None:
    """A copied or unpickled signer keeps its public key and its seed."""
    signer = LeanSphincsSigner(b"\x11" * 32)
    duplicated = duplicate(signer)
    assert isinstance(duplicated, LeanSphincsSigner)
    assert bytes(duplicated) == bytes(signer)
    assert duplicated.seed == signer.seed
