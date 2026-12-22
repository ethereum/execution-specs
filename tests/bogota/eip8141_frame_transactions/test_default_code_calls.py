"""
Tests of calls to an account delegated to the EIP-8141 default code, which
answers `isValidSignature` of ERC-1271 and performs the vouch operation for
its caller, on claims that the proof frames of the transaction prove.
"""

from typing import Any, Callable, Dict, List

import pytest
from execution_testing import (
    EOA,
    Account,
    Address,
    Alloc,
    BalAccountExpectation,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    Bytes,
    CodeGasMeasure,
    Fork,
    Frame,
    FrameOutcome,
    Hash,
    Op,
    Opcode,
    StateTestFiller,
    Storage,
    Transaction,
    TransactionReceipt,
)

from ..eip8151_account_code_restricted_ecrecover.helpers import signed_input
from ..eip8565_vouch_instruction_for_ecrecover.helpers import (
    Target,
    deploy_probe,
    vouch_key,
)
from .keystore_helpers import (
    BUDGET,
    call_message,
    full_row,
    fund_default_code_account,
    is_valid_signature_data,
    key_proof,
    make_key,
    row_read_gas,
    row_slot,
    row_value,
    set_keystore,
    vouch_data,
)
from .proof_helpers import LEANSPHINCS_KEY
from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

pytestmark = [
    pytest.mark.valid_from("EIP7851"),
    # The Keystore has a fixed address.
    pytest.mark.pre_alloc_mutable,
    # A live network sets a delegation only through an authorization,
    # which cannot write the ECDSA-disabled designation.
    pytest.mark.execute(
        pytest.mark.skip(reason="Requires an ECDSA-disabled pre-state")
    ),
]

SENTINEL = 2**256 - 1
"""Word written over a call's output, so that empty output leaves it."""

SIGNED_HASH = Hash(Bytes(b"a message for a contract").keccak256())
"""The hash that `isValidSignature` is asked about."""

VALID = int.from_bytes(Spec.ERC1271_SELECTOR + bytes(28))
"""The word that `isValidSignature` returns for a valid signature."""

INVALID = int.from_bytes(Spec.ERC1271_INVALID + bytes(28))
"""The word that `isValidSignature` returns for any other signature."""

VOUCH = Op.VOUCH.with_metadata()
"""The `VOUCH` instruction, whose gas the vouch operation charges."""

FRAME_BUDGET = 1_000_000
"""Gas of either kind for a frame that runs a caller."""

# Memory layout of a caller: the output word, the success flag, then the
# input it forwards.
SUCCESS_OFFSET = 32
INPUT_OFFSET = 64


def claim_gas(fork: Fork) -> int:
    """Return the gas of testing the claim that authorizes a call."""
    return fork.gas_costs().DEFAULT_CODE_CALL_CLAIM


def deploy_caller(
    pre: Alloc,
    fork: Fork,
    account: Address,
    *,
    gas_consumed: int,
    success: bool = True,
    output: int | None = None,
    call_opcode: Opcode = Op.CALL,
    gas: int | None = None,
    value: int = 0,
    delegated: bool = True,
) -> Target:
    """
    Deploy a contract that forwards its input to `account`, a cold account
    that, if `delegated`, names the cold default account, with all its gas
    or with `gas`. It stores the gas of the call, whether it succeeded, the
    size of its output and the output's first word, expecting the called
    code to consume `gas_consumed` and to return one word, `output`, or
    nothing.
    """
    storage = Storage()
    arguments: Dict[str, Any] = {
        "gas": Op.GAS if gas is None else gas,
        "address": account,
        "args_offset": INPUT_OFFSET,
        "args_size": Op.CALLDATASIZE,
        "ret_offset": 0,
        "ret_size": 32,
        "address_warm": False,
    }
    if delegated:
        arguments["delegated_address"] = True
        arguments["delegated_address_warm"] = False
    if value:
        arguments["value"] = value
        arguments["value_transfer"] = True
        # The call comes with a stipend, which the called code gives back.
        gas_consumed -= fork.call_value_stipend()
    call = Op.MSTORE(SUCCESS_OFFSET, call_opcode(**arguments))
    code = (
        # Memory is expanded over all that the call touches first, which
        # keeps expansion out of the measurement.
        Op.CALLDATACOPY(INPUT_OFFSET, 0, Op.CALLDATASIZE)
        + Op.MSTORE(0, SENTINEL)
        + Op.MSTORE(SUCCESS_OFFSET, 0)
        + CodeGasMeasure(
            code=call,
            sstore_key=storage.store_next(
                call.gas_cost(fork) + gas_consumed, "call_gas"
            ),
        )
        + Op.SSTORE(
            storage.store_next(int(success), "success"),
            Op.MLOAD(SUCCESS_OFFSET),
        )
        + Op.SSTORE(
            storage.store_next(0 if output is None else 32, "output_size"),
            Op.RETURNDATASIZE,
        )
        + Op.SSTORE(
            storage.store_next(
                SENTINEL if output is None else output, "output"
            ),
            Op.MLOAD(0),
        )
    )
    return Target(pre.deploy_contract(code, balance=value), code, storage)


