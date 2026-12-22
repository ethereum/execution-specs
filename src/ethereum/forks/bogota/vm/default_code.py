"""
Keys and calls of the protocol default code.

The default code stands in for the code of an account that has none, and of
an account whose ECDSA-disabled delegation names [`DEFAULT_ACCOUNT`][da]. It
is evaluated natively: it is not EVM code, and no account holds it.

It authenticates an account with a **key**: a verifier, together with the
`key` of a claim under that verifier, which a proof frame of the transaction
has to prove. The key of an account without code is its secp256k1 key. An
account delegated to the default code holds its keys as rows of the
Keystore, a contract at [`KEYSTORE`][ks] that wallets share, and a frame or
a call names the one it uses (see [`account_key`][ak]).

Frames run the default code through the operations in
[`frame_interpreter`][fi]. A call to an account delegated to the default code
is answered by [`answer_call`][ac].

[da]: ref:ethereum.forks.bogota.transactions.frame_transaction.DEFAULT_ACCOUNT
[ks]: ref:ethereum.forks.bogota.transactions.frame_transaction.KEYSTORE
[ak]: ref:ethereum.forks.bogota.vm.default_code.account_key
[fi]: ref:ethereum.forks.bogota.vm.frame_interpreter
[ac]: ref:ethereum.forks.bogota.vm.default_code.answer_call
"""  # noqa: E501

from typing import Final, Optional, Tuple

from ethereum_types.bytes import Bytes, Bytes4, Bytes32
from ethereum_types.numeric import U256

from ethereum.crypto.hash import Hash32, Hash40, keccak256, shake256
from ethereum.state import Address
from ethereum.trace import (
    PrecompileEnd,
    PrecompileStart,
    StorageRead,
    evm_trace,
)
from ethereum.utils.byte import left_pad_zero_bytes, right_pad_zero_bytes

from ..state_tracker import (
    TransactionState,
    get_account,
    get_code,
    get_storage,
    set_vouch_storage,
)
from ..transactions.frame_transaction import (
    DEFAULT_ACCOUNT,
    ERC1271_SELECTOR,
    KEYSTORE,
    MAX_CLAIM_FIELD_LENGTH,
    MIN_CLAIM_FIELD_LENGTH,
    SIGNATURE_HASH_LENGTHS,
    VOUCH_DATA_LENGTH,
    VOUCH_SELECTOR,
    encode_claim,
    proves_claim,
)
from . import Evm, TransactionEnvironment
from .eoa_delegation import ECDSA_DISABLED_DELEGATION_MARKER, NULL_ADDRESS
from .exceptions import Revert, WriteInStaticContext
from .gas import GasCosts, charge_gas
from .protocol_verifiers import SECP256K1_VERIFIER_ADDRESS, address_key

KEYSTORE_ROWS_POSITION: Final[U256] = U256(2)
"""
Storage position of the Keystore's mapping of rows, from which the slot of
each row is derived (see [`keystore_row_slot`][rs]).

[rs]: ref:ethereum.forks.bogota.vm.default_code.keystore_row_slot
"""

KEYSTORE_ROW_CONFIG_LENGTH: Final[int] = 12
"""
Length, in bytes, of the `config` that leads a row of the Keystore, before
the verifier's address. Only a zero `config` makes the row a full key.
"""

CALL_MESSAGE_PREFIX: Final[bytes] = b"\x19\x00"
"""
Bytes that lead the preimage of a call message (see [`call_message`][cm]).
They keep it apart from the preimage of a signature hash, which starts with
the transaction type.

[cm]: ref:ethereum.forks.bogota.vm.default_code.call_message
"""

ERC1271_INVALID_SIGNATURE: Final[Bytes4] = Bytes4(b"\xff\xff\xff\xff")
"""
Value that `isValidSignature` returns for a signature that is not valid.
"""


