"""
Tests calling the protocol verifiers of
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141)
from EVM code and from transactions of other types.

A protocol verifier is a claim-only address: it is valid only as the
verifier of a proof frame. Any other message call to it halts
exceptionally, inside a frame transaction and outside one, whatever its
input and the gas given to it. The halt is the call's own: the calling
code sees a failed call and carries on. A call to an account whose
EIP-7702 designation names a protocol verifier is no call to the
verifier, and runs no code.
"""

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    AuthorizationTuple,
    BalAccountExpectation,
    BlockAccessListExpectation,
    Bytes,
    CodeGasMeasure,
    DelegationDesignation,
    Fork,
    Frame,
    GasConsumer,
    Hash,
    Op,
    RecipientType,
    StateTestFiller,
    Storage,
    Transaction,
    TransactionReceipt,
    add_kzg_version,
    compute_create_address,
)
from execution_testing import Macros as Om

from ...cancun.eip4844_blobs.spec import Spec as Spec4844
from ...prague.eip7702_set_code_tx.helpers import CodeAt, place_code_at
from .helpers import APPROVE_ALL, CALL_VALUE, with_code_at_verifier
from .proof_helpers import DIGEST, protocol_verifier_proof
from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = pytest.mark.valid_from("Bogota")

IDENTITY = Address(0x04)
"""The `IDENTITY` precompile, which returns its input."""

SLOT_GAS_USED = 0
"""Storage slot of the gas the call consumes, where `CodeGasMeasure`
writes it."""

SLOT_CALL_FAILED = 1
"""Storage slot recording that a call to a verifier pushed 0."""

SLOT_WRITTEN = 2
"""Storage slot a contract writes to show that it ran to its end."""

SURPLUS_GAS = 10_000
"""Gas given to a call beyond the verifier's cost."""

TAIL_GAS = 10_000
"""Gas a contract needs after a call it forwards all its gas to."""

TRANSACTION_GAS_LIMIT = 1_000_000
"""
Gas limit of a transaction sent to a protocol verifier, far above what
it could use if it executed anything.
"""

OUTPUT_SENTINEL = 0x5E
"""Word a call's output buffer holds before the call."""

VERIFIER_GAS = {
    Spec.SECP256K1_VERIFIER: Spec.SECP256K1_VERIFIER_GAS,
    Spec.LEANSPHINCS_VERIFIER: Spec.LEANSPHINCS_VERIFIER_GAS,
}


def accepted_input(pre: Alloc, protocol_verifier: Address) -> Bytes:
    """
    Return `key || msg || proof` data which `protocol_verifier` accepts
    as the data of a proof frame.
    """
    return protocol_verifier_proof(
        protocol_verifier, pre.fund_eoa(amount=0), msg=DIGEST
    ).data