def relayed(
    relayer: EOA, fork: Fork, proofs: List[Frame], frames: List[Frame]
) -> Transaction:
    """
    Return the transaction of `relayer`, an account without code, that
    carries `proofs` and runs `frames`.
    """
    return Transaction(
        sender=relayer,
        frames=[
            Frame.proof(relayer),
            *proofs,
            Frame.verify(),
            *frames,
        ],
    ).resolve_frames(fork, pin_total_gas=False)


def call_frame(
    account: Address,
    data: bytes,
    *,
    build: Callable[..., Frame] = Frame.sender,
    **overrides: Any,
) -> Frame:
    """
    Return the frame that calls `account`, which another account sends, with
    `data`, expecting no state gas and no logs.
    """
    fields: Dict[str, Any] = {
        "target": account,
        "data": data,
        "logs": [],
        "state_gas_limit": 0,
        "state_gas_used": 0,
    }
    if "gas_limit_delta" not in overrides:
        fields["gas_limit"] = BUDGET
    fields.update(overrides)
    return build(**fields)


def caller_frame(fork: Fork, caller: Target, data: bytes) -> Frame:
    """
    Return the frame in which `caller` forwards `data`, expecting the state
    gas of the slots that `caller` sets.
    """
    slots_set = sum(1 for value in caller.storage.root.values() if value)
    return Frame.sender(
        target=caller.address,
        data=data,
        gas_limit=FRAME_BUDGET,
        state_gas_limit=FRAME_BUDGET,
        state_gas_used=slots_set * Op.SSTORE(0, 1).state_cost(fork),
        pin_gas=False,
    )


