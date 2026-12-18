"""
EIP-8483: Post-Quantum Material Registration.

Predeploy contracts with which the execution address of a validator or a
builder registers post-quantum material for it, queuing the registrations as
EIP-7685 requests. A registration carries a leanXMSS proof of possession,
which the contracts verify before they queue it.

The contracts are the ones of sys-asm, which are ahead of the EIP's text for
validators: they follow leanVM `bindings-v0.23.0-beta.3`, where validator
`pq_data` is 72 bytes (a 36-byte leanXMSS public key and 36 unsigned bytes,
for a 2014-byte request and 140-byte record), where the EIP still has 68 bytes
(2010-byte request and 136-byte record). The builder contract matches the EIP.
See `contracts/README.md`.

https://eips.ethereum.org/EIPS/eip-8483
"""

from typing import ClassVar, List, Literal, Mapping, Self, Type

from execution_testing.base_types import (
    Address,
    BLSPublicKey,
    CamelModel,
    FixedSizeBytes,
    HexNumber,
)

from ....base_fork import BaseFork, SystemCallPhase
from ....bytecode import load_contract_bytecode, load_contract_resource
from ....requests import FeeSystemContractRequest, SystemContractRequest

# The EIP doesn't set the addresses yet. These are provisional: the addresses
# at which the EIP-7997 factory deploys the init code of each contract with
# the provisional salts in `*_factory_deploy.json`, so they change whenever
# the init code does.
VALIDATOR_PQ_REGISTRATION_REQUEST_PREDEPLOY_ADDRESS = (
    0x0000A087E18201ADFAB5F03B33CB571F7E158344
)
VALIDATOR_PQ_REGISTRATION_REQUEST_PREDEPLOY_BYTECODE = load_contract_bytecode(
    __name__, "validator_pq_registration_request.bin"
)

BUILDER_PQ_REGISTRATION_REQUEST_PREDEPLOY_ADDRESS = (
    0x00001D225E8C1148B8F9C412A514727F9808EE20
)
BUILDER_PQ_REGISTRATION_REQUEST_PREDEPLOY_BYTECODE = load_contract_bytecode(
    __name__, "builder_pq_registration_request.bin"
)

# Both constructors store `EXCESS_PRE_FORK` in the excess slot. While it is
# there a registration pays the fixed fee, whose value is provisional in the
# EIP, and the first system call replaces it with a zero excess.
EXCESS_PRE_FORK = 2**256 - 2
PRE_FORK_PQ_REGISTRATION_REQUEST_FEE = 500_000_000_000_000

# Block access list items allowed on top of those the block gas limit pays
# for, to absorb the items of system calls.
BAL_SYSTEM_ITEMS = 12_000


class LeanXmssPublicKey(FixedSizeBytes[36]):  # type: ignore
    """A leanXMSS public key: 18-byte root followed by 18-byte parameter."""

    pass


class ValidatorPQData(FixedSizeBytes[72]):  # type: ignore
    """
    Post-quantum material of a validator: a 36-byte leanXMSS public key
    followed by 36 bytes that the proof of possession does not sign.
    """

    pass


class LeanXmssSignature(FixedSizeBytes[1894]):  # type: ignore
    """A leanXMSS signature, which carries its leaf index."""

    pass


class LeanXmssProofOfPossession(CamelModel):
    """
    A leanXMSS proof of possession: a signature by `xmss_pubkey` that binds
    it to `bls_pubkey` on one chain.
    """

    bls_pubkey: BLSPublicKey
    xmss_pubkey: LeanXmssPublicKey
    signature: LeanXmssSignature


class LeanXmssProofVectors(CamelModel):
    """Proofs of possession signed for one chain, as the generator writes."""

    chain_id: HexNumber
    proofs: List[LeanXmssProofOfPossession]


_VECTORS = LeanXmssProofVectors.model_validate_json(
    load_contract_resource(__name__, "leanxmss_pop_chain_1.json")
)
assert _VECTORS.chain_id == 1, "proofs must be for chain 1"
_PROOFS = _VECTORS.proofs


