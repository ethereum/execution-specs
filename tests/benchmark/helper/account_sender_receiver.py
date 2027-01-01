"""Deterministic benchmark sender and receiver accounts."""

import itertools
from collections.abc import Hashable
from typing import Generator

from execution_testing import (
    DETERMINISTIC_FACTORY_ADDRESS,
    EOA,
    Address,
    Alloc,
    Bytecode,
    Initcode,
    Op,
    compute_create2_address,
    compute_create_address,
    keccak256,
)

from tests.benchmark.helper.account_verification import (
    AccountExpectation,
    register_target_range,
)
from tests.bogota.eip8141_frame_transactions.spec import Spec as FrameSpec
from tests.prague.eip7702_set_code_tx.spec import Spec

# Deterministic sender pool, pre-funded via system-contract withdrawals
# (funding.txt) during payload generation. Kept out of the pre-allocation so
# the accounts stay uncached.
SENDER_BASE_KEY = int.from_bytes(
    keccak256(b"gas-repricings-private-key"), "big"
)

# Deterministic EIP-7702 delegate authorities:
# Authority i delegates to EXISTING_CONTRACT_DIFF_MAX receiver i.
DELEGATE_BASE_KEY = int.from_bytes(
    keccak256(b"gas-repricings-7702-delegate"), "big"
)


class ContractSenderCode:
    """
    Code of the contract senders of EIP-8141 frame transactions.

        offset   contents
        ------   ---------------------------------------
        0x00     PUSH1 0x0a  TXPARAM    <- current frame index
        0x03     PUSH1 0x0d  JUMPI      <- frame 0 falls through
        0x06     APPROVE(0, 0, 3)       <- VERIFY frame approves
        0x0d     JUMPDEST  STOP         <- a SENDER frame stops
    """

    condition = Op.JUMPI(
        Op.PUSH1[0x0D], Op.TXPARAM(FrameSpec.TXPARAM_CURRENT_FRAME_INDEX)
    )
    true_path = Op.APPROVE(0, 0, FrameSpec.APPROVE_EXECUTION_AND_PAYMENT)
    false_path = Op.JUMPDEST + Op.STOP
    initcode = Initcode(deploy_code=condition + true_path + false_path)

    @classmethod
    def code_path(cls, approve: bool) -> Bytecode:
        """Return the code a frame entering the sender runs."""
        return cls.condition + (cls.true_path if approve else cls.false_path)


# Bittrex controller mainnet address: it created 1.5M contracts via CREATE with
# deterministic addresses, none self-destructed. Used as existing-contract
# receivers.
BITTREX_CONTROLLER_ADDRESS = Address(
    0xA3C1E324CA1CE40DB73ED6026C4A177F099B5770
)


def yield_distinct_sender() -> Generator[EOA, None, None]:
    """Yield deterministic sender EOAs pre-funded on-chain."""
    for i in itertools.count(0):
        yield EOA(key=SENDER_BASE_KEY + i)


def contract_sender_address(index: int) -> Address:
    """Return the contract sender the CREATE2 factory deploys at ``index``."""
    return Address(
        compute_create2_address(
            address=DETERMINISTIC_FACTORY_ADDRESS,
            salt=index,
            initcode=ContractSenderCode.initcode,
        ),
        label="contract_sender",
    )


def yield_distinct_contract_sender() -> Generator[Address, None, None]:
    """Yield deterministic contract senders pre-funded on-chain."""
    for index in itertools.count(0):
        yield contract_sender_address(index)


def register_contract_sender_targets(
    pre: Alloc,
    count: int,
    *,
    verified_accounts: dict[Hashable, int],
) -> None:
    """Register the first *count* contract senders, deployed on-chain."""
    register_target_range(
        pre,
        key="contract_sender",
        count=count,
        expectation=AccountExpectation(is_contract=True),
        address_of=contract_sender_address,
        verified_accounts=verified_accounts,
    )


def yield_distinct_create2_receiver(
    initcode: bytes,
) -> Generator[Address, None, None]:
    """Yield addresses deployed by the deterministic CREATE2 factory."""
    for salt in itertools.count(0):
        yield compute_create2_address(
            address=DETERMINISTIC_FACTORY_ADDRESS,
            salt=salt,
            initcode=initcode,
        )


def yield_distinct_contract_receiver() -> Generator[Address, None, None]:
    """Yield contracts created by the Bittrex controller via CREATE."""
    for nonce in itertools.count(2):
        yield compute_create_address(
            address=BITTREX_CONTROLLER_ADDRESS, nonce=nonce
        )


def yield_distinct_existent_receiver() -> Generator[Address, None, None]:
    """
    Yield existing balance-only EOAs on bloatnet, pre-funded by Spamoor
    (https://github.com/CPerezz/spamoor/pull/12).
    """
    for address in itertools.count(0x1000):
        yield Address(address)


def yield_distinct_nonexistent_receiver() -> Generator[Address, None, None]:
    """Yield non-existent accounts starting from keccak256('random')."""
    for address in itertools.count(0xF3CF193BB4AF1022AF7D2089F37D8BAE7157B85F):
        yield Address(address)


def yield_distinct_delegate_receiver() -> Generator[Address, None, None]:
    """Yield EOA delegating to a distinct EXISTING_CONTRACT_DIFF_MAX."""
    for i in itertools.count(0):
        yield EOA(key=DELEGATE_BASE_KEY + i)


def expected_delegation() -> AccountExpectation:
    """
    Expected shape of a 7702-delegated authority.

    Only asserts the account carries a delegation designator; the delegate
    target it points to is not checked.
    """
    return AccountExpectation(code_prefix=bytes(Spec.DELEGATION_DESIGNATION))


def register_bittrex_targets(
    pre: Alloc,
    count: int,
    *,
    verified_accounts: dict[Hashable, int],
) -> None:
    """Register the first *count* Bittrex CREATE contract receivers."""
    register_target_range(
        pre,
        key="bittrex_contract",
        count=count,
        expectation=AccountExpectation(is_contract=True),
        address_of=lambda index: Address(
            compute_create_address(
                address=BITTREX_CONTROLLER_ADDRESS, nonce=2 + index
            ),
            label="diff_to_contract",
        ),
        verified_accounts=verified_accounts,
    )


def register_delegate_targets(
    pre: Alloc,
    count: int,
    *,
    verified_accounts: dict[Hashable, int],
) -> None:
    """Register the first *count* delegated authorities (7702 designator)."""
    register_target_range(
        pre,
        key="delegate_authority",
        count=count,
        expectation=expected_delegation(),
        address_of=lambda index: Address(
            EOA(key=DELEGATE_BASE_KEY + index), label="delegate_authority"
        ),
        verified_accounts=verified_accounts,
    )
