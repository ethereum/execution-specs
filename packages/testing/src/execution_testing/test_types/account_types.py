"""Account-related types for Ethereum tests."""

import copy
import functools
import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum, auto
from hashlib import sha256
from types import ModuleType
from typing import (
    Any,
    ClassVar,
    Dict,
    ItemsView,
    Iterator,
    List,
    Literal,
    Optional,
    Self,
    Set,
    Tuple,
)

import ethereum.state as spec_state
import ethereum.state_mpt as spec_state_mpt
import py_lean_pq
from cryptography.hazmat.primitives.asymmetric import ec
from ethereum.crypto.hash import Hash32
from ethereum.crypto.hash import keccak256 as spec_keccak256
from ethereum_types.bytes import Bytes as SpecBytes
from ethereum_types.bytes import Bytes20
from ethereum_types.numeric import U256, Bytes32, Uint
from pydantic import Field, PrivateAttr, model_validator
from spec256k1 import PrivateKey

from execution_testing.base_types import (
    LEANSPHINCS_VERIFIER,
    SECP256K1_VERIFIER,
    Address,
    Bytes,
    CamelModel,
    FixedSizeBytes,
    Hash,
    HashInt,
    Number,
    Signer,
    StateCommitment,
    Storage,
    StorageRootType,
    ZeroPaddedHexNumber,
)
from execution_testing.base_types import (
    Account as BaseAccount,
)
from execution_testing.base_types import Alloc as BaseAlloc
from execution_testing.base_types.conversions import (
    BytesConvertible,
    FixedSizeBytesConvertible,
    NumberConvertible,
)
from execution_testing.forks.delegation_designation import (
    DelegationDesignation,
)

from .balance_expectations import (
    BalanceExpression,
    FeeRecipientTerm,
    PostStateContext,
)
from .incremental_trie import IncrementalStateTrie
from .p256 import p256_sign
from .utils import keccak256


class _Phase(Enum):
    """
    Lifecycle phase of an `Alloc` instance used as a `PreState`.

    See `Alloc` for the rules each phase enforces.
    """

    CONSTRUCTION = auto()
    """
    Free mutations on `self.root` are allowed. Caches derived from it are
    rebuilt when it changes.
    """
    LIVE = auto()
    """Cache built; only `apply_diff` may mutate."""
    FROZEN = auto()
    """No mutations are allowed."""


class EOA(Address, Signer):
    """
    An Externally Owned Account (EOA) is an account controlled by a private
    key.

    The EOA is defined by its address and (optionally) by its corresponding
    private key.
    """

    proof_verifier: ClassVar[Address] = SECP256K1_VERIFIER
    signature_length: ClassVar[int] = 65
    """Length of a secp256k1 signature: `v || r || s`."""

    key: Hash | None
    nonce: Number

    def __new__(
        cls,
        address: "FixedSizeBytesConvertible | Address | EOA | None" = None,
        *,
        key: FixedSizeBytesConvertible | None = None,
        nonce: NumberConvertible = 0,
    ) -> "EOA":
        """Init the EOA."""
        if address is None:
            if key is None:
                raise ValueError(
                    "impossible to initialize EOA without address"
                )
            private_key = PrivateKey(Hash(key))
            public_key = private_key.public_key
            address = Address(
                keccak256(public_key.format(compressed=False)[1:])[32 - 20 :]
            )
        elif isinstance(address, EOA):
            return address
        instance = super(EOA, cls).__new__(cls, address)
        instance.key = Hash(key) if key is not None else None
        instance.nonce = Number(nonce)
        return instance

    def sign_message(self, message: Hash) -> Bytes:
        """
        Sign `message` with secp256k1 and return `v || r || s`, with `v` in
        `{0, 1}`.
        """
        if self.key is None:
            raise ValueError(f"EOA {Address(self)} has no key to sign with")
        signature = PrivateKey(self.key).sign_recoverable(bytes(message))
        return Bytes(bytes([signature[64]]) + signature[0:64])

    def get_nonce(self) -> Number:
        """Return current nonce of the EOA and increments it by one."""
        nonce = self.nonce
        self.nonce = Number(nonce + 1)
        return nonce

    def copy(self) -> Self:
        """Return copy of the EOA."""
        return self.__class__(Address(self), key=self.key, nonce=self.nonce)


class P256Signer(Address, Signer):
    """
    A NIST P-256 (secp256r1) private key, identified by the address its
    public key hashes to: `keccak256(qx || qy)[12:]`.

    Signs the proofs of EIP-8141 proof frames for a contract verifier: no
    protocol verifier checks P-256 signatures, so a proof frame for this
    signer must name its verifier as `target`. A P256 key cannot
    authorize a transaction through the default code, so an account using
    it needs code of its own.
    """

    proof_verifier: ClassVar[Optional[Address]] = None
    signature_length: ClassVar[int] = 128
    """Length of a P256 signature: `r || s || qx || qy`."""

    key: Hash
    public_key: Bytes
    """The uncompressed public key `qx || qy`."""

    def __new__(
        cls,
        key: FixedSizeBytesConvertible,
        *,
        label: str | None = None,
    ) -> "P256Signer":
        """Derive the signer's address from `key`."""
        private_key = Hash(key)
        public_key = _p256_public_key(private_key)
        instance = super(P256Signer, cls).__new__(
            cls, keccak256(public_key)[12:], label=label
        )
        instance.key = private_key
        instance.public_key = public_key
        return instance

    def __getnewargs_ex__(self) -> Tuple[Tuple[Hash], Dict[str, Any]]:
        """
        Rebuild the signer from its key when copied or pickled, since its
        bytes are the derived address, not the key `__new__` expects.
        """
        return (self.key,), {"label": self.label}

    def sign_message(self, message: Hash) -> Bytes:
        """
        Sign `message` with deterministic (RFC 6979) ECDSA and return
        `r || s || qx || qy`, with `s` normalized to the lower half of the
        curve order.
        """
        return Bytes(bytes(p256_sign(bytes(message), self.key)))


