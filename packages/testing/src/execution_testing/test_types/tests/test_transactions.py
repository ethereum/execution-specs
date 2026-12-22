"""Test suite for transaction signing and serialization."""

import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Set, Tuple

import pytest
from ethereum.forks.bogota.transactions import (
    decode_transaction,
    get_transaction_hash,
)
from ethereum.forks.bogota.transactions.frame_transaction import (
    FrameMode as SpecFrameMode,
)
from ethereum.forks.bogota.transactions.frame_transaction import (
    FrameTransaction,
    claim_length,
    compute_frame_signature_hash,
    compute_frame_signature_hash_40,
    frame_transaction_root,
    resolve_claim,
)
from ethereum.forks.bogota.vm.protocol_verifiers.mapping import (
    PROTOCOL_VERIFIERS,
)
from ethereum_rlp.exceptions import DecodingError
from pydantic import ValidationError
from spec256k1 import PublicKey

from execution_testing.base_types import (
    LEANSPHINCS_VERIFIER,
    SECP256K1_VERIFIER,
    AccessList,
    Address,
    Bytes,
    Hash,
    Signer,
    encode_claim,
)
from execution_testing.forks import (
    ALL_FORKS,
    Bogota,
    Fork,
    Frontier,
    Homestead,
    SpuriousDragon,
)
from execution_testing.vm import Op

from .. import transaction_types
from ..account_types import EOA, LeanSphincsKey, P256Signer
from ..receipt_types import FrameReceipt, TransactionReceipt
from ..transaction_types import (
    REQUIRES_RESOLUTION,
    Frame,
    FrameFlag,
    FrameMode,
    FrameOutcome,
    FrameSettlement,
    Transaction,
)
from ..utils import keccak256

CONTRACT_VERIFIER = Address(0xC0DE)
"""A contract verifier for the proof frames of P256 signers."""

SIGNING_KEY = Hash(bytes(range(1, 33)))
OTHER_KEY = Hash(bytes(range(33, 65)))


def signable_transaction(**kwargs: Any) -> Transaction:
    """Return a minimal legacy transaction ready to be signed."""
    return Transaction(ty=0, gas_limit=21_000, nonce=0, **kwargs)


def recover_sender(tx: Transaction) -> Address:
    """Recover the sender of a signed transaction from its signature."""
    public_key = PublicKey.from_signature_and_message(
        tx.signature_bytes,
        tx.rlp_signing_bytes().keccak256(),
    )
    return Address(
        keccak256(public_key.format(compressed=False)[1:])[32 - 20 :]
    )


