"""
EIP-8483: Post-Quantum Material Registration.

Predeploy contracts with which the execution address of a validator or a
builder registers post-quantum material for it (or, for validators, queues a
PoP-less consolidation), queuing the requests as EIP-7685 requests. Neither
contract charges a fee (non-system calls require `msg.value == 0` and there is
no fee getter); registrations carry a role-separated leanXMSS proof of
possession at any leaf index, which the contracts verify via `STATICCALL` to
the standalone leanXMSS verifier before queuing. See `contracts/README.md`.

https://eips.ethereum.org/EIPS/eip-8483
"""

from typing import Any, ClassVar, List, Mapping, Self, Type

from pydantic import Field, field_validator, model_validator

from execution_testing.base_types import (
    Address,
    BLSPublicKey,
    CamelModel,
    FixedSizeBytes,
    HexNumber,
)
from execution_testing.base_types import Bytes as EtBytes

from ....base_fork import BaseFork, SystemCallPhase
from ....bytecode import load_contract_bytecode, load_contract_resource
from ....requests import (
    QueuedSystemContractRequest,
    SystemContractRequest,
)

# EIP-7997 CREATE2 deployment addresses from `ethereum/sys-asm#64`, matching
# the salts and init code in `*_factory_deploy.json`. Changing the verifier
# salt or init code changes its address, which changes both queue runtimes and
# their CREATE2 addresses too.
LEANXMSS_VERIFIER_PREDEPLOY_ADDRESS = (
    0xF6CC809047689A1ADF3CEE4F53D6F1AA980C8483
)
LEANXMSS_VERIFIER_PREDEPLOY_BYTECODE = load_contract_bytecode(
    __name__, "leanxmss_verifier.bin"
)

VALIDATOR_PQ_REGISTRATION_REQUEST_PREDEPLOY_ADDRESS = (
    0x49712D0F0EB49256E45299F9B50F1DF6080A8483
)
VALIDATOR_PQ_REGISTRATION_REQUEST_PREDEPLOY_BYTECODE = load_contract_bytecode(
    __name__, "validator_pq_registration_request.bin"
)

BUILDER_PQ_REGISTRATION_REQUEST_PREDEPLOY_ADDRESS = (
    0x6314E499445033FC9CD5FACDDE35275E550B8483
)
BUILDER_PQ_REGISTRATION_REQUEST_PREDEPLOY_BYTECODE = load_contract_bytecode(
    __name__, "builder_pq_registration_request.bin"
)

# 32 zero bytes at the start of `pq_data` mark a validator consolidation.
CONSOLIDATION_PREFIX = bytes(32)

# Block access list items allowed on top of those the block gas limit pays
# for, to absorb the items of system calls.
BAL_SYSTEM_ITEMS = 12_000


class LeanXmssPublicKey(FixedSizeBytes[40]):  # type: ignore
    """A leanXMSS public key: 20-byte parameter followed by 20-byte root."""

    pass


class ValidatorPQData(FixedSizeBytes[80]):  # type: ignore
    """
    80-byte validator payload: in a registration, a 40-byte leanXMSS public
    key (whose first 32 bytes are not all zero) followed by 40 unsigned bytes;
    in a consolidation, 32 zero bytes followed by the 48-byte target validator
    BLS public key.
    """

    pass


class LeanXmssSignature(FixedSizeBytes[2264]):  # type: ignore
    """
    A leanXMSS signature: 4-byte big-endian leaf index followed by
    `R (20) || 80 chains (1600) || 32 siblings (640)`.
    """

    pass


class LeanXmssProofOfPossession(CamelModel):
    """
    A leanXMSS proof of possession: a signature by `xmss_pubkey` that binds
    it to `bls_pubkey`, one role domain, and one chain.
    """

    bls_pubkey: BLSPublicKey
    xmss_pubkey: LeanXmssPublicKey
    signature: LeanXmssSignature


class LeanXmssProofVectors(CamelModel):
    """Role-separated proofs of possession signed for one chain."""

    chain_id: HexNumber
    validator_proofs: List[LeanXmssProofOfPossession]
    builder_proofs: List[LeanXmssProofOfPossession]


_VECTORS = LeanXmssProofVectors.model_validate_json(
    load_contract_resource(__name__, "leanxmss_pop_chain_1.json")
)
assert _VECTORS.chain_id == 1, "proofs must be for chain 1"
_VALIDATOR_PROOFS = _VECTORS.validator_proofs
_BUILDER_PROOFS = _VECTORS.builder_proofs