def is_delegated_to_default_code(
    tx_state: TransactionState, address: Address
) -> bool:
    """
    Check whether `address` is _delegated to the default code_: its code is
    the ECDSA-disabled delegation indicator naming [`DEFAULT_ACCOUNT`][da].

    [da]: ref:ethereum.forks.bogota.transactions.frame_transaction.DEFAULT_ACCOUNT
    """  # noqa: E501
    code = get_code(tx_state, get_account(tx_state, address).code_hash)
    return code == ECDSA_DISABLED_DELEGATION_MARKER + DEFAULT_ACCOUNT


def keystore_key_id(key: Bytes) -> Bytes32:
    """
    Return the id that stands for `key` in the Keystore: the key itself if
    it is one word long, and its hash otherwise.
    """
    if len(key) == Bytes32.LENGTH:
        return Bytes32(key)
    return Bytes32(keccak256(key))


def keystore_row_slot(account: Address, key_id: Bytes32) -> Bytes32:
    """
    Return the Keystore's storage slot that holds the row of `account` for
    `key_id`.
    """
    rows_of_id = keccak256(key_id + KEYSTORE_ROWS_POSITION.to_be_bytes32())
    return Bytes32(keccak256(left_pad_zero_bytes(account, 32) + rows_of_id))


def read_keystore(evm: Evm, slot: Bytes32) -> Bytes32:
    """
    Read a storage slot of the Keystore, without calling the contract.

    The frame or call pays the warm or cold access of the account and of the
    slot in one charge, and both are warm afterwards. If it cannot cover the
    sum, it halts and nothing is read.
    """
    if KEYSTORE in evm.accessed_addresses:
        access_gas_cost = GasCosts.WARM_ACCESS
    else:
        access_gas_cost = GasCosts.COLD_ACCOUNT_ACCESS
    if (KEYSTORE, slot) in evm.accessed_storage_keys:
        access_gas_cost += GasCosts.WARM_ACCESS
    else:
        access_gas_cost += GasCosts.COLD_STORAGE_ACCESS
    charge_gas(evm, access_gas_cost)

    evm.accessed_addresses.add(KEYSTORE)
    evm.accessed_storage_keys.add((KEYSTORE, slot))
    row = get_storage(evm.tx_env.state, KEYSTORE, slot)
    evm_trace(evm, StorageRead(KEYSTORE, slot))
    return row.to_be_bytes32()


def keystore_verifier(evm: Evm, key: Bytes) -> Optional[Address]:
    """
    Return the verifier that the current account's row for `key` names, or
    `None` if the account holds no full row for it.

    A row is one word, `config || verifier`. It is a full key only if its
    `config` is zero, and a zero verifier is no row. A `key` outside the
    bounds of a claim's `key` has no row, and nothing is read for it.
    """
    if not MIN_CLAIM_FIELD_LENGTH <= len(key) <= MAX_CLAIM_FIELD_LENGTH:
        return None
    slot = keystore_row_slot(evm.current_target, keystore_key_id(key))
    row = read_keystore(evm, slot)
    config = row[:KEYSTORE_ROW_CONFIG_LENGTH]
    verifier = Address(row[KEYSTORE_ROW_CONFIG_LENGTH:])
    if any(config) or verifier == NULL_ADDRESS:
        return None
    return verifier


def account_key(evm: Evm, name: Bytes) -> Optional[Tuple[Address, Bytes]]:
    """
    Return the key of the current account that `name` names: a verifier, and
    the `key` of a claim under that verifier. Return `None` if `name` names
    no key of the account.

    For an account delegated to the default code, `name` is the key, and the
    account's row for it in the Keystore gives the verifier (see
    [`keystore_verifier`][kv]). Such an account may hold several keys. An
    account without code has one, which the empty `name` names: the verifier
    is the secp256k1 protocol verifier, and the key is the account's address,
    left-padded.

    [kv]: ref:ethereum.forks.bogota.vm.default_code.keystore_verifier
    """
    account = evm.current_target
    if is_delegated_to_default_code(evm.tx_env.state, account):
        verifier = keystore_verifier(evm, name)
        if verifier is None:
            return None
        return verifier, name
    if len(name) == 0:
        return SECP256K1_VERIFIER_ADDRESS, address_key(account)
    return None


