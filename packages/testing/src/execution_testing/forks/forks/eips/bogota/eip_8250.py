"""
EIP-8250: Keyed Nonces for Frame Transactions.

Replace the single sender nonce of a frame transaction with a bounded
set of nonce keys sharing one sequence number: each key selects an
independent sequence held by a nonce manager contract, while the empty
key set selects the sender's account nonce.

https://eips.ethereum.org/EIPS/eip-8250
"""

from dataclasses import replace
from typing import List, Mapping, Sequence, Tuple

from ethereum_rlp import rlp
from ethereum_types.numeric import U256

from execution_testing.base_types import Address, Bytes

from ....base_fork import BaseFork
from ....gas_costs import GasCosts

NONCE_MANAGER_ADDRESS = 0x8250968C12E01A19D6F667B9B2F3B3A4D0E51CB7
NONCE_MANAGER_BYTECODE = bytes.fromhex("60006000fd")
MAX_NONCE_SEQ = 2**64 - 1


class EIP8250(BaseFork):
    """EIP-8250 class."""

    @classmethod
    def gas_costs(cls) -> GasCosts:
        """
        Add the keyed nonce access cost: EIP-8038's cold storage access
        plus storage write, which the framework models together as
        `COLD_STORAGE_WRITE`.
        """
        parent = super(EIP8250, cls).gas_costs()
        return replace(parent, KEYED_NONCE_ACCESS=parent.COLD_STORAGE_WRITE)

    @classmethod
    def _frame_transaction_nonce_access_cost(
        cls, nonce_keys: Sequence[int]
    ) -> int:
        """
        Charge the read and write of each key's nonce manager slot. The
        empty key set uses the account nonce instead.
        """
        return len(nonce_keys) * cls.gas_costs().KEYED_NONCE_ACCESS

    @classmethod
    def _frame_transaction_nonce_bytes(
        cls, nonce_keys: Sequence[int], nonce_seq: int
    ) -> List[Bytes]:
        """
        Price the nonce key set and, except for a keyed single-use
        transaction, the nonce sequence as calldata.
        """
        priced_sequence = (
            b""
            if nonce_keys and nonce_seq == MAX_NONCE_SEQ
            else rlp.encode(U256(nonce_seq))
        )
        return [
            Bytes(
                rlp.encode([U256(key) for key in nonce_keys]) + priced_sequence
            )
        ]

    @classmethod
    def keyed_nonce_slots(
        cls, sender: Address, nonce_keys: Sequence[int]
    ) -> List[Tuple[Address, int]]:
        """
        Return each key's slot in the nonce manager: the hash of the
        left-padded sender followed by the big-endian key.
        """
        manager = Address(NONCE_MANAGER_ADDRESS)
        padded_sender = bytes(sender).rjust(32, b"\x00")
        return [
            (
                manager,
                int.from_bytes(
                    Bytes(padded_sender + key.to_bytes(32, "big")).keccak256(),
                    "big",
                ),
            )
            for key in nonce_keys
        ]

    @classmethod
    def pre_allocation(cls) -> Mapping:
        """Pre-allocate the nonce manager contract."""
        return {
            NONCE_MANAGER_ADDRESS: {
                "nonce": 1,
                "code": NONCE_MANAGER_BYTECODE,
            }
        } | super(EIP8250, cls).pre_allocation()  # type: ignore

    @classmethod
    def pre_allocation_blockchain(cls) -> Mapping:
        """Pre-allocate the nonce manager contract."""
        return {
            NONCE_MANAGER_ADDRESS: {
                "nonce": 1,
                "code": NONCE_MANAGER_BYTECODE,
            }
        } | super(EIP8250, cls).pre_allocation_blockchain()  # type: ignore
