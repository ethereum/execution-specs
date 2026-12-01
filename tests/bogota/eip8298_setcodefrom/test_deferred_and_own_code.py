"""
STEEL tests for EIPs#12716 (EIP-8298 end-of-tx/frame deferral and own-code
restrictions (EIPs#12716)).

Covers:
1. End-of-tx deferral blocking mid-call and sibling-call codehash spoofing
2. Regular-code DELEGATECALL / CALLCODE hijack halt + BAL source exclusion,
   contrasted with DELEGATECALL to identical bytecode (own-code hash equality)
3. Nested revert discarding pending code hash (inner and outer reverts)
4. Repeated-adoption gas (compared against pending hash) and adopt-then-restore
   BAL net-zero code-change omission
5. EIP-7702 delegate own-code check (direct delegate and same-code delegatecall
   succeed; module DELEGATECALL / CALLCODE halt without accessing source)
6. EIP-8141 frame-end commit (Frame 1 adoption visible in Frame 2, non-atomic
   Frame 2 revert keeps Frame 1, atomic batch Frame 2 revert unrolls Frame 1)
7. Initcode own-code check and non-empty return halt (direct initcode
   with empty return adopts cleanly; non-empty return halts creation;
   initcode DELEGATECALL / CALLCODE helper halts before source access)
"""

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    AuthorizationTuple,
    BalAccountExpectation,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    Bytecode,
    CodeGasMeasure,
    Conditional,
    Fork,
    Frame,
    Initcode,
    Op,
    StateTestFiller,
    Transaction,
    compute_create_address,
)

from ...prague.eip7702_set_code_tx.spec import Spec as Spec7702
from ..eip8141_frame_transactions.spec import Spec as Spec8141
from .helpers import (
    MARKER_A,
    MARKER_SLOT,
    RESULT_SLOT,
    SENTINEL,
    SSTORE_MARKER_A,
    SSTORE_MARKER_B,
    adoption,
    word,
)
from .spec import ref_spec_8298

REFERENCE_SPEC_GIT_PATH = ref_spec_8298.git_path
REFERENCE_SPEC_VERSION = ref_spec_8298.version

pytestmark = pytest.mark.valid_from("EIP8298")

APPROVE_ALL = Op.APPROVE(0, 0, Spec8141.APPROVE_EXECUTION_AND_PAYMENT)