class ValidatorPQRegistrationRequest(QueuedSystemContractRequest):
    """
    Post-quantum registration or consolidation request of a validator
    (EIP-8483).

    Authorized by the caller's address (recorded as `source_address`).

    - Registration (`signature` set): 2,394-byte calldata carrying
      `validator_pubkey (48) ++ pq_data (80) ++ sweep_threshold (2, BE) ++
      signature (2,264)`. `pq_data[0:32]` must not be all zero, and
      `signature` is a leanXMSS proof of possession for `pq_data[0:40]`
      bound to `VALIDATOR_POP_DOMAIN`, `validator_pubkey`, and `chainid`.
      Neither `pq_data[40:80]` nor `sweep_threshold` is signed.
    - Consolidation (`signature` is `None`): 128-byte calldata carrying
      `validator_pubkey (48) ++ 0x00 * 32 ++ target_pubkey (48)`. It requires
      no proof of possession and records `sweep_threshold = 0`.

    Each record's first slot (`4 + 5 * i`) and `LOG0` encode `sweep_threshold`
    big-endian; the 150-byte EIP-7685 dequeued record (`__bytes__`) encodes
    `sweep_threshold` little-endian (matching SSZ `uint16`):
    `source_address (20) ++ validator_pubkey (48) ++ pq_data (80) ++
    sweep_threshold (2, LE)`.
    """

    source_address: Address = Address(0)
    """
    The address of the execution layer account that made the request.
    """
    validator_pubkey: BLSPublicKey = Field(..., frozen=True)
    """The public key of the validator."""
    pq_data: ValidatorPQData = Field(..., frozen=True)
    """
    The 80-byte post-quantum material (registration) or `0x00 * 32 ++
    target_pubkey` (consolidation).
    """
    sweep_threshold: HexNumber = Field(default=HexNumber(0), frozen=True)
    """
    Custom sweep threshold in ETH (`uint16`, 0..65535): big-endian in
    calldata, storage, and `LOG0`, and little-endian in the dequeued EIP-7685
    request; always zero for consolidations.
    """
    signature: LeanXmssSignature | None = Field(default=None, frozen=True)
    """
    The leanXMSS proof of possession (registration), or `None` for a 128-byte
    PoP-less consolidation. Not part of the queued record.
    """

    type: ClassVar[int] = 5
    system_contract_address: ClassVar[Address] = Address(
        VALIDATOR_PQ_REGISTRATION_REQUEST_PREDEPLOY_ADDRESS,
        label="VALIDATOR_PQ_REGISTRATION_REQUEST_PREDEPLOY_ADDRESS",
    )
    max_per_block: ClassVar[int] = 1024
    # Each record's first slot (`4 + 5 * i`) packs
    # `sweep_threshold (2 B BE) ++ 0x00 * 10 ++ source_address`;
    # the next four slots hold `validator_pubkey (48 B) ++ pq_data (80 B)`.
    slots_per_request: ClassVar[int] = 5
    # Different proofs take different gas to verify.
    uniform_request_gas: ClassVar[bool] = False

    @field_validator("sweep_threshold", mode="before")
    @classmethod
    def _validate_sweep_threshold_type(cls, value: Any) -> Any:
        """Reject booleans and raw bytes for the `uint16` sweep threshold."""
        if isinstance(value, (bool, bytes, bytearray)):
            raise ValueError(
                "sweep_threshold must be an integer (or hex str) in 0..65535"
            )
        return value

    @model_validator(mode="after")
    def _validate_request_form(self) -> Self:
        """
        Validate `sweep_threshold` bounds and consistency between `signature`,
        `pq_data[0:32]`, and `sweep_threshold`.

        Consolidations (`signature is None`) always carry zero
        `sweep_threshold`. Requests marked `valid=True` must also match the
        contract's 32-byte consolidation prefix rule: zero prefix iff
        `signature is None`. Deliberate negative descriptors can opt out with
        `valid=False`.
        """
        if not (0 <= int(self.sweep_threshold) <= 0xFFFF):
            raise ValueError(
                f"sweep_threshold {int(self.sweep_threshold)} out of range "
                "0..65535"
            )
        has_zero_prefix = bytes(self.pq_data)[:32] == CONSOLIDATION_PREFIX
        if self.signature is None:
            if self.sweep_threshold != 0:
                raise ValueError(
                    "consolidations (signature=None) must have zero "
                    "sweep_threshold"
                )
            if self.valid and not has_zero_prefix:
                raise ValueError(
                    "valid consolidations (signature=None) must start "
                    "pq_data with 32 zero bytes"
                )
        elif self.valid and has_zero_prefix:
            raise ValueError(
                "valid registrations (signature set) must not start "
                "pq_data with 32 zero bytes"
            )
        return self

    @property
    def is_consolidation(self) -> bool:
        """Return whether this request uses the 128-byte consolidation path."""
        return self.signature is None

    def __bytes__(self) -> bytes:
        """
        Return the 150-byte EIP-7685 dequeued record (with `sweep_threshold`
        encoded little-endian, matching SSZ `uint16`).
        """
        return (
            bytes(self.source_address)
            + bytes(self.validator_pubkey)
            + bytes(self.pq_data)
            + self.sweep_threshold.to_bytes(2, "little")
        )

    @property
    def calldata(self) -> bytes:
        """
        Return the 2,394-byte registration input (`validator_pubkey ++ pq_data
        ++ sweep_threshold (BE) ++ signature`) or the 128-byte consolidation
        input (`validator_pubkey ++ pq_data`).
        """
        if self.signature is None:
            return self.calldata_modifier(
                bytes(self.validator_pubkey) + bytes(self.pq_data)
            )
        return self.calldata_modifier(
            bytes(self.validator_pubkey)
            + bytes(self.pq_data)
            + self.sweep_threshold.to_bytes(2, "big")
            + bytes(self.signature)
        )

    def with_source_address(self, source_address: Address) -> Self:
        """Return a copy with the source address set."""
        return self.copy(source_address=source_address)

    @classmethod
    def from_index(cls, index: int) -> Self:
        """
        Build a registration from a sequential index. The proofs repeat, and
        `index` is the unsigned part of `pq_data` (nonzero from index 1, which
        tests needing nonzero storage slots rely on) and varies the non-zero,
        non-palindromic `sweep_threshold`.
        """
        proof = _VALIDATOR_PROOFS[index % len(_VALIDATOR_PROOFS)]
        raw_threshold = 1 + ((0x1232 + index) % 0xFFFF)
        if (raw_threshold >> 8) == (raw_threshold & 0xFF):
            raw_threshold ^= 1
        sweep_threshold = HexNumber(raw_threshold)
        return cls(
            validator_pubkey=proof.bls_pubkey,
            pq_data=bytes(proof.xmss_pubkey) + index.to_bytes(40, "big"),
            sweep_threshold=sweep_threshold,
            signature=proof.signature,
        )

    @classmethod
    def consolidation(
        cls,
        validator_pubkey: BLSPublicKey | bytes | int,
        target_pubkey: BLSPublicKey | bytes | int,
    ) -> Self:
        """
        Build a 128-byte PoP-less consolidation request for `validator_pubkey`
        into `target_pubkey`.
        """
        return cls(
            validator_pubkey=BLSPublicKey(validator_pubkey),
            pq_data=ValidatorPQData(
                CONSOLIDATION_PREFIX + bytes(BLSPublicKey(target_pubkey))
            ),
            sweep_threshold=HexNumber(0),
            signature=None,
        )

    @classmethod
    def consolidation_from_index(cls, index: int) -> Self:
        """
        Build a deterministic consolidation from a sequential index whose
        validator and target BLS public keys are distinct and non-zero in
        every storage word.
        """
        src0 = bytes(EtBytes(f"eip8483-csrc0-{index}".encode()).keccak256())
        src1 = bytes(EtBytes(f"eip8483-csrc1-{index}".encode()).keccak256())[
            :16
        ]
        tgt0 = bytes(EtBytes(f"eip8483-ctgt0-{index}".encode()).keccak256())
        tgt1 = bytes(EtBytes(f"eip8483-ctgt1-{index}".encode()).keccak256())[
            :16
        ]
        return cls.consolidation(
            validator_pubkey=src0 + src1,
            target_pubkey=tgt0 + tgt1,
        )


