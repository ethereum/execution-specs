"""
Test the deferred effect and own-code rules of `SETCODEFROM`.

A recorded code hash is written only when the top-level frame, or the
creation of the account, ends successfully, so the code an account holds
never changes while a transaction executes. `SETCODEFROM` adopts only from
the current account's own code: its regular code, the code its EIP-7702
delegation indicator names, or its initcode while it is being created. Any
other executing code halts before `source` is accessed.
"""

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    AuthorizationTuple,
    BalAccountAbsentValues,
    BalAccountExpectation,
    BalCodeChange,
    BalNonceChange,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    Bytecode,
    CodeGasMeasure,
    Conditional,
    Fork,
    Initcode,
    Op,
    StateTestFiller,
    Storage,
    Transaction,
    TransactionReceipt,
    compute_create_address,
)

from ...prague.eip7702_set_code_tx.spec import Spec as Spec7702
from .helpers import (
    MARKER_A,
    MARKER_B,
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
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    call_opcode: Op,
) -> None:
    """
    Verify a contract holding regular deployed code halts exceptionally
    (burning all forwarded gas) if a module or library invoked via DELEGATECALL
    or CALLCODE executes SETCODEFROM, and that the source is never accessed or
    added to the BAL.
    """
    evil_template = pre.deploy_contract(SSTORE_MARKER_A)
    evil_module = pre.deploy_contract(
        Op.POP(Op.SETCODEFROM(evil_template)) + Op.STOP
    )
    call_gas = 100_000
    call_code = call_opcode(
        address=evil_module,
        gas=call_gas,
        address_warm=False,
        inner_call_cost=call_gas,
    )
    measured_call = Op.TSTORE(0, call_code)
    safe_code = (
        CodeGasMeasure(code=measured_call, sstore_key=1)
        + Op.SSTORE(0, Op.TLOAD(0))
        + Op.STOP
    )
    safe_proxy = pre.deploy_contract(safe_code, storage={0: SENTINEL})
    sender = pre.fund_eoa()
    tx = Transaction(sender=sender, to=safe_proxy)

    state_test(
        pre=pre,
        post={
            safe_proxy: Account(
                code=safe_code,
                storage={0: 0, 1: measured_call.gas_cost(fork)},
            ),
        },
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                safe_proxy: BalAccountExpectation(code_changes=[]),
                evil_template: None,
            }
        ),
    )