def test_mid_call_and_sibling_codehash_spoof_blocked(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Verify end-of-transaction deferral blocks mid-call, re-entrant, and
    sibling-call codehash spoofing, and takes effect in the next transaction.
    """
    pair_template = pre.deploy_contract(SSTORE_MARKER_A)

    router = pre.deploy_contract(
        Op.SSTORE(0, Op.EXTCODEHASH(Op.CALLER))
        + Op.SSTORE(1, Op.EXTCODESIZE(Op.CALLER))
        + Op.MSTORE(0, 1)
        + Op.POP(Op.CALL(address=Op.CALLER, args_size=32))
        + Op.SSTORE(2, Op.EXTCODEHASH(Op.CALLER))
        + Op.STOP
    )

    attacker_code = Conditional(
        condition=Op.EQ(Op.CALLDATALOAD(0), 1),
        if_true=Op.SSTORE(5, 0xAA) + Op.STOP,
        if_false=Conditional(
            condition=Op.EQ(Op.CALLDATALOAD(0), 2),
            if_true=Op.SSTORE(6, 0xBB) + Op.STOP,
            if_false=(
                Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(pair_template))
                + Op.SSTORE(1, Op.EXTCODEHASH(Op.ADDRESS))
                + Op.POP(Op.CALL(address=router))
                + Op.STOP
            ),
        ),
    )
    attacker = pre.deploy_contract(attacker_code)

    # In tx1, even after attacker's call returns to driver, EXTCODEHASH and
    # a sibling CALL still see attacker_code; tx2 runs SSTORE_MARKER_A.
    driver = pre.deploy_contract(
        Op.POP(Op.CALL(address=attacker))
        + Op.SSTORE(0, Op.EXTCODEHASH(attacker))
        + Op.MSTORE(0, 2)
        + Op.POP(Op.CALL(address=attacker, args_size=32))
        + Op.STOP
    )
    sender = pre.fund_eoa()
    tx1 = Transaction(sender=sender, to=driver, nonce=0, gas_limit=2_000_000)
    tx2 = Transaction(sender=sender, to=attacker, nonce=1, gas_limit=1_000_000)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx1, tx2],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        attacker: BalAccountExpectation(
                            code_changes=adoption(1, SSTORE_MARKER_A),
                        ),
                    }
                ),
            )
        ],
        post={
            attacker: Account(
                code=SSTORE_MARKER_A,
                storage={
                    RESULT_SLOT: 1,
                    1: attacker_code.keccak256(),
                    5: 0xAA,
                    6: 0xBB,
                    MARKER_SLOT: MARKER_A,
                },
            ),
            router: Account(
                storage={
                    0: attacker_code.keccak256(),
                    1: len(attacker_code),
                    2: attacker_code.keccak256(),
                }
            ),
            driver: Account(storage={0: attacker_code.keccak256()}),
        },
    )


@pytest.mark.parametrize(
    "call_opcode",
    [
        pytest.param(Op.DELEGATECALL, id="DELEGATECALL"),
        pytest.param(Op.CALLCODE, id="CALLCODE"),
    ],
)
def test_regular_code_delegatecall_hijack_halts(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    call_opcode: Op,
) -> None:
    """
    Verify a contract holding regular deployed code halts if a module or
    library invoked via DELEGATECALL or CALLCODE executes SETCODEFROM, and
    that the source is never accessed or added to the BAL.
    """
    evil_template = pre.deploy_contract(SSTORE_MARKER_A)
    evil_module = pre.deploy_contract(
        Op.POP(Op.SETCODEFROM(evil_template)) + Op.STOP
    )
    safe_code = (
        Op.SSTORE(0, call_opcode(address=evil_module, gas=100_000)) + Op.STOP
    )
    safe_proxy = pre.deploy_contract(safe_code, storage={0: SENTINEL})
    sender = pre.fund_eoa()
    tx = Transaction(sender=sender, to=safe_proxy, gas_limit=300_000)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        safe_proxy: BalAccountExpectation(code_changes=[]),
                        evil_template: None,
                    }
                ),
            )
        ],
        post={
            safe_proxy: Account(code=safe_code, storage={0: 0}),
        },
    )


def test_delegatecall_same_code_allowed(
    state_test: StateTestFiller,
    pre: Alloc,
) -> None:
    """
    Verify EIPs#12716 compares code hashes rather than call opcodes: a
    contract executing DELEGATECALL into a sibling holding identical bytecode
    is allowed to record a pending adoption, which commits when its outermost
    frame exits.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    shared_code = Conditional(
        condition=Op.EQ(Op.CALLDATALOAD(0), 1),
        if_true=Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(template)) + Op.STOP,
        if_false=(
            Op.MSTORE(0, 1)
            + Op.SSTORE(
                1,
                Op.DELEGATECALL(address=Op.CALLDATALOAD(0), args_size=32),
            )
            + Op.SSTORE(2, Op.EXTCODEHASH(Op.ADDRESS))
            + Op.STOP
        ),
    )
    contract_a = pre.deploy_contract(shared_code)
    sibling_b = pre.deploy_contract(shared_code)
    sender = pre.fund_eoa()
    tx = Transaction(
        sender=sender,
        to=contract_a,
        data=word(sibling_b),
    )

    state_test(
        pre=pre,
        post={
            contract_a: Account(
                code=SSTORE_MARKER_A,
                storage={
                    RESULT_SLOT: 1,
                    1: 1,
                    2: shared_code.keccak256(),
                },
            ),
            sibling_b: Account(code=shared_code, storage={}),
        },
        tx=tx,
    )


