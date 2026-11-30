"""Exercise real prefix execution without changing payload execution."""

import pytest
from execution_testing import (
    Account,
    Alloc,
    Block,
    BlockchainTestFiller,
    Bytecode,
    Conditional,
    Frame,
    Hash,
    OmissionClaim,
    Op,
    Transaction,
    Withdrawal,
)

from .spec import ref_spec_8369

REFERENCE_SPEC_GIT_PATH = ref_spec_8369.git_path
REFERENCE_SPEC_VERSION = ref_spec_8369.version

pytestmark = [
    pytest.mark.valid_from("Bogota"),
    pytest.mark.blockchain_test_engine_only,
]


@pytest.mark.parametrize(
    ("operation", "satisfied"),
    [
        pytest.param(Op.POP(Op.SLOAD(0)), False, id="sender-slot-zero"),
        pytest.param(Op.POP(Op.SLOAD(3)), False, id="sender-slot-three"),
        pytest.param(Op.POP(Op.SLOAD(4)), True, id="sender-slot-four"),
        pytest.param(Op.POP(Op.BALANCE(0)), True, id="balance-opcode"),
        pytest.param(Op.POP(Op.SELFBALANCE), True, id="self-balance-opcode"),
        pytest.param(Op.POP(Op.TIMESTAMP), True, id="timestamp-opcode"),
        pytest.param(Op.POP(Op.SLOTNUM), True, id="slot-opcode"),
        pytest.param(Op.POP(Op.GAS), True, id="gas-without-call"),
        pytest.param(Op.POP(Op.ORIGIN), False, id="origin-is-allowed"),
    ],
)
def test_omitted_prefix_trace_and_isolation(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    operation: Bytecode,
    satisfied: bool,
) -> None:
    """Apply prefix trace rules and discard nonce, fees and body effects."""
    balance = 10**18
    sender = pre.deploy_contract(
        code=operation + Op.APPROVE(0, 0, 3),
        balance=balance,
        storage={0: 7, 3: 9, 4: 11},
    )
    body = pre.deploy_contract(code=Op.SSTORE(0, 99), storage={0: 23})
    omitted = Transaction(
        sender=sender,
        nonce=1,
        frames=[
            Frame(mode=1, flags=3, gas_limit=50_000, state_gas_limit=0),
            Frame(mode=2, target=body),
        ],
    )
    blockchain_test(
        pre=pre,
        post={
            sender: Account(
                nonce=1, balance=balance, storage={0: 7, 3: 9, 4: 11}
            ),
            body: Account(storage={0: 23}),
        },
        blocks=[
            Block(
                txs=[],
                inclusion_lists=[[omitted]] + [[] for _ in range(15)],
                expected_inclusion_list_satisfied=satisfied,
            )
        ],
    )


@pytest.mark.parametrize("funding", ["transaction", "withdrawal"])
def test_end_index_excludes_withdrawals(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    funding: str,
) -> None:
    """Use balances after body transactions but before withdrawal credits."""
    sender = pre.fund_eoa(amount=1)
    omitted = Transaction(
        sender=sender,
        frames=[Frame(mode=1, flags=3, gas_limit=50_000)],
    )
    transfer = Transaction(sender=pre.fund_eoa(), to=sender, value=10**9)
    withdrawal = Withdrawal(
        index=0, validator_index=0, address=sender, amount=1
    )
    blockchain_test(
        pre=pre,
        post={sender: Account(nonce=0, balance=1 + 10**9)},
        blocks=[
            Block(
                txs=[transfer] if funding == "transaction" else [],
                withdrawals=[withdrawal] if funding == "withdrawal" else [],
                inclusion_lists=[[omitted]] + [[] for _ in range(15)],
                expected_inclusion_list_satisfied=funding == "withdrawal",
            )
        ],
    )


@pytest.mark.parametrize("forbidden", [False, True])
@pytest.mark.parametrize("child_reverts", [False, True])
def test_child_trace_survives_revert(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    forbidden: bool,
    child_reverts: bool,
) -> None:
    """A parent cannot hide a forbidden dependency by swallowing failure."""
    child = pre.deploy_contract(
        code=(Op.POP(Op.TIMESTAMP) if forbidden else Op.POP(1))
        + (Op.REVERT(0, 0) if child_reverts else Op.STOP)
    )
    sender = pre.deploy_contract(
        code=Op.POP(Op.STATICCALL(gas=20_000, address=child))
        + Op.APPROVE(0, 0, 3),
        balance=10**18,
    )
    omitted = Transaction(
        sender=sender,
        nonce=1,
        frames=[Frame(mode=1, flags=3, gas_limit=50_000, state_gas_limit=0)],
    )
    blockchain_test(
        pre=pre,
        post={sender: Account(nonce=1, balance=10**18)},
        blocks=[
            Block(
                txs=[],
                inclusion_lists=[[omitted]] + [[] for _ in range(15)],
                expected_inclusion_list_satisfied=forbidden,
            )
        ],
    )


