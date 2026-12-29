"""
Build spec objects and call spec functions the same way on every fork.

Each fork is a full copy of the one before, so names and signatures drift
between them. This module is the one place that knows how they differ, and
the one bridge from the framework's transactions to the spec's.
"""

import dataclasses
import inspect
from types import ModuleType, SimpleNamespace, UnionType
from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Optional,
    Set,
    Tuple,
    Union,
    get_args,
    get_origin,
)

from ethereum_rlp import rlp
from ethereum_types.bytes import Bytes, Bytes0, Bytes32
from ethereum_types.numeric import U256, FixedUnsigned, Uint
from execution_testing import Transaction, TransactionType
from execution_testing.forks import Fork

import ethereum.exceptions
from ethereum.crypto.hash import keccak256
from ethereum.state import EMPTY_CODE_HASH, Account, Address
from ethereum.state_mpt import State
from ethereum_spec_tools.forks import Hardfork

# The spec's class for each EIP-2718 transaction type. Forks before typed
# transactions name their only class `Transaction`.
TYPE_BYTES = {
    "Transaction": TransactionType.LEGACY,
    "LegacyTransaction": TransactionType.LEGACY,
    "AccessListTransaction": TransactionType.ACCESS_LIST,
    "FeeMarketTransaction": TransactionType.BASE_FEE,
    "BlobTransaction": TransactionType.BLOB_TRANSACTION,
    "SetCodeTransaction": TransactionType.SET_CODE,
    "FrameTransaction": TransactionType.FRAME,
}
# EIP-8141: a frame transaction is a list of frames, with no recipient,
# value, data or gas limit of its own, and its receipt lists its frames.
# The properties of a transaction that makes one call leave it out.
FRAME_TYPES = frozenset({TransactionType.FRAME})
SINGLE_CALL_TYPES = [ty for ty in TransactionType if ty not in FRAME_TYPES]

# Spec field names that the framework spells differently.
FRAMEWORK_FIELD_NAMES = {
    "gas": "gas_limit",
    "y_parity": "v",
    "authorizations": "authorization_list",
    "account": "address",
    "slots": "storage_keys",
}


class _NoZero:
    """A field `zeroed` could not fill, which fails on any use."""

    def __repr__(self) -> str:
        return "NO_ZERO"

    def __getattr__(self, name: str) -> Any:
        raise AttributeError(f"a field `zeroed` could not fill has no {name}")

    def __bool__(self) -> bool:
        raise TypeError("a field `zeroed` could not fill has no truth value")


NO_ZERO = _NoZero()


def _zero_value(field_type: Any) -> Any:
    # A `NewType` is its supertype at run time.
    while hasattr(field_type, "__supertype__"):
        field_type = field_type.__supertype__
    origin = get_origin(field_type)
    if origin in (UnionType, Union):
        options = get_args(field_type)
        if type(None) in options:
            return None
        field_type = options[0]
        origin = get_origin(field_type)
    if origin in (tuple, list, set, dict):
        return origin()
    if isinstance(field_type, type) and issubclass(field_type, bool):
        return False
    if isinstance(field_type, type) and issubclass(
        field_type, (FixedUnsigned, Uint)
    ):
        return field_type(0)
    length = getattr(field_type, "LENGTH", None)
    if length is not None:
        return field_type(b"\x00" * length)
    if isinstance(field_type, type) and issubclass(field_type, bytes):
        return field_type(b"")
    # No zero to invent, such as for another dataclass: the caller's to set.
    return NO_ZERO


def zeroed(
    cls: Any, where_present: Optional[Dict[str, Any]] = None, **overrides: Any
) -> Any:
    """
    Build a dataclass with every field zero or empty except `overrides`.

    An override must name a field, so a misspelled or renamed one fails.
    `where_present` holds values for fields only some forks have. A field
    with no zero value, such as a nested dataclass, is left as `NO_ZERO`,
    which fails as soon as the spec uses it.
    """
    names = {f.name for f in dataclasses.fields(cls)}
    unknown = sorted(set(overrides) - names)
    if unknown:
        raise TypeError(f"{cls.__name__} has no field {unknown}")
    values = {
        name: value
        for name, value in (where_present or {}).items()
        if name in names
    }
    values.update(overrides)
    for f in dataclasses.fields(cls):
        if f.name not in values:
            values[f.name] = _zero_value(f.type)
    return cls(**values)