class LeanSphincsKey(Hash, Signer):
    """
    A leanSPHINCS key grown from a 32-byte seed, identified by the hash
    of its public key, `keccak256(PK.seed || PK.root)`, which is the `key`
    of its claims.

    Signs the proofs of EIP-8141 proof frames for the leanSPHINCS
    verifier. A leanSPHINCS key cannot authorize a transaction through the
    default code, so an account using it needs code of its own.
    """

    proof_verifier: ClassVar[Address] = LEANSPHINCS_VERIFIER
    signature_length: ClassVar[int] = 5682
    """Length of a leanSPHINCS proof: `pk || signature`."""

    seed: Hash
    """The seed the key is grown from, which is its secret key."""

    public_key: Bytes
    """The public key `PK.seed || PK.root`."""

    def __new__(cls, seed: FixedSizeBytesConvertible) -> "LeanSphincsKey":
        """Derive the key's public key, and from it the key, from `seed`."""
        secret = Hash(seed)
        public_key = Bytes(_lean_sphincs_secret_key(bytes(secret)).public_key)
        instance = super(LeanSphincsKey, cls).__new__(
            cls, keccak256(public_key)
        )
        instance.seed = secret
        instance.public_key = public_key
        return instance

    def __getnewargs__(self) -> Tuple[Hash]:
        """
        Rebuild the key from its seed when copied or pickled, since its
        bytes are the hash of the public key, not the seed `__new__`
        expects.
        """
        return (self.seed,)

    def sign_message(self, message: Hash) -> Bytes:
        """
        Sign `message` and return `pk || signature`. The scheme signs a
        message four bytes longer than a hash, so the signature is over
        `message` followed by four zero bytes.
        """
        return Bytes(
            self.public_key + self.signature(bytes(message) + bytes(4))
        )

    def signature(self, message: bytes) -> Bytes:
        """
        Return the signature of `message`, a message of the scheme's own
        length, without the public key; leanSPHINCS signing is
        deterministic.
        """
        secret_key = _lean_sphincs_secret_key(bytes(self.seed))
        return Bytes(secret_key.sign(bytes(message)))


@functools.lru_cache(maxsize=None)
def _lean_sphincs_secret_key(seed: bytes) -> py_lean_pq.SphincsSecretKey:
    """
    Return the leanSPHINCS secret key grown from `seed`.

    Growing the key is slow, and a `LeanSphincsKey` needs it when it is
    built, each time it is copied and each time it signs, so the keys are
    cached by seed.
    """
    return py_lean_pq.SphincsSecretKey.from_seed(seed)


def _p256_public_key(key: Hash) -> Bytes:
    private_key = ec.derive_private_key(
        int.from_bytes(key, "big"), ec.SECP256R1()
    )
    numbers = private_key.public_key().public_numbers()
    return Bytes(numbers.x.to_bytes(32, "big") + numbers.y.to_bytes(32, "big"))


class AllocGroupHash(FixedSizeBytes[8]):  # type: ignore
    """Class that helps represent hashes used to group allocs."""

    @classmethod
    def from_preimage(cls, x: str | bytes) -> "AllocGroupHash":
        """
        Perform a hash (sha256) then truncate the output to get the alloc
        hash.
        """
        if isinstance(x, str):
            x = x.encode("utf-8")
        return cls(sha256(x).digest()[:8])

    def __xor__(self, other: "int | AllocGroupHash") -> "AllocGroupHash":
        """
        Alloc hashes are usually combination of multiple inputs via
        XOR operation.
        """
        if isinstance(other, int):
            other = AllocGroupHash(other)
        return AllocGroupHash(
            bytes(a ^ b for a, b in zip(self, other, strict=True))
        )


