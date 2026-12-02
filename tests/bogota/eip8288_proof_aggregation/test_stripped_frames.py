"""
Aggregatable and stripped proof frames under
[EIP-8288](https://eips.ethereum.org/EIPS/eip-8288).

A proof frame verified by the leanSPHINCS verifier precompile with neither
`PROOF_READ_FLAG` nor `PROOF_COMMIT_FLAG` is aggregatable: a block may
strip its proof, leaving `[claim, len(proof)]`, and prove its claim in the
block's dependency proof instead. Every other proof frame keeps its proof.
Stripping changes neither the signature hash, nor the gas charged, nor
what the transaction's code observes.
"""

from typing import List, Optional, Tuple

import pytest
from execution_testing import (
    Account,
    Alloc,
    BalAccountExpectation,
    Block,
    BlockAccessListExpectation,
    BlockchainTestFiller,
    Bytes,
    Fork,
    Frame,
    GasFee,
    Hash,
    Header,
    LeanSphincsKey,
    Op,
    P256Signer,
    Transaction,
    TransactionException,
)

from ..eip8141_frame_transactions.spec import Spec as Spec8141
from ..eip8141_frame_transactions.test_proof_accounts import (
    BODY_CODE,
    SLOT_EXECUTED,
    account_code,
    make_owner,
)
from .helpers import (
    DIGESTS,
    KEYS,
    VERIFIER_GAS,
    Dependency,
    claim_of,
    dependency,
    deps_hash,
    frame_transaction,
    lean_proof,
    stripped_frame,
)
from .spec import ref_spec_8288

REFERENCE_SPEC_GIT_PATH = ref_spec_8288.git_path
REFERENCE_SPEC_VERSION = ref_spec_8288.version

pytestmark = pytest.mark.valid_from("Bogota")

ProofSpec = Tuple[int, Optional[int], bool]
"""
A leanSPHINCS proof frame: the index of its key, the index of its digest
(`None` for the canonical signature hash), and whether it is stripped.
"""


def build(
    pre: Alloc, transactions: List[List[ProofSpec]]
) -> Tuple[List[Transaction], List[Dependency]]:
    """
    Return one frame transaction per entry of `transactions`, with its
    leanSPHINCS proof frames, and the dependencies of the stripped ones.
    """
    txs = []
    dependencies = []
    for proofs in transactions:
        tx = frame_transaction(
            pre,
            [
                lean_proof(
                    KEYS[key], None if msg is None else DIGESTS[msg], strip=s
                )
                for key, msg, s in proofs
            ],
        )
        signature_hash = Hash(tx.rlp_signing_bytes().keccak256())
        for key, msg, s in proofs:
            if s:
                digest = signature_hash if msg is None else DIGESTS[msg]
                dependencies.append(dependency(KEYS[key], digest))
        txs.append(tx)
    return txs, dependencies


@pytest.mark.parametrize(
    "transactions",
    [
        pytest.param([[(0, 0, True)]], id="explicit_msg"),
        pytest.param([[(0, None, True)]], id="signature_hash_msg"),
        pytest.param([[(0, 0, False)]], id="every_proof_inline"),
        pytest.param(
            [[(0, 0, False), (1, 1, True)]], id="inline_and_stripped"
        ),
        pytest.param(
            [[(0, 0, True), (0, 0, True)]], id="same_claim_twice_in_tx"
        ),
        pytest.param(
            [[(0, 0, True)], [(0, 0, True)]], id="same_claim_across_txs"
        ),
        pytest.param(
            [[(0, 0, False)], [(0, 0, True)]],
            id="same_claim_inline_and_stripped",
        ),
        pytest.param([[(0, 0, True), (1, 0, True)]], id="same_msg_two_keys"),
        pytest.param(
            [[(2, 3, True), (1, 2, True), (0, None, True)], [(3, 0, True)]],
            id="many_claims",
        ),
    ],
)
def test_stripped_claims(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    transactions: List[List[ProofSpec]],
) -> None:
    """
    Accept a block stripping any subset of its aggregatable proofs, its
    dependency proof covering exactly the stripped claims, each mapped to
    `(0x10, msg, key)` with a zero `msg` resolved to the signature hash.
    """
    txs, dependencies = build(pre, transactions)
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=txs,
                header_verify=Header(block_deps_hash=deps_hash(dependencies)),
            )
        ],
        post={},
    )