@pytest.mark.with_all_protocol_verifiers
@pytest.mark.with_all_call_opcodes
@pytest.mark.parametrize(
    "call_input", ["accepted_proof", "rejected_proof", "no_input"]
)
def test_verifier_call_fails(
    state_test: StateTestFiller,
    pre: Alloc,
    protocol_verifier: Address,
    call_opcode: Op,
    call_input: str,
) -> None:
    """
    Call a protocol verifier from a contract: the call fails, returning
    nothing and leaving its output buffer untouched, and the caller
    carries on. It fails alike with the data of a valid proof frame, of
    an invalid one, and with no data, under every call instruction.
    """
    if call_input == "accepted_proof":
        verifier_input = accepted_input(pre, protocol_verifier)
    elif call_input == "rejected_proof":
        accepted = accepted_input(pre, protocol_verifier)
        verifier_input = Bytes(accepted[:-1] + bytes([accepted[-1] ^ 1]))
    elif call_input == "no_input":
        verifier_input = Bytes(b"")
    else:
        raise ValueError(f"unhandled input: {call_input}")
    # The first word past the input, and past the word `IDENTITY` reads.
    output_offset = max(32, (len(verifier_input) + 31) // 32 * 32)

    storage = Storage()
    code = (
        Om.MSTORE(verifier_input)
        + Op.MSTORE(output_offset, OUTPUT_SENTINEL)
        # Leave return data behind, which the failed call must clear.
        + Op.POP(Op.STATICCALL(gas=Op.GAS, address=IDENTITY, args_size=32))
        + Op.SSTORE(
            storage.store_next(0, "call result"),
            call_opcode(
                # Enough for the verifier to accept the proof, were it
                # to run.
                gas=VERIFIER_GAS[protocol_verifier] + SURPLUS_GAS,
                address=protocol_verifier,
                args_offset=0,
                args_size=len(verifier_input),
                ret_offset=output_offset,
                ret_size=32,
            ),
        )
        + Op.SSTORE(
            storage.store_next(0, "return data size"), Op.RETURNDATASIZE
        )
        + Op.SSTORE(
            storage.store_next(OUTPUT_SENTINEL, "output buffer"),
            Op.MLOAD(output_offset),
        )
        + Op.SSTORE(storage.store_next(1, "caller carried on"), 1)
    )
    caller = pre.deploy_contract(code=code, storage=storage.canary())

    state_test(
        pre=pre,
        tx=Transaction(sender=pre.fund_eoa(), to=caller),
        post={caller: Account(storage=storage)},
    )


@pytest.mark.with_all_protocol_verifiers
@pytest.mark.with_all_call_opcodes
@pytest.mark.parametrize(
    "call_gas_delta",
    [
        pytest.param(None, id="no_gas"),
        pytest.param(0, id="cost"),
        pytest.param(SURPLUS_GAS, id="surplus"),
    ],
)
def test_verifier_call_consumes_forwarded_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    call_opcode: Op,
    call_gas_delta: int | None,
) -> None:
    """
    Measure a call to a protocol verifier: it costs the cold access to
    the verifier plus all the gas forwarded, whether that is nothing,
    the verifier's cost, or more.
    """
    verifier_input = accepted_input(pre, protocol_verifier)
    call_gas = (
        0
        if call_gas_delta is None
        else VERIFIER_GAS[protocol_verifier] + call_gas_delta
    )

    # A protocol verifier is warm only in a proof frame's own access
    # sets, so the call's access to it is cold.
    call = call_opcode(
        gas=call_gas,
        address=protocol_verifier,
        args_offset=0,
        args_size=len(verifier_input),
        ret_offset=0,
        ret_size=0,
    )
    code = (
        # The input is in memory before the measurement, so the call
        # expands none.
        Om.MSTORE(verifier_input)
        + CodeGasMeasure(
            code=call,
            extra_stack_items=1,
            sstore_key=SLOT_GAS_USED,
        )
    )
    caller = pre.deploy_contract(code=code)

    state_test(
        pre=pre,
        tx=Transaction(sender=pre.fund_eoa(), to=caller),
        post={
            caller: Account(
                # The call's own cost, then all the gas given to it.
                storage={SLOT_GAS_USED: call.gas_cost(fork) + call_gas}
            )
        },
    )


@pytest.mark.with_all_protocol_verifiers
@pytest.mark.with_all_call_opcodes
@pytest.mark.parametrize(
    "claim_only",
    [
        pytest.param(True, id="protocol_verifier"),
        pytest.param(False, id="codeless_account"),
    ],
)
def test_verifier_call_consumes_all_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    call_opcode: Op,
    claim_only: bool,
) -> None:
    """
    Forward all gas to a protocol verifier from a contract that needs
    gas afterwards: the call consumes what it was given, so the contract
    runs out of gas on what the call withheld. The same contract ends
    normally when it calls a codeless account instead.
    """
    callee = protocol_verifier if claim_only else pre.fund_eoa(amount=0)
    forwarder_code = (
        Op.POP(call_opcode(gas=Op.GAS, address=callee))
        + GasConsumer(gas=TAIL_GAS, fork=fork)
        + Op.STOP
    )
    forwarder = pre.deploy_contract(code=forwarder_code)

    storage = Storage()
    code = Op.SSTORE(
        storage.store_next(0 if claim_only else 1, "forwarder result"),
        # Exactly what the forwarder spends when its call hands back
        # the gas it was given.
        Op.CALL(gas=forwarder_code.gas_cost(fork), address=forwarder),
    )
    caller = pre.deploy_contract(code=code, storage=storage.canary())

    state_test(
        pre=pre,
        tx=Transaction(sender=pre.fund_eoa(), to=caller),
        post={caller: Account(storage=storage)},
    )