def proves_message(
    tx_env: TransactionEnvironment,
    verifier: Address,
    key: Bytes,
    message: Hash40,
) -> bool:
    """
    Check whether the transaction proves `key` over `message` under
    `verifier`: some proof frame proves the claim of `key` over the whole
    `message` or over the hash of the shorter length that it starts with, as
    `HASCLAIM` tests each (see [`proves_claim`][pc]). The verifier decides
    which of the two lengths it accepts.

    A transaction of another type has no proof frames and proves nothing.

    [pc]: ref:ethereum.forks.bogota.transactions.frame_transaction.proves_claim
    """
    frame_context = tx_env.frame_context
    if frame_context is None:
        return False

    return any(
        proves_claim(
            frame_context.tx,
            frame_context.signature_hash_40,
            verifier=Bytes32(address_key(verifier)),
            claim=encode_claim(key, Bytes(message[:length])),
        )
        for length in SIGNATURE_HASH_LENGTHS
    )


def proves_key(
    tx_env: TransactionEnvironment, verifier: Address, key: Bytes
) -> bool:
    """
    Check whether the frame transaction proves `key` under `verifier` over
    its own signature hash (see [`proves_message`][pm]).

    [pm]: ref:ethereum.forks.bogota.vm.default_code.proves_message
    """
    frame_context = tx_env.frame_context
    assert frame_context is not None
    return proves_message(
        tx_env, verifier, key, frame_context.signature_hash_40
    )


def proves_account_key(evm: Evm, name: Bytes) -> bool:
    """
    Check whether the frame transaction proves the key of the current
    account that `name` names (see [`account_key`][ak] and
    [`proves_key`][pk]). Reading a row of the Keystore charges the frame,
    and raises if the frame cannot cover it.

    [ak]: ref:ethereum.forks.bogota.vm.default_code.account_key
    [pk]: ref:ethereum.forks.bogota.vm.default_code.proves_key
    """
    named_key = account_key(evm, name)
    if named_key is None:
        return False
    verifier, key = named_key
    return proves_key(evm.tx_env, verifier, key)


def call_message(account: Address, data: Bytes) -> Hash40:
    """
    Return the message that a key of `account` signs to authorize a call
    with `data`.

    It covers the account, since one key can be a row of several accounts. It
    is hashed as the signature hash is, so that a verifier that signs
    transactions for the account can also sign its calls.
    """
    preimage = CALL_MESSAGE_PREFIX + account + data
    return Hash40(shake256(preimage, Hash40.LENGTH))


def proves_call(evm: Evm, name: Bytes, data: Bytes) -> bool:
    """
    Check whether the transaction proves a call to the current account with
    `data`: the key that `name` names, over the [`call_message`][cm] of
    `data`.

    Unlike a proof over the signature hash, this one is not bound to its
    transaction. Any other transaction can carry it again.

    [cm]: ref:ethereum.forks.bogota.vm.default_code.call_message
    """
    named_key = account_key(evm, name)
    if named_key is None:
        return False
    verifier, key = named_key
    message = call_message(evm.current_target, data)
    return proves_message(evm.tx_env, verifier, key, message)