@pytest.mark.parametrize("call_opcode", [Op.CALL, Op.STATICCALL])
@pytest.mark.parametrize("msg_length", [32, 40])
@pytest.mark.parametrize("key_length", [32, 40, 64])
def test_is_valid_signature_of_a_proven_hash(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    key_length: int,
    msg_length: int,
    call_opcode: Opcode,
) -> None:
    """
    Answer `isValidSignature` with its selector when a proof frame proves
    the key that the signature argument names over the message of the hash,
    in either length, for the claim's test and the read of the key's row.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(key_length)
    account = fund_default_code_account(pre)
    row = full_row(account, key, verifier)
    set_keystore(pre, row)
    caller = deploy_caller(
        pre,
        fork,
        account,
        gas_consumed=claim_gas(fork) + row_read_gas(fork),
        output=VALID,
        call_opcode=call_opcode,
    )
    message = call_message(account, SIGNED_HASH, msg_length)
    tx = relayed(
        pre.fund_eoa(),
        fork,
        [key_proof(verifier, key, msg=message)],
        [
            caller_frame(
                fork, caller, is_valid_signature_data(SIGNED_HASH, key)
            )
        ],
    )
    state_test(
        pre=pre,
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={
                Spec.KEYSTORE: BalAccountExpectation(
                    storage_reads=list(row), storage_changes=[]
                ),
                Spec.DEFAULT_ACCOUNT: BalAccountExpectation.empty(),
            }
        ),
        post={caller.address: caller.account},
    )


@pytest.mark.parametrize(
    "shape",
    [
        "no_proof",
        "hash_itself_proven",
        "signature_hash_proven",
        "other_hash_proven",
        "proven_for_another_account",
        "proven_under_another_verifier",
        "other_key_proven",
        "no_row",
        "config_set",
    ],
)
def test_is_valid_signature_without_a_proof(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, shape: str
) -> None:
    """
    Answer `isValidSignature` as not valid, without failing the call and for
    the gas of a valid answer, unless the named key is a full row's and is
    proven over the message that covers both the account and the hash.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    account = fund_default_code_account(pre)
    other_account = fund_default_code_account(pre)
    # One key can be a row of several accounts.
    rows = {
        **full_row(account, key, verifier),
        **full_row(other_account, key, verifier),
    }
    message = call_message(account, SIGNED_HASH)
    proofs = [key_proof(verifier, key, msg=message)]
    if shape == "no_proof":
        proofs = []
    elif shape == "hash_itself_proven":
        proofs = [key_proof(verifier, key, msg=SIGNED_HASH)]
    elif shape == "signature_hash_proven":
        proofs = [
            key_proof(verifier, key, msg_length=32),
            key_proof(verifier, key, msg_length=40),
        ]
    elif shape == "other_hash_proven":
        other_message = call_message(account, bytes(32))
        proofs = [key_proof(verifier, key, msg=other_message)]
    elif shape == "proven_for_another_account":
        other_message = call_message(other_account, SIGNED_HASH)
        proofs = [key_proof(verifier, key, msg=other_message)]
    elif shape == "proven_under_another_verifier":
        other_verifier = pre.deploy_contract(code=Op.STOP)
        proofs = [key_proof(other_verifier, key, msg=message)]
    elif shape == "other_key_proven":
        proofs = [key_proof(verifier, make_key(40, seed=2), msg=message)]
    elif shape == "no_row":
        del rows[row_slot(account, key)]
    elif shape == "config_set":
        rows[row_slot(account, key)] = row_value(verifier, config=1)
    else:
        raise ValueError(shape)
    set_keystore(pre, rows)
    caller = deploy_caller(
        pre,
        fork,
        account,
        gas_consumed=claim_gas(fork) + row_read_gas(fork),
        output=INVALID,
    )
    tx = relayed(
        pre.fund_eoa(),
        fork,
        proofs,
        [
            caller_frame(
                fork, caller, is_valid_signature_data(SIGNED_HASH, key)
            )
        ],
    )
    state_test(pre=pre, tx=tx, post={caller.address: caller.account})


