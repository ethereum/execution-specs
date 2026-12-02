"""Reference spec for [EIP-7805: FOCIL](https://eips.ethereum.org/EIPS/eip-7805)."""

from dataclasses import dataclass


@dataclass(frozen=True)
class ReferenceSpec:
    """Reference specification."""

    git_path: str
    version: str


ref_spec_7805 = ReferenceSpec(
    git_path="EIPS/eip-7805.md",
    version="7047d0f100e792902164b122afdef138e2040c90",
)
