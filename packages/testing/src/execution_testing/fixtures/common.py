"""Common types used to define multiple fixture types."""

from typing import Any, ClassVar, Dict, List, Self, Sequence

import ethereum_rlp as eth_rlp
from ethereum_types.numeric import Uint
from pydantic import (
    AliasChoices,
    Field,
    computed_field,
    model_validator,
)
from trie import HexaryTrie

from execution_testing.base_types import (
    BlobSchedule,
    Bloom,
    Bytes,
    CamelModel,
    EthereumTestRootModel,
    Hash,
    RLPSerializable,
    SignableRLPSerializable,
    ZeroPaddedHexNumber,
)
from execution_testing.test_types import frame_ssz
from execution_testing.test_types.account_types import Address
from execution_testing.test_types.receipt_types import (
    ReceiptDelegation,
    TransactionReceipt,
)
from execution_testing.test_types.transaction_types import (
    AuthorizationTupleGeneric,
    FrameGeneric,
    Transaction,
)


class FixtureForkBlobSchedule(CamelModel):
    """Representation of the blob schedule of a given fork."""

    target_blobs_per_block: ZeroPaddedHexNumber = Field(..., alias="target")
    max_blobs_per_block: ZeroPaddedHexNumber = Field(..., alias="max")
    base_fee_update_fraction: ZeroPaddedHexNumber = Field(...)


class FixtureBlobSchedule(
    EthereumTestRootModel[Dict[str, FixtureForkBlobSchedule]]
):
    """Blob schedule configuration dictionary."""

    root: Dict[str, FixtureForkBlobSchedule] = Field(
        default_factory=dict, validate_default=True
    )

    @classmethod
    def from_blob_schedule(
        cls, blob_schedule: BlobSchedule | None
    ) -> "FixtureBlobSchedule | None":
        """Return a FixtureBlobSchedule from a BlobSchedule."""
        if blob_schedule is None:
            return None
        return cls(
            root=blob_schedule.model_dump(),
        )


class FixtureAuthorizationTuple(
    AuthorizationTupleGeneric[ZeroPaddedHexNumber], SignableRLPSerializable
):
    """Authorization tuple for fixture transactions."""

    # Allow extra fields: FixtureAuthorizationTuple is constructed from
    # AuthorizationTuple via model_dump(), which has extra fields.
    model_config = CamelModel.model_config | {"extra": "ignore"}

    v: ZeroPaddedHexNumber = Field(
        validation_alias=AliasChoices("v", "yParity")
    )
    r: ZeroPaddedHexNumber
    s: ZeroPaddedHexNumber

    signer: Address | None = None

    @model_validator(mode="before")
    @classmethod
    def strip_y_parity_duplicate(cls, data: Any) -> Any:
        """
        Strip yParity if v is present since yParity is added as a duplicate
        during serialization for compatibility.
        """
        if isinstance(data, dict) and "v" in data and "yParity" in data:
            data.pop("yParity")
        return data

    @classmethod
    def from_authorization_tuple(
        cls, auth_tuple: AuthorizationTupleGeneric
    ) -> "FixtureAuthorizationTuple":
        """Return FixtureAuthorizationTuple from an AuthorizationTuple."""
        # Exclude fields that don't exist in FixtureAuthorizationTuple
        auth_dump = auth_tuple.model_dump()
        auth_dump.pop("secret_key", None)
        return cls(**auth_dump)

    def sign(self) -> None:
        """Sign the current object for further serialization."""
        # No-op, as the object is always already signed
        return


class FixtureFrame(FrameGeneric[ZeroPaddedHexNumber]):
    """Fixture variant of the EIP-8141 Frame type."""

    # Allow extra fields: FixtureFrame is constructed from Frame via
    # model_dump(), which may include extra fields.
    model_config = CamelModel.model_config | {"extra": "ignore"}

    proof_length: ZeroPaddedHexNumber | None = None


class FixtureTransactionLog(CamelModel, RLPSerializable):
    """Fixture variant of the TransactionLog type."""

    model_config = CamelModel.model_config | {"extra": "ignore"}

    address: Address | None = None
    topics: List[Hash] | None = None
    data: Bytes | None = None

    rlp_fields: ClassVar[List[str]] = [
        "address",
        "topics",
        "data",
    ]

    def to_ssz(self) -> frame_ssz.Log:
        """Return the log as the SSZ `Log` of a frame receipt."""
        assert self.address is not None
        return frame_ssz.Log(
            address=bytes(self.address),
            topics=[bytes(topic) for topic in self.topics or []],
            data=bytes(self.data or b""),
        )