def block_state_with(
    tracker: ModuleType,
    address: bytes,
    *,
    nonce: int,
    balance: int,
    code: bytes = b"",
) -> Any:
    """
    Return a block's state over an empty pre-state, holding one account as
    an earlier transaction of the block left it.
    """
    block_state = tracker.BlockState(pre_state=State())
    add_account(block_state, address, nonce=nonce, balance=balance, code=code)
    return block_state


def add_account(
    block_state: Any,
    address: bytes,
    *,
    nonce: int,
    balance: int,
    code: bytes = b"",
) -> None:
    """Write an account and its code into a block's state."""
    code_hash = keccak256(code) if code else EMPTY_CODE_HASH
    block_state.account_writes[Address(address)] = Account(
        nonce=Uint(nonce), balance=U256(balance), code_hash=code_hash
    )
    if code:
        block_state.code_writes[code_hash] = Bytes(code)


def transaction_types(transactions: ModuleType) -> Tuple[type, ...]:
    """Return every transaction class of a fork."""
    return get_args(transactions.Transaction) or (transactions.Transaction,)


def single_call_types(fork: Fork) -> List[int]:
    """Return the transaction types of a fork that make one call."""
    return [ty for ty in fork.tx_types() if ty not in FRAME_TYPES]


def single_call_classes(transactions: ModuleType) -> Tuple[type, ...]:
    """Return the transaction classes of a fork that make one call."""
    return tuple(
        tx_type
        for tx_type in transaction_types(transactions)
        if type_byte(tx_type) not in FRAME_TYPES
    )


def type_byte(tx_type: type) -> int:
    """Return the EIP-2718 type byte of a transaction class."""
    return TYPE_BYTES[tx_type.__name__]


def _spec_value(field_type: Any, value: Any) -> Any:
    origin = get_origin(field_type)
    if origin is tuple:
        item_type, _ = get_args(field_type)
        return tuple(_spec_value(item_type, item) for item in value or ())
    if origin in (UnionType, Union):
        # Only `to` is a union: empty for a contract creation.
        assert set(get_args(field_type)) == {Bytes0, Address}, field_type
        return Bytes0(b"") if value is None else Address(value)
    if dataclasses.is_dataclass(field_type):
        return _spec_object(field_type, value)
    if issubclass(field_type, (FixedUnsigned, Uint)):
        return field_type(int(value))
    return field_type(bytes(value))


def _spec_object(cls: Any, framework_object: Any) -> Any:
    return cls(
        **{
            field.name: _spec_value(
                field.type,
                getattr(
                    framework_object,
                    FRAMEWORK_FIELD_NAMES.get(field.name, field.name),
                ),
            )
            for field in dataclasses.fields(cls)
        }
    )


def spec_transaction(transactions: ModuleType, tx: Transaction) -> Any:
    """Return the spec's copy of a framework transaction."""
    (tx_type,) = (
        tx_type
        for tx_type in transaction_types(transactions)
        if type_byte(tx_type) == tx.ty
    )
    return _spec_object(tx_type, tx)


def spec_authorization(fork_types: ModuleType, authorization: Any) -> Any:
    """Return the spec's copy of a framework EIP-7702 authorization."""
    return _spec_object(fork_types.Authorization, authorization)


def validate_authorization(
    vm: ModuleType, block_env: Any, tx_env: Any, authorization: Any
) -> Tuple[Optional[Address], Set[Address]]:
    """
    Check one EIP-7702 authorization, and return its authority, or None if
    it is invalid, with the addresses the check warmed.

    Some forks warm the authority in the message's accessed addresses, and
    later ones collect it in a set of its own.
    """
    validate = vm.eoa_delegation.validate_authorization
    accessed: Set[Address] = set()
    if "message" not in inspect.signature(validate).parameters:
        return validate(block_env, tx_env, accessed, authorization), accessed
    message = zeroed(
        vm.Message,
        block_env=block_env,
        tx_env=tx_env,
        accessed_addresses=accessed,
    )
    return validate(message, authorization), accessed