def test_dependency_order(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Sort dependencies by message, then key: of two claims, the one with
    the smaller key and the larger message sorts last.
    """
    small, large = sorted(KEYS[:2], key=bytes)
    first = dependency(large, DIGESTS[0])
    last = dependency(small, DIGESTS[1])
    tx = frame_transaction(
        pre,
        [lean_proof(small, DIGESTS[1]), lean_proof(large, DIGESTS[0])],
    )
    digest = Hash(Bytes(first[0] + first[1] + last[0] + last[1]).keccak256())
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=[tx], header_verify=Header(block_deps_hash=digest))],
        post={},
    )


SLOT_KEY = 0x10
SLOT_MSG = 0x11
SLOT_VERIFIER = 0x12
SLOT_DATA_LENGTH = 0x13
SLOT_GAS_USED = 0x14


@pytest.mark.parametrize("strip", [True, False], ids=["stripped", "inline"])
@pytest.mark.parametrize(
    "gas_limit",
    [VERIFIER_GAS, VERIFIER_GAS + 10_000],
    ids=["exact_budget", "surplus_budget"],
)
def test_stripped_frame_observed_as_inline(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    strip: bool,
    gas_limit: int,
) -> None:
    """
    Expose a stripped frame to the transaction's code as if its proof
    were inline: the same claim through `PROOFPARAM`, the same data length
    and the full execution budget charged through `FRAMEPARAM`.
    """
    key = KEYS[0]
    code = (
        Op.SSTORE(SLOT_KEY, Op.PROOFPARAM(1, Spec8141.PROOFPARAM_KEY))
        + Op.SSTORE(SLOT_MSG, Op.PROOFPARAM(1, Spec8141.PROOFPARAM_MSG))
        + Op.SSTORE(
            SLOT_VERIFIER, Op.PROOFPARAM(1, Spec8141.PROOFPARAM_VERIFIER)
        )
        + Op.SSTORE(
            SLOT_DATA_LENGTH, Op.FRAMEPARAM(1, Spec8141.FRAMEPARAM_DATA_LENGTH)
        )
        + Op.SSTORE(
            SLOT_GAS_USED,
            Op.FRAMEPARAM(1, Spec8141.FRAMEPARAM_EXECUTION_GAS_USED),
        )
    )
    target = pre.deploy_contract(code)
    tx = frame_transaction(
        pre,
        [lean_proof(key, strip=strip, gas_limit=gas_limit)],
        body=Frame.sender(target=target),
    )
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=[tx])],
        post={
            target: Account(
                storage={
                    SLOT_KEY: int.from_bytes(bytes(key), "big"),
                    SLOT_MSG: 0,
                    SLOT_VERIFIER: Spec8141.LEANSPHINCS_VERIFIER,
                    SLOT_DATA_LENGTH: Spec8141.PROOF_CLAIM_LENGTH
                    + Spec8141.LEANSPHINCS_SIGNATURE_LENGTH,
                    SLOT_GAS_USED: gas_limit,
                }
            )
        },
    )


@pytest.mark.parametrize("strip", [True, False], ids=["stripped", "inline"])
def test_stripped_frame_accesses_verifier_as_inline(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    fork: Fork,
    strip: bool,
) -> None:
    """
    Enter a stripped frame as an inline one, skipping only the
    verification: both record the leanSPHINCS verifier in the block
    access list and charge the transaction the same gas.
    """
    tx = frame_transaction(pre, [lean_proof(KEYS[0], strip=strip)])
    tx = tx.resolve_frames(fork)
    gas_used = tx.frame_settlement(fork).payer_gas_used()
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                expected_block_access_list=BlockAccessListExpectation(
                    account_expectations={
                        Spec8141.LEANSPHINCS_VERIFIER: (
                            BalAccountExpectation.empty()
                        ),
                    },
                ),
            )
        ],
        post={tx.sender: Account(balance_change=-GasFee(tx, gas=gas_used))},
    )


def test_account_authorized_by_stripped_claim(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Approve a leanSPHINCS account's transaction on its stripped claim
    over the signature hash, which only the dependency proof establishes.
    """
    owner = make_owner("leansphincs", pre, 1)
    assert isinstance(owner.signer, LeanSphincsKey)
    sender = pre.deploy_contract(account_code(owner), balance=10**18)
    target = pre.deploy_contract(BODY_CODE)
    tx = Transaction(
        sender=sender,
        nonce=1,
        frames=[
            lean_proof(owner.signer),
            Frame.verify(),
            Frame.sender(target=target),
        ],
    )
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=[tx])],
        post={
            sender: Account(nonce=2),
            target: Account(storage={SLOT_EXECUTED: 1}),
        },
    )


