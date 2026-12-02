"""
EIP-7805: Fork-choice enforced Inclusion Lists (FOCIL).

Pass separate inclusion lists and omission claims through the Engine API.

https://eips.ethereum.org/EIPS/eip-7805
"""

from ....base_fork import BaseFork


class EIP7805(
    BaseFork,
    # Engine API method version bumps
    engine_new_payload_version_bump=True,
    engine_get_payload_version_bump=True,
    engine_forkchoice_updated_version_bump=True,
    engine_get_inclusion_list_version_bump=True,
):
    """EIP-7805 class."""

    @classmethod
    def engine_new_payload_inclusion_list_transactions(cls) -> bool:
        """Require inclusion lists in payload submission and building."""
        return True

    @classmethod
    def engine_new_payload_omission_claims(cls) -> bool:
        """Require separate lists and claims in engine_newPayloadV6."""
        return True

    @classmethod
    def inclusion_list_transactions_size_limit(cls) -> int | None:
        """A committee member's list carries at most 8 KiB of transactions."""
        return 8192
