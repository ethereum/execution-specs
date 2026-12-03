"""Exercise which omitted frame transactions are inclusion-list candidates."""

import pytest
from execution_testing import (
    Account,
    Alloc,
    Block,
    BlockchainTestFiller,
    Fork,
    Frame,
    OmissionClaim,
    Op,
    Transaction,
)

from ..eip8250_keyed_nonces.helpers import NONCE_KEY, keyed_nonce_first_use
from .spec import ref_spec_7805

REFERENCE_SPEC_GIT_PATH = ref_spec_7805.git_path
REFERENCE_SPEC_VERSION = ref_spec_7805.version

pytestmark = [
    pytest.mark.valid_from("Bogota"),
    pytest.mark.blockchain_test_engine_only,
]

MAX_VERIFY_GAS_PER_TX = 2**18
SENDER_BALANCE = 10**18


def empty_lists_after(inclusion_list: list[Transaction]) -> list:
    """Return one non-empty inclusion list followed by fifteen empty ones."""
    return [inclusion_list] + [[] for _ in range(15)]


@pytest.mark.parametrize("sponsored", [False, True])
@pytest.mark.parametrize("included", [False, True])
def test_sponsored_omission_is_excused(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    sponsored: bool,
    included: bool,
) -> None:
    """
    Excuse an omitted sponsored transaction but not its self-paid twin.

    The included variants show both transactions are valid, and that the
    sponsor rather than the sender pays for the sponsored one.
    """
    sender = pre.deploy_contract(
        code=Op.APPROVE(0, 0, 2 if sponsored else 3),
        balance=SENDER_BALANCE,
    )
    sponsor = pre.deploy_contract(code=Op.APPROVE(0, 0, 1), balance=10**18)
    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[
            Frame(
                mode=1,
                flags=2 if sponsored else 3,
                gas_limit=50_000,
                state_gas_limit=0,
            ),
            *(
                [
                    Frame(
                        mode=1,
                        flags=1,
                        target=sponsor,
                        gas_limit=50_000,
                        state_gas_limit=0,
                    )
                ]
                if sponsored
                else []
            ),
        ],
    ).with_signature_and_sender()
    unpaid = sponsored or not included
    blockchain_test(
        pre=pre,
        post={
            sender: Account(
                nonce=2 if included else 1,
                **({"balance": SENDER_BALANCE} if unpaid else {}),
            )
        },
        blocks=[
            Block(
                txs=[tx] if included else [],
                inclusion_lists=empty_lists_after([tx]),
                expected_inclusion_list_satisfied=included or sponsored,
            )
        ],
    )


@pytest.mark.parametrize(
    "over_limit",
    [
        pytest.param(False, id="at-limit"),
        pytest.param(True, id="over-limit"),
    ],
)
def test_verify_cost_per_transaction_limit(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    over_limit: bool,
) -> None:
    """Excuse an omission whose declared prefix gas exceeds the cap."""
    sender = pre.deploy_contract(
        code=Op.APPROVE(0, 0, 3), balance=SENDER_BALANCE
    )
    omitted = Transaction(
        sender=sender,
        nonce=1,
        frames=[
            Frame(
                mode=1,
                flags=3,
                gas_limit=MAX_VERIFY_GAS_PER_TX + int(over_limit),
                state_gas_limit=0,
            ),
        ],
    ).with_signature_and_sender()
    blockchain_test(
        pre=pre,
        post={sender: Account(nonce=1, balance=SENDER_BALANCE)},
        blocks=[
            Block(
                txs=[],
                inclusion_lists=empty_lists_after([omitted]),
                expected_inclusion_list_satisfied=over_limit,
            )
        ],
    )


@pytest.mark.parametrize(
    ("claims", "satisfied"),
    [
        pytest.param([], True, id="no-claim"),
        pytest.param([0], False, id="claim-before-sender-transaction"),
        pytest.param([1], True, id="claim-after-sender-transaction"),
    ],
)
def test_sender_transaction_invalidates_omission(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    claims: list[int],
    satisfied: bool,
) -> None:
    """
    Excuse an omission whose nonce the sender's own included transaction
    used, unless a claim evaluates it before that transaction.
    """
    sender = pre.deploy_contract(
        code=Op.APPROVE(0, 0, 3), balance=SENDER_BALANCE
    )

    def self_paid(data: bytes) -> Transaction:
        return Transaction(
            sender=sender,
            nonce=1,
            frames=[
                Frame(
                    mode=1,
                    flags=3,
                    gas_limit=50_000,
                    state_gas_limit=0,
                    data=data,
                ),
            ],
        ).with_signature_and_sender()

    omitted = self_paid(b"\x01")
    included = self_paid(b"\x02")
    blockchain_test(
        pre=pre,
        post={sender: Account(nonce=2)},
        blocks=[
            Block(
                txs=[included],
                inclusion_lists=empty_lists_after([omitted]),
                omission_claims=[
                    OmissionClaim(
                        transaction_hash=omitted.hash, evaluation_index=index
                    )
                    for index in claims
                ],
                expected_inclusion_list_satisfied=satisfied,
            )
        ],
    )


@pytest.mark.parametrize("key_used", [False, True])
def test_keyed_nonce_omission(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    key_used: bool,
) -> None:
    """
    Condemn an omitted keyed-nonce transaction, and excuse it once an
    included transaction of the same sender consumed its key.
    """
    sender = pre.deploy_contract(
        code=Op.APPROVE(0, 0, 3), balance=SENDER_BALANCE
    )

    def keyed(data: bytes) -> Transaction:
        return Transaction(
            sender=sender,
            nonce_keys=[NONCE_KEY],
            nonce=0,
            frames=[
                Frame(
                    mode=1,
                    flags=3,
                    gas_limit=50_000,
                    state_gas_limit=keyed_nonce_first_use(fork),
                    data=data,
                ),
            ],
        ).with_signature_and_sender()

    omitted = keyed(b"\x01")
    blockchain_test(
        pre=pre,
        post={sender: Account(nonce=1)},
        blocks=[
            Block(
                txs=[keyed(b"\x02")] if key_used else [],
                inclusion_lists=empty_lists_after([omitted]),
                expected_inclusion_list_satisfied=key_used,
            )
        ],
    )