@pytest.mark.parametrize(
    "shape",
    [
        "unpadded",
        "trailing_bytes",
        "selector_alone",
        "one_byte_short_of_the_length",
        "one_byte_short_of_the_name",
        "other_offset",
        "offset_beyond_a_word",
        "length_beyond_a_word",
        "empty_name",
        "name_of_31_bytes",
        "name_of_65_bytes",
        "ecdsa_signature",
    ],
)
def test_is_valid_signature_decodes_its_input(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, shape: str
) -> None:
    """
    Accept the ABI encoding of the arguments, with or without padding and
    whatever follows, and answer any other input as not valid without
    failing the call. No row is read for input that names no possible key.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    name = bytes(key)
    data = bytes(is_valid_signature_data(SIGNED_HASH, name))
    name_start = 4 + 3 * 32
    valid = False
    if shape == "unpadded":
        data = data[: name_start + len(name)]
        valid = True
    elif shape == "trailing_bytes":
        data = data + b"\x01"
        valid = True
    elif shape == "selector_alone":
        data = data[:4]
    elif shape == "one_byte_short_of_the_length":
        data = data[: name_start - 1]
    elif shape == "one_byte_short_of_the_name":
        data = data[: name_start + len(name) - 1]
    elif shape == "other_offset":
        # A valid encoding, with a word between the arguments and the name.
        data = bytes(is_valid_signature_data(SIGNED_HASH, name, offset=96))
        data = data[:68] + bytes(32) + data[68:]
    elif shape == "offset_beyond_a_word":
        data = bytes(
            is_valid_signature_data(SIGNED_HASH, name, offset=2**64 + 64)
        )
    elif shape == "length_beyond_a_word":
        data = bytes(
            is_valid_signature_data(
                SIGNED_HASH, name, length=2**64 + len(name)
            )
        )
    elif shape == "empty_name":
        name = b""
    elif shape in ("name_of_31_bytes", "name_of_65_bytes"):
        name = bytes(make_key(31 if shape == "name_of_31_bytes" else 65))
    elif shape == "ecdsa_signature":
        # `r || s || v`, as contracts pass it on for an ECDSA key.
        name = bytes(make_key(64)) + b"\x1b"
    else:
        raise ValueError(shape)
    if name != bytes(key):
        data = bytes(is_valid_signature_data(SIGNED_HASH, name))
    account = fund_default_code_account(pre)
    set_keystore(
        pre,
        full_row(account, key, verifier),
        full_row(account, name, verifier),
    )
    caller = deploy_caller(
        pre,
        fork,
        account,
        gas_consumed=claim_gas(fork) + (row_read_gas(fork) if valid else 0),
        output=VALID if valid else INVALID,
    )
    message = call_message(account, SIGNED_HASH)
    tx = relayed(
        pre.fund_eoa(),
        fork,
        [key_proof(verifier, key, msg=message)],
        [caller_frame(fork, caller, data)],
    )
    state_test(pre=pre, tx=tx, post={caller.address: caller.account})


@pytest.mark.parametrize(
    "operation,short_of",
    [
        ("is_valid_signature", "nothing"),
        ("is_valid_signature", "claim"),
        ("is_valid_signature", "row"),
        ("vouch", "nothing"),
        ("vouch", "claim"),
        ("vouch", "row"),
        ("vouch", "vouch"),
    ],
)
def test_call_runs_out_of_gas(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    operation: str,
    short_of: str,
) -> None:
    """
    Halt the call, consuming all it was given, one gas short of the claim's
    test, of the row's read after it, or of the vouch's write after both.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    account = fund_default_code_account(pre)
    set_keystore(pre, full_row(account, key, verifier))
    cost = claim_gas(fork)
    if short_of != "claim":
        cost += row_read_gas(fork)
    if operation == "is_valid_signature":
        signed = bytes(SIGNED_HASH)
        data = bytes(is_valid_signature_data(SIGNED_HASH, key))
        output = VALID
    elif operation == "vouch":
        signed = bytes(vouch_data(1))
        data = bytes(vouch_data(1, name=key))
        output = None
        if short_of in ("nothing", "vouch"):
            cost += VOUCH.gas_cost(fork)
    else:
        raise ValueError(operation)
    halts = short_of != "nothing"
    gas = cost - 1 if halts else cost
    caller = deploy_caller(
        pre,
        fork,
        account,
        gas=gas,
        gas_consumed=gas,
        success=not halts,
        output=None if halts else output,
    )
    tx = relayed(
        pre.fund_eoa(),
        fork,
        [key_proof(verifier, key, msg=call_message(account, signed))],
        [caller_frame(fork, caller, data)],
    )
    state_test(pre=pre, tx=tx, post={caller.address: caller.account})


@pytest.mark.parametrize("build", [Frame.sender, Frame.default])
@pytest.mark.parametrize("operation", ["is_valid_signature", "vouch"])
@pytest.mark.parametrize("target", ["sender", "another_account"])
def test_frame_is_answered_as_a_call(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    target: str,
    operation: str,
    build: Callable[..., Frame],
) -> None:
    """
    Answer a `SENDER` or `DEFAULT` frame at an account delegated to the
    default code as a call, on a claim over the call message, for the
    frame's entry access and the answer's gas. Only vouch data in a `SENDER`
    frame of the sender to itself is the sender's own operation instead,
    which pays for no such claim.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    sender = fund_default_code_account(pre)
    rows = full_row(sender, key, verifier)
    account = sender
    if target == "another_account":
        account = fund_default_code_account(pre)
        rows.update(full_row(account, key, verifier))
    elif target != "sender":
        raise ValueError(target)
    set_keystore(pre, rows)
    # The `VERIFY` frame reads the sender's row.
    reads = row_read_gas(fork, keystore_warm=True, row_warm=account == sender)
    signature_input = bytes(signed_input(account))
    vouched = operation == "vouch"
    if operation == "is_valid_signature":
        signed = bytes(SIGNED_HASH)
        data = is_valid_signature_data(SIGNED_HASH, key)
        execution_gas = claim_gas(fork) + reads
    elif operation == "vouch":
        signed = bytes(vouch_data(vouch_key(signature_input)))
        data = vouch_data(vouch_key(signature_input), name=key)
        execution_gas = claim_gas(fork) + reads + VOUCH.gas_cost(fork)
        if account == sender and build == Frame.sender:
            # The sender's key is proven over the signature hash, which
            # authorizes its own operation: no claim over a call is tested.
            execution_gas = reads + VOUCH.gas_cost(fork)
    else:
        raise ValueError(operation)
    after = deploy_probe(pre, account if vouched else SENTINEL, label="after")
    tx = Transaction(
        sender=sender,
        frames=[
            key_proof(verifier, key),
            key_proof(verifier, key, msg=call_message(account, signed)),
            Frame.verify(data=key, execution_gas=row_read_gas(fork)),
            call_frame(
                account,
                data,
                build=build,
                execution_gas=execution_gas,
            ),
            after.frame(fork, data=signature_input),
        ],
    ).resolve_frames(fork, pin_total_gas=False)
    state_test(pre=pre, tx=tx, post={after.address: after.account})


def test_relayer_vouches_for_an_account(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Have a relayer call the vouch operation of an account that signed the
    call message with its leanSPHINCS key, so that `ecRecover` returns the
    account for the signature of its old ECDSA key in the next frame.
    """
    account = fund_default_code_account(pre)
    key = LEANSPHINCS_KEY.public_key
    set_keystore(pre, full_row(account, key, Spec.LEANSPHINCS_VERIFIER))
    signed = bytes(signed_input(account))
    message = call_message(account, vouch_data(vouch_key(signed)))
    before = deploy_probe(pre, SENTINEL, label="before")
    after = deploy_probe(pre, account, label="after")
    tx = relayed(
        pre.fund_eoa(),
        fork,
        [Frame.proof(LEANSPHINCS_KEY, msg=message)],
        [
            before.frame(fork, data=signed),
            call_frame(
                account,
                vouch_data(vouch_key(signed), name=key),
                # `ecRecover` accessed the account it recovered.
                warm=True,
                execution_gas=claim_gas(fork)
                + row_read_gas(fork)
                + VOUCH.gas_cost(fork),
            ),
            after.frame(fork, data=signed),
        ],
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            before.address: before.account,
            after.address: after.account,
        },
    )