class Account(BaseAccount):
    """State associated with an address."""

    nonce_change: int = Field(0, exclude=True)
    """
    Used to specify a expectation of increment or decrement in the nonce by the
    post-state assertions.
    """
    balance_change: BalanceExpression = Field(
        default_factory=BalanceExpression, exclude=True
    )
    """
    Used to specify a expectation of increment or decrement in balance by the
    post-state assertions.

    Accepts an integer, or an expression combining integers with fee terms
    (`GasFee`, `Tip`, `BlobFee`, `BlockReward`) that are resolved against
    the block in which each transaction landed.
    """

    NONEXISTENT: ClassVar[None] = None
    """
    Sentinel object used to specify when an account should not exist in the
    state.
    """

    model_config = {
        **CamelModel.model_config,
        "frozen": True,
    }

    @model_validator(mode="after")
    def _absolute_or_relative(self) -> Self:
        """Reject expecting both an absolute value and a change."""
        for absolute, relative in (
            ("nonce", "nonce_change"),
            ("balance", "balance_change"),
        ):
            if (
                absolute in self.model_fields_set
                and relative in self.model_fields_set
            ):
                raise ValueError(
                    f"`{absolute}` and `{relative}` are mutually exclusive"
                )
        return self

    @dataclass(kw_only=True)
    class NonceMismatchError(Exception):
        """
        Test expected a certain nonce value for an account but a different
        value was found.
        """

        address: Address
        want: int | None
        got: int | None

        def __init__(
            self,
            address: Address,
            want: int | None,
            got: int | None,
            *args: Any,
        ) -> None:
            """
            Initialize the exception with the address, wanted and got values.
            """
            super().__init__(args)
            self.address = address
            self.want = want
            self.got = got

        def __str__(self) -> str:
            """Print exception string."""
            label_str = ""
            if self.address.label is not None:
                label_str = f" ({self.address.label})"
            return (
                f"unexpected nonce for account {self.address}{label_str}: "
                + f"want {self.want}, got {self.got}"
            )

    @dataclass(kw_only=True)
    class BalanceMismatchError(Exception):
        """
        Test expected a certain balance for an account but a different value
        was found.
        """

        address: Address
        want: int | None
        got: int | None
        expectation: str | None

        def __init__(
            self,
            address: Address,
            want: int | None,
            got: int | None,
            *args: Any,
            expectation: str | None = None,
        ) -> None:
            """
            Initialize the exception with the address, wanted and got values.
            """
            super().__init__(args)
            self.address = address
            self.want = want
            self.got = got
            self.expectation = expectation

        def __str__(self) -> str:
            """Print exception string."""
            label_str = ""
            if self.address.label is not None:
                label_str = f" ({self.address.label})"
            expectation_str = ""
            if self.expectation is not None:
                expectation_str = f" ({self.expectation})"
            return (
                f"unexpected balance for account {self.address}{label_str}: "
                + f"want {self.want}{expectation_str}, got {self.got}"
            )

    @dataclass(kw_only=True)
    class CodeMismatchError(Exception):
        """
        Test expected a certain bytecode for an account but a different one was
        found.
        """

        address: Address
        want: bytes | None
        got: bytes | None

        def __init__(
            self,
            address: Address,
            want: bytes | None,
            got: bytes | None,
            *args: Any,
        ) -> None:
            """
            Initialize the exception with the address, wanted and got values.
            """
            super().__init__(args)
            self.address = address
            self.want = want
            self.got = got

        def __str__(self) -> str:
            """Print exception string."""
            label_str = ""
            if self.address.label is not None:
                label_str = f" ({self.address.label})"
            return (
                f"unexpected code for account {self.address}{label_str}: "
                f"want {self.want.hex() if self.want else self.want}, "
                f"got {self.got.hex() if self.got else self.got}"
            )

    def check_alloc(
        self,
        *,
        address: Address,
        pre_account: Self | BaseAccount | None,
        account: Self | BaseAccount,
        context: PostStateContext,
    ) -> None:
        """
        Check the returned alloc against an expected account in post state.

        Balance and nonce changes are relative to `pre_account`, which is
        treated as empty when `None`. Fee terms in `balance_change` are
        resolved against `context`. Raises exception on failure.
        """
        if pre_account is None:
            pre_account = Account()

        if "nonce" in self.model_fields_set:
            want_nonce = self.nonce
            if want_nonce != account.nonce:
                raise Account.NonceMismatchError(
                    address=address,
                    want=want_nonce,
                    got=account.nonce,
                )

        if "nonce_change" in self.model_fields_set:
            want_nonce = ZeroPaddedHexNumber(
                pre_account.nonce + self.nonce_change
            )
            if want_nonce != account.nonce:
                raise Account.NonceMismatchError(
                    address=address,
                    want=want_nonce,
                    got=account.nonce,
                )

        if "balance" in self.model_fields_set:
            want_balance = self.balance
            if want_balance != account.balance:
                raise Account.BalanceMismatchError(
                    address=address,
                    want=want_balance,
                    got=account.balance,
                )

        if "balance_change" in self.model_fields_set:
            for _, term in self.balance_change.terms:
                if isinstance(term, FeeRecipientTerm):
                    term.check_recipient(address, context)
            want_balance = ZeroPaddedHexNumber(
                pre_account.balance + self.balance_change.resolve(context)
            )
            if want_balance != account.balance:
                raise Account.BalanceMismatchError(
                    address=address,
                    want=want_balance,
                    got=account.balance,
                    expectation=(
                        f"pre {pre_account.balance} + ({self.balance_change})"
                    ),
                )

        if "code" in self.model_fields_set:
            if self.code != account.code:
                raise Account.CodeMismatchError(
                    address=address,
                    want=self.code,
                    got=account.code,
                )

        if "storage" in self.model_fields_set:
            self.storage.must_be_equal(address=address, other=account.storage)

    def expects_only_changes(self) -> bool:
        """
        Return whether this account only expects changes relative to the
        pre-state (`balance_change` and/or `nonce_change`).
        """
        return bool(self.model_fields_set) and self.model_fields_set <= {
            "balance_change",
            "nonce_change",
        }

    def __bool__(self) -> bool:
        """Return True on a non-empty account."""
        return any((self.nonce, self.balance, self.code, self.storage))

    def hash(self) -> Hash:
        """Return the hash of the account given its properties."""
        data = self.model_dump(mode="json")
        blob = json.dumps(
            data,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return Hash(hashlib.sha256(blob).digest())

    @classmethod
    def with_code(cls, code: BytesConvertible) -> Self:
        """Create account with provided `code` and nonce of `1`."""
        return cls(nonce=1, code=code)

    @classmethod
    def merge(
        cls,
        account_1: Dict | Self | None,
        account_2: Dict | Self | None,
    ) -> Self:
        """Create a merged account from two sources."""

        def to_kwargs_dict(account: Dict | Self | None) -> Dict:
            if account is None:
                return {}
            if isinstance(account, dict):
                return account
            elif isinstance(account, cls):
                return account.model_dump(exclude_unset=True)
            raise TypeError(
                f"Unexpected type for account merge: {type(account)}"
            )

        kwargs = to_kwargs_dict(account_1)
        kwargs.update(to_kwargs_dict(account_2))

        return cls(**kwargs)


def _spec_account(account: Account) -> spec_state.Account:
    """Return the spec-side counterpart of `account`, without its storage."""
    code = bytes(account.code) if account.code else b""
    return spec_state.Account(
        nonce=Uint(int(account.nonce)),
        balance=U256(int(account.balance)),
        code_hash=spec_keccak256(code) if code else spec_state.EMPTY_CODE_HASH,
    )


class Alloc(BaseAlloc):
    """
    Allocation of accounts in the state, pre and post test execution.

    Doubles as a `PreState` provider for the spec's state transition: once
    any `PreState` method is called the instance transitions from
    `CONSTRUCTION` to `LIVE` (the code-hash → bytes cache is built) and
    further free mutations via `__setitem__`/`__delitem__` are rejected.
    The only mutation entry point in `LIVE` is `apply_diff`, which patches
    `self.root` and updates the caches in lockstep. `freeze` locks the
    allocation for read-only assertion use.

    Accounts are replaced, never mutated in place: `apply_diff` builds new
    `Account`s and structural copies share account objects. The derived
    caches (code store and incremental state trie) notice an account that
    was added, removed or replaced, but not an in-place write such as
    `alloc[address].storage[key] = value` made after a state root was
    computed or the allocation was copied.
    """

    root: Dict[Address, Account | None] = Field(  # type: ignore[assignment]
        default_factory=dict, validate_default=True
    )

    _phase: _Phase = PrivateAttr(default=_Phase.CONSTRUCTION)
    _code_store: Dict[Hash32, SpecBytes] = PrivateAttr(default_factory=dict)
    _state_commitment: StateCommitment | None = PrivateAttr(default=None)
    """
    Commitment scheme this allocation's state root is computed under.

    Unset by default: it must be seeded from the accompanying fork before any
    state-root computation.
    """
    _derived_from: Dict[Address, "Account | None"] | None = PrivateAttr(
        default=None
    )
    """
    The `root` that `_code_store` and `_state_trie` were derived from.

    Accounts are replaced rather than mutated, so the comparison with `root`
    is cheap and detects any account added, removed or replaced since.
    """
    _state_trie: IncrementalStateTrie | None = PrivateAttr(default=None)
    """
    Incremental MPT of `root`, built on first use, advanced by `apply_diff`
    and shared with structural copies.
    """
    _pending_state_trie: (
        Tuple[spec_state.BlockDiff, IncrementalStateTrie] | None
    ) = PrivateAttr(default=None)
    """Trie computed by `compute_state_root`, for `apply_diff` to reuse."""
    _zero_storage_addresses: List[Address] = PrivateAttr(default_factory=list)
    """Accounts in `root` holding zero storage values, for `apply_diff`."""
    _genesis_accounts: Literal["absent", "seeded", "deferred"] = PrivateAttr(
        default="absent"
    )
    """
    Where the accounts the fork allocates at genesis come from: already in
    the allocation (`seeded`), added by the spec when it builds the genesis
    (`deferred`), or nowhere (`absent`).
    """
    _declared_empty_accounts: Set[Address] = PrivateAttr(default_factory=set)
    """Empty accounts the test placed in the allocation on purpose."""

    @dataclass(kw_only=True)
    class UnexpectedAccountError(Exception):
        """Unexpected account found in the allocation."""

        address: Address
        account: Account | None

        def __str__(self) -> str:
            """Print exception string."""
            return (
                f"unexpected account in allocation {self.address}: "
                f"{self.account}"
            )

    @dataclass(kw_only=True)
    class MissingAccountError(Exception):
        """Expected account not found in the allocation."""

        address: Address

        def __str__(self) -> str:
            """Print exception string."""
            return f"Account missing from allocation {self.address}"

    @dataclass(kw_only=True)
    class CollisionError(Exception):
        """Different accounts at the same address."""

        address: Address
        account_1: Account | None
        account_2: Account | None

        def to_json(self) -> Dict[str, Any]:
            """Dump to json object."""
            return {
                "address": self.address.hex(),
                "account_1": self.account_1.model_dump(mode="json")
                if self.account_1 is not None
                else None,
                "account_2": self.account_2.model_dump(mode="json")
                if self.account_2 is not None
                else None,
            }

        @classmethod
        def from_json(cls, obj: Dict[str, Any]) -> Self:
            """Parse from a json dict."""
            return cls(
                address=Address(obj["address"]),
                account_1=Account.model_validate(obj["account_1"])
                if obj["account_1"] is not None
                else None,
                account_2=Account.model_validate(obj["account_2"])
                if obj["account_2"] is not None
                else None,
            )

        def __str__(self) -> str:
            """Print exception string."""
            return (
                "Overlapping key defining different accounts detected:\n"
                f"{json.dumps(self.to_json(), indent=2)}"
            )

    class KeyCollisionMode(Enum):
        """Mode for handling key collisions when merging allocations."""

        ERROR = auto()
        OVERWRITE = auto()

    @classmethod
    def merge(
        cls,
        alloc_1: "Alloc",
        alloc_2: "Alloc",
        key_collision_mode: KeyCollisionMode = KeyCollisionMode.OVERWRITE,
        state_commitment: StateCommitment | None = None,
    ) -> "Alloc":
        """Return merged allocation of two sources."""
        overlapping_keys = alloc_1.root.keys() & alloc_2.root.keys()
        if overlapping_keys:
            if key_collision_mode == cls.KeyCollisionMode.ERROR:
                raise Exception(
                    f"Overlapping keys detected: "
                    f"{[key.hex() for key in overlapping_keys]}"
                )
        merged = alloc_1.model_copy(deep=True)

        for address, other_account in alloc_2.root.items():
            merged_account = Account.merge(merged.get(address), other_account)
            if merged_account:
                merged[address] = merged_account
            elif address in merged:
                merged.root.pop(address, None)

        if state_commitment is not None:
            merged.migrate_state_commitment(state_commitment)
        else:
            # By default, state commitment of the second alloc takes precedence
            merged.migrate_state_commitment(alloc_2.state_commitment())
        return merged

    def __iter__(self) -> Iterator[Address]:  # type: ignore [override]
        """Return iterator over the allocation."""
        return iter(self.root)

    def items(self) -> ItemsView[Address, Account | None]:
        """Return iterator over the allocation items."""
        return self.root.items()

    def __getitem__(
        self, address: Address | FixedSizeBytesConvertible
    ) -> Account | None:
        """Return account associated with an address."""
        if not isinstance(address, Address):
            address = Address(address)
        return self.root[address]

    def __setitem__(
        self,
        address: Address | FixedSizeBytesConvertible,
        account: Account | None,
    ) -> None:
        """Set account associated with an address."""
        self._require_construction("__setitem__")
        if not isinstance(address, Address):
            address = Address(address)
        self.root[address] = account

    def __delitem__(
        self, address: Address | FixedSizeBytesConvertible
    ) -> None:
        """Delete account associated with an address."""
        self._require_construction("__delitem__")
        if not isinstance(address, Address):
            address = Address(address)
        self.root.pop(address, None)

    def __eq__(self, other: object) -> bool:
        """Return True if both allocations are equal."""
        if not isinstance(other, Alloc):
            return False
        return self.root == other.root

    def __contains__(
        self, address: Address | FixedSizeBytesConvertible
    ) -> bool:
        """Check if an account is in the allocation."""
        if not isinstance(address, Address):
            address = Address(address)
        return address in self.root

    def get(self, address: Address) -> Account | None:
        """Get an account if it's present in the allocation, otherwise None."""
        account = self.root.get(address)
        if not account:
            return None
        return account

    def update_account(
        self, address: Address | FixedSizeBytesConvertible, **fields: Any
    ) -> None:
        """
        Replace the given fields of an account already in the allocation,
        keeping the rest unchanged.
        """
        account = self.get(Address(address))
        if account is None:
            raise ValueError(f"No account at {Address(address)} to update.")
        self[address] = account.copy(**fields)

    @property
    def genesis_accounts(self) -> Literal["absent", "seeded", "deferred"]:
        """Return where the fork's genesis accounts come from."""
        return self._genesis_accounts

    def with_genesis_accounts(self) -> Self:
        """
        Have the spec add the accounts the fork allocates at genesis beneath
        this allocation, for one built outside the `pre` fixture.
        """
        self._genesis_accounts = "deferred"
        return self

    def empty_accounts(self) -> List[Address]:
        """Return list of addresses of empty accounts."""
        return [
            address for address, account in self.root.items() if not account
        ]

    def undeclared_empty_accounts(self) -> List[Address]:
        """
        Return the addresses of empty accounts the test did not place in the
        allocation on purpose.
        """
        return [
            address
            for address in self.empty_accounts()
            if address not in self._declared_empty_accounts
        ]

    def state_root(self) -> Hash:
        """Return state root of the allocation."""
        state_module = self._state_module()
        if state_module is spec_state_mpt:
            return Hash(self._incremental_state_trie().root())
        return Hash(state_module.state_root(self._materialize_state()))

    def verify_post_alloc(
        self,
        *,
        pre_alloc: Self | BaseAlloc,
        got_alloc: Self | BaseAlloc,
        context: PostStateContext,
    ) -> None:
        """
        Verify that the allocation matches the expected post in the test.

        `pre_alloc` is the state before any transaction executed, and
        `context` records where each transaction landed; both are used to
        resolve balance and nonce changes. Raises exception on unexpected
        values.
        """
        assert isinstance(got_alloc, Alloc), (
            f"got_alloc is not an Alloc: {got_alloc}"
        )
        for address, account in self.root.items():
            if account is None:
                # Account must not exist
                got_account = got_alloc.root.get(address)
                if got_account is not None:
                    raise Alloc.UnexpectedAccountError(
                        address=address, account=got_account
                    )
            else:
                assert isinstance(account, Account)
                pre_account = pre_alloc.get(address=address)
                if address in got_alloc.root:
                    got_account = got_alloc.root[address]
                    assert isinstance(got_account, Account)
                elif account.expects_only_changes() and pre_account is None:
                    # An account that was empty before and is absent after
                    # is still empty, which is what a zero change expects.
                    got_account = Account()
                else:
                    raise Alloc.MissingAccountError(address=address)
                account.check_alloc(
                    address=address,
                    pre_account=pre_account,
                    account=got_account,
                    context=context,
                )

    def get_alloc_grouping_hash(self) -> AllocGroupHash | None:
        """
        Return the grouping hash if the allocation belongs to a particular
        group, otherwise `None`.

        Method can be overloaded by other implementations of the Alloc to
        return the appropriate group.
        """
        return None

    def calculate_diff(self, base_alloc: "Alloc") -> "Alloc":
        """
        Calculate the state difference between self and a base.

        Returns an Alloc containing only the accounts that:
        - Changed between base and self (balance, nonce, storage, code)
        - Were created during test execution (new accounts)
        - Were deleted during test execution (represented as None)

        Args:
            base_alloc: Genesis pre-allocation state

        Returns:
            Alloc containing only the state differences for efficient storage

        """
        diff: Dict[Address, Account | None] = {}
        base_root = base_alloc.root

        for address, post_account in self.root.items():
            genesis_account = base_root.get(address)

            # Account shared with the base, as after `structural_copy`
            if genesis_account is post_account:
                continue

            # Account was deleted (exists in genesis but not in post)
            if genesis_account is not None and post_account is None:
                diff[address] = None

            # Account was created (doesn't exist in genesis but exists in post)
            elif genesis_account is None and post_account is not None:
                diff[address] = post_account

            # Account was modified (exists in both but different)
            elif genesis_account != post_account:
                diff[address] = post_account

            # Account unchanged - don't include in diff

        # Account was deleted (exists in genesis only)
        for address, genesis_account in base_root.items():
            if genesis_account is not None and address not in self.root:
                diff[address] = None

        return Alloc(diff)

    # ------------------------------------------------------------------
    # PreState protocol implementation
    # ------------------------------------------------------------------

    def _require_construction(self, operation: str) -> None:
        """Reject mutations once the allocation has left construction."""
        if self._phase is not _Phase.CONSTRUCTION:
            raise RuntimeError(
                f"{operation} not allowed: Alloc is in phase "
                f"{self._phase.name}. Mutate via apply_diff during LIVE, "
                f"or call freeze() to lock the allocation."
            )

    def _build_cache(self) -> None:
        """
        Derive the code-hash → bytes cache and the zero-storage list from
        `self.root` and drop the state trie, unless they were already
        derived from the same accounts.
        """
        if self._derived_from is not None and self._derived_from == self.root:
            return
        self._code_store = {spec_state.EMPTY_CODE_HASH: SpecBytes(b"")}
        self._zero_storage_addresses = []
        for address, account in self.root.items():
            if account is None:
                continue
            if any(int(value) == 0 for value in account.storage.root.values()):
                self._zero_storage_addresses.append(address)
            code = bytes(account.code) if account.code else b""
            if not code:
                continue
            self._code_store[spec_keccak256(code)] = SpecBytes(code)
        self._state_trie = None
        self._pending_state_trie = None
        self._derived_from = dict(self.root)

    def _incremental_state_trie(self) -> IncrementalStateTrie:
        """Return the incremental MPT of `self.root`, building it if needed."""
        self._build_cache()
        if self._state_trie is None:
            trie = IncrementalStateTrie.build(
                (
                    bytes(address),
                    _spec_account(account),
                    {
                        int(key).to_bytes(32, "big"): int(value)
                        for key, value in account.storage.root.items()
                    },
                )
                for address, account in self.root.items()
                if account is not None
            )
            # Encode every node now, so that copies sharing the trie only
            # re-encode the paths their blocks touch.
            trie.root()
            self._state_trie = trie
        return self._state_trie

    def structural_copy(self) -> Self:
        """
        Return a copy to execute blocks against, cheaper than a deep copy.

        The copy shares account objects and the state trie with `self`.
        `apply_diff` replaces accounts instead of mutating them and the trie
        is immutable, so separate account maps, code stores and private
        attributes are enough to keep the two apart.
        """
        if self._state_commitment in (None, StateCommitment.MPT):
            # Callers like `T8N` seed the commitment on the copy only, so
            # share a trie unless `self` is committed to another scheme.
            self._incremental_state_trie()
        else:
            self._build_cache()
        copied = self.model_copy(update={"root": dict(self.root)})
        # `RootModel.__copy__` leaves the copy sharing the private attribute
        # dict of `self`, so give it its own: shallow copies, except for the
        # derived state, which is shared or reset. TODO: rely on
        # `model_copy` once pydantic/pydantic#13989 is released.
        derived = {
            "_derived_from": self._derived_from,
            "_state_trie": self._state_trie,
            "_pending_state_trie": None,
        }
        own_private: Dict[str, Any] = self.__pydantic_private__ or {}
        private = {
            name: derived[name] if name in derived else copy.copy(value)
            for name, value in own_private.items()
        }
        object.__setattr__(copied, "__pydantic_private__", private)
        return copied

    def _ensure_live(self) -> None:
        """Transition from `CONSTRUCTION` to `LIVE`, building the cache."""
        if self._phase is _Phase.CONSTRUCTION:
            self._build_cache()
            self._phase = _Phase.LIVE

    def _state_module(self) -> ModuleType:
        """
        Return the spec state module implementing `self._state_commitment`.
        """
        if self._state_commitment is None:
            raise ValueError(
                "Alloc state commitment is unset; seed it from the "
                "accompanying fork."
            )
        if self._state_commitment is StateCommitment.MPT:
            return spec_state_mpt
        raise NotImplementedError("State commitment type not yet implemented.")

    def _materialize_state(self) -> spec_state.PreState:
        """
        Build a spec-side `PreState` mirror of `self.root` using the
        implementation module for this allocation's commitment scheme.

        Used for state roots under commitments that have no incremental
        trie. The materialized state is not retained.
        """
        mod = self._state_module()
        state: spec_state.PreState = mod.State()
        for address, account in self.root.items():
            if account is None:
                continue
            addr = Bytes20(address)
            code = bytes(account.code) if account.code else b""
            if code:
                code_hash = mod.store_code(state, code)
            else:
                code_hash = spec_state.EMPTY_CODE_HASH
            mod.set_account(
                state,
                addr,
                spec_state.Account(
                    nonce=Uint(int(account.nonce)),
                    balance=U256(int(account.balance)),
                    code_hash=code_hash,
                ),
            )
            for key_hi, value_hi in account.storage.root.items():
                value_int = int(value_hi)
                if value_int == 0:
                    continue
                mod.set_storage(
                    state,
                    addr,
                    Bytes32(int(key_hi).to_bytes(32, "big")),
                    U256(value_int),
                )
        return state

    def get_account_optional(
        self, address: Bytes20
    ) -> Optional[spec_state.Account]:
        """
        Return the spec-side `Account` at `address`, or `None`.

        Conforms to `ethereum.state.PreState.get_account_optional`.
        """
        self._ensure_live()
        account = self.root.get(Address(address))
        if account is None:
            return None
        return _spec_account(account)

    def get_storage(self, address: Bytes20, key: Bytes32) -> U256:
        """
        Return the storage value at `key` for `address`, or `U256(0)`.

        Conforms to `ethereum.state.PreState.get_storage`.
        """
        self._ensure_live()
        account = self.root.get(Address(address))
        if account is None:
            return U256(0)
        key_int = int.from_bytes(bytes(key), "big")
        value_hi = account.storage.root.get(HashInt(key_int))
        if value_hi is None:
            return U256(0)
        return U256(int(value_hi))

    def get_code(self, code_hash: Hash32) -> SpecBytes:
        """
        Return the bytecode for `code_hash`.

        Conforms to `ethereum.state.PreState.get_code`.
        """
        self._ensure_live()
        if code_hash == spec_state.EMPTY_CODE_HASH:
            return SpecBytes(b"")
        return self._code_store[code_hash]

    def compute_state_root(self, block_diff: spec_state.BlockDiff) -> Hash32:
        """
        Compute the state root after applying `block_diff` to the
        pre-state.

        Conforms to `ethereum.state.PreState.compute_state_root`.
        """
        self._ensure_live()
        if self._state_module() is not spec_state_mpt:
            return self._materialize_state().compute_state_root(block_diff)
        trie = self._incremental_state_trie().with_diff(block_diff)
        self._pending_state_trie = (block_diff, trie)
        return trie.root()

    # ------------------------------------------------------------------
    # Lifecycle: apply_diff and freeze
    # ------------------------------------------------------------------

    def apply_diff(self, diff: spec_state.BlockDiff) -> None:
        """
        Apply a `BlockDiff` to mutate the allocation in place.

        The only mutation entry point in the `LIVE` phase. Writes bypass
        `__setitem__` intentionally — `_code_store` is updated additively
        in lockstep with `self.root`, and the state trie is advanced with
        them.
        """
        if self._phase is _Phase.FROZEN:
            raise RuntimeError("apply_diff not allowed: Alloc is FROZEN")
        if self._phase is _Phase.CONSTRUCTION:
            raise RuntimeError(
                "apply_diff not allowed in CONSTRUCTION: the allocation "
                "has not been used as a PreState yet, so its cache is not "
                "built. Trigger a PreState method (or hand it to a "
                "BlockState) before calling apply_diff."
            )

        # Rebuild the caches if `root` was changed outside `apply_diff`.
        self._build_cache()
        state_trie = None
        if self._state_trie is not None:
            pending = self._pending_state_trie
            if pending is not None and pending[0] == diff:
                state_trie = pending[1]
            else:
                state_trie = self._state_trie.with_diff(diff)

        for code_hash, code in diff.code_changes.items():
            self._code_store[Hash32(code_hash)] = SpecBytes(code)

        # `model_copy` skips the validator that freezes an `Account`'s
        # storage, so each storage swapped in below is frozen explicitly.
        for address in diff.storage_clears:
            addr = Address(address)
            current = self.root.get(addr)
            if current is not None and current.storage.root:
                self.root[addr] = current.model_copy(
                    update={"storage": Storage(root={}).freeze()}
                )

        for address, spec_account in diff.account_changes.items():
            addr = Address(address)
            if spec_account is None:
                self.root.pop(addr, None)
                continue
            code_hash = Hash32(spec_account.code_hash)
            if code_hash == spec_state.EMPTY_CODE_HASH:
                code = SpecBytes(b"")
            else:
                code = self._code_store[code_hash]
            existing = self.root.get(addr)
            existing_storage = (
                existing.storage if existing is not None else Storage(root={})
            )
            self.root[addr] = Account(
                nonce=int(spec_account.nonce),
                balance=int(spec_account.balance),
                code=code,
                storage=existing_storage,
            )

        for address, slots in diff.storage_changes.items():
            addr = Address(address)
            account = self.root.get(addr)
            if account is None:
                continue
            merged: Dict[HashInt, HashInt] = dict(account.storage.root)
            for key, value in slots.items():
                key_int = HashInt(int.from_bytes(bytes(key), "big"))
                value_int = int(value)
                if value_int == 0:
                    merged.pop(key_int, None)
                else:
                    merged[key_int] = HashInt(value_int)
            self.root[addr] = account.model_copy(
                update={"storage": Storage(root=merged).freeze()}
            )

        # Drop zero-valued storage entries carried over from the
        # pre-state. Ethereum treats an absent slot as zero, so a literal
        # `{0x00: 0x00}` pair from the pre-state JSON would otherwise
        # survive into the post-state dump and produce noise the
        # spec-state-backed pipeline never had (the spec's `set_storage`
        # drops zeros on insert). The diff never adds zeros, so only
        # accounts that held them before can hold them now.
        for addr in self._zero_storage_addresses:
            account = self.root.get(addr)
            if account is None or not account.storage.root:
                continue
            cleaned = {
                key: value
                for key, value in account.storage.root.items()
                if int(value) != 0
            }
            if len(cleaned) != len(account.storage.root):
                self.root[addr] = account.model_copy(
                    update={"storage": Storage(root=cleaned).freeze()}
                )

        self._derived_from = dict(self.root)
        self._state_trie = state_trie
        self._pending_state_trie = None
        self._zero_storage_addresses = []

    def freeze(self) -> None:
        """Lock the allocation: no further mutations allowed."""
        self._phase = _Phase.FROZEN

    def state_commitment(self) -> StateCommitment | None:
        """
        Return the commitment scheme this allocation is committed under, or
        `None` if it has not been seeded from a fork yet.
        """
        return self._state_commitment

    def migrate_state_commitment(
        self, commitment: StateCommitment | None
    ) -> None:
        """
        Switch the commitment scheme used to compute the state root.
        """
        if self._phase is _Phase.FROZEN:
            raise RuntimeError(
                "migrate_state_commitment not allowed: Alloc is FROZEN"
            )
        self._state_commitment = commitment

    def deterministic_deploy_contract(
        self,
        *,
        deploy_code: BytesConvertible,
        salt: Hash | int = 0,
        initcode: BytesConvertible | None = None,
        storage: Storage | StorageRootType | None = None,
        label: str | None = None,
    ) -> Address:
        """
        Deploy a contract to the allocation at a deterministic location
        using a deterministic deployment proxy.

        The initcode is not executed during test filling; it is executed only
        when the tests run on live networks. Therefore, if the initcode
        performs modifications to the storage, these must be specified using
        the `storage` parameter.

        Args:
            deploy_code: Contract code to deploy.
            salt: Salt to use for deterministic deployment.
            initcode: Initcode to use for deterministic deployment.
                      If `None`, the initcode is derived from `deploy_code`.
            storage: The expected storage state of the deployed contract after
                     initcode execution.
            label: Label to use for the contract.

        """
        raise NotImplementedError(
            "deterministic_deploy_contract is not implemented in the base "
            "class"
        )

    def deploy_contract(
        self,
        code: BytesConvertible,
        *,
        storage: Storage | StorageRootType | None = None,
        balance: NumberConvertible = 0,
        nonce: NumberConvertible = 1,
        address: Address | None = None,
        label: str | None = None,
        stub: str | None = None,
    ) -> Address:
        """Deploy a contract to the allocation."""
        raise NotImplementedError(
            "deploy_contract is not implemented in the base class"
        )

    def stub_eoa(self, label: str) -> EOA:
        """Return the EOA for a key-bearing stub."""
        raise NotImplementedError(
            "stub_eoa is not implemented in the base class"
        )

    def fund_eoa(
        self,
        amount: NumberConvertible | None = None,
        label: str | None = None,
        storage: Storage | None = None,
        code: BytesConvertible | None = None,
        delegation: Address | Literal["Self"] | None = None,
        nonce: NumberConvertible | None = None,
        delegation_designation: DelegationDesignation | None = None,
    ) -> EOA:
        """
        Add a previously unused EOA to the pre-alloc with the balance specified
        by `amount`.

        With `delegation`, the account's code is `delegation_designation`
        followed by the delegate's address. Without it, the pre-alloc's
        default designation applies, which the
        `with_all_delegation_designations` marker parametrizes.
        """
        raise NotImplementedError(
            "fund_eoa is not implemented in the base class"
        )

    def fund_address(
        self,
        address: Address,
        amount: NumberConvertible,
        *,
        minimum_balance: bool = False,
    ) -> None:
        """
        Fund an address with a given amount.

        Add a funded account to the pre-allocation.
        The address must not already exist in the pre-allocation. To set the
        balance of an account, use the `amount` parameter in `fund_eoa()` or
        the `balance` parameter in `deploy_contract()` at creation time.

        Args:
            address: Address to fund
            amount: Amount to fund in Wei
            minimum_balance: If set to True, account will be checked to have a
                minimum balance of `amount` and only fund if the balance is
                insufficient

        """
        raise NotImplementedError(
            "fund_address is not implemented in the base class"
        )

    def nonexistent_account(self) -> Address:
        """
        Return the address of a previously unused nonexistent account.

        The address is guaranteed to not be a precompile or a system contract.
        No account is created — it remains nonexistent in the pre-state.
        """
        raise NotImplementedError(
            "nonexistent_account is not implemented in the base class"
        )

    def empty_account(self, address: Address | None = None) -> Address:
        """
        Add an empty account to the pre-state and return its address.

        The account exists but has zero nonce, zero balance, no code and no
        storage, which is what EIP-161 calls empty. Only forks before Paris
        allow it (EIP-7523). `address` places it at a given address.
        """
        raise NotImplementedError(
            "empty_account is not implemented in the base class"
        )

    def expect_account_state(
        self,
        addresses: Address | Sequence[Address],
        *,
        is_existing_account: bool = True,
        is_contract: bool = False,
        min_balance: int | None = None,
        code_prefix: bytes | None = None,
    ) -> None:
        """
        Register start-block expectation(s) for predeployed account(s).

        Accepts a single address or a range; labels ride on the addresses
        themselves. Used only by fill-stateful; ignored by other
        allocations.
        """

    def verify_deployed_accounts(self, block_number: int) -> None:
        """
        Verify predeployed-account expectations at block_number.

        No-op unless fill-stateful allocation.
        """
