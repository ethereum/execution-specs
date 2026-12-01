"""
EIP-8288: In-mempool signature and proof aggregation.

A block may strip the proofs of its EIP-8141 proof frames verified by
the leanSPHINCS verifier precompile with neither proof flag set. One
recursive STARK, the dependency proof, proves the stripped frames' claims.
It travels in the execution payload, and the header commits to it and to
the digest of the stripped claims.

https://eips.ethereum.org/EIPS/eip-8288
"""

from typing import Optional, Sequence, Tuple

import py_lean_pq

from ....base_fork import BaseFork

Claim = Tuple[bytes, bytes]
"""A leanSPHINCS claim: `(public_key, message)`."""


def prove_dependencies(
    witnesses: Sequence[Tuple[bytes, bytes, bytes]],
    children: Sequence[Tuple[bytes, Sequence[Claim]]] = (),
    claims: Optional[Sequence[Claim]] = None,
) -> bytes:
    """
    Return a recursive leanVM aggregate of the leanSPHINCS `witnesses`,
    each `(public_key, message, signature)`, and the aggregates
    `children`, each with the claims it proves, proving `claims` when
    given and every input claim otherwise.

    Proving is deterministic, so the same inputs always fill the same
    proof.
    """
    return py_lean_pq.aggregate(
        children=[
            py_lean_pq.Aggregate.from_bytes(
                bytes(child),
                sphincs_claims=[(bytes(k), bytes(m)) for k, m in child_claims],
            )
            for child, child_claims in children
        ],
        sphincs=[
            (bytes(key), bytes(msg), bytes(sig)) for key, msg, sig in witnesses
        ],
        sphincs_claims=(
            None
            if claims is None
            else [(bytes(key), bytes(msg)) for key, msg in claims]
        ),
    ).to_bytes()


class EIP8288(BaseFork):
    """EIP-8288 class."""

    @classmethod
    def header_dependency_proof_required(cls) -> bool:
        """The header commits to the block's dependency proof."""
        return True

    @classmethod
    def engine_new_payload_version(cls) -> Optional[int]:
        """
        Submit payloads with `engine_newPayloadV7`, whose payload carries
        the dependency proof (execution-apis#1028; provisional).
        """
        return 7

    @classmethod
    def engine_get_payload_version(cls) -> Optional[int]:
        """
        Build payloads with `engine_getPayloadV8` (execution-apis#1028;
        provisional).
        """
        return 8