@pytest.mark.parametrize(
    "call_opcode",
    [
        pytest.param(Op.DELEGATECALL, id="DELEGATECALL"),
        pytest.param(Op.CALLCODE, id="CALLCODE"),
    ],
)
def test_delegatecall_same_code_allowed(
    state_test: StateTestFiller,
    pre: Alloc,
    call_opcode: Op,
) -> None:
    """
    Verify the own-code rule compares code hashes rather than call opcodes: a
    contract executing DELEGATECALL or CALLCODE into a sibling holding
    identical bytecode is allowed to record a pending adoption, which commits
    when its outermost frame exits.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    shared_code = Conditional(
        condition=Op.EQ(Op.CALLDATALOAD(0), 1),
        if_true=Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(template)) + Op.STOP,
        if_false=(
            Op.MSTORE(0, 1)
            + Op.SSTORE(
                1,
                call_opcode(address=Op.CALLDATALOAD(0), args_size=32),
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
    "call_opcode",
    [
        pytest.param(Op.DELEGATECALL, id="DELEGATECALL"),
        pytest.param(Op.CALLCODE, id="CALLCODE"),
    ],
)
def test_delegatecall_similar_code_disallowed(
    state_test: StateTestFiller,
    pre: Alloc,
    call_opcode: Op,
) -> None:
    """
    Verify DELEGATECALL or CALLCODE into a contract whose bytecode is one byte
    longer than the caller's own code halts before accessing `source`.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    shared_code = Conditional(
        condition=Op.EQ(Op.CALLDATALOAD(0), 1),
        if_true=Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(template)) + Op.STOP,
        if_false=(
            Op.MSTORE(0, 1)
            + Op.SSTORE(
                1,
                call_opcode(
                    gas=100_000, address=Op.CALLDATALOAD(0), args_size=32
                ),
            )
            + Op.STOP
        ),
    )
    similar_code = shared_code + Op.STOP
    assert len(similar_code) == len(shared_code) + 1
    contract_a = pre.deploy_contract(shared_code, storage={1: SENTINEL})
    similar_b = pre.deploy_contract(similar_code)
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=contract_a,
        data=word(similar_b),
    )

    state_test(
        pre=pre,
        post={
            contract_a: Account(code=shared_code, storage={1: 0}),
            similar_b: Account(code=similar_code, storage={}),
        },
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                contract_a: BalAccountExpectation(code_changes=[]),
                template: None,
            }
        ),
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
    template_c = pre.deploy_contract(SSTORE_MARKER_B)

    if not revert_outer:
        template_b = pre.deploy_contract(SSTORE_MARKER_A)
        code = Conditional(
            condition=Op.EQ(Op.CALLDATALOAD(0), 1),
            if_true=Op.MSTORE(0, Op.SETCODEFROM(template_c))
            + Op.REVERT(0, 32),
            if_false=(
                Op.SSTORE(0, Op.SETCODEFROM(template_b))
                + Op.MSTORE(0, 1)
                + Op.SSTORE(
                    1,
                    Op.CALL(
                        address=Op.ADDRESS,
                        args_size=32,
                        ret_offset=64,
                        ret_size=32,
                    ),
                )
                + Op.SSTORE(3, Op.MLOAD(64))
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
                            ),
                            template_c: BalAccountExpectation.empty(),
                        }
                    ),
                )
            ],
            post={
                adopter: Account(
                    code=SSTORE_MARKER_A,
                    storage={0: 1, 1: 0, 2: expected_warm_unchanged, 3: 1},
                )
            },
        )
    else:
        code = Conditional(
            condition=Op.EQ(Op.CALLDATALOAD(0), 1),
            if_true=Op.MSTORE(0, Op.SETCODEFROM(template_c))
            + Op.RETURN(0, 32),
            if_false=(
                Op.MSTORE(0, 1)
                + Op.MSTORE(64, SENTINEL)
                + Op.MSTORE(
                    32,
                    Op.CALL(
                        address=Op.ADDRESS,
                        args_size=32,
                        ret_offset=64,
                        ret_size=32,
                    ),
                )
                + Op.MSTORE(96, Op.EXTCODEHASH(Op.ADDRESS))
                + Op.REVERT(32, 96)
            ),
        )
        adopter = pre.deploy_contract(code)
        driver = pre.deploy_contract(
            Op.SSTORE(0, Op.CALL(address=adopter, ret_offset=0, ret_size=96))
            + Op.SSTORE(1, Op.MLOAD(0))
            + Op.SSTORE(2, Op.MLOAD(32))
            + Op.SSTORE(3, Op.MLOAD(64))
            + Op.STOP,
            storage={0: SENTINEL, 1: SENTINEL, 2: SENTINEL, 3: SENTINEL},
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
                            template_c: BalAccountExpectation.empty(),
                        }
                    ),
                )
            ],
            post={
                adopter: Account(code=code, storage={}),
                driver: Account(
                    storage={0: 0, 1: 1, 2: 1, 3: code.keccak256()}
                ),
            },
        )