class BuilderPQRegistrationRequest(QueuedSystemContractRequest):
    """
    Post-quantum registration request of a builder (EIP-8483).

    Authorized by the caller's address (recorded as `source_address`).
    `pq_data` is a leanXMSS public key, and `signature` is its proof of
    possession bound to `BUILDER_POP_DOMAIN`, `builder_pubkey`, and `chainid`.
    Builders have no consolidations or `sweep_threshold`.
    """

    source_address: Address = Address(0)
    """
    The address of the execution layer account that made the registration.
    """
    builder_pubkey: BLSPublicKey
    """The public key of the builder."""
    pq_data: LeanXmssPublicKey
    """The post-quantum material registered for the builder."""
    signature: LeanXmssSignature
    """The proof of possession, which is not part of the request."""

    type: ClassVar[int] = 6
    system_contract_address: ClassVar[Address] = Address(
        BUILDER_PQ_REGISTRATION_REQUEST_PREDEPLOY_ADDRESS,
        label="BUILDER_PQ_REGISTRATION_REQUEST_PREDEPLOY_ADDRESS",
    )
    max_per_block: ClassVar[int] = 1024
    # Source address, then the 48-byte builder pubkey and 40-byte pq_data.
    slots_per_request: ClassVar[int] = 4
    # Different proofs take different gas to verify.
    uniform_request_gas: ClassVar[bool] = False

    def __bytes__(self) -> bytes:
        """Return the registration's attributes as bytes."""
        return (
            bytes(self.source_address)
            + bytes(self.builder_pubkey)
            + bytes(self.pq_data)
        )

    @property
    def calldata(self) -> bytes:
        """
        Return the 2352-byte input: `builder_pubkey ++ pq_data ++ signature`.
        """
        return self.calldata_modifier(
            bytes(self.builder_pubkey)
            + bytes(self.pq_data)
            + bytes(self.signature)
        )

    def with_source_address(self, source_address: Address) -> Self:
        """Return a copy with the source address set."""
        return self.copy(source_address=source_address)

    @classmethod
    def from_index(cls, index: int) -> Self:
        """
        Build a registration from a sequential index. All of `pq_data` is
        signed, so indices that share a proof give the same request.
        """
        proof = _BUILDER_PROOFS[index % len(_BUILDER_PROOFS)]
        return cls(
            builder_pubkey=proof.bls_pubkey,
            pq_data=proof.xmss_pubkey,
            signature=proof.signature,
        )