@pytest.mark.parametrize(
    [
        "tx",
        "expected_signature",
        "expected_sender",
        "expected_serialized",
    ],
    [
        (
            Transaction(
                ty=0,
                gas_limit=21000,
                nonce=0,
                gas_price=1000000000,
                protected=False,
            ),
            (
                27,
                53278292994103027856810056625464356790495244130915206464977063215688423053889,
                51913880459033617104276213638042305667358907564476883662899087493955291953870,
            ),
            "0xa94f5374fce5edbc8e2a8697c15331677e6ebf0b",
            "0xf86380843b9aca008252089400000000000000000000000000000000000000aa80801ba075ca71"
            "f8b7f1e95841db86704f4fe3da864694d135e0ed12ddf936f009541a41a072c6370f0c078df435b4"
            "041fe9e1fd596f7bcbd810993122b39a7f212617bace",
        ),
        (
            Transaction(
                ty=0,
                gas_limit=21000,
                nonce=0,
                gas_price=1000000000,
                protected=False,
                to=None,
            ),
            (
                27,
                69580953802627422387708984158392304322597795331978871908970340300185024633230,
                9987437858655471264845875982426404737641514329900923987672173898100072610198,
            ),
            "0xa94f5374fce5edbc8e2a8697c15331677e6ebf0b",
            "0xf84f80843b9aca008252088080801ba099d56c9a276e7b5c29f433bdc5ee0d551a242542445d2f"
            "f793be942cd4cc998ea01614b083596de05d65f22e0319d969a8465732ce5ad199c41c17fd72a651"
            "7996",
        ),
        (
            Transaction(
                ty=0,
                gas_limit=21000,
                nonce=0,
                gas_price=1000000000,
                protected=True,
            ),
            (
                37,
                43493668498277122407922969255529421324465897185389682326746699251814478581534,
                22805784714726510606244238945786421174106485654201651664508077741484361436093,
            ),
            "0xa94f5374fce5edbc8e2a8697c15331677e6ebf0b",
            "0xf86380843b9aca008252089400000000000000000000000000000000000000aa808025a060288b"
            "4319025f4955e36c53831871a91b2b59131b0355dbbc01a34f05b30f1ea0326b9de159e61d79e55c"
            "1844a8b0de520eef2fcb8b2992750c2f694d841ccbbd",
        ),
        (
            Transaction(
                ty=1,
                gas_limit=21000,
                nonce=0,
                gas_price=1000000000,
            ),
            (
                1,
                64717097837956073364449107040675652683171442339602810813343912669101132492723,
                16766093433587703483635506527630997640109434240457156669715758246025787266781,
            ),
            "0xa94f5374fce5edbc8e2a8697c15331677e6ebf0b",
            "0x01f8650180843b9aca008252089400000000000000000000000000000000000000aa8080c001a0"
            "8f14944d8d46e2b6280d61afee759646d42aa23189e0764ed409e68f45962fb3a0251145c8de5edc"
            "9a19b3244f37caca6858aec3a1056330e251491881cbd2d6dd",
        ),
        (
            Transaction(
                ty=1,
                gas_limit=21000,
                nonce=0,
                gas_price=1000000000,
                access_list=[],
            ),
            (
                1,
                64717097837956073364449107040675652683171442339602810813343912669101132492723,
                16766093433587703483635506527630997640109434240457156669715758246025787266781,
            ),
            "0xa94f5374fce5edbc8e2a8697c15331677e6ebf0b",
            "0x01f8650180843b9aca008252089400000000000000000000000000000000000000aa8080c001a0"
            "8f14944d8d46e2b6280d61afee759646d42aa23189e0764ed409e68f45962fb3a0251145c8de5edc"
            "9a19b3244f37caca6858aec3a1056330e251491881cbd2d6dd",
        ),
        (
            Transaction(
                ty=1,
                gas_limit=21000,
                nonce=0,
                gas_price=1000000000,
                access_list=[
                    AccessList(
                        address="0x0000000000000000000000000000000000000123",
                        storage_keys=[0x456, 0x789],
                    )
                ],
            ),
            (
                0,
                66978004263684299215005885298552000328779940885769675563360335351527355325681,
                56105983548446712608196400571580400910290560012106232439738315212890613615554,
            ),
            "0xa94f5374fce5edbc8e2a8697c15331677e6ebf0b",
            "0x01f8c10180843b9aca008252089400000000000000000000000000000000000000aa8080f85bf8"
            "59940000000000000000000000000000000000000123f842a0000000000000000000000000000000"
            "0000000000000000000000000000000456a000000000000000000000000000000000000000000000"
            "0000000000000000078980a0941434fdc19a5853453cad120ebdea00bc0fce323301794b908ca9f7"
            "a0661cf1a07c0adc80aec2b076a8dbfde04e0a51de29e9e904510f804cd57e153a804e0bc2",
        ),
        (
            Transaction(
                ty=1,
                gas_limit=21000,
                nonce=0,
                gas_price=1000000000,
                to=None,
                access_list=[
                    AccessList(address=0x123, storage_keys=[0x456, 0x789])
                ],
            ),
            (
                0,
                16814800520830332761874524721118962980778925570205706327283408113434790879234,
                38982159227826105391951884315531363239837729091757253660549724931098838198780,
            ),
            "0xa94f5374fce5edbc8e2a8697c15331677e6ebf0b",
            "0x01f8ad0180843b9aca00825208808080f85bf85994000000000000000000000000000000000000"
            "0123f842a00000000000000000000000000000000000000000000000000000000000000456a00000"
            "00000000000000000000000000000000000000000000000000000000078980a0252cd6ff24fb485a"
            "50aa3cc4e11947e257c325213a6d5c6ae2ea70cb68b26002a0562f1ec7bfd17a0cc72ae25192b8a7"
            "450b315a4a8bcea8f60281d3e72bd669fc",
        ),
        (
            Transaction(
                ty=2,
                gas_limit=21000,
                nonce=0,
                access_list=[
                    AccessList(address=0x123, storage_keys=[0x456, 0x789])
                ],
                max_fee_per_gas=10,
                max_priority_fee_per_gas=5,
            ),
            (
                0,
                91749892362404225540206401600149574009569116775084797886968775355264509620768,
                44616954018220623825844796436003012227293665710878821792267483622343477105629,
            ),
            "0xa94f5374fce5edbc8e2a8697c15331677e6ebf0b",
            "0x02f8be0180050a8252089400000000000000000000000000000000000000aa8080f85bf8599400"
            "00000000000000000000000000000000000123f842a0000000000000000000000000000000000000"
            "0000000000000000000000000456a000000000000000000000000000000000000000000000000000"
            "0000000000078980a0cad8994ac160fd7e167715bbe20212939abdd5cd5a1f6c4dd6e5612cd8b332"
            "20a062a44d12b176bbd669d09d20d26281b5a693d8a52ab02a9d130201ee5db113dd",
        ),
        (
            Transaction(
                ty=2,
                gas_limit=21000,
                nonce=0,
                to=None,
                access_list=[
                    AccessList(address=0x123, storage_keys=[0x456, 0x789])
                ],
                max_fee_per_gas=10,
                max_priority_fee_per_gas=5,
            ),
            (
                0,
                90322080068302816931882206183311797596224841408506356995778410737685074239457,
                11150681916082931632476906514672946504836769153730288987778622018872414351162,
            ),
            "0xa94f5374fce5edbc8e2a8697c15331677e6ebf0b",
            "0x02f8aa0180050a825208808080f85bf859940000000000000000000000000000000000000123f8"
            "42a00000000000000000000000000000000000000000000000000000000000000456a00000000000"
            "00000000000000000000000000000000000000000000000000078980a0c7b07c5552829e585f68e2"
            "eed4495ed6dfbe8cb1453edb2dc1e959d1087f5fe1a018a70ff379958b47e85172bc93fe5e47dc23"
            "d13e3b0e4a800f1f3a0766a0af3a",
        ),
        (
            Transaction(
                ty=3,
                gas_limit=21000,
                nonce=0,
                access_list=[
                    AccessList(address=0x123, storage_keys=[0x456, 0x789])
                ],
                max_fee_per_gas=10,
                max_priority_fee_per_gas=5,
                max_fee_per_blob_gas=100,
                blob_versioned_hashes=[],
            ),
            (
                0,
                48031212734270141632897997738964470162703155533103542626635301519303700733477,
                25274846027382763458393508666208718022841865508839207374090140639125166603463,
            ),
            "0xa94f5374fce5edbc8e2a8697c15331677e6ebf0b",
            "0x03f8c00180050a8252089400000000000000000000000000000000000000aa8080f85bf8599400"
            "00000000000000000000000000000000000123f842a0000000000000000000000000000000000000"
            "0000000000000000000000000456a000000000000000000000000000000000000000000000000000"
            "0000000000078964c080a06a30b3f8fd434b55ee40d662263ffa98ff9c31ca0f9bce61ca5de5019c"
            "4d5e25a037e10e4f6ca934236d6bf064134f7c3203b7308a16d5c43b3c9ce8b8a6fbbcc7",
        ),
        (
            Transaction(
                ty=3,
                gas_limit=21000,
                nonce=0,
                access_list=[
                    AccessList(address=0x123, storage_keys=[0x456, 0x789])
                ],
                max_fee_per_gas=10,
                max_priority_fee_per_gas=5,
                max_fee_per_blob_gas=100,
                blob_versioned_hashes=[Hash(0), Hash(0x01)],
            ),
            (
                1,
                16459258601065735918558202846976552354069849089672096317954578689965269615539,
                13812345945591193204859005420918043741474532833353814142223502482030426489098,
            ),
            "0xa94f5374fce5edbc8e2a8697c15331677e6ebf0b",
            "0x03f901030180050a8252089400000000000000000000000000000000000000aa8080f85bf85994"
            "0000000000000000000000000000000000000123f842a00000000000000000000000000000000000"
            "000000000000000000000000000456a0000000000000000000000000000000000000000000000000"
            "000000000000078964f842a000000000000000000000000000000000000000000000000000000000"
            "00000000a0000000000000000000000000000000000000000000000000000000000000000101a024"
            "639c3863663bb71a82b48482fd92428a4e1e6962c8ebe467a72adf2dc283b3a01e8982c15e3b5b53"
            "e90ae56d2a6e93ebd918d778ff0cf7f4f8f96eb2f472810a",
        ),
    ],
    ids=[
        "type-0-not-protected",
        "type-0-protected-contract-creation",
        "type-0-protected",
        "type-1",
        "type-1-access-list-empty",
        "type-1-access-list-filled",
        "type-1-access-list-filled-contract-creation",
        "type-2",
        "type-2-contract-creation",
        "type-3-minimal-empty-blobs",
        "type-3-minimal-two-blobs",
    ],
)
def test_transaction_signing(
    tx: Transaction,
    expected_signature: Tuple[int, int, int],
    expected_sender: str,
    expected_serialized: str,
) -> None:
    """Test that transaction signing / serialization works as expected."""
    tx = tx.with_signature_and_sender()
    signature = (tx.v, tx.r, tx.s)
    assert signature is not None

    assert signature == expected_signature
    assert tx.sender is not None
    assert tx.sender.hex() == expected_sender
    assert (tx.rlp().hex()) == expected_serialized


@pytest.mark.parametrize(
    "fork", [Frontier, Homestead, SpuriousDragon, Bogota], ids=str
)
def test_unset_protected_follows_fork(fork: Fork) -> None:
    """Test that signing for a fork applies its EIP-155 support."""
    tx = Transaction(ty=0, gas_limit=21_000, gas_price=1)
    signed = tx.with_signature_and_sender(fork=fork)
    assert signed.protected == fork.supports_protected_txs()
    # A protected `v` encodes the chain ID; an unprotected one is 27 or 28.
    assert (signed.v >= 35) == fork.supports_protected_txs()


