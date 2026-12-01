"""Helpers for EIP-8288 proof aggregation tests."""

from typing import Iterable, List, Optional, Sequence, Tuple

from execution_testing import (
    Alloc,
    Bytes,
    Frame,
    Hash,
    LeanSphincsKey,
    Op,
    Transaction,
    TransactionException,
)
from execution_testing.forks.forks.eips.bogota.eip_8288 import (
    prove_dependencies,
)

from ..eip8141_frame_transactions.spec import Spec as Spec8141

KEYS = [LeanSphincsKey(bytes([seed]) * 32) for seed in range(1, 5)]
"""leanSPHINCS keys signing the claims of the tests."""

DIGESTS = [Hash(bytes([0x40 + index]) * 32) for index in range(4)]
"""Explicit `msg`s signed by the claims of the tests."""

VERIFIER_GAS = 100 + Spec8141.LEANSPHINCS_VERIFIER_GAS
"""
Execution budget covering a proof frame's call to the leanSPHINCS
verifier precompile: its warm access and its fixed cost.
"""

Dependency = Tuple[bytes, bytes]
"""A leanSPHINCS dependency as the tests name it: `(msg, key)`."""


def lean_proof(
    key: LeanSphincsKey,
    msg: Optional[Hash] = None,
    *,
    strip: bool = True,
    **overrides: object,
) -> Frame:
    """
    Return a leanSPHINCS proof frame of `key`'s signature of `msg`, the
    canonical signature hash when unset, stripped unless `strip` is unset.
    """
    return Frame.proof(key, msg=msg, strip=strip, **overrides)  # type: ignore


def stripped_frame(
    claim: bytes, proof_length: int, **overrides: object
) -> Frame:
    """
    Return a proof frame encoded stripped, carrying `claim` and declaring
    `proof_length`, with no proof to aggregate.
    """
    fields: dict = {
        "mode": Spec8141.MODE_PROOF,
        "target": Spec8141.LEANSPHINCS_VERIFIER,
        "gas_limit": VERIFIER_GAS,
        "state_gas_limit": 0,
    }
    fields.update(overrides)
    return Frame(
        data=Bytes(claim), stripped_proof_length=proof_length, **fields
    )


def claim_of(key: LeanSphincsKey, msg: Hash) -> bytes:
    """Return the claim `key || msg`."""
    return bytes(key) + bytes(msg)


def frame_transaction(
    pre: Alloc,
    proofs: Sequence[Frame],
    body: Optional[Frame] = None,
    error: Optional[TransactionException] = None,
) -> Transaction:
    """
    Return a frame transaction from a fresh sender proving its secp256k1
    signature, then the `proofs`, approving with the default code and
    running `body`, a call to a contract that stops by default, expected
    to fail with `error` when set.
    """
    sender = pre.fund_eoa()
    if body is None:
        body = Frame.sender(target=pre.deploy_contract(Op.STOP))
    return Transaction(
        sender=sender,
        frames=[Frame.proof(sender), *proofs, Frame.verify(), body],
        error=error,
    )


def dependency(key: LeanSphincsKey, msg: Hash) -> Dependency:
    """Return the dependency of `key`'s claim over `msg`."""
    return (bytes(msg), bytes(key))


def deps_hash(dependencies: Iterable[Dependency]) -> Hash:
    """
    Return `get_deps_hash` of the deduplicated, sorted `dependencies`:
    Keccak-256 over each one's message and key.
    """
    return Hash(
        Bytes(
            b"".join(msg + key for msg, key in sorted(set(dependencies)))
        ).keccak256()
    )


def witnesses(
    dependencies: Iterable[Dependency],
) -> List[Tuple[bytes, bytes, bytes]]:
    """
    Return the `(key, msg, signature)` witnesses of `dependencies`, each
    signed by the test key it names.
    """
    by_key = {bytes(key): key for key in KEYS}
    return [
        (key, msg, bytes(by_key[key].sign_message(Hash(msg))))
        for msg, key in dependencies
    ]


def prove(dependencies: Iterable[Dependency]) -> Bytes:
    """Return an aggregate proving exactly `dependencies`."""
    return Bytes(prove_dependencies(witnesses(dependencies)))