@pytest.mark.parametrize(
    "revert_outer",
    [
        pytest.param(False, id="inner-reverts-outer-pending-kept"),
        pytest.param(True, id="outer-reverts-inner-pending-discarded"),
    ],
)
def test_nested_revert_pending_hash(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    revert_outer: bool,
) -> None:
    """
    Verify pending code hashes follow EVM revert journaling:
    - When inner re-entrant call records C and reverts, outer pending B is
      restored (and a follow-up SETCODEFROM(B) pays warm unchanged gas, not
      ACCOUNT_WRITE) and B commits on outer exit.
    - When inner re-entrant call records C and succeeds (not yet written),
      then outer frame reverts, pending C is discarded and BAL has no change.
    """
    template_b = pre.deploy_contract(SSTORE_MARKER_A)
    template_c = pre.deploy_contract(SSTORE_MARKER_B)

    if not revert_outer:
        code = Conditional(
            condition=Op.EQ(Op.CALLDATALOAD(0), 1),
            if_true=Op.MSTORE(0, Op.SETCODEFROM(template_c))
            + Op.REVERT(0, 32),
            if_false=(
                Op.SSTORE(0, Op.SETCODEFROM(template_b))
                + Op.MSTORE(0, 1)
                + Op.SSTORE(1, Op.CALL(address=Op.ADDRESS, args_size=32))
                + CodeGasMeasure(
                    code=Op.SETCODEFROM(template_b),
                    extra_stack_items=1,
                    sstore_key=2,
                )
                + Op.STOP
            ),
        )
        adopter = pre.deploy_contract(code)
        sender = pre.fund_eoa()
        tx = Transaction(sender=sender, to=adopter, gas_limit=2_000_000)

        expected_warm_unchanged = Op.SETCODEFROM(
            template_b,
            address_warm=True,
            source_valid=True,
            code_changed=False,
        ).gas_cost(fork)
        blockchain_test(
            pre=pre,
            blocks=[
                Block(
                    txs=[tx],
                    expected_block_access_list=BlockAccessListExpectation(
                        account_expectations={
                            adopter: BalAccountExpectation(
                                code_changes=adoption(1, SSTORE_MARKER_A),
                            )
                        }
                    ),
                )
            ],
            post={
                adopter: Account(
                    code=SSTORE_MARKER_A,
                    storage={0: 1, 1: 0, 2: expected_warm_unchanged},
                )
            },
        )
    else:
        code = Conditional(
            condition=Op.EQ(Op.CALLDATALOAD(0), 1),
            if_true=Op.POP(Op.SETCODEFROM(template_c)) + Op.STOP,
            if_false=(
                Op.MSTORE(0, 1)
                + Op.POP(
                    Op.CALL(
                        address=Op.ADDRESS,
                        args_size=32,
                        ret_offset=64,
                        ret_size=32,
                    )
                )
                + Op.SSTORE(6, Op.MLOAD(64))
                + Op.REVERT(0, 0)
            ),
        )
        adopter = pre.deploy_contract(code)
        driver = pre.deploy_contract(
            Op.SSTORE(0, Op.CALL(address=adopter)) + Op.STOP,
            storage={0: SENTINEL},
        )
        sender = pre.fund_eoa()
        tx = Transaction(sender=sender, to=driver, gas_limit=500_000)

        blockchain_test(
            pre=pre,
            blocks=[
                Block(
                    txs=[tx],
                    expected_block_access_list=BlockAccessListExpectation(
                        account_expectations={
                            adopter: BalAccountExpectation(code_changes=[]),
                        }
                    ),
                )
            ],
            post={
                adopter: Account(code=code, storage={}),
                driver: Account(storage={0: 0}),
            },
        )


