"""
EIP-8483: Post-Quantum Material Registration.

Predeploy contracts with which the execution address of a validator or a
builder registers post-quantum material for it, queuing the registrations as
EIP-7685 requests. Every request pays the fixed registration fee and carries a
leanXMSS proof of possession at any leaf index, which the contracts verify via
`STATICCALL` to the standalone leanXMSS verifier before they queue it. See
`contracts/README.md`.

https://eips.ethereum.org/EIPS/eip-8483
"""

from typing import ClassVar, List, Mapping, Self, Type

from execution_testing.base_types import (
    Address,
    BLSPublicKey,
    CamelModel,
    FixedSizeBytes,
    HexNumber,
)

from ....base_fork import BaseFork, SystemCallPhase
from ....bytecode import load_contract_bytecode, load_contract_resource
from ....requests import (
    FixedFeeSystemContractRequest,
    SystemContractRequest,
)

# The EIP doesn't set the addresses yet. These are provisional: the addresses
# at which the EIP-7997 factory deploys each contract's init code with the
# provisional salts in `*_factory_deploy.json`. Changing the verifier salt or
# init code changes its address, which changes both queue runtimes and their
# CREATE2 addresses too.
LEANXMSS_VERIFIER_PREDEPLOY_ADDRESS = (
    0xEF9DF76BFB80819DB58B480FD4BFE3B623E79ABF
)
LEANXMSS_VERIFIER_PREDEPLOY_BYTECODE = load_contract_bytecode(
    __name__, "leanxmss_verifier.bin"
)

VALIDATOR_PQ_REGISTRATION_REQUEST_PREDEPLOY_ADDRESS = (
    0x00008C3762C281B0AEE4831230D8C5ED5D65C964
)
VALIDATOR_PQ_REGISTRATION_REQUEST_PREDEPLOY_BYTECODE = load_contract_bytecode(
    __name__, "validator_pq_registration_request.bin"
)

BUILDER_PQ_REGISTRATION_REQUEST_PREDEPLOY_ADDRESS = (
    0x00001F97D1872DF5CD974F1F686566C54A45DFAA
)
BUILDER_PQ_REGISTRATION_REQUEST_PREDEPLOY_BYTECODE = load_contract_bytecode(
    __name__, "builder_pq_registration_request.bin"
)

# Fixed fee charged for every registration, before and after activation
# (0.0005 ETH, provisional in the EIP).
PQ_REGISTRATION_REQUEST_FEE = 500_000_000_000_000


class LeanXmssPublicKey(FixedSizeBytes[40]):  # type: ignore
    """A leanXMSS public key: 20-byte root followed by 20-byte parameter."""

    pass


class ValidatorPQData(FixedSizeBytes[80]):  # type: ignore
    """
    Post-quantum material of a validator: a 40-byte leanXMSS public key
    followed by 40 bytes that the proof of possession does not sign.
    """

    pass


class LeanXmssSignature(FixedSizeBytes[2264]):  # type: ignore
    """
    A leanXMSS registration proof: 4-byte big-endian leaf index followed by
    the 2,260-byte ABI signature (`R || 80 chains || 32 siblings`).
    """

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


class ValidatorPQRegistrationRequest(FixedFeeSystemContractRequest):
    """
    Post-quantum registration request of a validator (EIP-8483).

    Authorized by the caller's address (recorded as `source_address`). The
    first 40 bytes of `pq_data` are a leanXMSS public key, and `signature`
    is its proof of possession for `validator_pubkey` (4-byte big-endian leaf
    index followed by the 2,260-byte signature). The last 40 bytes of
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
    fixed_fee: ClassVar[int] = PQ_REGISTRATION_REQUEST_FEE
    # Source address, then the 48-byte validator pubkey and 80-byte pq_data.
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
        Return the 2392-byte input: `validator_pubkey ++ pq_data ++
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
            pq_data=bytes(proof.xmss_pubkey) + index.to_bytes(40, "big"),
            signature=proof.signature,
        )


class BuilderPQRegistrationRequest(FixedFeeSystemContractRequest):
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
    fixed_fee: ClassVar[int] = PQ_REGISTRATION_REQUEST_FEE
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