@pytest.mark.parametrize(
    ("claims", "satisfied"),
    [
        pytest.param([], True, id="missing-defaults-to-end"),
        pytest.param([0], False, id="before-first-transaction"),
        pytest.param([1], True, id="after-first-transaction"),
        pytest.param([2**64 - 1], True, id="index-clamped-to-end"),
        pytest.param([0, 0], True, id="identical-duplicate-ignored"),
        pytest.param([0, 1], True, id="conflicting-duplicate-ignored"),
    ],
)
def test_claim_selects_transaction_boundary(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    claims: list[int],
    satisfied: bool,
) -> None:
    """Use the claimed state; duplicate hashes never select an early state."""
    sender = pre.deploy_contract(
        code=Conditional(
            condition=Op.CALLDATASIZE,
            if_true=Op.SSTORE(0, 1),
            if_false=Conditional(
                condition=Op.SLOAD(0),
                if_true=Op.REVERT(0, 0),
                if_false=Op.APPROVE(0, 0, 3),
            ),
        ),
        balance=10**18,
    )
    omitted = Transaction(
        sender=sender,
        nonce=1,
        frames=[Frame(mode=1, flags=3, gas_limit=50_000, state_gas_limit=0)],
    ).with_signature_and_sender()
    mutate = Transaction(sender=pre.fund_eoa(), to=sender, data=b"\x01")
    claim_list = [
        OmissionClaim(transaction_hash=omitted.hash, evaluation_index=index)
        for index in claims
    ]
    # An unrelated claim must not alter the omitted transaction's default.
    claim_list.append(
        OmissionClaim(transaction_hash=Hash(123), evaluation_index=0)
    )
    blockchain_test(
        pre=pre,
        post={sender: Account(nonce=1, balance=10**18, storage={0: 1})},
        blocks=[
            Block(
                txs=[mutate],
                inclusion_lists=[[omitted]] + [[] for _ in range(15)],
                omission_claims=claim_list,
                expected_inclusion_list_satisfied=satisfied,
            )
        ],
    )


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("included", [False, True])
def test_self_verify_requires_joint_approval(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    split: bool,
    included: bool,
) -> None:
    """Allow split approval in payloads, but excuse its omission from ILs."""
    code = (
        Conditional(
            condition=Op.EQ(Op.CALLER, Op.ADDRESS),
            if_true=Op.APPROVE(0, 0, 2),
            if_false=Op.POP(Op.STATICCALL(gas=10_000, address=Op.ADDRESS))
            + Op.APPROVE(0, 0, 1),
        )
        if split
        else Op.APPROVE(0, 0, 3)
    )
    sender = pre.deploy_contract(code=code, balance=10**18)
    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[
            Frame(mode=1, flags=3, gas_limit=50_000, state_gas_limit=0),
        ],
    )
    blockchain_test(
        pre=pre,
        post={sender: Account(nonce=2 if included else 1)},
        blocks=[
            Block(
                txs=[tx] if included else [],
                inclusion_lists=[[tx]] + [[] for _ in range(15)],
                expected_inclusion_list_satisfied=included or split,
            )
        ],
    )


@pytest.mark.parametrize("opcode", [Op.EXTCODESIZE, Op.EXTCODECOPY])
@pytest.mark.parametrize("can_read", [False, True])
def test_out_of_gas_code_read_does_not_consume_code_budget(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    opcode: Op,
    can_read: bool,
) -> None:
    """Count code only after the child can pay for reading it."""
    target = pre.deploy_contract(code=Op.STOP + bytes(32))
    read = (
        opcode(target) if opcode == Op.EXTCODESIZE else opcode(target, 0, 0, 1)
    )
    child = pre.deploy_contract(code=read + Op.STOP)
    # Sender and child account for the remaining two allowed bodies.
    bodies = [
        pre.deploy_contract(code=Op.PUSH1(i) + Op.STOP) for i in range(14)
    ]
    code = sum((Op.POP(Op.EXTCODESIZE(body)) for body in bodies), Bytecode())
    sender = pre.deploy_contract(
        code=code
        + Op.POP(Op.STATICCALL(gas=5_000 if can_read else 100, address=child))
        + Op.APPROVE(0, 0, 3),
        balance=10**18,
    )
    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[
            Frame(mode=1, flags=3, gas_limit=200_000, state_gas_limit=0),
        ],
    )
    blockchain_test(
        pre=pre,
        post={sender: Account(nonce=1, balance=10**18)},
        blocks=[
            Block(
                txs=[],
                inclusion_lists=[[tx]] + [[] for _ in range(15)],
                expected_inclusion_list_satisfied=can_read,
            )
        ],
    )