def test_repeated_adoption_gas_and_self_restore_bal(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Verify:
    1. First SETCODEFROM(B) charges cold write (12,200).
    2. Second SETCODEFROM(B) in the same frame compares against pending H_B
       and charges warm unchanged (300, no ACCOUNT_WRITE).
    3. Third SETCODEFROM(self) compares H_self against pending H_B, charges
       warm write (9,300), replaces pending with H_self, and on frame exit
       writes nothing -> BAL records NO code change.
    """
    template_b = pre.deploy_contract(SSTORE_MARKER_A)
    code = (
        CodeGasMeasure(
            code=Op.SETCODEFROM(template_b),
            extra_stack_items=1,
            sstore_key=0,
        )
        + CodeGasMeasure(
            code=Op.SETCODEFROM(template_b),
            extra_stack_items=1,
            sstore_key=1,
        )
        + CodeGasMeasure(
            code=Op.SETCODEFROM(Op.ADDRESS),
            extra_stack_items=1,
            sstore_key=2,
        )
        + Op.STOP
    )
    adopter = pre.deploy_contract(code)
    sender = pre.fund_eoa()
    tx = Transaction(sender=sender, to=adopter, gas_limit=2_000_000)

    expected_cold_write = Op.SETCODEFROM(
        template_b,
        address_warm=False,
        source_valid=True,
        code_changed=True,
    ).gas_cost(fork)
    expected_warm_unchanged = Op.SETCODEFROM(
        template_b,
        address_warm=True,
        source_valid=True,
        code_changed=False,
    ).gas_cost(fork)
    expected_warm_restore = Op.ADDRESS.gas_cost(fork) + Op.SETCODEFROM(
        address_warm=True,
        source_valid=True,
        code_changed=True,
    ).gas_cost(fork)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        adopter: BalAccountExpectation(code_changes=[]),
                    }
                ),
            )
        ],
        post={
            adopter: Account(
                code=code,
                storage={
                    0: expected_cold_write,
                    1: expected_warm_unchanged,
                    2: expected_warm_restore,
                },
            )
        },
    )


@pytest.mark.parametrize(
    "mode",
    [
        pytest.param("direct_delegate", id="direct-delegate-succeeds"),
        pytest.param(
            "same_code_delegatecall", id="same-code-delegatecall-succeeds"
        ),
        pytest.param("module_delegatecall", id="module-delegatecall-halts"),
        pytest.param("module_callcode", id="module-callcode-halts"),
    ],
)
def test_eip7702_delegate_own_code_check(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    mode: str,
) -> None:
    """
    Verify EIP-7702 delegate own-code check:
    - Direct execution of the delegate's own code succeeds, remains delegated
      until the end of the transaction, and runs adopted code in tx2.
    - DELEGATECALL from the delegate to a contract holding identical code
      succeeds (code-hash equality).
    - DELEGATECALL or CALLCODE from the delegate to a different module halts
      exceptionally before reading source (source omitted from BAL).
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    eoa = pre.fund_eoa(amount=0)

    if mode == "direct_delegate":
        delegator = pre.deploy_contract(
            Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(template))
            + Op.SSTORE(2, Op.EXTCODESIZE(Op.ADDRESS))
            + Op.STOP
        )
        succeeds = True
    elif mode == "same_code_delegatecall":
        # Two distinct addresses with byte-identical code: first entry
        # (CALLDATASIZE == 32) DELEGATECALLs twin (from calldata) with empty
        # calldata, which adopts for the delegated EOA.
        code = Conditional(
            condition=Op.ISZERO(Op.CALLDATASIZE),
            if_true=Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(template)) + Op.STOP,
            if_false=(
                Op.SSTORE(1, Op.DELEGATECALL(address=Op.CALLDATALOAD(0)))
                + Op.STOP
            ),
        )
        twin = pre.deploy_contract(code)
        delegator = pre.deploy_contract(code)
        succeeds = True
    else:
        call_op = (
            Op.DELEGATECALL if mode == "module_delegatecall" else Op.CALLCODE
        )
        module = pre.deploy_contract(
            Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(template)) + Op.STOP
        )
        delegator = pre.deploy_contract(
            Op.SSTORE(1, Op.ISZERO(call_op(gas=100_000, address=module)))
            + Op.STOP,
        )
        succeeds = False

    if mode == "same_code_delegatecall":
        call_eoa = Op.MSTORE(0, twin) + Op.POP(
            Op.CALL(address=eoa, args_size=32)
        )
    else:
        call_eoa = Op.POP(Op.CALL(address=eoa))
    driver = pre.deploy_contract(
        call_eoa + Op.SSTORE(0, Op.EXTCODESIZE(eoa)) + Op.STOP
    )
    sender = pre.fund_eoa()
    tx1 = Transaction(
        sender=sender,
        to=driver,
        nonce=0,
        gas_limit=2_000_000,
        authorization_list=[
            AuthorizationTuple(address=delegator, nonce=0, signer=eoa)
        ],
    )
    designator = Spec7702.delegation_designation(delegator)

    if succeeds:
        tx2 = Transaction(sender=sender, to=eoa, nonce=1, gas_limit=1_000_000)
        eoa_storage: dict[int, int] = {
            RESULT_SLOT: 1,
            MARKER_SLOT: MARKER_A,
        }
        if mode == "direct_delegate":
            eoa_storage[2] = 23
        else:
            eoa_storage[1] = 1
        blockchain_test(
            pre=pre,
            blocks=[
                Block(
                    txs=[tx1, tx2],
                    expected_block_access_list=BlockAccessListExpectation(
                        account_expectations={
                            eoa: BalAccountExpectation(
                                code_changes=adoption(1, SSTORE_MARKER_A),
                            ),
                            template: BalAccountExpectation.empty(),
                        }
                    ),
                )
            ],
            post={
                eoa: Account(code=SSTORE_MARKER_A, storage=eoa_storage),
                driver: Account(storage={0: 23}),
            },
        )
    else:
        blockchain_test(
            pre=pre,
            blocks=[
                Block(
                    txs=[tx1],
                    expected_block_access_list=BlockAccessListExpectation(
                        account_expectations={
                            template: None,
                        }
                    ),
                )
            ],
            post={
                eoa: Account(code=designator, storage={1: 1}),
                driver: Account(storage={0: 23}),
            },
        )