@pytest.mark.parametrize("protected", [True, False])
@pytest.mark.parametrize("fork", [Frontier, Bogota], ids=str)
def test_explicit_protected_is_kept(fork: Fork, protected: bool) -> None:
    """Test that signing for a fork keeps an explicit `protected` value."""
    tx = Transaction(ty=0, gas_limit=21_000, gas_price=1, protected=protected)
    signed = tx.with_signature_and_sender(fork=fork)
    assert signed.protected == protected
    assert (signed.v >= 35) == protected


def test_unset_protected_without_fork_is_protected() -> None:
    """Test that signing without a fork keeps the protected default."""
    signed = Transaction(
        ty=0, gas_limit=21_000, gas_price=1
    ).with_signature_and_sender()
    assert signed.protected
    assert signed.v >= 35


def test_signed_transaction_is_not_resigned_for_fork() -> None:
    """Test that a fork does not change an existing signature."""
    signed = Transaction(
        ty=0, gas_limit=21_000, gas_price=1
    ).with_signature_and_sender()
    resigned = signed.with_signature_and_sender(fork=Frontier)
    assert (resigned.v, resigned.r, resigned.s) == (
        signed.v,
        signed.r,
        signed.s,
    )
    # `signature_bytes` decodes `v` by `protected`, so it also catches a
    # fork flipping the protection of a transaction it did not re-sign.
    assert resigned.signature_bytes == signed.signature_bytes


@pytest.mark.parametrize("fork", [Frontier, Bogota], ids=str)
def test_typed_transaction_ignores_fork_protection(fork: Fork) -> None:
    """Test that only legacy transactions take protection from the fork."""
    tx = Transaction(ty=2, gas_limit=21_000)
    assert tx.with_signature_and_sender(fork=fork).rlp() == (
        tx.with_signature_and_sender().rlp()
    )


def test_gas_limit_none_is_unset() -> None:
    """Test that `gas_limit=None` behaves exactly like omitting the field."""
    tx = Transaction(gas_limit=None)
    assert "gas_limit" not in tx.model_fields_set
    assert tx.gas_limit == 21_000


@pytest.mark.parametrize("alias", ["gas_limit", "gasLimit", "gas"])
def test_gas_limit_none_alias_is_unset(alias: str) -> None:
    """Test that a `None` gas limit via any alias counts as unset."""
    tx = Transaction.model_validate({alias: None})
    assert "gas_limit" not in tx.model_fields_set
    assert tx.gas_limit == 21_000


@pytest.mark.parametrize(
    "blob_versioned_hashes",
    [
        pytest.param([Hash(b"\x01" + bytes(31))], id="with_blobs"),
        pytest.param([], id="without_blobs"),
    ],
)
def test_frame_tx_max_fee_default(blob_versioned_hashes: List[Hash]) -> None:
    """
    A frame transaction defaults its `max_fee` budget, which the
    execution environment's per-gas fees leave alone, and encodes its
    fees as `[max_fee, max_priority_fee_per_gas]`.
    """
    tx = Transaction(
        sender=EOA(key=SIGNING_KEY),
        frames=[Frame()],
        blob_versioned_hashes=blob_versioned_hashes,
    )
    assert tx.max_fee == transaction_types.TransactionDefaults.max_fee
    assert "max_fee" not in tx.model_fields_set
    assert tx.max_fee_per_gas is None
    assert tx.max_fee_per_blob_gas is None
    tx.set_gas_price(
        gas_price=10,
        max_fee_per_gas=10,
        max_priority_fee_per_gas=1,
        max_fee_per_blob_gas=5,
    )
    assert tx.max_fee == transaction_types.TransactionDefaults.max_fee
    assert tx.fees == [tx.max_fee, 1]


def test_frame_tx_rejects_per_gas_fee_caps() -> None:
    """A frame transaction caps its fee with `max_fee` alone."""
    with pytest.raises(ValidationError, match="set max_fee"):
        Transaction(
            sender=EOA(key=SIGNING_KEY),
            frames=[Frame()],
            max_fee_per_gas=10,
        )


def test_derived_sender_matches_recovery() -> None:
    """The derived sender equals the one recovered from the signature."""
    signed = signable_transaction(
        secret_key=SIGNING_KEY
    ).with_signature_and_sender()
    assert signed.sender == recover_sender(signed)


def test_known_sender_skips_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sender holding the signing key is reused as-is."""

    def unexpected_recovery(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError(
            "recovered the public key even though the sender was known"
        )

    monkeypatch.setattr(
        transaction_types.PublicKey,
        "from_signature_and_message",
        unexpected_recovery,
    )
    sender = EOA(key=SIGNING_KEY)
    signed = signable_transaction(sender=sender).with_signature_and_sender()
    assert signed.sender == sender


@pytest.mark.parametrize(
    "sender",
    [
        pytest.param(EOA(key=OTHER_KEY), id="holds_another_key"),
        pytest.param(EOA(address=0x1234), id="keyless"),
    ],
)
def test_sender_without_the_signing_key_is_derived(sender: EOA) -> None:
    """A sender that does not hold the signing key is not trusted."""
    tx = signable_transaction(sender=sender, secret_key=SIGNING_KEY)
    assert tx.with_signature_and_sender().sender == EOA(key=SIGNING_KEY)


def test_reassigned_sender_does_not_override_the_signer() -> None:
    """
    A sender reassigned after construction is not trusted.

    `validate_assignment=True` lets `sender` be replaced while
    `secret_key` keeps the original key.
    """
    tx = signable_transaction(sender=EOA(key=SIGNING_KEY))
    assert tx.secret_key == SIGNING_KEY
    tx.sender = EOA(key=OTHER_KEY)
    assert tx.with_signature_and_sender().sender == EOA(key=SIGNING_KEY)


def test_mismatched_sender_address_is_trusted() -> None:
    """
    An `EOA` whose address does not derive from its key is taken as-is.
    """
    inconsistent = EOA(address=0x1234, key=SIGNING_KEY)
    signed = signable_transaction(
        sender=inconsistent
    ).with_signature_and_sender()
    assert signed.sender == inconsistent
    assert signed.sender != recover_sender(signed)


@pytest.mark.parametrize(
    "copy_transaction",
    [
        pytest.param(lambda tx: tx.copy(), id="copy"),
        pytest.param(lambda tx: tx.with_nonce(1), id="with_nonce"),
        pytest.param(lambda tx: tx.with_error([]), id="with_error"),
    ],
)
def test_frame_tx_copy_unsupported(
    copy_transaction: Callable[[Transaction], Transaction],
) -> None:
    """
    Copying a frame transaction raises instead of returning a copy whose
    proof frames have lost their signers.
    """
    tx = Transaction(sender=EOA(key=SIGNING_KEY), frames=[Frame()])
    with pytest.raises(NotImplementedError, match="frame transaction"):
        copy_transaction(tx)


@pytest.mark.parametrize(
    "budget",
    [
        pytest.param({}, id="default_budget"),
        pytest.param({"gas_limit_delta": 0}, id="budget_delta"),
    ],
)
def test_frame_tx_reused_frames_match_fresh_frames(
    budget: Dict[str, int],
) -> None:
    """
    Frames reused by a second frame transaction expect the receipts fresh
    frames would, whatever the first transaction deduced for them.
    """
    first_sender = EOA(key=SIGNING_KEY)
    second_sender = EOA(key=OTHER_KEY)

    def build_frames() -> List[Frame]:
        return [
            Frame.verify(),
            Frame.default(target=first_sender, **budget),
        ]

    shared_frames = build_frames()
    Transaction(sender=first_sender, frames=shared_frames).resolve_frames(
        Bogota
    )
    reused = Transaction(
        sender=second_sender, frames=shared_frames
    ).resolve_frames(Bogota)
    fresh = Transaction(
        sender=second_sender, frames=build_frames()
    ).resolve_frames(Bogota)
    assert reused.expected_receipt == fresh.expected_receipt


@pytest.mark.parametrize(
    "failing,expected",
    [
        pytest.param(
            None,
            [FrameOutcome.SUCCESS] * 3,
            id="success",
        ),
        pytest.param(
            (0, FrameOutcome.REVERT),
            [FrameOutcome.REVERT, FrameOutcome.SKIPPED, FrameOutcome.SKIPPED],
            id="first_reverts",
        ),
        pytest.param(
            (1, FrameOutcome.HALT),
            [FrameOutcome.UNROLLED, FrameOutcome.HALT, FrameOutcome.SKIPPED],
            id="inner_halts",
        ),
        pytest.param(
            (2, FrameOutcome.REVERT),
            [
                FrameOutcome.UNROLLED,
                FrameOutcome.UNROLLED,
                FrameOutcome.REVERT,
            ],
            id="closing_reverts",
        ),
    ],
)
def test_frame_batch(
    failing: Tuple[int, FrameOutcome] | None,
    expected: List[FrameOutcome],
) -> None:
    """
    Flag every frame of a batch but the last, unroll the frames before
    the first failing frame and skip those after it.
    """
    frames = [
        Frame.default(),
        Frame.sender(),
        Frame.default(),
    ]
    if failing is not None:
        index, outcome = failing
        frames[index] = frames[index].model_copy(update={"outcome": outcome})

    batch = Frame.batch(*frames)

    assert [frame.flags for frame in batch] == [
        FrameFlag.ATOMIC_BATCH,
        FrameFlag.ATOMIC_BATCH,
        0,
    ]
    assert [frame.outcome for frame in batch] == expected


@pytest.mark.parametrize(
    "frames",
    [
        pytest.param([Frame.default()], id="one_frame"),
        pytest.param(
            [Frame.default(), Frame.default(flags=FrameFlag.ATOMIC_BATCH)],
            id="flagged_last_frame",
        ),
        pytest.param(
            [Frame.default(outcome=FrameOutcome.UNROLLED), Frame.default()],
            id="preset_unrolled",
        ),
        pytest.param(
            [Frame.default(), Frame.default(outcome=FrameOutcome.SKIPPED)],
            id="preset_skipped",
        ),
        pytest.param([Frame.default(), Frame.verify()], id="verify_frame"),
    ],
)
def test_frame_batch_rejects(frames: List[Frame]) -> None:
    """Refuse a batch the EIP's static validity or `Frame.batch` rules out."""
    with pytest.raises(AssertionError):
        Frame.batch(*frames)