def test_repeated_adoption_gas_and_self_restore_bal(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
) -> None:
    """
    Verify:
    1. First SETCODEFROM(B) charges a cold source plus `ACCOUNT_WRITE`.
    2. Second SETCODEFROM(B) in the same frame compares against pending H_B
       and charges a warm source without `ACCOUNT_WRITE`.
    3. Third SETCODEFROM(self) compares H_self against pending H_B, charges
       a warm source plus `ACCOUNT_WRITE` with no gas refund, replaces pending
       with H_self, and on frame exit writes nothing -> BAL records NO code
       change.
    """
    template_b = pre.deploy_contract(SSTORE_MARKER_A)
    adopt_b_cold = Op.SETCODEFROM(
        template_b,
        address_warm=False,
        source_valid=True,
        code_changed=True,
    )
    adopt_b_warm = Op.SETCODEFROM(
        template_b,
        address_warm=True,
        source_valid=True,
        code_changed=False,
    )
    restore_self = Op.SETCODEFROM(
        Op.ADDRESS,
        address_warm=True,
        source_valid=True,
        code_changed=True,
    )
    code = (
        CodeGasMeasure(
            code=adopt_b_cold,
            extra_stack_items=1,
            sstore_key=0,
        )
        + CodeGasMeasure(
            code=adopt_b_warm,
            extra_stack_items=1,
            sstore_key=1,
        )
        + CodeGasMeasure(
            code=restore_self,
            extra_stack_items=1,
            sstore_key=2,
        )
        + Op.STOP
    )
    adopter = pre.deploy_contract(code)
    sender = pre.fund_eoa()
    expected_tx_gas = (
        fork.transaction_intrinsic_cost_calculator()(
            return_cost_deducted_prior_execution=True,
        )
        + fork.transaction_top_frame_execution_gas()
        + fork.transaction_top_frame_state_gas()
        + code.gas_cost(fork)
    )
    floor = fork.transaction_data_floor_cost_calculator()(data=b"")
    assert floor < expected_tx_gas, "the calldata floor must not bind"
    tx = Transaction(
        sender=sender,
        to=adopter,
        expected_receipt=TransactionReceipt(
            cumulative_gas_used=expected_tx_gas
        ),
    )

    state_test(
        pre=pre,
        post={
            adopter: Account(
                code=code,
                storage={
                    0: adopt_b_cold.gas_cost(fork),
                    1: adopt_b_warm.gas_cost(fork),
                    2: restore_self.gas_cost(fork),
                },
            )
        },
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                adopter: BalAccountExpectation(code_changes=[]),
            }
        ),
    )


@pytest.mark.parametrize("creation", ["returned", "adopted"])
@pytest.mark.with_all_create_opcodes
def test_same_tx_created_adopt_and_restore_bal(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Op,
    creation: str,
) -> None:
    """
    Verify a contract created in the transaction with code `X` that adopts
    `Y` and then a pre-existing twin of `X` writes nothing at the end of the
    transaction, so its BAL code change keeps the form of its creation: the
    bytecode when its initcode returned `X`, the code hash when its initcode
    adopted `X`.
    """
    template_y = pre.deploy_contract(SSTORE_MARKER_B)
    contract_x_code = (
        Op.SSTORE(0, Op.SETCODEFROM(Op.CALLDATALOAD(0)))
        + Op.SSTORE(1, Op.SETCODEFROM(Op.CALLDATALOAD(32)))
        + Op.STOP
    )
    twin_x = pre.deploy_contract(contract_x_code)
    initcode: Bytecode
    if creation == "returned":
        initcode = Initcode(deploy_code=contract_x_code)
        code_changes = [
            BalCodeChange(block_access_index=1, new_code=contract_x_code)
        ]
    elif creation == "adopted":
        initcode = Op.POP(Op.SETCODEFROM(twin_x)) + Op.STOP
        code_changes = adoption(1, contract_x_code)
    else:
        raise ValueError(f"Unknown creation: {creation}")
    factory = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.MSTORE(0, create_opcode(offset=0, size=Op.CALLDATASIZE))
        + Op.MSTORE(32, template_y)
        + Op.MSTORE(64, twin_x)
        + Op.SSTORE(
            0,
            Op.CALL(
                address=Op.MLOAD(0),
                args_offset=32,
                args_size=64,
            ),
        )
        + Op.STOP,
        storage={0: SENTINEL},
    )
    created = compute_create_address(
        address=factory,
        nonce=1,
        salt=0,
        initcode=initcode,
        opcode=create_opcode,
    )
    tx = Transaction(sender=pre.fund_eoa(), to=factory, data=initcode)
    state_test(
        pre=pre,
        post={
            factory: Account(storage={0: 1}, nonce=2),
            created: Account(
                code=contract_x_code,
                nonce=1,
                storage={0: 1, 1: 1},
            ),
            twin_x: Account(code=contract_x_code, storage={}),
        },
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                created: BalAccountExpectation(
                    nonce_changes=[
                        BalNonceChange(block_access_index=1, post_nonce=1)
                    ],
                    code_changes=code_changes,
                ),
                template_y: BalAccountExpectation.empty(),
                twin_x: BalAccountExpectation.empty(),
            }
        ),
    )


