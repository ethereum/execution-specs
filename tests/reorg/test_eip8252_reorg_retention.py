"""
EIP-8252: a reorg that forks between the last finalized block and the head
is processed from the client's own retained state, with finality stalled.

Source mapping and port limitations: ``tests/reorg/README.md``
(test_eip8252_reorg_retention.py section).

Finality stalls at a1: every forkchoiceUpdated from a2 on keeps safe and
finalized there while the head advances. The chain is blocks without
transactions plus one ledger block, a3, that changes every kind of state a
rollback has to undo; one of its slots changes again 64 blocks below the head
and at the head. The fork point's state differs from the head's in each of
them, and the sibling block spends the restored state (the sender's nonce,
the CREATE2 address), so it is valid only on an exact rollback.
"""

from dataclasses import dataclass
from typing import Dict, List, Tuple

import pytest
from execution_testing import (
    EOA,
    Address,
    Alloc,
    AuthorizationTuple,
    Hash,
    Initcode,
    Op,
    Transaction,
    Withdrawal,
    WithdrawalRequest,
    compute_create2_address,
)
from execution_testing.fixtures.reorg import (
    AccountExpectation,
    AssertCanonicalStep,
    AssertStateStep,
    AwaitHeadStep,
    ForkchoiceUpdatedStep,
    GetPayloadStep,
    NewPayloadStep,
    Outcome,
    Step,
)
from execution_testing.specs import ReorgBlock, ReorgTestFiller

from ..prague.eip7702_set_code_tx.spec import Spec as Spec7702
from .helpers import applied, build_attrs

REFERENCE_SPEC_GIT_PATH = "EIPS/eip-8252.md"
REFERENCE_SPEC_VERSION = "228d5ae3cc4defbca331e71e8223aa8a1570ab07"

DEPTHS = [129, 513, 1025]
"""
Just past the 128 state layers geth and ethrex keep in memory and besu's
512-block rollback limit, and twice that.
"""

FINALIZED = "a1"

OVERWRITTEN, CLEARED, SET, TIERED = 1, 2, 3, 4
"""Setter slots: overwritten, cleared, set from zero, changed three times."""

TIERED_BELOW_HEAD = 64
"""Blocks below the head where the tiered slot changes again."""


@dataclass
class Ledger:
    """The accounts the ledger block changes."""

    sender: EOA
    setter: Address
    factory: Address
    child: Address
    child_initcode: Initcode
    fresh: Address
    delegator: EOA
    predelegated: EOA
    doomed: Address
    beneficiary: Address
    payee: Address

    def set_slot(self, nonce: int, slot: int, value: int) -> Transaction:
        """Write ``value`` to the setter's ``slot``."""
        return Transaction(
            sender=self.sender,
            nonce=nonce,
            to=self.setter,
            data=Hash(slot) + Hash(value),
            gas_limit=100_000,
        )

    def create_child(self, nonce: int) -> Transaction:
        """CREATE2 the child through the factory."""
        return Transaction(
            sender=self.sender,
            nonce=nonce,
            to=self.factory,
            data=bytes(self.child_initcode),
            gas_limit=300_000,
        )


def new_ledger(pre: Alloc) -> Ledger:
    """Deploy the contracts and fund the accounts the ledger block uses."""
    child_initcode = Initcode(
        deploy_code=Op.STOP, initcode_prefix=Op.SSTORE(0, 0x42)
    )
    factory = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.SSTORE(0, Op.CREATE2(0, 0, Op.CALLDATASIZE, 0))
    )
    setter = pre.deploy_contract(
        Op.SSTORE(Op.CALLDATALOAD(0), Op.CALLDATALOAD(32)),
        storage={OVERWRITTEN: 1, CLEARED: 7, TIERED: 10},
    )
    beneficiary = pre.nonexistent_account()
    return Ledger(
        sender=pre.fund_eoa(),
        setter=setter,
        factory=factory,
        child=compute_create2_address(factory, 0, child_initcode),
        child_initcode=child_initcode,
        fresh=pre.nonexistent_account(),
        delegator=pre.fund_eoa(),
        predelegated=pre.fund_eoa(delegation=setter),
        doomed=pre.deploy_contract(Op.SELFDESTRUCT(beneficiary), balance=1000),
        beneficiary=beneficiary,
        payee=pre.nonexistent_account(),
    )