def encode_transaction(transactions: ModuleType, tx: Any) -> bytes:
    """Return a transaction's encoding, with its type byte if it has one."""
    encode = getattr(transactions, "encode_transaction", None)
    encoded = tx if encode is None else encode(tx)
    return encoded if isinstance(encoded, bytes) else rlp.encode(encoded)


def transaction_hash(transactions: ModuleType, tx: Any) -> bytes:
    """Return a transaction's hash, the hash of its encoding."""
    encode = getattr(transactions, "encode_transaction", None)
    return transactions.get_transaction_hash(
        tx if encode is None else encode(tx)
    )


def decode_transaction(
    transactions: ModuleType, encoded: bytes, *, legacy_from_bytes: bool
) -> Any:
    """
    Decode a transaction encoded by `encode_transaction`.

    A fork with `legacy_from_bytes` has the spec read a legacy transaction
    from its bytes. On an earlier fork the block's own RLP decoding yields
    a legacy transaction, so the spec's function is never handed one.
    """
    if not hasattr(transactions, "decode_transaction"):
        return rlp.decode_to(transactions.Transaction, encoded)
    if encoded[0] >= 0xC0 and not legacy_from_bytes:
        # An RLP list: a legacy transaction.
        return rlp.decode_to(transactions.LegacyTransaction, encoded)
    return transactions.decode_transaction(Bytes(encoded))


def sender_of(transactions: ModuleType, tx: Any) -> Address:
    """
    Recover a transaction's sender, after the EIP-155 chain id check that
    forks with one run first.
    """
    if hasattr(transactions, "chain_id"):
        transactions.chain_id(tx)
    return transactions.recover_sender(tx)


def exception_named(spec: Hardfork, name: str) -> type:
    """Return a fork's exception class, or a shared one like InvalidBlock."""
    fork_exceptions = spec.module("exceptions")
    if hasattr(fork_exceptions, name):
        return getattr(fork_exceptions, name)
    return getattr(ethereum.exceptions, name)


def validate_tx(transactions: ModuleType, tx: Any, sender: bytes) -> None:
    """Validate `tx` as sent by `sender`, on forks that take a sender."""
    validate = transactions.validate_transaction
    if "sender" in inspect.signature(validate).parameters:
        validate(tx, Address(sender))
    else:
        validate(tx)


def validate_header(fork: ModuleType, parent: Any, header: Any) -> None:
    """
    Validate `header` against `parent`, on forks that read the parent from
    the chain as well as on those that take it directly.
    """
    validate = fork.validate_header
    if "chain" in inspect.signature(validate).parameters:
        chain = SimpleNamespace(blocks=[SimpleNamespace(header=parent)])
        validate(chain, header)
    else:
        validate(parent, header)


def set_storage(
    block_state: Any, address: bytes, key: int, value: int
) -> None:
    """Write a storage slot into a block's state."""
    slots = block_state.storage_writes.setdefault(Address(address), {})
    slots[Bytes32(key.to_bytes(32, "big"))] = U256(value)


def gas_meter(gas: ModuleType, gas_left: int, state_gas: int = 0) -> Any:
    """
    Return an EIP-8037 meter holding `gas_left` and a reservoir of
    `state_gas`. A fork with frame transactions keeps the reservoir in an
    object of its own, which a frame's meter goes without.
    """
    levels: Dict[str, Any] = {
        "state_gas_left": Uint(state_gas),
        "state_gas_baseline": Uint(state_gas),
    }
    if not hasattr(gas, "StateGasReservoir"):
        return gas.GasMeter(gas_left=Uint(gas_left), **levels)
    reservoir = gas.StateGasReservoir(**levels)
    return gas.GasMeter(gas_left=Uint(gas_left), reservoir=reservoir)


def state_gas_left(meter: Any) -> int:
    """Return what is left in a meter's state gas reservoir."""
    reservoir = meter.reservoir if hasattr(meter, "reservoir") else meter
    return int(reservoir.state_gas_left)