@pytest.mark.parametrize("proven", [True, False])
def test_clearing_a_vouch_needs_a_proof_of_its_own(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, proven: bool
) -> None:
    """
    Clear a vouch with a call only on a claim over that call: the claim that
    made the vouch covers its value.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    account = fund_default_code_account(pre)
    set_keystore(pre, full_row(account, key, verifier))
    signed = bytes(signed_input(account))
    values = (1, 0) if proven else (1,)
    proofs = [
        key_proof(
            verifier,
            key,
            msg=call_message(account, vouch_data(vouch_key(signed), value)),
        )
        for value in values
    ]
    after = deploy_probe(pre, SENTINEL if proven else account, label="after")
    vouch_gas = VOUCH.gas_cost(fork)
    warm_read = row_read_gas(fork, keystore_warm=True, row_warm=True)
    tx = relayed(
        pre.fund_eoa(),
        fork,
        proofs,
        [
            call_frame(
                account,
                vouch_data(vouch_key(signed), 1, name=key),
                execution_gas=claim_gas(fork) + row_read_gas(fork) + vouch_gas,
            ),
            call_frame(
                account,
                vouch_data(vouch_key(signed), 0, name=key),
                warm=True,
                execution_gas=claim_gas(fork)
                + warm_read
                + (vouch_gas if proven else 0),
                outcome=FrameOutcome.SUCCESS
                if proven
                else FrameOutcome.REVERT,
            ),
            after.frame(fork, data=signed),
        ],
    )
    state_test(pre=pre, tx=tx, post={after.address: after.account})


@pytest.mark.parametrize(
    "shape",
    [
        "no_proof",
        "signature_hash_proven",
        "proven_with_the_name",
        "proven_for_another_account",
        "no_row",
        "no_name",
        "one_byte_short",
        "selector_alone",
    ],
)
def test_vouch_call_reverts(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, shape: str
) -> None:
    """
    Revert a vouch call, vouching for nothing and returning its value and
    unused gas, when its data is too short or its caller has no claim of the
    account's key over the selector, the vouch key and the value.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    account = fund_default_code_account(pre)
    other_account = fund_default_code_account(pre)
    rows = {
        **full_row(account, key, verifier),
        **full_row(other_account, key, verifier),
    }
    signed = bytes(signed_input(account))
    vouch = bytes(vouch_data(vouch_key(signed)))
    data = bytes(vouch_data(vouch_key(signed), name=key))
    proofs = [key_proof(verifier, key, msg=call_message(account, vouch))]
    gas_consumed = claim_gas(fork) + row_read_gas(fork)
    if shape == "no_proof":
        proofs = []
    elif shape == "signature_hash_proven":
        proofs = [
            key_proof(verifier, key, msg_length=32),
            key_proof(verifier, key, msg_length=40),
        ]
    elif shape == "proven_with_the_name":
        proofs = [key_proof(verifier, key, msg=call_message(account, data))]
    elif shape == "proven_for_another_account":
        message = call_message(other_account, vouch)
        proofs = [key_proof(verifier, key, msg=message)]
    elif shape == "no_row":
        del rows[row_slot(account, key)]
    elif shape == "no_name":
        data = vouch
        gas_consumed = claim_gas(fork)
    elif shape == "one_byte_short":
        data = vouch[:-1]
        gas_consumed = 0
    elif shape == "selector_alone":
        data = Spec.VOUCH_SELECTOR
        gas_consumed = 0
    else:
        raise ValueError(shape)
    set_keystore(pre, rows)
    value = 1
    caller = deploy_caller(
        pre,
        fork,
        account,
        gas_consumed=gas_consumed,
        success=False,
        value=value,
    )
    after = deploy_probe(pre, SENTINEL, label="after")
    tx = relayed(
        pre.fund_eoa(),
        fork,
        proofs,
        [caller_frame(fork, caller, data), after.frame(fork, data=signed)],
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            caller.address: Account(storage=caller.storage, balance=value),
            after.address: after.account,
        },
    )