class FixtureReceiptDelegation(ReceiptDelegation):
    """Fixture variant of the ReceiptDelegation type."""

    nonce: ZeroPaddedHexNumber


class FixtureFrameReceipt(CamelModel):
    """
    Fixture variant of the EIP-8141 FrameReceipt type.

    The consensus encoding nests the frame's gas usage as
    `gas_used = {execution, state}`; here the two dimensions are the
    flat `gas_used` and `state_gas_used` fields.
    """

    model_config = CamelModel.model_config | {"extra": "ignore"}

    status: ZeroPaddedHexNumber
    gas_used: ZeroPaddedHexNumber
    state_gas_used: ZeroPaddedHexNumber
    logs: List[FixtureTransactionLog]


class FixtureTransactionReceipt(CamelModel, RLPSerializable):
    """Fixture variant of the TransactionReceipt type."""

    transaction_hash: Hash
    ty: ZeroPaddedHexNumber = Field(..., alias="type")
    cumulative_gas_used: ZeroPaddedHexNumber
    bloom: Bloom
    logs: List[FixtureTransactionLog]
    post_state: Hash | None = None
    status: bool | None = None

    payer: Address | None = None
    frame_receipts: List[FixtureFrameReceipt] | None = None

    rlp_fields: ClassVar[List[str]] = [
        "post_state",
        "status",
        "cumulative_gas_used",
        "bloom",
        "logs",
    ]
    rlp_exclude_none: ClassVar[bool] = True

    @model_validator(mode="before")
    @classmethod
    def _drop_computed_fields(cls, data: Any) -> Any:
        if isinstance(data, dict):
            data = dict(data)
            data.pop("rlp", None)
            data.pop("rlp_field", None)
        return data

    @computed_field(alias="rlp")
    def rlp_field(self) -> Bytes:
        """Return the RLP."""
        return self.rlp()

    def to_ssz(self) -> frame_ssz.Receipt:
        """Return an EIP-8141 frame transaction receipt as its SSZ type."""
        assert self.payer is not None and self.frame_receipts is not None
        return frame_ssz.Receipt(
            selector=0x01,
            data=frame_ssz.FrameTransactionReceipt(
                cumulative_gas_used=int(self.cumulative_gas_used),
                payer=bytes(self.payer),
                frame_receipts=[
                    frame_ssz.FrameReceipt(
                        selector=0x01,
                        data=frame_ssz.BasicFrameReceipt(
                            status=int(frame.status),
                            gas_used=frame_ssz.FrameGasAmounts(
                                execution=int(frame.gas_used),
                                state=int(frame.state_gas_used),
                            ),
                            logs=[log.to_ssz() for log in frame.logs],
                        ),
                    )
                    for frame in self.frame_receipts
                ],
            ),
        )

    def rlp(self) -> Bytes:
        """
        Return the serialized receipt. An EIP-8141 frame transaction's
        receipt is its type followed by its SSZ encoding.
        """
        if self.payer is None:
            return super().rlp()
        return Bytes(self.get_rlp_prefix() + self.to_ssz().encode_bytes())

    def trie_value(self) -> Bytes:
        """
        Return the receipt's value in the receipts trie: its encoding, or
        for an EIP-8141 frame transaction its type and its root.
        """
        if self.payer is None:
            return self.rlp()
        return Bytes(self.get_rlp_prefix() + self.to_ssz().hash_tree_root())

    @classmethod
    def list_root(cls, element_list: Sequence[Self]) -> bytes:
        """Return the root of the receipts trie holding the receipts."""
        trie = HexaryTrie(db={})
        for i, receipt in enumerate(element_list):
            trie.set(eth_rlp.encode(Uint(i)), receipt.trie_value())
        return trie.root_hash

    def get_rlp_prefix(self) -> bytes:
        """
        Return a prefix that has to be appended to the serialized object.

        By default, an empty string is returned.
        """
        if self.ty > 0:
            return bytes([self.ty])
        return b""

    @classmethod
    def from_transaction_receipt(
        cls,
        receipt: TransactionReceipt,
        tx: Transaction,
    ) -> "FixtureTransactionReceipt":
        """Return FixtureTransactionReceipt from a TransactionReceipt."""
        model_as_dict = receipt.model_dump(
            exclude_none=True, include=set(cls.model_fields.keys())
        ) | {"ty": tx.ty, "transaction_hash": tx.hash}
        # t8n tools such as Besu's report a receipt without logs as
        # `"logs": null`.
        model_as_dict.setdefault("logs", [])
        return cls(**model_as_dict)