def test_contract_verifier_claim_stays_inline(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Cover only the leanSPHINCS claim with the aggregate when a contract
    verifier proves the same message and key, its proof staying inline.
    """
    key = KEYS[0]
    tx = frame_transaction(
        pre,
        [
            lean_proof(key, DIGESTS[0]),
            Frame.proof(
                key=bytes(key),
                msg=DIGESTS[0],
                proof=b"",
                target=pre.deploy_contract(Op.STOP),
                gas_limit=20_000,
            ),
        ],
    )
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[tx],
                header_verify=Header(
                    block_deps_hash=deps_hash([dependency(key, DIGESTS[0])])
                ),
            )
        ],
        post={},
    )


def invalid_stripped_frames() -> List[object]:
    """Return the stripped proof frames no block may carry."""
    claim = claim_of(KEYS[0], DIGESTS[0])
    length = Spec8141.LEANSPHINCS_SIGNATURE_LENGTH
    p256 = P256Signer(1)
    return [
        pytest.param(
            stripped_frame(claim, length, flags=Spec8141.PROOF_READ_FLAG),
            id="read_flag",
        ),
        pytest.param(
            stripped_frame(claim, length, flags=Spec8141.PROOF_COMMIT_FLAG),
            id="commit_flag",
        ),
        pytest.param(
            stripped_frame(
                claim,
                length,
                flags=Spec8141.PROOF_READ_FLAG | Spec8141.PROOF_COMMIT_FLAG,
            ),
            id="both_flags",
        ),
        pytest.param(
            stripped_frame(
                bytes(32) + bytes(DIGESTS[0]),
                65,
                target=Spec8141.SECP256K1_VERIFIER,
                gas_limit=100 + Spec8141.SECP256K1_VERIFIER_GAS,
            ),
            id="secp256k1_verifier",
        ),
        pytest.param(
            stripped_frame(
                bytes(p256) + bytes(DIGESTS[0]),
                128,
                target=Spec8141.P256_VERIFIER,
                gas_limit=100 + Spec8141.P256_VERIFIER_GAS,
            ),
            id="p256_verifier",
        ),
        pytest.param(
            stripped_frame(claim, length, target=Spec8141.ENTRY_POINT),
            id="contract_verifier",
        ),
        pytest.param(stripped_frame(claim[:63], length), id="claim_63_bytes"),
        pytest.param(
            stripped_frame(claim + b"\x00", length), id="claim_65_bytes"
        ),
        pytest.param(stripped_frame(b"", length), id="empty_claim"),
        pytest.param(
            stripped_frame(bytes(32) + bytes(DIGESTS[0]), length),
            id="zero_key",
        ),
        pytest.param(stripped_frame(claim, length - 1), id="short_proof"),
        pytest.param(stripped_frame(claim, length + 1), id="long_proof"),
        pytest.param(stripped_frame(claim, 0), id="no_proof"),
        pytest.param(
            stripped_frame(claim, length, gas_limit=VERIFIER_GAS - 1),
            id="budget_below_verifier",
        ),
        pytest.param(
            stripped_frame(claim, length, gas_limit=0), id="zero_budget"
        ),
    ]


@pytest.mark.exception_test
@pytest.mark.parametrize("frame", invalid_stripped_frames())
def test_invalid_stripped_frame(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    frame: Frame,
) -> None:
    """
    Reject a block carrying a stripped proof frame that is not
    aggregatable, whose claim is not 64 bytes with a nonzero key, whose
    declared proof length is not a leanSPHINCS signature's, or whose
    budget does not cover the verifier call.
    """
    tx = frame_transaction(
        pre, [frame], error=TransactionException.TYPE_6_INVALID_FRAME_FORMAT
    )
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=[tx], exception=tx.error)],
        post={},
    )


@pytest.mark.exception_test
@pytest.mark.parametrize(
    "mode",
    [Spec8141.MODE_DEFAULT, Spec8141.MODE_VERIFY, Spec8141.MODE_SENDER],
    ids=["default", "verify", "sender"],
)
def test_stripped_data_on_non_proof_frame(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    mode: int,
) -> None:
    """Reject a block carrying stripped data in a frame of another mode."""
    claim = claim_of(KEYS[0], DIGESTS[0])
    frame = Frame(
        mode=mode,
        target=pre.deploy_contract(Op.STOP),
        data=Bytes(claim),
        stripped_proof_length=Spec8141.LEANSPHINCS_SIGNATURE_LENGTH,
    )
    sender = pre.fund_eoa()
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sender),
            Frame.verify(),
            Frame.sender(target=pre.deploy_contract(Op.STOP)),
            frame,
        ],
        error=TransactionException.TYPE_6_INVALID_FRAME_FORMAT,
    )
    blockchain_test(
        pre=pre,
        blocks=[Block(txs=[tx], exception=tx.error)],
        post={},
    )