@pytest.mark.parametrize(
    "case",
    [
        pytest.param("frame2_runs_adopted", id="frame2-runs-adopted-code"),
        pytest.param(
            "frame2_reverts_non_atomic",
            id="frame2-revert-non-atomic-keeps-frame1",
        ),
        pytest.param(
            "frame2_reverts_atomic_batch",
            id="frame2-revert-atomic-batch-unrolls-frame1",
        ),
    ],
)
def test_eip8141_frame_end_commit_and_atomic_batch_rollback(
    state_test: StateTestFiller,
    pre: Alloc,
    case: str,
) -> None:
    """
    Verify EIP-8141 frame-end deferral and atomic batch rollback semantics:
    - Frame 1 (SENDER) adopts v2 and exits -> v2 is committed at frame end.
    - Frame 2 (SENDER) immediately runs v2 in the same transaction.
    - Non-atomic Frame 2 revert discards Frame 2's pending v3 while keeping
      Frame 1's committed v2.
    - Atomic batch Frame 2 revert unrolls Frame 1's committed v2 back to
      the original sender code.
    """
    v3_code = SSTORE_MARKER_B
    v3 = pre.deploy_contract(v3_code)
    if case == "frame2_runs_adopted":
        v2_code = SSTORE_MARKER_A
    else:
        v2_code = Op.POP(Op.SETCODEFROM(v3)) + Op.REVERT(0, 0)
    v2 = pre.deploy_contract(v2_code)

    sender_code = Conditional(
        condition=Op.ISZERO(Op.TXPARAM(Spec8141.TXPARAM_CURRENT_FRAME_INDEX)),
        if_true=APPROVE_ALL,
        if_false=Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(v2)) + Op.STOP,
    )
    sender = pre.deploy_contract(sender_code, balance=10**18)

    frame1_flags = (
        Spec8141.ATOMIC_BATCH_FLAG
        if case == "frame2_reverts_atomic_batch"
        else Spec8141.APPROVE_NONE
    )
    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[
            Frame.verify(),
            Frame.sender(flags=frame1_flags),
            Frame.sender(),
        ],
    )

    if case == "frame2_runs_adopted":
        expected = Account(
            code=v2_code, storage={RESULT_SLOT: 1, MARKER_SLOT: MARKER_A}
        )
    elif case == "frame2_reverts_non_atomic":
        expected = Account(code=v2_code, storage={RESULT_SLOT: 1})
    else:
        expected = Account(code=sender_code, storage={})

    state_test(pre=pre, post={sender: expected}, tx=tx)