@pytest.mark.with_all_protocol_verifiers
@pytest.mark.with_all_call_opcodes
def test_verify_frame_calling_verifier(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    call_opcode: Op,
) -> None:
    """
    Call a protocol verifier from a `VERIFY` frame that ignores the
    result and approves: only the call halts, so the frame succeeds and
    the transaction is valid.
    """
    sender_code = (
        Op.POP(call_opcode(gas=0, address=protocol_verifier)) + APPROVE_ALL
    )
    sender = pre.deploy_contract(code=sender_code, balance=10**18)

    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[Frame.verify(code=sender_code)],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={sender: Account(nonce=2)},
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                protocol_verifier: BalAccountExpectation.empty()
            }
        ),
    )


@pytest.mark.with_all_protocol_verifiers
@pytest.mark.with_all_call_opcodes(
    selector=lambda call_opcode: call_opcode in (Op.CALL, Op.CALLCODE)
)
def test_verifier_call_with_value(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    call_opcode: Op,
) -> None:
    """
    Send value along with a call to a protocol verifier: the call fails
    and the value stays with the caller, while the caller is charged for
    the transfer and gets back neither the forwarded gas nor the
    stipend. No account is created, so the frame uses no state gas
    beyond its own storage writes.
    """
    # The failed first call leaves the verifier warm for the second.
    second_call = call_opcode(
        gas=0,
        address=protocol_verifier,
        value=CALL_VALUE,
        address_warm=True,
        value_transfer=True,
    )
    code = Op.SSTORE(
        SLOT_CALL_FAILED,
        Op.ISZERO(
            call_opcode(
                gas=0,
                address=protocol_verifier,
                value=CALL_VALUE,
                value_transfer=True,
            )
        ),
    ) + CodeGasMeasure(
        code=second_call, extra_stack_items=1, sstore_key=SLOT_GAS_USED
    )
    caller = pre.deploy_contract(code=code, balance=CALL_VALUE)
    sender = pre.fund_eoa()

    tx = Transaction(
        sender=sender,
        frames=[Frame.verify(), Frame.default(target=caller, code=code)],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            caller: Account(
                balance=CALL_VALUE,
                storage={
                    SLOT_CALL_FAILED: 1,
                    SLOT_GAS_USED: second_call.gas_cost(fork),
                },
            ),
            protocol_verifier: Account.NONEXISTENT,
        },
    )


@pytest.mark.with_all_protocol_verifiers
def test_verifier_call_at_depth(
    state_test: StateTestFiller,
    pre: Alloc,
    protocol_verifier: Address,
) -> None:
    """
    Call a protocol verifier two calls below the transaction's entry:
    the call fails there as it does at the top, and every caller above
    carries on.
    """
    inner_code = Op.SSTORE(
        SLOT_CALL_FAILED, Op.ISZERO(Op.CALL(address=protocol_verifier))
    )
    inner = pre.deploy_contract(code=inner_code)
    middle = pre.deploy_contract(
        code=Op.SSTORE(SLOT_WRITTEN, Op.CALL(gas=Op.GAS, address=inner))
    )
    outer = pre.deploy_contract(
        code=Op.SSTORE(SLOT_WRITTEN, Op.CALL(gas=Op.GAS, address=middle))
    )

    state_test(
        pre=pre,
        tx=Transaction(sender=pre.fund_eoa(), to=outer),
        post={
            inner: Account(storage={SLOT_CALL_FAILED: 1}),
            middle: Account(storage={SLOT_WRITTEN: 1}),
            outer: Account(storage={SLOT_WRITTEN: 1}),
        },
    )


@pytest.mark.with_all_protocol_verifiers
@pytest.mark.with_all_create_opcodes
def test_verifier_call_from_initcode(
    state_test: StateTestFiller,
    pre: Alloc,
    protocol_verifier: Address,
    create_opcode: Op,
) -> None:
    """
    Call a protocol verifier from initcode: the call fails and the
    creation goes through.
    """
    initcode = Op.SSTORE(
        SLOT_CALL_FAILED, Op.ISZERO(Op.CALL(address=protocol_verifier))
    )
    factory_code = Om.MSTORE(bytes(initcode)) + Op.SSTORE(
        SLOT_WRITTEN, create_opcode(value=0, offset=0, size=len(initcode))
    )
    factory = pre.deploy_contract(code=factory_code)
    created = compute_create_address(
        address=factory, nonce=1, initcode=initcode, opcode=create_opcode
    )

    state_test(
        pre=pre,
        tx=Transaction(sender=pre.fund_eoa(), to=factory),
        post={
            factory: Account(storage={SLOT_WRITTEN: created}),
            created: Account(nonce=1, storage={SLOT_CALL_FAILED: 1}),
        },
    )