@pytest.mark.parametrize("data_length", ["whole", "one_byte_short"])
def test_static_vouch_call_halts(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, data_length: str
) -> None:
    """
    Halt a proven vouch call that is static, consuming all it was given, as
    the `VOUCH` instruction does. Data that is too short reverts first.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    account = fund_default_code_account(pre)
    set_keystore(pre, full_row(account, key, verifier))
    signed = bytes(signed_input(account))
    vouch = bytes(vouch_data(vouch_key(signed)))
    halts = data_length == "whole"
    data = vouch + bytes(key) if halts else vouch[:-1]
    gas = 10_000
    caller = deploy_caller(
        pre,
        fork,
        account,
        call_opcode=Op.STATICCALL,
        gas=gas,
        gas_consumed=gas if halts else 0,
        success=False,
    )
    after = deploy_probe(pre, SENTINEL, label="after")
    tx = relayed(
        pre.fund_eoa(),
        fork,
        [key_proof(verifier, key, msg=call_message(account, vouch))],
        [caller_frame(fork, caller, data), after.frame(fork, data=signed)],
    )
    state_test(
        pre=pre,
        tx=tx,
        post={
            caller.address: caller.account,
            after.address: after.account,
        },
    )


def test_vouch_call_is_undone_with_its_caller(
    state_test: StateTestFiller, pre: Alloc, fork: Fork
) -> None:
    """
    Undo the vouch of a call when the contract that made the call reverts.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    account = fund_default_code_account(pre)
    set_keystore(pre, full_row(account, key, verifier))
    signed = bytes(signed_input(account))
    vouch = vouch_data(vouch_key(signed))
    reverter = pre.deploy_contract(
        code=Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE)
        + Op.POP(Op.CALL(address=account, args_size=Op.CALLDATASIZE))
        + Op.REVERT(0, 0)
    )
    after = deploy_probe(pre, SENTINEL, label="after")
    tx = relayed(
        pre.fund_eoa(),
        fork,
        [key_proof(verifier, key, msg=call_message(account, vouch))],
        [
            Frame.sender(
                target=reverter,
                data=bytes(vouch) + bytes(key),
                gas_limit=BUDGET,
                state_gas_limit=0,
                outcome=FrameOutcome.REVERT,
                pin_gas=False,
            ),
            after.frame(fork, data=signed),
        ],
    )
    state_test(pre=pre, tx=tx, post={after.address: after.account})