@pytest.mark.parametrize(
    "mode",
    [
        pytest.param(
            "direct_initcode_empty_return",
            id="direct-initcode-empty-return-succeeds",
        ),
        pytest.param(
            "direct_initcode_ef_return",
            id="direct-initcode-0xEF-return-halts",
        ),
        pytest.param(
            "direct_initcode_valid_return",
            id="direct-initcode-valid-return-halts",
        ),
        pytest.param(
            "direct_initcode_oversized_return",
            id="direct-initcode-oversized-return-halts",
        ),
        pytest.param(
            "initcode_delegatecall", id="initcode-delegatecall-helper-halts"
        ),
        pytest.param("initcode_callcode", id="initcode-callcode-helper-halts"),
    ],
)
@pytest.mark.with_all_create_opcodes
def test_initcode_own_code_check_and_return_conflict(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    create_opcode: Op,
    mode: str,
) -> None:
    """
    Verify initcode own-code and non-empty return rules:
    - Direct initcode calling SETCODEFROM with empty return succeeds and
      keeps EXTCODEHASH empty during initcode.
    - Direct initcode calling SETCODEFROM and returning non-empty bytes
      (0xEF00, valid runtime bytes, or > MAX_CODE_SIZE) fails creation with
      an exceptional halt, discarding state changes and returning 0.
    - Initcode invoking a helper via DELEGATECALL or CALLCODE halts
      exceptionally before reading source (source omitted from BAL), so the
      constructor deploys its returned runtime bytecode normally.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    helper = pre.deploy_contract(
        Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(template)) + Op.STOP
    )
    adopt_prefix = Op.SSTORE(
        RESULT_SLOT, Op.SETCODEFROM(template)
    ) + Op.SSTORE(1, Op.EXTCODEHASH(Op.ADDRESS))
    if mode == "direct_initcode_empty_return":
        initcode: Bytecode = adopt_prefix + Op.RETURN(0, 0)
    elif mode == "direct_initcode_ef_return":
        initcode = (
            adopt_prefix
            + Op.MSTORE8(0, 0xEF)
            + Op.MSTORE8(1, 0x00)
            + Op.RETURN(0, 2)
        )
    elif mode == "direct_initcode_valid_return":
        initcode = Initcode(
            initcode_prefix=adopt_prefix, deploy_code=SSTORE_MARKER_B
        )
    elif mode == "direct_initcode_oversized_return":
        initcode = adopt_prefix + Op.RETURN(0, fork.max_code_size() + 1)
    else:
        call_op = (
            Op.DELEGATECALL if mode == "initcode_delegatecall" else Op.CALLCODE
        )
        initcode = Initcode(
            initcode_prefix=(
                Op.SSTORE(2, call_op(gas=100_000, address=helper))
                + Op.SSTORE(1, Op.EXTCODEHASH(Op.ADDRESS))
            ),
            deploy_code=SSTORE_MARKER_B,
        )

    factory = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.SSTORE(0, create_opcode(offset=0, size=Op.CALLDATASIZE))
        + Op.SSTORE(1, Op.RETURNDATASIZE)
        + Op.STOP,
        storage={0: SENTINEL, 1: SENTINEL},
    )
    created = compute_create_address(
        address=factory,
        nonce=1,
        salt=0,
        initcode=initcode,
        opcode=create_opcode,
    )
    sender = pre.fund_eoa()
    tx = Transaction(sender=sender, to=factory, data=initcode)

    if mode == "direct_initcode_empty_return":
        bal: dict[Address, BalAccountExpectation | None] = {
            template: BalAccountExpectation.empty(),
            created: BalAccountExpectation(
                code_changes=adoption(1, SSTORE_MARKER_A),
            ),
        }
        factory_storage = {0: created, 1: 0}
        created_post: Account | None = Account(
            code=SSTORE_MARKER_A,
            storage={RESULT_SLOT: 1, 1: Bytecode().keccak256()},
        )
    elif mode.startswith("direct_initcode_"):
        # Exceptional halt on non-empty return discards creation state while
        # keeping template accessed in the BAL (SETCODEFROM already ran).
        bal = {template: BalAccountExpectation.empty()}
        factory_storage = {0: 0, 1: 0}
        created_post = Account.NONEXISTENT
    else:
        bal = {template: None}
        factory_storage = {0: created, 1: 0}
        created_post = Account(
            code=SSTORE_MARKER_B,
            storage={1: Bytecode().keccak256(), 2: 0},
        )

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations=bal
                ),
            )
        ],
        post={
            factory: Account(storage=factory_storage),
            created: created_post,
        },
    )


@pytest.mark.parametrize(
    "frame2_restores_original",
    [
        pytest.param(False, id="frame2-adopts-new-code-single-bal"),
        pytest.param(True, id="frame2-restores-original-empty-bal"),
    ],
)
def test_eip8141_frame2_adoption_and_bal(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    frame2_restores_original: bool,
) -> None:
    """
    Verify frame-end commitment and BAL net effect when Frame 2 executes
    freshly adopted code and adopts again:
    - Frame 1 adopts P; Frame 2 runs P (passing the own-code check against
      the freshly written hash) and adopts Q -> single BAL adoption(1, Q).
    - If Q has the same code hash as the original sender code -> empty BAL.
    """
    q_code = SSTORE_MARKER_B
    q = pre.deploy_contract(q_code)
    sender_placeholder_target = pre.deploy_contract(Op.STOP)

    # p_code adopts calldata target (either q or original_twin)
    p_code = Op.SSTORE(1, Op.SETCODEFROM(Op.CALLDATALOAD(0))) + Op.STOP
    p = pre.deploy_contract(p_code)

    sender_code = Conditional(
        condition=Op.ISZERO(Op.TXPARAM(Spec8141.TXPARAM_CURRENT_FRAME_INDEX)),
        if_true=APPROVE_ALL,
        if_false=Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(p)) + Op.STOP,
    )
    original_twin = pre.deploy_contract(sender_code)
    sender = pre.deploy_contract(sender_code, balance=10**18)

    frame2_target = original_twin if frame2_restores_original else q
    final_code = sender_code if frame2_restores_original else q_code
    expected_code_changes = (
        [] if frame2_restores_original else adoption(1, q_code)
    )
    _ = sender_placeholder_target

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[
            Frame.verify(),
            Frame.sender(),
            Frame.sender(data=word(frame2_target)),
        ],
    )

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        sender: BalAccountExpectation(
                            code_changes=expected_code_changes,
                        ),
                    }
                ),
            )
        ],
        post={
            sender: Account(
                code=final_code,
                storage={RESULT_SLOT: 1, 1: 1},
            )
        },
    )


@pytest.mark.parametrize("created_same_tx", [True, False])
def test_pending_code_hash_with_selfdestruct_same_tx(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    created_same_tx: bool,
) -> None:
    """
    Verify EIP-6780 ordering when an account records a pending SETCODEFROM
    code hash and executes SELFDESTRUCT in the same transaction:
    - Created in same tx: deleted under EIP-6780 (or keeps adopted code under
      EIP-4758, which only sweeps balance).
    - Pre-existing account: sweeps balance, keeps account, commits adoption.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    adopter_code = Op.SSTORE(
        RESULT_SLOT, Op.SETCODEFROM(template)
    ) + Op.SELFDESTRUCT(Op.ORIGIN)
    sender = pre.fund_eoa()
    if created_same_tx:
        initcode = Initcode(deploy_code=adopter_code)
        factory = pre.deploy_contract(
            Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
            + Op.MSTORE(0, Op.CREATE(0, 0, Op.CALLDATASIZE))
            + Op.POP(Op.CALL(address=Op.MLOAD(0)))
            + Op.STOP
        )
        adopter = compute_create_address(address=factory, nonce=1)
        tx = Transaction(sender=sender, to=factory, data=initcode)
        if fork.is_eip_enabled(4758):
            post: dict[Address, Account | None] = {
                adopter: Account(
                    code=SSTORE_MARKER_A,
                    nonce=1,
                    storage={RESULT_SLOT: 1},
                )
            }
            bal_expect = BalAccountExpectation(
                code_changes=adoption(1, SSTORE_MARKER_A),
            )
        else:
            post = {adopter: Account.NONEXISTENT}
            bal_expect = BalAccountExpectation(
                nonce_changes=[],
                code_changes=[],
                storage_changes=[],
                storage_reads=[RESULT_SLOT],
                balance_changes=[],
            )
    else:
        adopter = pre.deploy_contract(adopter_code, balance=5)
        tx = Transaction(sender=sender, to=adopter)
        post = {
            adopter: Account(
                code=SSTORE_MARKER_A,
                balance=0,
                storage={RESULT_SLOT: 1},
            )
        }
        bal_expect = BalAccountExpectation(
            code_changes=adoption(1, SSTORE_MARKER_A),
        )

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={adopter: bal_expect}
                ),
            )
        ],
        post=post,
    )


def test_regular_code_delegatecall_via_7702_delegated_to_self(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Verify regular code R executing DELEGATECALL into an account D that is
    EIP-7702 delegated to R satisfies the own-code hash check and succeeds.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    r_code = Conditional(
        condition=Op.ISZERO(Op.CALLDATASIZE),
        if_true=Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(template)) + Op.STOP,
        if_false=(
            Op.SSTORE(1, Op.DELEGATECALL(address=Op.CALLDATALOAD(0))) + Op.STOP
        ),
    )
    r_contract = pre.deploy_contract(r_code)
    delegated_to_r = pre.fund_eoa(delegation=r_contract)

    tx = Transaction(
        sender=pre.fund_eoa(),
        to=r_contract,
        data=word(delegated_to_r),
    )
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        r_contract: BalAccountExpectation(
                            code_changes=adoption(1, SSTORE_MARKER_A),
                        ),
                    }
                ),
            )
        ],
        post={
            r_contract: Account(
                code=SSTORE_MARKER_A,
                storage={RESULT_SLOT: 1, 1: 1},
            )
        },
    )