def call_environment(
    vm: ModuleType,
    *,
    recipient: bytes,
    is_create: bool = False,
    value: int = 0,
    data: bytes = b"",
    **tx_fields: Any,
) -> Any:
    """
    Return the environment of a transaction that calls `recipient`, or
    creates it. The call is described on the environment
    itself, and from frame transactions on in a context it holds.
    """
    call: Dict[str, Any] = {
        "recipient": Address(recipient),
        "is_create": is_create,
        "data": Bytes(data),
        "value": U256(value),
    }
    if not hasattr(vm, "TopLevelContext"):
        return zeroed(vm.TransactionEnvironment, **call, **tx_fields)
    context = vm.TopLevelContext(**call)
    return zeroed(
        vm.TransactionEnvironment, top_level_context=context, **tx_fields
    )


def call_of(tx_env: Any) -> Any:
    """Return where a transaction's environment describes its call."""
    if hasattr(tx_env, "top_level_context"):
        return tx_env.top_level_context
    return tx_env


def create_evm(spec: Hardfork, block_env: Any, tx_env: Any, meter: Any) -> Any:
    """Build the top frame of the call `tx_env` describes."""
    build = spec.module("vm.interpreter").create_evm
    if hasattr(tx_env, "top_level_context"):
        return build(block_env, tx_env, tx_env.top_level_context, meter)
    return build(block_env, tx_env, meter)


def run_code(
    spec: Hardfork,
    block_state: Any,
    code: bytes,
    *,
    caller: bytes,
    address: bytes,
    gas: int,
    state_gas: int = 0,
    warm_addresses: Iterable[bytes] = (),
    warm_storage_keys: Iterable[int] = (),
) -> SimpleNamespace:
    """
    Run `code` as the account at `address`, called by `caller` with no
    value or data, and return how the frame ended: its `error`, the
    `gas_left`, the `state_gas_left`, the `refund` it earned and its
    `stack`.
    """
    vm = spec.module("vm")
    interpreter = spec.module("vm.interpreter")
    tracker = spec.module("state_tracker")
    target = Address(address)
    accessed_addresses = {Address(a) for a in warm_addresses}
    accessed_storage_keys = {
        (target, Bytes32(key.to_bytes(32, "big"))) for key in warm_storage_keys
    }
    tx_state = tracker.TransactionState(parent=block_state)
    block_env = zeroed(vm.BlockEnvironment, state=block_state)

    if hasattr(interpreter, "create_evm"):
        # EIP-8037: the frame's gas is a meter with a state gas reservoir.
        meter = gas_meter(spec.module("vm.gas"), gas, state_gas)
        tx_env = call_environment(
            vm,
            recipient=target,
            origin=Address(caller),
            state=tx_state,
            access_list_addresses=accessed_addresses,
            access_list_storage_keys=accessed_storage_keys,
        )
        evm = interpreter.process_call(
            create_evm(spec, block_env, tx_env, meter)
        )
        return SimpleNamespace(
            error=evm.error,
            gas_left=int(meter.gas_left),
            state_gas_left=state_gas_left(meter),
            refund=int(meter.refund_counter),
            stack=[int(item) for item in evm.stack],
        )

    tx_env = zeroed(
        vm.TransactionEnvironment, origin=Address(caller), state=tx_state
    )
    message = zeroed(
        vm.Message,
        # EIP-2929 brought warm and cold access, and the flag came with
        # `DELEGATECALL`.
        where_present={
            "should_transfer_value": False,
            "accessed_addresses": {
                target,
                Address(caller),
                *accessed_addresses,
            },
            "accessed_storage_keys": accessed_storage_keys,
        },
        block_env=block_env,
        tx_env=tx_env,
        caller=Address(caller),
        target=target,
        current_target=target,
        code_address=target,
        gas=Uint(gas),
        code=Bytes(code),
        parent_evm=None,
    )
    evm = interpreter.process_message(message)
    return SimpleNamespace(
        error=evm.error,
        gas_left=int(evm.gas_left),
        state_gas_left=0,
        refund=int(evm.refund_counter),
        stack=[int(item) for item in evm.stack],
    )