class EIP8483(BaseFork):
    """EIP-8483 class."""

    @classmethod
    def max_request_type(cls) -> int:
        """
        Two request types are introduced: post-quantum registrations (and
        validator consolidations) of validators (0x05) and registrations of
        builders (0x06).
        """
        return super(EIP8483, cls).max_request_type() + 2

    @classmethod
    def empty_block_bal_item_count(cls) -> int:
        """Add block-level access list elements for an empty block."""
        return (
            super(EIP8483, cls).empty_block_bal_item_count()
            + ValidatorPQRegistrationRequest.empty_block_bal_item_count()
            + BuilderPQRegistrationRequest.empty_block_bal_item_count()
        )

    @classmethod
    def block_access_list_item_limit(cls, block_gas_limit: int) -> int:
        """
        Allow `BAL_SYSTEM_ITEMS` items on top of those the block gas limit
        pays for, for the items of system calls, which pay no block gas. The
        largest is a full dequeue of both registration queues.
        """
        return (
            super(EIP8483, cls).block_access_list_item_limit(block_gas_limit)
            + BAL_SYSTEM_ITEMS
        )

    @classmethod
    def system_contracts(cls) -> List[Address]:
        """Add the two registration predeploy contracts."""
        return [
            ValidatorPQRegistrationRequest.system_contract_address,
            BuilderPQRegistrationRequest.system_contract_address,
        ] + super(EIP8483, cls).system_contracts()

    @classmethod
    def system_contract_call_phases(cls) -> Mapping[Address, SystemCallPhase]:
        """Call the registration predeploys after the transactions."""
        return {
            ValidatorPQRegistrationRequest.system_contract_address: (
                SystemCallPhase.AFTER_TRANSACTIONS
            ),
            BuilderPQRegistrationRequest.system_contract_address: (
                SystemCallPhase.AFTER_TRANSACTIONS
            ),
            **super(EIP8483, cls).system_contract_call_phases(),
        }

    @classmethod
    def system_contract_request_types(
        cls,
    ) -> List[Type[SystemContractRequest]]:
        """Add the two registration request types."""
        request_types: List[Type[SystemContractRequest]] = [
            ValidatorPQRegistrationRequest,
            BuilderPQRegistrationRequest,
        ]
        return (
            request_types + super(EIP8483, cls).system_contract_request_types()
        )

    @classmethod
    def pre_allocation(cls) -> Mapping:
        """Pre-allocate the standalone leanXMSS verifier."""
        return {
            LEANXMSS_VERIFIER_PREDEPLOY_ADDRESS: {
                "nonce": 1,
                "code": LEANXMSS_VERIFIER_PREDEPLOY_BYTECODE,
            },
            **super(EIP8483, cls).pre_allocation(),
        }

    @classmethod
    def pre_allocation_blockchain(cls) -> Mapping:
        """
        Pre-allocate the standalone leanXMSS verifier and the two
        registration predeploys.
        """
        return {
            LEANXMSS_VERIFIER_PREDEPLOY_ADDRESS: {
                "nonce": 1,
                "code": LEANXMSS_VERIFIER_PREDEPLOY_BYTECODE,
            },
            VALIDATOR_PQ_REGISTRATION_REQUEST_PREDEPLOY_ADDRESS: {
                "nonce": 1,
                "code": VALIDATOR_PQ_REGISTRATION_REQUEST_PREDEPLOY_BYTECODE,
            },
            BUILDER_PQ_REGISTRATION_REQUEST_PREDEPLOY_ADDRESS: {
                "nonce": 1,
                "code": BUILDER_PQ_REGISTRATION_REQUEST_PREDEPLOY_BYTECODE,
            },
            **super(EIP8483, cls).pre_allocation_blockchain(),
        }