@pytest.mark.with_all_protocol_verifiers
def test_verifier_call_in_atomic_batch(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
) -> None:
    """
    Call a protocol verifier from a frame of an atomic batch: the failed
    call is not a failed frame, so the batch is not unrolled.
    """
    sender = pre.fund_eoa()
    caller_code = Op.POP(
        Op.CALL(gas=0, address=protocol_verifier)
    ) + Op.SSTORE(SLOT_WRITTEN, 1)
    caller = pre.deploy_contract(code=caller_code)
    worker_code = Op.SSTORE(SLOT_WRITTEN, 1)
    worker = pre.deploy_contract(code=worker_code)

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.default(
                flags=Spec.ATOMIC_BATCH_FLAG, target=caller, code=caller_code
            ),
            Frame.default(target=worker, code=worker_code),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            caller: Account(storage={SLOT_WRITTEN: 1}),
            worker: Account(storage={SLOT_WRITTEN: 1}),
        },
    )


@pytest.mark.with_all_protocol_verifiers
@pytest.mark.with_all_call_opcodes
@pytest.mark.with_all_delegation_designations
@with_code_at_verifier
def test_call_to_account_delegating_to_verifier(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    call_opcode: Op,
    verifier_code: CodeAt,
) -> None:
    """
    Call an account whose designation names a protocol
    verifier: the call runs no code and succeeds, as it does for a
    designation naming a precompile. It pays the cold access to the
    verifier, which is warm afterwards. Code at the verifier's address
    does not run either.
    """
    placed = place_code_at(pre, protocol_verifier, verifier_code)
    authority = pre.fund_eoa(delegation=protocol_verifier)

    call = call_opcode(
        gas=SURPLUS_GAS,
        address=authority,
        delegated_address=True,
        delegated_address_warm=False,
    )
    verifier_balance = Op.BALANCE(address=protocol_verifier, address_warm=True)
    storage = Storage()
    code = (
        CodeGasMeasure(
            code=call,
            extra_stack_items=1,
            # The call hands back the gas given to it.
            sstore_key=storage.store_next(call.gas_cost(fork), "call gas"),
        )
        + Op.SSTORE(
            storage.store_next(1, "call result"),
            call_opcode(gas=SURPLUS_GAS, address=authority),
        )
        + CodeGasMeasure(
            code=verifier_balance,
            extra_stack_items=1,
            sstore_key=storage.store_next(
                verifier_balance.gas_cost(fork), "verifier access gas"
            ),
        )
    )
    caller = pre.deploy_contract(code=code)

    state_test(
        pre=pre,
        tx=Transaction(sender=pre.fund_eoa(), to=caller),
        post={
            caller: Account(storage=storage),
            authority: Account(storage={}),
            **placed.post,
        },
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                protocol_verifier: BalAccountExpectation.empty(),
                **placed.absent_from_bal,
            }
        ),
    )


@pytest.mark.with_all_protocol_verifiers
@pytest.mark.with_all_tx_types(selector=lambda tx_type: tx_type != 6)
@pytest.mark.parametrize(
    "value",
    [
        pytest.param(0, id="zero_value"),
        pytest.param(CALL_VALUE, id="non_zero_value"),
    ],
)
@with_code_at_verifier
def test_transaction_to_verifier(
    state_test: StateTestFiller,
    pre: Alloc,
    protocol_verifier: Address,
    tx_type: int,
    value: int,
    verifier_code: CodeAt,
) -> None:
    """
    Send a transaction of every other type to a protocol verifier, with
    the data of a valid proof frame: its message call halts, so the
    transaction is included, fails, consumes its whole gas limit and
    moves no value. Code at the verifier's address does not run.
    """
    placed = place_code_at(pre, protocol_verifier, verifier_code)
    sender = pre.fund_eoa()
    authorization_list = None
    if tx_type == 4:
        authorization_list = [
            AuthorizationTuple(
                address=pre.deploy_contract(code=Op.STOP),
                nonce=0,
                signer=pre.fund_eoa(),
            )
        ]
    blob_versioned_hashes = None
    if tx_type == 3:
        blob_versioned_hashes = add_kzg_version(
            [Hash(1)], Spec4844.BLOB_COMMITMENT_VERSION_KZG
        )

    tx = Transaction(
        ty=tx_type,
        sender=sender,
        to=protocol_verifier,
        value=value,
        data=accepted_input(pre, protocol_verifier),
        authorization_list=authorization_list,
        blob_versioned_hashes=blob_versioned_hashes,
        gas_limit=TRANSACTION_GAS_LIMIT,
        expected_receipt=TransactionReceipt(
            cumulative_gas_used=TRANSACTION_GAS_LIMIT
        ),
    )

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            protocol_verifier: Account.NONEXISTENT,
            **placed.post,
        },
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                protocol_verifier: BalAccountExpectation.empty(),
                **placed.absent_from_bal,
            }
        ),
    )