def ledger_block(ledger: Ledger) -> ReorgBlock:
    """
    a3: storage overwritten, cleared and set; an account created by a
    transfer, one by CREATE2 and one by a withdrawal; a 7702 delegation set
    and another cleared; a pre-existing contract self-destructed (EIP-6780:
    its balance moves, the account stays); an EIP-7002 withdrawal request.
    """
    request = WithdrawalRequest(validator_pubkey=0x01, amount=0, fee=1)
    return ReorgBlock(
        label="a3",
        parent="a2",
        txs=[
            ledger.set_slot(0, OVERWRITTEN, 2),
            ledger.set_slot(1, CLEARED, 0),
            ledger.set_slot(2, SET, 5),
            ledger.set_slot(3, TIERED, 11),
            Transaction(
                sender=ledger.sender, nonce=4, to=ledger.fresh, value=1
            ),
            ledger.create_child(5),
            Transaction(
                sender=ledger.sender,
                nonce=6,
                to=ledger.delegator,
                gas_limit=200_000,
                authorization_list=[
                    AuthorizationTuple(
                        address=ledger.setter,
                        nonce=0,
                        signer=ledger.delegator,
                    ),
                    AuthorizationTuple(
                        address=Address(0),
                        nonce=1,
                        signer=ledger.predelegated,
                    ),
                ],
            ),
            Transaction(
                sender=ledger.sender,
                nonce=7,
                to=ledger.doomed,
                gas_limit=100_000,
            ),
            Transaction(
                sender=ledger.sender,
                nonce=8,
                to=request.system_contract_address,
                value=request.value,
                data=request.calldata,
                gas_limit=200_000,
            ),
        ],
        withdrawals=[
            Withdrawal(
                index=0, validator_index=0, address=ledger.payee, amount=1
            )
        ],
    )


def stalled_chain(
    ledger: Ledger, head: int
) -> Tuple[List[ReorgBlock], List[Step]]:
    """
    a1..a{head}, each made the head in turn; from a2 on safe and finalized
    stay at a1. a3 is the ledger block, and the tiered slot changes again
    ``TIERED_BELOW_HEAD`` blocks below the head and at the head.
    """
    blocks = [
        ReorgBlock(label="a1", parent="genesis"),
        ReorgBlock(label="a2", parent="a1"),
        ledger_block(ledger),
    ]
    touches = {head - TIERED_BELOW_HEAD: 12, head: 13}
    nonce = 9
    for height in range(4, head + 1):
        txs = []
        if height in touches:
            txs = [ledger.set_slot(nonce, TIERED, touches[height])]
            nonce += 1
        blocks.append(
            ReorgBlock(label=f"a{height}", parent=f"a{height - 1}", txs=txs)
        )
    steps: List[Step] = [
        NewPayloadStep(block="a1"),
        ForkchoiceUpdatedStep(head="a1"),
    ]
    for block in blocks[1:]:
        steps += [
            NewPayloadStep(block=block.label),
            ForkchoiceUpdatedStep(
                head=block.label, safe=FINALIZED, finalized=FINALIZED
            ),
        ]
    return blocks, steps


def sibling(ledger: Ledger, label: str, parent: str) -> ReorgBlock:
    """Spend the restored nonce and re-create the CREATE2 child."""
    return ReorgBlock(
        label=label,
        parent=parent,
        txs=[
            ledger.set_slot(0, OVERWRITTEN, 99),
            ledger.create_child(1),
        ],
    )


def state_at_fork_point(ledger: Ledger) -> Dict[Address, AccountExpectation]:
    """What every ledger account holds before a3."""
    return {
        ledger.sender: AccountExpectation(nonce=0),
        ledger.setter: AccountExpectation(
            storage={
                Hash(OVERWRITTEN): Hash(1),
                Hash(CLEARED): Hash(7),
                Hash(SET): Hash(0),
                Hash(TIERED): Hash(10),
            }
        ),
        ledger.factory: AccountExpectation(storage={Hash(0): Hash(0)}),
        ledger.child: AccountExpectation(nonce=0, code=b""),
        ledger.fresh: AccountExpectation(balance=0, nonce=0),
        ledger.delegator: AccountExpectation(code=b""),
        ledger.predelegated: AccountExpectation(
            nonce=1, code=Spec7702.delegation_designation(ledger.setter)
        ),
        ledger.doomed: AccountExpectation(balance=1000),
        ledger.beneficiary: AccountExpectation(balance=0),
        ledger.payee: AccountExpectation(balance=0),
    }