EXPECTATION_FIELDS = [
    pytest.param({"outcome": FrameOutcome.REVERT}, id="outcome"),
    pytest.param({"code": Op.STOP}, id="code"),
    pytest.param({"execution_gas": 0}, id="execution_gas"),
    pytest.param({"gas_limit_delta": 0}, id="gas_limit_delta"),
    pytest.param({"state_gas_limit_delta": 0}, id="state_gas_limit_delta"),
    pytest.param({"warm": True}, id="warm"),
    pytest.param({"delegated": False}, id="delegated_default_value"),
    pytest.param({"delegation_warm": True}, id="delegation_warm"),
    pytest.param({"pin_gas": False}, id="pin_gas"),
    pytest.param({"gas_used": 0}, id="gas_used"),
    pytest.param({"state_gas_used": 0}, id="state_gas_used"),
    pytest.param({"logs": []}, id="logs"),
]
"""
One value per expectation field. A value equal to the field's default
still counts, since the caller set it.
"""


def test_expectation_fields_name_every_expectation() -> None:
    """
    `EXPECTATION_FIELDS` sets every field left out of a frame's encoding
    other than a proof frame's signer, and every field marked as
    requiring resolution, so each test iterating it checks a new
    expectation too.
    """
    listed: Set[str] = set()
    for param in EXPECTATION_FIELDS:
        [expectation] = param.values
        assert isinstance(expectation, dict)
        listed |= expectation.keys()
    assert listed == {
        name for name, field in Frame.model_fields.items() if field.exclude
    } - {"signed_by"}
    assert listed >= {
        name
        for name, field in Frame.model_fields.items()
        if REQUIRES_RESOLUTION in field.metadata
    }


@pytest.mark.parametrize("expectation", EXPECTATION_FIELDS)
def test_frame_expectation_requires_resolution(
    expectation: Dict[str, Any],
) -> None:
    """Setting any expectation field requires the frame to be resolved."""
    assert Frame.default(**expectation).requires_resolution


@pytest.mark.parametrize(
    "frame",
    [
        pytest.param(Frame(), id="frame"),
        pytest.param(Frame.default(), id="default"),
        pytest.param(Frame.sender(), id="sender"),
        pytest.param(Frame.verify(), id="verify"),
        pytest.param(Frame.expiry(), id="expiry"),
    ],
)
def test_frame_without_expectations_requires_no_resolution(
    frame: Frame,
) -> None:
    """
    A frame setting no expectation field requires no resolution, and its
    transaction encodes without `resolve_frames`.
    """
    assert not frame.requires_resolution
    assert not frame.resolved
    Transaction(
        sender=EOA(key=SIGNING_KEY), frames=[Frame.verify(), frame]
    ).rlp()


@pytest.mark.parametrize("expectation", EXPECTATION_FIELDS)
def test_frame_tx_encoding_requires_resolution(
    expectation: Dict[str, Any],
) -> None:
    """
    A frame transaction whose frames set expectation fields encodes only
    once `resolve_frames` resolved them, so its signature never
    covers a budget that resolution changes afterwards.
    """
    tx = Transaction(
        sender=EOA(key=SIGNING_KEY),
        frames=[Frame.verify(), Frame.default(**expectation)],
    )
    with pytest.raises(AssertionError, match="resolve_frames"):
        tx.rlp()
    tx.resolve_frames(Bogota)
    assert tx.frames is not None
    assert all(frame.resolved for frame in tx.frames)
    tx.rlp()


@pytest.mark.parametrize(
    "read",
    [
        pytest.param(lambda tx: tx.rlp(), id="rlp"),
        pytest.param(lambda tx: tx.hash, id="hash"),
        pytest.param(lambda tx: tx.signature_hash, id="signature_hash"),
        pytest.param(lambda tx: tx.trie_value(), id="trie_value"),
    ],
)
def test_frame_tx_hashes_require_resolution(
    read: Callable[[Transaction], Any],
) -> None:
    """
    Every encoding and hash of a frame transaction requires its frames
    resolved, not only the ones that sign it.
    """
    tx = Transaction(
        sender=EOA(key=SIGNING_KEY),
        frames=[Frame.verify(), Frame.default(gas_limit_delta=0)],
    )
    with pytest.raises(AssertionError, match="resolve_frames"):
        read(tx)
    read(tx.resolve_frames(Bogota))


def test_frame_tx_has_no_signing_encoding() -> None:
    """
    A frame transaction signs a tree hash, so asking for the bytes it
    signs fails instead of returning an encoding nothing signs.
    """
    tx = Transaction(sender=EOA(key=SIGNING_KEY), frames=[Frame.verify()])
    with pytest.raises(NotImplementedError, match="signature_hash"):
        tx.rlp_signing_bytes()