@pytest.mark.with_all_protocol_verifiers
@pytest.mark.with_all_tx_types(selector=lambda tx_type: tx_type != 6)
@pytest.mark.parametrize(
    "value",
    [
        pytest.param(0, id="zero_value"),
        pytest.param(CALL_VALUE, id="non_zero_value"),
    ],
)
@pytest.mark.with_all_delegation_designations
@pytest.mark.filter_combinations(
    lambda tx_type, delegation_designation, **_: (
        tx_type != 4
        or delegation_designation == DelegationDesignation.ECDSA_ENABLED
    ),
    reason="an authorization sets only the EIP-7702 designation",
)
@with_code_at_verifier
def test_transaction_to_account_delegating_to_verifier(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    protocol_verifier: Address,
    delegation_designation: DelegationDesignation,
    tx_type: int,
    value: int,
    verifier_code: CodeAt,
) -> None:
    """
    Send a transaction of every other type to an account whose
    designation names a protocol verifier: it runs no code and succeeds,
    paying the cold access to the verifier, and the value arrives. A
    set-code transaction installs that designation itself. Code at the
    verifier's address does not run either.
    """
    placed = place_code_at(pre, protocol_verifier, verifier_code)
    sender = pre.fund_eoa()
    authorization_list = []
    if tx_type == 4:
        authority = pre.fund_eoa(amount=1)
        authorization_list = [
            AuthorizationTuple(
                address=protocol_verifier,
                nonce=0,
                signer=authority,
                creates_account=False,
                # A value transfer to the authority already pays for
                # the write to its account.
                first_write=value == 0,
            )
        ]
    else:
        authority = pre.fund_eoa(amount=1, delegation=protocol_verifier)
    blob_versioned_hashes = None
    if tx_type == 3:
        blob_versioned_hashes = add_kzg_version(
            [Hash(1)], Spec4844.BLOB_COMMITMENT_VERSION_KZG
        )

    gas_used = (
        fork.transaction_intrinsic_cost_calculator()(
            sends_value=value > 0,
            recipient_type=RecipientType.DELEGATION_7702,
            authorization_list_or_count=authorization_list,
            return_cost_deducted_prior_execution=True,
        )
        # The cold access to the verifier the designation names.
        + fork.transaction_top_frame_execution_gas(
            sends_value=value > 0,
            recipient_type=RecipientType.DELEGATION_7702,
            authorizations=authorization_list,
        )
        + fork.transaction_top_frame_state_gas(
            sends_value=value > 0,
            recipient_type=RecipientType.DELEGATION_7702,
            authorizations=authorization_list,
        )
    )
    tx = Transaction(
        ty=tx_type,
        sender=sender,
        to=authority,
        value=value,
        authorization_list=authorization_list or None,
        blob_versioned_hashes=blob_versioned_hashes,
        expected_receipt=TransactionReceipt(cumulative_gas_used=gas_used),
    )

    state_test(
        pre=pre,
        tx=tx,
        post={
            sender: Account(nonce=1),
            authority: Account(
                nonce=1,
                balance=1 + value,
                code=delegation_designation.designate(protocol_verifier),
                storage={},
            ),
            protocol_verifier: Account.NONEXISTENT,
            **placed.post,
        },
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                protocol_verifier: BalAccountExpectation.empty(),
                **placed.absent_from_bal,
            }
        ),
    )