@pytest.mark.parametrize(
    "shape",
    [
        "no_data",
        "three_selector_bytes",
        "another_selector",
        "set_delegate",
        "callcode",
        "delegatecall",
        "enabled_delegation",
        "account_without_code",
    ],
)
def test_other_calls_run_empty_code(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, shape: str
) -> None:
    """
    Succeed without output, for no gas of its own, in a call that the
    default code does not answer: one with other data, one that runs the
    code in the caller's context, or one to an account that is not delegated
    to the default code by an ECDSA-disabled indicator.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    data = bytes(is_valid_signature_data(SIGNED_HASH, key))
    call_opcode = Op.CALL
    account = fund_default_code_account(pre)
    if shape == "no_data":
        data = b""
    elif shape == "three_selector_bytes":
        data = data[:3]
    elif shape == "another_selector":
        data = b"\xff" + data[1:]
    elif shape == "set_delegate":
        data = Spec.SET_DELEGATE_SELECTOR + verifier + bytes(key)
    elif shape == "callcode":
        call_opcode = Op.CALLCODE
    elif shape == "delegatecall":
        call_opcode = Op.DELEGATECALL
    elif shape == "enabled_delegation":
        account = pre.fund_eoa(delegation=Spec.DEFAULT_ACCOUNT)
    elif shape == "account_without_code":
        account = pre.fund_eoa()
    else:
        raise ValueError(shape)
    set_keystore(pre, full_row(account, key, verifier))
    delegated = shape != "account_without_code"
    caller = deploy_caller(
        pre,
        fork,
        account,
        gas_consumed=0,
        call_opcode=call_opcode,
        delegated=delegated,
    )
    tx = relayed(
        pre.fund_eoa(),
        fork,
        [key_proof(verifier, key, msg=call_message(account, SIGNED_HASH))],
        [caller_frame(fork, caller, data)],
    )
    state_test(
        pre=pre,
        tx=tx,
        expected_block_access_list=BlockAccessListExpectation(
            account_expectations={Spec.KEYSTORE: None}
        ),
        post={
            caller.address: caller.account,
            account: Account(nonce=1 if delegated else 0),
        },
    )


@pytest.mark.parametrize("operation", ["is_valid_signature", "vouch"])
def test_other_transaction_types_prove_nothing(
    state_test: StateTestFiller, pre: Alloc, fork: Fork, operation: str
) -> None:
    """
    Answer a contract's call in a transaction without proof frames as not
    proven, for the gas of a frame transaction.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    key = make_key(40)
    account = fund_default_code_account(pre)
    set_keystore(pre, full_row(account, key, verifier))
    valid = operation == "is_valid_signature"
    if valid:
        data = is_valid_signature_data(SIGNED_HASH, key)
    elif operation == "vouch":
        data = vouch_data(1, name=key)
    else:
        raise ValueError(operation)
    caller = deploy_caller(
        pre,
        fork,
        account,
        gas_consumed=claim_gas(fork) + row_read_gas(fork),
        success=valid,
        output=INVALID if valid else None,
    )
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=caller.address,
        data=data,
        gas_limit=2 * FRAME_BUDGET,
    )
    state_test(pre=pre, tx=tx, post={caller.address: caller.account})


@pytest.mark.parametrize("operation", ["is_valid_signature", "vouch"])
def test_transaction_calls_the_default_code(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    operation: str,
) -> None:
    """
    Answer a transaction of another type sent straight to an account
    delegated to the default code: `isValidSignature` succeeds, a vouch
    reverts and returns the transaction's value, and both pay for the
    claim's test and the row.
    """
    verifier = pre.deploy_contract(code=Op.STOP)
    # Short enough that the calldata floor does not hide what is charged.
    key = make_key(32)
    account = fund_default_code_account(pre)
    set_keystore(pre, full_row(account, key, verifier))
    before = pre[account]
    assert before is not None
    succeeds = operation == "is_valid_signature"
    if succeeds:
        data = is_valid_signature_data(SIGNED_HASH, key)
    elif operation == "vouch":
        data = vouch_data(1, name=key)
    else:
        raise ValueError(operation)
    delegate_access = Op.BALANCE.with_metadata(address_warm=False)
    intrinsic = fork.transaction_intrinsic_cost_calculator()
    execution = (
        intrinsic(calldata=data, return_cost_deducted_prior_execution=True)
        + delegate_access.gas_cost(fork)
        + claim_gas(fork)
        + row_read_gas(fork)
    )
    floor = fork.transaction_data_floor_cost_calculator()(data=data)
    assert execution > floor
    tx = Transaction(
        sender=pre.fund_eoa(),
        to=account,
        data=data,
        gas_limit=2 * BUDGET,
        expected_receipt=TransactionReceipt(
            status=int(succeeds), cumulative_gas_used=execution
        ),
    )
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=[tx])],
        post={account: Account(balance=before.balance)},
    )