@pytest.mark.parametrize("expectation", EXPECTATION_FIELDS)
def test_frame_copy_keeps_expectations(expectation: Dict[str, Any]) -> None:
    """
    A frame's copy keeps the expectation that was set and leaves the
    other expectations unset.
    """
    [(name, value)] = expectation.items()
    copy = Frame.sender(target=Address(0x1234), **expectation).copy(flags=0)
    assert getattr(copy, name) == value
    assert copy.requires_resolution
    assert copy.model_fields_set & set(Frame.model_fields) == {
        "mode",
        "target",
        "flags",
        name,
    }


def test_frame_copy_keeps_the_signer() -> None:
    """A proof frame's copy is signed later by the same signer."""
    frame = Frame.proof(EOA(key=SIGNING_KEY))
    copy = frame.copy(flags=0)
    assert frame.signed_by is not None
    assert copy.signed_by is frame.signed_by
    assert copy.data == frame.data


def test_frame_copy_kwargs_override_expectations() -> None:
    """An expectation passed to the copy replaces the kept one."""
    frame = Frame.sender(outcome=FrameOutcome.REVERT)
    assert frame.copy(outcome=FrameOutcome.SUCCESS).outcome == (
        FrameOutcome.SUCCESS
    )


def test_frame_tx_resolved_budget_is_signed() -> None:
    """
    A frame transaction encodes and signs its frames' resolved budgets, not
    the placeholder a frame declaring a budget delta starts with.
    """
    sender = EOA(key=SIGNING_KEY)
    target = Address(0x1234)
    resolved = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.default(target=target, gas_limit_delta=0),
        ],
    ).resolve_frames(Bogota)
    placeholder = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.default(target=target, gas_limit=Frame().gas_limit),
        ],
    )
    assert resolved.frames is not None
    assert resolved.frames[2].gas_limit != Frame().gas_limit
    assert resolved.rlp() != placeholder.rlp()
    assert placeholder.frames is not None
    assert resolved.frames[0].data != placeholder.frames[0].data


def test_frame_receipt_requires_resolution() -> None:
    """
    The receipt of a frame setting expectation fields is only available
    from its resolved copy in the transaction, not from the frame passed in.
    """
    frame = Frame.default(outcome=FrameOutcome.REVERT)
    with pytest.raises(AssertionError, match="resolve_frames"):
        frame.receipt(Bogota)
    tx = Transaction(
        sender=EOA(key=SIGNING_KEY), frames=[Frame.verify(), frame]
    ).resolve_frames(Bogota)
    assert tx.frames is not None
    assert tx.frames[2].resolved
    assert not frame.resolved
    receipt = tx.frames[2].receipt(Bogota)
    assert tx.expected_receipt is not None
    assert tx.expected_receipt.frame_receipts is not None
    assert receipt == tx.expected_receipt.frame_receipts[2]


def test_expected_receipt_as_sent_adds_the_proof_receipt() -> None:
    """
    Frame receipts written by hand gain the receipt of the proof frame
    the transaction added, and only then.
    """
    sender = EOA(key=SIGNING_KEY)
    written = [FrameReceipt(status=1, gas_used=7)]
    tx = Transaction(
        sender=sender,
        frames=[Frame.verify()],
        expected_receipt=TransactionReceipt(frame_receipts=written),
    )
    as_sent = tx.expected_receipt_as_sent()
    assert tx.frames is not None and as_sent is not None
    assert as_sent.frame_receipts == [tx.frames[0].receipt(Bogota), *written]
    assert tx.with_signature_and_sender().expected_receipt_as_sent() == (
        as_sent
    )

    assigned = Transaction(sender=sender, frames=[Frame.verify()])
    assigned.expected_receipt = TransactionReceipt(frame_receipts=written)
    assert assigned.expected_receipt_as_sent() == as_sent

    for complete in (
        Transaction(
            sender=sender,
            frames=[Frame.proof(sender), Frame.verify()],
            expected_receipt=TransactionReceipt(frame_receipts=written * 2),
        ),
        Transaction(
            sender=sender,
            frames=[Frame.verify()],
            prove_sender=False,
            expected_receipt=TransactionReceipt(frame_receipts=written),
        ),
        Transaction(sender=sender, frames=[Frame.verify()]).resolve_frames(
            Bogota
        ),
    ):
        assert complete.expected_receipt is not None
        assert complete.expected_receipt_as_sent() == complete.expected_receipt


SIGNERS = [
    pytest.param(EOA(key=SIGNING_KEY), id="eoa"),
    pytest.param(LeanSphincsKey(b"\x01" * 32), id="leansphincs"),
]


@pytest.mark.parametrize("signer", SIGNERS)
def test_proof_frame_defaults_to_signer_verifier(signer: Any) -> None:
    """
    A proof frame built from a signer targets the signer's protocol
    verifier, names the signer as its key, proves the signature hash of
    the signer's message length, and budgets exactly what the verifier
    needs.
    """
    frame = Frame.proof(signer)
    assert frame.mode == FrameMode.PROOF
    assert frame.target == signer.proof_verifier
    assert frame.proof_claim == encode_claim(
        bytes(signer).rjust(32, b"\x00"), bytes(signer.message_length)
    )
    assert len(frame.proof_bytes) == signer.signature_length
    assert int(frame.state_gas_limit) == 0
    assert int(frame.gas_limit) == (
        transaction_types.PROTOCOL_VERIFIER_ENTRY_GAS
        + transaction_types.PROTOCOL_VERIFIER_GAS[signer.proof_verifier]
    )
    assert frame.signed_by is signer


def test_proof_frame_gas_matches_fork() -> None:
    """
    The verifier costs and the entry charge `Frame.proof` budgets match
    the fork's: each protocol verifier's fixed cost, and a warm access.
    """
    gas_costs = Bogota.gas_costs()
    assert transaction_types.PROTOCOL_VERIFIER_GAS == {
        SECP256K1_VERIFIER: gas_costs.PROTOCOL_VERIFIER_SECP256K1,
        LEANSPHINCS_VERIFIER: gas_costs.PROTOCOL_VERIFIER_LEANSPHINCS,
    }
    assert transaction_types.PROTOCOL_VERIFIER_ENTRY_GAS == (
        Bogota.frame_entry_gas_calculator()(target_warm=True)
    )


@pytest.mark.parametrize("signer", SIGNERS)
def test_proof_frame_explicit_msg_signed_at_once(signer: Any) -> None:
    """
    A proof frame over an explicit `msg` is signed as it is built, since
    its proof does not depend on the transaction.
    """
    msg = b"\x5a" * signer.message_length
    frame = Frame.proof(signer, msg=msg)
    assert frame.signed_by is None
    assert frame.proof_claim[-len(msg) :] == msg
    assert frame.proof_bytes == signer.sign_message(msg)


@pytest.mark.parametrize("signer", SIGNERS)
def test_proof_frame_rejects_zero_msg_to_sign(signer: Any) -> None:
    """
    A zero `msg` stands for the canonical signature hash, so the helper
    refuses to sign the zero digest for it; an explicit proof is kept.
    """
    zero_msg = bytes(signer.message_length)
    with pytest.raises(AssertionError, match="zero msg"):
        Frame.proof(signer, msg=zero_msg)
    proof = signer.sign_message(zero_msg)
    assert Frame.proof(signer, proof=proof).proof_bytes == proof