@pytest.mark.with_all_create_opcodes
def test_reverted_creation_by_adoption_then_returned_code_bal(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Op,
) -> None:
    """
    Verify a reverted creation whose initcode adopted code does not decide
    the BAL form: when the same address is created again in the transaction
    with code that its initcode returns, the last write that was not
    reverted is that creation, so the BAL records the bytecode.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    returned_code = SSTORE_MARKER_B
    # Without value the initcode adopts `template`; with value it returns
    # `returned_code`.
    initcode = Conditional(
        condition=Op.CALLVALUE,
        if_true=Op.MSTORE(0, int.from_bytes(bytes(returned_code), "big"))
        + Op.RETURN(32 - len(returned_code), len(returned_code)),
        if_false=Op.POP(Op.SETCODEFROM(template)) + Op.STOP,
    )
    # Called by itself, the factory creates without value and reverts, which
    # restores its nonce. Called by the transaction, it first calls itself
    # and then creates the same address again, with value.
    factory = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Conditional(
            condition=Op.EQ(Op.CALLER, Op.ADDRESS),
            if_true=Op.POP(
                create_opcode(value=0, offset=0, size=Op.CALLDATASIZE)
            )
            + Op.REVERT(0, 0),
            if_false=Op.POP(
                Op.CALL(address=Op.ADDRESS, args_size=Op.CALLDATASIZE)
            )
            + Op.SSTORE(
                0, create_opcode(value=1, offset=0, size=Op.CALLDATASIZE)
            )
            + Op.STOP,
        ),
        balance=1,
        storage={0: SENTINEL},
    )
    created = compute_create_address(
        address=factory,
        nonce=1,
        salt=0,
        initcode=initcode,
        opcode=create_opcode,
    )
    tx = Transaction(sender=pre.fund_eoa(), to=factory, data=initcode)
    state_test(
        pre=pre,
        post={
            factory: Account(storage={0: created}, nonce=2, balance=0),
            created: Account(code=returned_code, nonce=1, balance=1),
        },
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                created: BalAccountExpectation(
                    nonce_changes=[
                        BalNonceChange(block_access_index=1, post_nonce=1)
                    ],
                    code_changes=[
                        BalCodeChange(
                            block_access_index=1, new_code=returned_code
                        )
                    ],
                    absent_values=BalAccountAbsentValues(
                        code_changes=adoption(1, returned_code)
                        + adoption(1, SSTORE_MARKER_A)
                    ),
                ),
            }
        ),
    )


@pytest.mark.parametrize(
    "scenario,call_opcode",
    [
        pytest.param("direct_delegate", None, id="direct-delegate-succeeds"),
        *(
            pytest.param(
                scenario,
                call_opcode,
                id=f"{scenario_id}-{op_id}-{outcome}",
            )
            for scenario, scenario_id, outcome in [
                ("same_code", "same-code", "succeeds"),
                ("same_delegate_eoa", "same-delegate-eoa", "succeeds"),
                ("module", "module", "halts"),
            ]
            for call_opcode, op_id in [
                (Op.DELEGATECALL, "delegatecall"),
                (Op.CALLCODE, "callcode"),
            ]
        ),
    ],
)
def test_eip7702_delegate_own_code_check(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    scenario: str,
    call_opcode: Op | None,
) -> None:
    """
    Verify EIP-7702 delegate own-code check:
    - Direct execution of the delegate's own code succeeds, remains delegated
      until the end of the transaction, and runs adopted code in tx2.
    - DELEGATECALL or CALLCODE from the delegate to a contract holding
      identical code succeeds (code-hash equality) and leaves the twin
      unchanged.
    - DELEGATECALL or CALLCODE from one delegated EOA into a second EOA
      delegated to the same delegate succeeds for the first EOA while leaving
      the second EOA's designator and storage unchanged.
    - DELEGATECALL or CALLCODE from the delegate to a different module halts
      exceptionally before reading source (source omitted from BAL).
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    eoa = pre.fund_eoa(amount=0)
    extra_post: dict[Address, Account] = {}
    target_for_call: Address | None = None

    if scenario == "direct_delegate":
        delegator = pre.deploy_contract(
            Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(template))
            + Op.SSTORE(2, Op.EXTCODESIZE(Op.ADDRESS))
            + Op.STOP
        )
        succeeds = True
    elif scenario in ("same_code", "same_delegate_eoa"):
        assert call_opcode is not None
        # First entry (CALLDATASIZE == 32) invokes the target address from
        # calldata with empty calldata, which adopts for the delegated EOA.
        code = Conditional(
            condition=Op.ISZERO(Op.CALLDATASIZE),
            if_true=Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(template)) + Op.STOP,
            if_false=(
                Op.SSTORE(1, call_opcode(address=Op.CALLDATALOAD(0))) + Op.STOP
            ),
        )
        delegator = pre.deploy_contract(code)
        if scenario == "same_code":
            twin = pre.deploy_contract(code)
            target_for_call = twin
            extra_post[twin] = Account(code=code, storage={})
        else:
            eoa2 = pre.fund_eoa(
                delegation=delegator,
                storage=Storage({9: 0xBEEF}),  # type: ignore[dict-item]
            )
            target_for_call = eoa2
            extra_post[eoa2] = Account(
                code=Spec7702.delegation_designation(delegator),
                storage={9: 0xBEEF},
            )
        succeeds = True
    elif scenario == "module":
        assert call_opcode is not None
        module = pre.deploy_contract(
            Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(template)) + Op.STOP
        )
        delegator = pre.deploy_contract(
            Op.SSTORE(1, Op.ISZERO(call_opcode(gas=100_000, address=module)))
            + Op.STOP,
        )
        succeeds = False
    else:
        raise ValueError(f"Unknown scenario: {scenario}")

    if target_for_call is not None:
        call_eoa = Op.MSTORE(0, target_for_call) + Op.POP(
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
        if scenario == "direct_delegate":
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
                **extra_post,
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
    "call_opcode",
    [
        pytest.param(Op.DELEGATECALL, id="DELEGATECALL"),
        pytest.param(Op.CALLCODE, id="CALLCODE"),
    ],
)
@pytest.mark.with_all_create_opcodes
def test_initcode_delegated_helper_halts(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    create_opcode: Op,
    call_opcode: Op,
) -> None:
    """
    Verify initcode invoking a helper via DELEGATECALL or CALLCODE halts
    exceptionally (burning all forwarded gas) before reading source (source
    omitted from BAL), so the constructor deploys its returned runtime
    bytecode normally.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    helper = pre.deploy_contract(
        Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(template)) + Op.STOP
    )
    call_gas = 100_000
    call_code = call_opcode(
        gas=call_gas,
        address=helper,
        address_warm=False,
        inner_call_cost=call_gas,
    )
    measured_call = Op.TSTORE(0, call_code)
    initcode = Initcode(
        initcode_prefix=(
            CodeGasMeasure(code=measured_call, sstore_key=3)
            + Op.SSTORE(2, Op.TLOAD(0))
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
    tx = Transaction(sender=pre.fund_eoa(), to=factory, data=initcode)
    state_test(
        pre=pre,
        post={
            factory: Account(storage={0: created, 1: 0}),
            created: Account(
                code=SSTORE_MARKER_B,
                storage={
                    1: Bytecode().keccak256(),
                    2: 0,
                    3: measured_call.gas_cost(fork),
                },
            ),
        },
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={template: None}
        ),
    )


@pytest.mark.parametrize(
    "hop1",
    [
        pytest.param(Op.DELEGATECALL, id="DELEGATECALL"),
        pytest.param(Op.CALLCODE, id="CALLCODE"),
    ],
)
@pytest.mark.parametrize(
    "hop2",
    [
        pytest.param(Op.DELEGATECALL, id="DELEGATECALL"),
        pytest.param(Op.CALLCODE, id="CALLCODE"),
    ],
)
@pytest.mark.with_all_create_opcodes
def test_initcode_indirect_delegated_helper_halts(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    create_opcode: Op,
    hop1: Op,
    hop2: Op,
) -> None:
    """
    Verify two-hop initcode delegation (`initcode -> helper_1 -> helper_2 ->
    SETCODEFROM`) halts before accessing `source` across all DELEGATECALL and
    CALLCODE pairs, letting the constructor deploy its returned code.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    helper_2 = pre.deploy_contract(
        Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(template)) + Op.STOP
    )
    helper_1 = pre.deploy_contract(
        Op.SSTORE(3, hop2(gas=100_000, address=helper_2)) + Op.STOP
    )
    initcode = Initcode(
        initcode_prefix=(
            Op.SSTORE(2, hop1(gas=200_000, address=helper_1))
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
    tx = Transaction(sender=pre.fund_eoa(), to=factory, data=initcode)
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={template: None}
                ),
            )
        ],
        post={
            factory: Account(storage={0: created, 1: 0}),
            created: Account(
                code=SSTORE_MARKER_B,
                storage={1: Bytecode().keccak256(), 2: 1, 3: 0},
            ),
        },
    )


