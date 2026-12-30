"""Frame modes of EIP-8141 frame transactions."""

from enum import IntEnum


class FrameMode(IntEnum):
    """
    Mode of a frame in an [EIP-8141](https://eips.ethereum.org/EIPS/eip-8141)
    frame transaction: who the frame executes as and when it runs.

    Defined here, below both `forks` and `test_types`, so that a fork can
    list the modes it supports (see `BaseFork.frame_modes`).
    """

    DEFAULT = 0
    VERIFY = 1
    SENDER = 2
    PROOF = 3

    def __str__(self) -> str:
        """
        Return the mode's name, so that test ids read `frame_mode_VERIFY`
        rather than `frame_mode_1`.
        """
        return self.name