def test_proof_frame_hash_commits_to_proof_length() -> None:
    """
    The signature hash covers a proof frame's claim and its proof's
    length, and not the proof's bytes, which only the trie value covers.
    """
    sender = EOA(key=SIGNING_KEY)

    def build(proof: bytes) -> Transaction:
        frame = Frame.proof(
            key=Hash(1), msg=Hash(1), proof=proof, target=CONTRACT_VERIFIER
        )
        return Transaction(sender=sender, nonce=0, frames=[frame])

    tx = build(b"\x01\x02")
    replaced = build(b"\x03\x04")
    lengthened = build(b"\x01\x02\x00")
    assert tx.signature_hash_40 == replaced.signature_hash_40
    assert tx.trie_value() != replaced.trie_value()
    assert tx.signature_hash_40 != lengthened.signature_hash_40


def test_unset_frame_target_is_the_sender() -> None:
    """
    A frame's target defaults to its transaction's sender, without a
    change to the frame given, and an explicit `None` stays empty.
    """
    sender = EOA(key=SIGNING_KEY)
    frames = [Frame.verify(), Frame.sender(target=None), Frame.expiry()]
    tx = Transaction(sender=sender, nonce=0, frames=frames, prove_sender=False)
    assert tx.frames is not None
    assert [frame.target for frame in tx.frames] == [
        Address(sender),
        None,
        Frame.expiry().target,
    ]
    assert "target" not in frames[0].model_fields_set
    with pytest.raises(DecodingError):
        decode_transaction(bytes(tx.rlp()))


def test_proof_frame_budgets_every_protocol_verifier() -> None:
    """
    A proof frame has a default budget for exactly the protocol verifiers
    the forks list: one left out would get a generic frame's budget.
    """
    verifiers = {
        verifier
        for fork in ALL_FORKS
        for verifier in fork.protocol_verifiers()
    }
    assert verifiers == set(transaction_types.PROTOCOL_VERIFIER_GAS)


def test_p256_proof_frame_needs_target() -> None:
    """
    No protocol verifier checks P-256 signatures, so a P256 signer's proof
    frame must name its contract verifier, which gets no verifier budget.
    """
    with pytest.raises(AssertionError, match="no protocol verifier"):
        Frame.proof(P256Signer(1))
    frame = Frame.proof(P256Signer(1), target=CONTRACT_VERIFIER)
    assert frame.target == CONTRACT_VERIFIER
    assert frame.gas_limit == Frame().gas_limit


def test_expiry_frame_target_fixed() -> None:
    """An expiry frame always targets the expiry verifier."""
    assert Frame.expiry().target is not None
    with pytest.raises(AssertionError, match="not an expiry frame"):
        Frame.expiry(target=Address(0x1234))


# Warmth deduction

STRANGER = Address(0x1234)
"""An address outside the warm set a transaction starts with."""


@pytest.mark.parametrize(
    "target,warm",
    [
        pytest.param("sender", True, id="sender"),
        pytest.param(Address(0x01), True, id="precompile"),
        pytest.param(SECP256K1_VERIFIER, False, id="protocol_verifier"),
        pytest.param(STRANGER, False, id="stranger"),
    ],
)
def test_frame_tx_deduces_target_warmth(target: Any, warm: bool) -> None:
    """
    A frame whose target is in the warm set a transaction starts with, the
    sender or a precompile, is warm unless it says otherwise.
    """
    sender = EOA(key=SIGNING_KEY)
    if isinstance(target, str):
        target = sender
    tx = Transaction(
        sender=sender, frames=[Frame.verify(), Frame.default(target=target)]
    ).resolve_frames(Bogota)
    assert tx.frames is not None
    assert tx.frames[2].warm is warm


@pytest.mark.parametrize(
    "target,warm",
    [
        pytest.param(SECP256K1_VERIFIER, True, id="protocol_verifier"),
        pytest.param(Address(0x01), True, id="precompile"),
        pytest.param("sender", False, id="sender"),
        pytest.param(STRANGER, False, id="stranger"),
    ],
)
def test_proof_frame_deduces_verifier_warmth(target: Any, warm: bool) -> None:
    """
    A proof frame's verifier is warm only when it is in the access sets
    such a frame starts with: the precompiles and the protocol verifiers.
    """
    sender = EOA(key=SIGNING_KEY)
    if isinstance(target, str):
        target = sender
    tx = Transaction(
        sender=sender,
        frames=[Frame.proof(sender, target=target), Frame.verify()],
    ).resolve_frames(Bogota)
    assert tx.frames is not None
    assert tx.frames[0].warm is warm


@pytest.mark.parametrize(
    "target,warm",
    [
        pytest.param(None, False, id="sender_declared_cold"),
        pytest.param(STRANGER, True, id="stranger_declared_warm"),
    ],
)
def test_frame_tx_keeps_declared_warmth(target: Any, warm: bool) -> None:
    """
    A frame that declares its warmth keeps it, such as a target an earlier
    frame touched, whatever the deduction would give.
    """
    tx = Transaction(
        sender=EOA(key=SIGNING_KEY),
        frames=[Frame.verify(), Frame.default(target=target, warm=warm)],
    ).resolve_frames(Bogota)
    assert tx.frames is not None
    assert tx.frames[2].warm is warm


def test_frame_tx_warmth_prices_entry() -> None:
    """A warm target is charged less at entry than a cold one."""
    sender = EOA(key=SIGNING_KEY)
    frames = [
        Transaction(
            sender=sender,
            frames=[Frame.verify(), Frame.default(target=target)],
        ).resolve_frames(Bogota)
        for target in (sender, STRANGER)
    ]
    warm_frame, cold_frame = (tx.frames[2] for tx in frames if tx.frames)
    assert warm_frame.entry_gas(Bogota) < cold_frame.entry_gas(Bogota)


# Settlement


def test_frame_settlement_arithmetic() -> None:
    """
    The settled amounts follow from the execution gas, state gas, calldata
    floor and refund: the floor holds the refunded execution gas up, state
    gas is never refunded or floored, and the header takes the larger
    dimension.
    """
    settlement = FrameSettlement(
        execution_gas=100,
        state_gas=30,
        calldata_floor=80,
        effective_refund=40,
    )
    assert settlement.gas_before_refund == 130
    assert settlement.floor_binds()
    assert not settlement.floor_binds(after_refund=False)
    assert settlement.payer_gas_used() == 80 + 30
    assert settlement.block_gas_used() == 100 + 30
    assert settlement.block_header_gas_used() == 100

    state_heavy = FrameSettlement(
        execution_gas=100, state_gas=300, calldata_floor=0, effective_refund=0
    )
    assert not state_heavy.floor_binds()
    assert state_heavy.payer_gas_used() == 400
    assert state_heavy.block_header_gas_used() == 300


def resolved_frame_tx(**frame_fields: Any) -> Transaction:
    """Return a resolved frame transaction with one `DEFAULT` frame."""
    return Transaction(
        sender=EOA(key=SIGNING_KEY),
        frames=[Frame.verify(), Frame.default(**frame_fields)],
    ).resolve_frames(Bogota)