def is_valid_signature(evm: Evm) -> bool:
    """
    Check the signature that a call to `isValidSignature` of [ERC-1271] asks
    the current account about.

    The call's data is the selector and the ABI encoding of a hash and of a
    byte string. The byte string carries no signature: it names the key, and
    the signature is in a proof frame of the transaction, over the call
    message of the hash (see [`proves_call`][pc]). Data that is too short for
    the byte string it declares, or that places it elsewhere than right
    behind the two arguments, holds no valid signature.

    [ERC-1271]: https://eips.ethereum.org/EIPS/eip-1271
    [pc]: ref:ethereum.forks.bogota.vm.default_code.proves_call
    """
    # The selector, the hash, the offset and the length of the name.
    data = evm.call_data
    hash_start = len(ERC1271_SELECTOR)
    offset_start = hash_start + 32
    length_start = offset_start + 32
    name_start = length_start + 32
    if len(data) < name_start:
        return False
    offset = U256.from_be_bytes(data[offset_start:length_start])
    if offset != U256(length_start - hash_start):
        return False
    name_length = int(U256.from_be_bytes(data[length_start:name_start]))
    if len(data) < name_start + name_length:
        return False

    name = Bytes(data[name_start : name_start + name_length])
    signed_hash = Hash32(data[hash_start:offset_start])
    return proves_call(evm, name, signed_hash)


def write_vouch(evm: Evm, data: Bytes) -> None:
    """
    Set the current account's [EIP-8565] vouch storage at the key in `data`,
    the input of a vouch operation, to the value after it, as the `VOUCH`
    instruction does and for its gas. A zero value clears the vouch.

    [EIP-8565]: https://eips.ethereum.org/EIPS/eip-8565
    """
    charge_gas(evm, GasCosts.OPCODE_VOUCH)
    key_start = len(VOUCH_SELECTOR)
    value_start = key_start + 32
    set_vouch_storage(
        evm.tx_env.state,
        evm.current_target,
        Bytes32(data[key_start:value_start]),
        U256.from_be_bytes(data[value_start:VOUCH_DATA_LENGTH]),
    )


def answer_vouch(evm: Evm) -> None:
    """
    Perform the vouch operation for a call to the current account.

    Anyone can make the call, so its data has to be proven under the key that
    follows it (see [`proves_call`][pc]). A call with too little data, or one
    that is not proven, reverts. A static call halts, as the `VOUCH`
    instruction does.

    [pc]: ref:ethereum.forks.bogota.vm.default_code.proves_call
    """
    data = evm.call_data
    if len(data) < VOUCH_DATA_LENGTH:
        raise Revert
    if evm.is_static:
        raise WriteInStaticContext
    charge_gas(evm, GasCosts.DEFAULT_CODE_CALL_CLAIM)
    name = Bytes(data[VOUCH_DATA_LENGTH:])
    if not proves_call(evm, name, Bytes(data[:VOUCH_DATA_LENGTH])):
        raise Revert
    write_vouch(evm, data)


def answer_call(evm: Evm) -> None:
    """
    Answer a call to the current account, which is delegated to the default
    code.

    The default code answers `isValidSignature` of [ERC-1271], with the
    value that the ERC defines for the outcome of
    [`is_valid_signature`][vs], and performs the vouch operation (see
    [`answer_vouch`][av]). Any other call succeeds as a call to empty code.

    An answer is traced as a precompile at the default account, since it is
    native code as well.

    [ERC-1271]: https://eips.ethereum.org/EIPS/eip-1271
    [vs]: ref:ethereum.forks.bogota.vm.default_code.is_valid_signature
    [av]: ref:ethereum.forks.bogota.vm.default_code.answer_vouch
    """
    if evm.call_data[: len(ERC1271_SELECTOR)] == ERC1271_SELECTOR:
        evm_trace(evm, PrecompileStart(DEFAULT_ACCOUNT))
        charge_gas(evm, GasCosts.DEFAULT_CODE_CALL_CLAIM)
        answer = ERC1271_INVALID_SIGNATURE
        if is_valid_signature(evm):
            answer = ERC1271_SELECTOR
        evm.output = right_pad_zero_bytes(answer, 32)
        evm_trace(evm, PrecompileEnd())
    elif evm.call_data[: len(VOUCH_SELECTOR)] == VOUCH_SELECTOR:
        evm_trace(evm, PrecompileStart(DEFAULT_ACCOUNT))
        answer_vouch(evm)
        evm_trace(evm, PrecompileEnd())
