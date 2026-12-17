"""
Proof frames for the benchmarks of the
[EIP-8141](https://eips.ethereum.org/EIPS/eip-8141) protocol verifiers.
"""

from itertools import count
from typing import List

from execution_testing import (
    EOA,
    Address,
    Alloc,
    Fork,
    Frame,
    Hash,
    LeanSphincsKey,
    Signer,
    Transaction,
    TransactionException,
)

from tests.bogota.eip8141_frame_transactions.helpers import APPROVE_ALL
from tests.bogota.eip8141_frame_transactions.spec import Spec

MAX_PROOF_FRAMES = Spec.MAX_FRAMES - 1
"""The most proof frames beside the `VERIFY` frame."""


class ProofTransactions:
    """
    Transactions of a contract sender whose proof frames lead a `VERIFY`
    frame approving from the sender's own code, the only other frame a
    transaction needs, since a proof frame cannot approve payment.
    """

    def __init__(self, pre: Alloc, protocol_verifier: Address) -> None:
        """Deploy the sender of the transactions."""
        self.sender = pre.deploy_contract(code=APPROVE_ALL, balance=10**24)
        self.protocol_verifier = protocol_verifier
        self.seeds = count(1)

    def fresh_hash(self) -> Hash:
        """Return a hash that no earlier call returned."""
        return Hash(next(self.seeds))

    def signer(self) -> Signer:
        """Return a key of `protocol_verifier` that no earlier call did."""
        if self.protocol_verifier == EOA.proof_verifier:
            return EOA(key=self.fresh_hash())
        elif self.protocol_verifier == LeanSphincsKey.proof_verifier:
            return LeanSphincsKey(self.fresh_hash())
        else:
            raise ValueError(f"no signer for {self.protocol_verifier}")

    def proof(self) -> Frame:
        """
        Return a valid proof frame over a key and a message that no
        earlier proof used, so no verification can reuse another's result.
        """
        return Frame.proof(self.signer(), msg=self.fresh_hash())

    def build(
        self,
        proofs: List[Frame],
        *,
        nonce: int = 1,
        error: TransactionException | None = None,
    ) -> Transaction:
        """Return the transaction carrying `proofs`."""
        return Transaction(
            sender=self.sender,
            nonce=nonce,
            frames=[
                *proofs,
                Frame.verify(
                    code=APPROVE_ALL,
                    gas_limit_delta=0,
                    state_gas_limit_delta=0,
                ),
            ],
            error=error,
        )

    def most_proofs(self, fork: Fork) -> int:
        """
        Return the most proof frames, up to `MAX_PROOF_FRAMES`, whose
        transaction fits the transaction gas limit cap.
        """
        # A proof frame is priced by its budget and its length alone, so
        # copies of one proof price a batch of any proofs.
        probe = self.proof()
        cap = fork.transaction_gas_limit_cap()
        for proof_count in range(MAX_PROOF_FRAMES, 0, -1):
            settlement = (
                self.build([probe.model_copy() for _ in range(proof_count)])
                .resolve_frames(fork, pin_total_gas=False)
                .frame_settlement(fork)
            )
            gas = max(settlement.execution_gas, settlement.calldata_floor)
            if cap is None or gas <= cap:
                return proof_count
        raise AssertionError("no proof frame fits the transaction cap")