def test_frame_settlement_sums_receipts() -> None:
    """
    The settled execution and state gas grow by exactly what a frame's
    receipt reports.
    """
    base = resolved_frame_tx(gas_used=0, state_gas_used=0).frame_settlement(
        Bogota
    )
    more = resolved_frame_tx(
        gas_used=1_000, state_gas_used=500
    ).frame_settlement(Bogota)
    assert more.execution_gas - base.execution_gas == 1_000
    assert more.state_gas - base.state_gas == 500
    assert more.calldata_floor == base.calldata_floor


@pytest.mark.parametrize(
    "refund,capped",
    [
        pytest.param(1, False, id="below_cap"),
        pytest.param(10**9, True, id="above_cap"),
    ],
)
def test_frame_settlement_caps_refund(refund: int, capped: bool) -> None:
    """The refund survives up to the fork's share of the spent gas."""
    tx = resolved_frame_tx(gas_used=50_000)
    settlement = tx.frame_settlement(Bogota, refund=refund)
    cap = settlement.gas_before_refund // Bogota.max_refund_quotient()
    assert settlement.effective_refund == (cap if capped else refund)


def test_frame_settlement_matches_expected_receipt() -> None:
    """
    The expected receipt charges the payer what the settlement gives, for
    the refund the frames were resolved with.
    """
    sender = EOA(key=SIGNING_KEY)
    tx = Transaction(
        sender=sender,
        frames=[Frame.verify(), Frame.default(gas_used=50_000)],
    ).resolve_frames(Bogota, refund=1_000)
    assert tx.expected_receipt is not None
    assert tx.expected_receipt.payer == sender
    assert (
        tx.expected_receipt.cumulative_gas_used
        == tx.frame_settlement(Bogota, refund=1_000).payer_gas_used()
    )


def test_frame_settlement_unpinned_without_total() -> None:
    """
    A frame whose execution gas is unpinned leaves the receipt's total
    unpinned too, since the total follows from every frame's gas.
    """
    tx = resolved_frame_tx(pin_gas=False)
    assert tx.expected_receipt is not None
    assert tx.expected_receipt.cumulative_gas_used is None


# Proof frames signed by the sender


def test_frame_tx_default_proof_from_sender() -> None:
    """
    A frame transaction without proof frames gets a leading proof frame
    signed by its sender, and its `VERIFY` frame's data stays empty, as
    the default code requires; a sender without a key, or one opting out,
    gets none.
    """
    sender = EOA(key=SIGNING_KEY)
    tx = Transaction(sender=sender, frames=[Frame.verify()])
    assert tx.frames is not None
    assert len(tx.frames) == 2
    assert tx.frames[0].mode == FrameMode.PROOF
    assert tx.frames[0].signed_by is sender
    assert tx.frames[1].data == Bytes(b"")

    keyless = Transaction(sender=EOA(Address(0x1234)), frames=[Frame.verify()])
    assert keyless.frames is not None and len(keyless.frames) == 1

    opted_out = Transaction(
        sender=sender, frames=[Frame.verify()], prove_sender=False
    )
    assert opted_out.frames is not None and len(opted_out.frames) == 1


def test_frame_tx_proof_frames_signed() -> None:
    """
    Proof frames over the canonical signature hash are signed with their
    signer's key when the transaction is.
    """
    sender = EOA(key=SIGNING_KEY)
    payer = EOA(key=OTHER_KEY)
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.proof(payer),
            Frame.proof(P256Signer(1), target=CONTRACT_VERIFIER),
            Frame.proof(LeanSphincsKey(1)),
            Frame.verify(flags=2),
            Frame.verify(flags=1, target=payer),
        ],
    )
    assert tx.frames is not None
    sig_hash = tx.signature_hash
    wide_sig_hash = tx.signature_hash_40
    tx.rlp()
    signers: List[Signer] = [
        sender,
        payer,
        P256Signer(1),
        LeanSphincsKey(1),
    ]
    for frame, signer in zip(tx.frames[:4], signers, strict=True):
        assert frame.signed_by is None
        assert frame.proof_bytes == signer.sign_message(
            wide_sig_hash[: signer.message_length]
        )
    assert tx.frames[3].proof_claim[-40:] == bytes(40)
    # Signing fills in the proofs, which the hash elides.
    assert tx.signature_hash == sig_hash


def test_frame_tx_proof_frames_copied() -> None:
    """
    Frames passed in are copied, so signing a transaction never modifies
    a proof frame shared with the caller or another transaction.
    """
    sender = EOA(key=SIGNING_KEY)
    proof = Frame.proof(sender)
    first = Transaction(sender=sender, frames=[proof, Frame.verify()])
    second = Transaction(
        sender=sender, frames=[proof, Frame.verify(), Frame.default()]
    )
    first.rlp()
    second.rlp()
    assert first.frames is not None and second.frames is not None
    assert first.frames[0] is not proof
    assert proof.signed_by is sender
    assert proof.proof_bytes == bytes(65)
    assert first.frames[0].data != second.frames[0].data


@pytest.mark.parametrize(
    "proofs",
    [
        pytest.param([], id="no_proofs"),
        pytest.param([{}], id="over_signature_hash"),
        pytest.param([{"msg": Hash(1)}], id="explicit_msg"),
        pytest.param([{}, {"msg": Hash(1)}], id="mixed"),
    ],
)
def test_frame_tx_hash_matches_spec(proofs: List[Dict[str, Any]]) -> None:
    """
    A frame transaction is identified as the spec identifies it: by its
    canonical signature hash, and not by the hash of its encoding.
    """
    sender = EOA(key=SIGNING_KEY)
    tx = Transaction(
        sender=sender,
        frames=[
            *(Frame.proof(sender, **proof) for proof in proofs),
            Frame.verify(),
        ],
        prove_sender=False,
    )
    encoded = tx.rlp()
    assert tx.hash == get_transaction_hash(bytes(encoded))
    assert tx.hash == tx.signature_hash
    assert tx.hash != encoded.keccak256()


@pytest.mark.parametrize(
    "nonce_keys",
    [
        pytest.param(None, id="default"),
        pytest.param([0], id="zero_key"),
        pytest.param([1, 2], id="two_keys"),
        pytest.param([2**256 - 1], id="max_key"),
    ],
)
def test_frame_tx_nonce_keys_match_spec(nonce_keys: List[int] | None) -> None:
    """
    A frame transaction encodes its nonce keys where the spec reads
    them: an empty list by default, and the given keys otherwise.
    """
    sender = EOA(key=SIGNING_KEY)
    tx = Transaction(
        sender=sender,
        nonce_keys=nonce_keys,
        frames=[Frame.proof(sender), Frame.verify()],
    )
    encoded = bytes(tx.rlp())
    decoded = decode_transaction(encoded)
    assert isinstance(decoded, FrameTransaction)
    assert [int(key) for key in decoded.nonce_keys] == (nonce_keys or [])
    assert tx.hash == get_transaction_hash(encoded)


def test_nonce_keys_rejected_outside_frame_tx() -> None:
    """Only a frame transaction encodes nonce keys."""
    with pytest.raises(ValidationError, match="nonce_keys must be None"):
        Transaction(nonce_keys=[1])


def proof_frame_tx(*proofs: Frame) -> Transaction:
    """Return a frame transaction carrying the given proof frames."""
    return Transaction(
        sender=EOA(key=SIGNING_KEY),
        frames=[*proofs, Frame.verify()],
        prove_sender=False,
    )