def state_after_sibling(ledger: Ledger) -> Dict[Address, AccountExpectation]:
    """The fork point's state with the sibling's two transactions applied."""
    state = state_at_fork_point(ledger)
    state[ledger.sender] = AccountExpectation(nonce=2)
    state[ledger.setter] = AccountExpectation(
        storage={
            Hash(OVERWRITTEN): Hash(99),
            Hash(CLEARED): Hash(7),
            Hash(SET): Hash(0),
            Hash(TIERED): Hash(10),
        }
    )
    state[ledger.factory] = AccountExpectation(
        storage={Hash(0): Hash(int.from_bytes(ledger.child, "big"))}
    )
    state[ledger.child] = AccountExpectation(
        nonce=1, code=bytes(Op.STOP), storage={Hash(0): Hash(0x42)}
    )
    return state


def completed_locally(head: str) -> ForkchoiceUpdatedStep:
    """
    Move the head to ``head`` with finality kept at a1: the update is
    applied, or answered SYNCING and then completed with no peer to sync
    from.
    """
    return ForkchoiceUpdatedStep(
        head=head,
        safe=FINALIZED,
        finalized=FINALIZED,
        expect=[
            Outcome(id="applied", status="VALID", latest_valid_hash=head),
            Outcome(id="syncing", status="SYNCING"),
        ],
        branches={"syncing": [AwaitHeadStep(latest=head)]},
    )


def client_builds_on(head: str) -> ForkchoiceUpdatedStep:
    """The client builds a block on ``head``, which then becomes the head."""
    return ForkchoiceUpdatedStep(
        head=head,
        safe=FINALIZED,
        finalized=FINALIZED,
        payload_attributes=build_attrs(0x8252),
        expect=applied(head, payload_id=True),
        branches={
            "applied": [
                GetPayloadStep(bind="built", parent=head),
                NewPayloadStep(
                    block="built",
                    expect=[
                        Outcome(
                            id="valid",
                            status="VALID",
                            latest_valid_hash="built",
                        )
                    ],
                ),
                ForkchoiceUpdatedStep(
                    head="built",
                    safe=FINALIZED,
                    finalized=FINALIZED,
                    expect=applied("built"),
                ),
            ]
        },
    )


@pytest.mark.valid_at("Osaka")
@pytest.mark.parametrize("depth", DEPTHS)
def test_reorg_to_sibling_within_retention(
    reorg_test: ReorgTestFiller, pre: Alloc, depth: int
) -> None:
    """
    Reorg ``depth`` blocks onto a sibling of a2 that forks at the finalized
    block a1, the deepest fork point EIP-8252 covers.

    The sibling's newPayload may wait (ACCEPTED, SYNCING); the
    forkchoiceUpdated to it is applied, or answered SYNCING and completed
    without a peer. The client then serves the sibling's state and builds on
    it.
    """
    ledger = new_ledger(pre)
    blocks, steps = stalled_chain(ledger, head=depth + 1)
    blocks.append(sibling(ledger, "s2", parent=FINALIZED))
    steps += [
        NewPayloadStep(
            block="s2",
            expect=[
                Outcome(id="valid", status="VALID", latest_valid_hash="s2"),
                Outcome(
                    id="accepted", status="ACCEPTED", latest_valid_hash="null"
                ),
                Outcome(id="syncing", status="SYNCING"),
            ],
        ),
        completed_locally("s2"),
        AssertCanonicalStep(blocks={2: "s2", 3: None}),
        AssertStateStep(accounts=state_after_sibling(ledger)),
        client_builds_on("s2"),
    ]
    reorg_test(pre=pre, blocks=blocks, steps=steps, min_reorg_depth=depth + 8)


@pytest.mark.valid_at("Osaka")
@pytest.mark.parametrize("depth", DEPTHS)
def test_rewind_within_retention(
    reorg_test: ReorgTestFiller, pre: Alloc, depth: int
) -> None:
    """
    Rewind the head ``depth`` blocks to a2, above the finalized block a1,
    then build a sibling of the ledger block on it.

    The rewind is applied, or answered SYNCING and completed without a peer.
    The client then serves a2's state, which differs from the head's in
    every ledger account, takes the sibling and builds on it.
    """
    ledger = new_ledger(pre)
    blocks, steps = stalled_chain(ledger, head=depth + 2)
    blocks.append(sibling(ledger, "r3", parent="a2"))
    steps += [
        completed_locally("a2"),
        AssertCanonicalStep(blocks={2: "a2", 3: None}),
        AssertStateStep(accounts=state_at_fork_point(ledger)),
        NewPayloadStep(block="r3"),
        ForkchoiceUpdatedStep(head="r3", safe=FINALIZED, finalized=FINALIZED),
        AssertCanonicalStep(blocks={3: "r3", 4: None}),
        AssertStateStep(accounts=state_after_sibling(ledger)),
        client_builds_on("r3"),
    ]
    reorg_test(pre=pre, blocks=blocks, steps=steps, min_reorg_depth=depth + 8)