class ValidatorPQRegistrationRequest(FeeSystemContractRequest):
    """
    Post-quantum registration request of a validator (EIP-8483).

    Authorized by the caller's address (recorded as `source_address`). The
    first 36 bytes of `pq_data` are a leanXMSS public key, and `signature`
    is its proof of possession for `validator_pubkey`. The last 36 bytes of
    `pq_data` are not signed, so one proof can register many of them.
    """

    source_address: Address = Address(0)
    """
    The address of the execution layer account that made the registration.
    """
    validator_pubkey: BLSPublicKey
    """The public key of the validator."""
    pq_data: ValidatorPQData
    """The post-quantum material registered for the validator."""
    signature: LeanXmssSignature
    """The proof of possession, which is not part of the request."""

    type: ClassVar[int] = 5
    system_contract_address: ClassVar[Address] = Address(
        VALIDATOR_PQ_REGISTRATION_REQUEST_PREDEPLOY_ADDRESS,
        label="VALIDATOR_PQ_REGISTRATION_REQUEST_PREDEPLOY_ADDRESS",
    )
    max_per_block: ClassVar[int] = 1024
    target_per_block: ClassVar[int] = 512
    min_fee: ClassVar[int] = 1
    fee_update_fraction: ClassVar[int] = 17
    excess_fee_processing: ClassVar[Literal["block", "call"]] = "call"
    excess_pre_fork: ClassVar[int] = EXCESS_PRE_FORK
    pre_fork_fee: ClassVar[int] = PRE_FORK_PQ_REGISTRATION_REQUEST_FEE
    # Source address, then the 48-byte validator pubkey and 72-byte pq_data.
    slots_per_request: ClassVar[int] = 5
    # Different proofs take different gas to verify.
    uniform_request_gas: ClassVar[bool] = False

    def __bytes__(self) -> bytes:
        """Return the registration's attributes as bytes."""
        return (
            bytes(self.source_address)
            + bytes(self.validator_pubkey)
            + bytes(self.pq_data)
        )

    @property
    def calldata(self) -> bytes:
        """
        Return the 2014-byte input: `validator_pubkey ++ pq_data ++
        signature`.
        """
        return self.calldata_modifier(
            bytes(self.validator_pubkey)
            + bytes(self.pq_data)
            + bytes(self.signature)
        )

    def with_source_address(self, source_address: Address) -> Self:
        """Return a copy with the source address set."""
        return self.copy(source_address=source_address)

    @classmethod
    def from_index(cls, index: int) -> Self:
        """
        Build a registration from a sequential index. The proofs repeat, and
        `index` is the unsigned part of `pq_data`. From index 1 that part
        isn't zero, which the tests that need a value in every storage slot
        of a record rely on.
        """
        proof = _PROOFS[index % len(_PROOFS)]
        return cls(
            validator_pubkey=proof.bls_pubkey,
            pq_data=bytes(proof.xmss_pubkey) + index.to_bytes(36, "big"),
            signature=proof.signature,
        )


class BuilderPQRegistrationRequest(FeeSystemContractRequest):
    """
    Post-quantum registration request of a builder (EIP-8483).

    Authorized by the caller's address (recorded as `source_address`).
    `pq_data` is a leanXMSS public key, and `signature` is its proof of
    possession for `builder_pubkey`.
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
    target_per_block: ClassVar[int] = 2
    min_fee: ClassVar[int] = 1
    fee_update_fraction: ClassVar[int] = 17
    excess_fee_processing: ClassVar[Literal["block", "call"]] = "call"
    excess_pre_fork: ClassVar[int] = EXCESS_PRE_FORK
    pre_fork_fee: ClassVar[int] = PRE_FORK_PQ_REGISTRATION_REQUEST_FEE
    # Source address, then the 48-byte builder pubkey and 36-byte pq_data.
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
        Return the 1978-byte input: `builder_pubkey ++ pq_data ++ signature`.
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
        proof = _PROOFS[index % len(_PROOFS)]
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
        Two request types are introduced: post-quantum registrations of
        validators (0x05) and of builders (0x06).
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
    def pre_allocation_blockchain(cls) -> Mapping:
        """Pre-allocate the two registration predeploys."""
        return {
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