def raw_proof(proof: bytes) -> Frame:
    """Return a proof frame carrying `proof` for one fixed claim."""
    return Frame.proof(
        target=Address(0x1234), key=b"\x01", msg=Hash(1), proof=proof
    )


@pytest.mark.parametrize(
    "first,second,same_hash",
    [
        pytest.param(
            [raw_proof(b"\x01")],
            [raw_proof(b"\x02")],
            True,
            id="replaced_proof",
        ),
        pytest.param(
            [raw_proof(b"\x01"), raw_proof(b"\x02")],
            [raw_proof(b"\x02"), raw_proof(b"\x01")],
            True,
            id="proof_order",
        ),
        pytest.param(
            [raw_proof(b"\x01")],
            [raw_proof(b"\x01\x00")],
            False,
            id="lengthened_proof",
        ),
        pytest.param(
            [raw_proof(b"\x01")],
            [raw_proof(b"\x01"), raw_proof(b"\x01")],
            False,
            id="duplicated_proof",
        ),
    ],
)
def test_frame_tx_hash_elides_proofs(
    first: List[Frame], second: List[Frame], same_hash: bool
) -> None:
    """
    Frame transactions that differ only in proofs of the same length, or
    in their order under one claim, share a hash, as the spec gives it.
    Only the hash of their encoding tells them apart.
    """
    one, other = proof_frame_tx(*first), proof_frame_tx(*second)
    assert (one.signature_hash == other.signature_hash) is same_hash
    assert (one.hash == other.hash) is same_hash
    for tx in (one, other):
        assert tx.hash == get_transaction_hash(bytes(tx.rlp()))
    assert one.rlp().keccak256() != other.rlp().keccak256()


EIP_HASH_VECTORS = json.loads(
    (
        Path(__file__).resolve().parents[6]
        / "tests"
        / "bogota"
        / "eip8141_frame_transactions"
        / "transaction_hash_vectors.json"
    ).read_text()
)
"""
The transaction hash vectors of EIP-8141, the transactions of the EIP's
`assets/eip-8141/transaction-hash-vectors.json` kept with the EIP's tests,
which read the same file.
"""


@pytest.mark.parametrize(
    "vector", EIP_HASH_VECTORS, ids=lambda vector: vector["name"]
)
def test_frame_tx_hash_eip_vectors(vector: Dict[str, Any]) -> None:
    """
    The spec gives each of the EIP's example transactions both signature
    hashes, the identifying hash, the root, and the resolved claims that
    the EIP lists for it.
    """
    encoded = bytes(Bytes(vector["rawTransaction"]))
    tx = decode_transaction(encoded)
    assert isinstance(tx, FrameTransaction)
    assert frame_transaction_root(tx) == Bytes(vector["txRoot"])
    assert compute_frame_signature_hash(tx) == Hash(vector["sigHash"])
    signature_hash_40 = compute_frame_signature_hash_40(tx)
    assert signature_hash_40 == Bytes(vector["wideSigHash"])
    assert get_transaction_hash(encoded) == Hash(vector["txHash"])
    if "resolvedClaims" in vector:
        resolved_claims = [
            resolve_claim(frame.data, signature_hash_40)
            for frame in tx.frames
            if frame.mode == SpecFrameMode.PROOF
        ]
        assert resolved_claims == [
            Bytes(claim) for claim in vector["resolvedClaims"]
        ]


EIP_MIXED_SIGNATURES = json.loads(
    (
        Path(__file__).resolve().parents[6]
        / "tests"
        / "bogota"
        / "eip8141_frame_transactions"
        / "mixed_signatures.json"
    ).read_text()
)
"""
The EIP's transaction proven with both protocol verifiers, a copy of its
`assets/eip-8141/mixed-signatures.json`.
"""


def test_frame_tx_mixed_signatures_eip_vector() -> None:
    """
    The spec gives the EIP's transaction proven with both protocol
    verifiers the hashes and resolved claims the EIP lists for it, and
    each protocol verifier accepts its proof and rejects it altered.
    """
    vector = EIP_MIXED_SIGNATURES
    encoded = bytes(Bytes(vector["rawTransaction"]))
    tx = decode_transaction(encoded)
    assert isinstance(tx, FrameTransaction)
    payload_hash = frame_transaction_root(tx)[:32]
    assert payload_hash == Hash(vector["payloadHash"])
    assert get_transaction_hash(encoded) == Hash(vector["txHash"])
    assert compute_frame_signature_hash(tx) == Hash(vector["sigHash"])
    signature_hash_40 = compute_frame_signature_hash_40(tx)
    assert signature_hash_40 == Bytes(vector["wideSigHash"])
    proof_frames = [
        frame for frame in tx.frames if frame.mode == SpecFrameMode.PROOF
    ]
    resolved_claims = [Bytes(claim) for claim in vector["resolvedClaims"]]
    assert len(proof_frames) == len(resolved_claims) == 2
    targets = set()
    for frame, claim in zip(proof_frames, resolved_claims, strict=True):
        assert resolve_claim(frame.data, signature_hash_40) == claim
        targets.add(frame.target)
        verifier = PROTOCOL_VERIFIERS[frame.target]
        proof = bytes(frame.data[claim_length(frame.data) :])
        assert verifier.verify(claim + proof)
        altered = proof[:-1] + bytes([proof[-1] ^ 1])
        assert not verifier.verify(claim + altered)
    assert targets == set(PROTOCOL_VERIFIERS)


def test_frame_signature_hash_40_matches_spec() -> None:
    """
    The framework's 40-byte signature hash and trie value are the spec's
    for the same transaction, and the first 32 bytes of the former are the
    canonical signature hash.
    """
    sender = EOA(key=SIGNING_KEY)
    tx = Transaction(
        sender=sender,
        frames=[Frame.proof(sender), Frame.verify(), Frame.default()],
    ).resolve_frames(Bogota)
    spec_tx = decode_transaction(bytes(tx.rlp()))
    assert isinstance(spec_tx, FrameTransaction)
    assert tx.signature_hash_40 == compute_frame_signature_hash_40(spec_tx)
    assert tx.signature_hash == compute_frame_signature_hash(spec_tx)
    assert tx.trie_value() == b"\x06" + frame_transaction_root(spec_tx)


@pytest.mark.parametrize(
    "frame",
    [
        pytest.param(Frame.sender(), id="no_expectation_fields"),
        pytest.param(Frame.default(gas_used=0), id="expectation_fields"),
    ],
)
def test_frame_settlement_requires_resolved_frames(frame: Frame) -> None:
    """
    Settling a frame transaction's gas requires `resolve_frames`
    first, which deduces the frames' warmth: settled any earlier, a frame
    targeting the sender would be priced as cold.
    """
    tx = Transaction(
        sender=EOA(key=SIGNING_KEY), frames=[Frame.verify(), frame]
    )
    with pytest.raises(AssertionError, match="resolve_frames"):
        tx.frame_settlement(Bogota)
    tx.resolve_frames(Bogota)
    tx.frame_settlement(Bogota)


def test_frame_settlement_requires_pinned_gas() -> None:
    """
    A frame whose execution gas is unpinned leaves nothing to settle the
    transaction's gas from, rather than counting as no gas.
    """
    tx = resolved_frame_tx(pin_gas=False)
    with pytest.raises(AssertionError, match="unpinned"):
        tx.frame_settlement(Bogota)