@pytest.mark.parametrize(
    "call_opcode",
    [
        pytest.param(Op.DELEGATECALL, id="DELEGATECALL"),
        pytest.param(Op.CALLCODE, id="CALLCODE"),
    ],
)
@pytest.mark.with_all_create_opcodes
def test_initcode_delegated_helper_reenters_self(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Op,
    call_opcode: Op,
) -> None:
    """
    Verify `initcode -> SETCODEFROM(template) -> DELEGATECALL/CALLCODE(helper)
    -> CALL(ADDRESS)` runs no code on the account under construction (never
    executing `template` during initcode) and installs `template` on exit.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    helper = pre.deploy_contract(
        Op.SSTORE(3, Op.CALL(address=Op.ADDRESS))
        + Op.SSTORE(4, Op.RETURNDATASIZE)
        + Op.SSTORE(5, Op.EXTCODESIZE(Op.ADDRESS))
        + Op.STOP
    )
    initcode = (
        Op.SSTORE(6, Op.SETCODEFROM(template))
        + Op.SSTORE(2, call_opcode(address=helper))
        + Op.SSTORE(1, Op.EXTCODEHASH(Op.ADDRESS))
        + Op.STOP
    )
    factory = pre.deploy_contract(
        Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.SSTORE(0, create_opcode(offset=0, size=Op.CALLDATASIZE))
        + Op.STOP,
        storage={0: SENTINEL},
    )
    created = compute_create_address(
        address=factory,
        nonce=1,
        salt=0,
        initcode=initcode,
        opcode=create_opcode,
    )
    tx = Transaction(sender=pre.fund_eoa(), to=factory, data=initcode)
    state_test(
        pre=pre,
        post={
            factory: Account(storage={0: created}),
            created: Account(
                code=SSTORE_MARKER_A,
                storage={
                    1: Bytecode().keccak256(),
                    2: 1,
                    3: 1,
                    4: 0,
                    5: 0,
                    6: 1,
                },
            ),
        },
        tx=tx,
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
    adopter_code = Conditional(
        condition=Op.SETCODEFROM(template),
        if_true=Op.SSTORE(RESULT_SLOT, 1) + Op.SELFDESTRUCT(Op.ORIGIN),
        if_false=Op.REVERT(0, 0),
    )
    sender = pre.fund_eoa()
    if created_same_tx:
        initcode = Initcode(deploy_code=adopter_code)
        factory = pre.deploy_contract(
            Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
            + Op.MSTORE(0, Op.CREATE(0, 0, Op.CALLDATASIZE))
            + Op.SSTORE(0, Op.CALL(address=Op.MLOAD(0)))
            + Op.STOP,
            storage={0: SENTINEL},
        )
        adopter = compute_create_address(address=factory, nonce=1)
        tx = Transaction(sender=sender, to=factory, data=initcode)
        if fork.is_eip_enabled(4758):
            post: dict[Address, Account | None] = {
                factory: Account(storage={0: 1}),
                adopter: Account(
                    code=SSTORE_MARKER_A,
                    nonce=1,
                    storage={RESULT_SLOT: 1},
                ),
            }
            bal_expect = BalAccountExpectation(
                code_changes=adoption(1, SSTORE_MARKER_A),
            )
        else:
            post = {
                factory: Account(storage={0: 1}),
                adopter: Account.NONEXISTENT,
            }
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
                    account_expectations={
                        adopter: bal_expect,
                        template: BalAccountExpectation.empty(),
                    }
                ),
            )
        ],
        post=post,
    )


@pytest.mark.parametrize(
    "call_opcode",
    [
        pytest.param(Op.DELEGATECALL, id="DELEGATECALL"),
        pytest.param(Op.CALLCODE, id="CALLCODE"),
    ],
)
@pytest.mark.parametrize(
    "delegate_target",
    [
        pytest.param("self", id="delegated-to-self"),
        pytest.param("same_code_hash", id="delegated-to-same-code-hash"),
        pytest.param("similar_code", id="delegated-to-similar-code"),
    ],
)
def test_regular_code_delegatecall_into_delegated_eoa(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    call_opcode: Op,
    delegate_target: str,
) -> None:
    """
    Verify regular code `R` executing DELEGATECALL or CALLCODE into an account
    `D` that is EIP-7702 delegated to `R`, to a distinct account `P` with
    `P.code_hash == R.code_hash`, or to a contract with one extra byte:
    - `self` and `same_code_hash` satisfy the own-code check and succeed.
    - `similar_code` halts before accessing `source`.
    """
    template = pre.deploy_contract(SSTORE_MARKER_A)
    r_code = Conditional(
        condition=Op.ISZERO(Op.CALLDATASIZE),
        if_true=Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(template)) + Op.STOP,
        if_false=(
            Op.SSTORE(1, call_opcode(gas=100_000, address=Op.CALLDATALOAD(0)))
            + Op.STOP
        ),
    )
    r_contract = pre.deploy_contract(r_code, storage={1: SENTINEL})
    extra_post: dict[Address, Account] = {}
    if delegate_target == "self":
        target = r_contract
        succeeds = True
    elif delegate_target == "same_code_hash":
        peer = pre.deploy_contract(r_code)
        target = peer
        extra_post[peer] = Account(code=r_code, storage={})
        succeeds = True
    elif delegate_target == "similar_code":
        similar_code = r_code + Op.STOP
        assert len(similar_code) == len(r_code) + 1
        peer = pre.deploy_contract(similar_code)
        target = peer
        extra_post[peer] = Account(code=similar_code, storage={})
        succeeds = False
    else:
        raise ValueError(f"Unknown delegate_target: {delegate_target}")

    delegated_d = pre.fund_eoa(delegation=target)
    extra_post[delegated_d] = Account(
        code=Spec7702.delegation_designation(target), storage={}
    )

    tx = Transaction(
        sender=pre.fund_eoa(),
        to=r_contract,
        data=word(delegated_d),
    )
    if succeeds:
        bal: dict[Address, BalAccountExpectation | None] = {
            r_contract: BalAccountExpectation(
                code_changes=adoption(1, SSTORE_MARKER_A),
            ),
            template: BalAccountExpectation.empty(),
        }
        r_post = Account(
            code=SSTORE_MARKER_A,
            storage={RESULT_SLOT: 1, 1: 1},
        )
    else:
        bal = {
            r_contract: BalAccountExpectation(code_changes=[]),
            template: None,
        }
        r_post = Account(code=r_code, storage={1: 0})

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
        post={r_contract: r_post, **extra_post},
    )


@pytest.mark.parametrize(
    "child_adopts",
    [
        pytest.param(False, id="child-returns-code"),
        pytest.param(True, id="child-adopts"),
    ],
)
@pytest.mark.with_all_create_opcodes
def test_creator_pending_hash_isolated_from_create(
    state_test: StateTestFiller,
    pre: Alloc,
    create_opcode: Op,
    child_adopts: bool,
) -> None:
    """
    Verify a factory holding a pending SETCODEFROM code hash does not affect
    a subsequent CREATE or CREATE2, and that completing the creation does not
    commit the factory's pending hash early:
    - When the child returns bytecode without adopting, creation succeeds
      rather than halting on the factory's pending hash.
    - When the child adopts in its initcode, only the child's pending hash is
      committed on creation completion; the factory still observes its own
      original code hash until the transaction ends.
    """
    factory_template = pre.deploy_contract(SSTORE_MARKER_A)
    child_template = pre.deploy_contract(SSTORE_MARKER_B)
    if child_adopts:
        initcode: Bytecode = (
            Op.SSTORE(RESULT_SLOT, Op.SETCODEFROM(child_template)) + Op.STOP
        )
        child_bal_code_changes = adoption(1, SSTORE_MARKER_B)
        child_storage = {RESULT_SLOT: 1, MARKER_SLOT: MARKER_B}
    else:
        initcode = Initcode(deploy_code=SSTORE_MARKER_B)
        child_bal_code_changes = [
            BalCodeChange(block_access_index=1, new_code=SSTORE_MARKER_B)
        ]
        child_storage = {MARKER_SLOT: MARKER_B}

    factory_code = (
        Op.SSTORE(0, Op.SETCODEFROM(factory_template))
        + Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.MSTORE(0, create_opcode(offset=0, size=Op.CALLDATASIZE))
        + Op.SSTORE(1, Op.MLOAD(0))
        + Op.SSTORE(2, Op.EXTCODEHASH(Op.ADDRESS))
        + Op.SSTORE(3, Op.CALL(address=Op.MLOAD(0)))
        + Op.STOP
    )
    factory = pre.deploy_contract(
        factory_code,
        storage={0: SENTINEL, 1: SENTINEL, 2: SENTINEL, 3: SENTINEL},
    )
    child = compute_create_address(
        address=factory,
        nonce=1,
        salt=0,
        initcode=initcode,
        opcode=create_opcode,
    )
    tx = Transaction(sender=pre.fund_eoa(), to=factory, data=initcode)

    state_test(
        pre=pre,
        post={
            factory: Account(
                code=SSTORE_MARKER_A,
                nonce=2,
                storage={
                    0: 1,
                    1: child,
                    2: factory_code.keccak256(),
                    3: 1,
                },
            ),
            child: Account(
                code=SSTORE_MARKER_B,
                nonce=1,
                storage=child_storage,
            ),
        },
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                factory: BalAccountExpectation(
                    code_changes=adoption(1, SSTORE_MARKER_A),
                ),
                child: BalAccountExpectation(
                    code_changes=child_bal_code_changes,
                ),
            }
        ),
    )
