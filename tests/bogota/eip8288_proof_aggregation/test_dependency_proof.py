"""
The block's dependency proof under
[EIP-8288](https://eips.ethereum.org/EIPS/eip-8288).

The proof travels in the execution payload, outside the block header and
body. The header commits to it with `dependency_proof_hash` and to the
digest of the stripped claims with `block_deps_hash`; both are
`keccak256(b"")` for a block that strips nothing. Blockchain fixtures carry
the proof next to each block, outside its RLP, and engine fixtures carry it
in the payload's `dependencyProof`.
"""

from typing import Callable, List

import pytest
from execution_testing import (
    Alloc,
    Block,
    BlockchainTestFiller,
    BlockException,
    Bytes,
    EngineAPIError,
    Hash,
    Header,
    Transaction,
    keccak256,
)
from execution_testing.forks.forks.eips.bogota.eip_8288 import (
    prove_dependencies,
)

from .helpers import (
    DIGESTS,
    KEYS,
    Dependency,
    dependency,
    deps_hash,
    frame_transaction,
    lean_proof,
    prove,
)
from .spec import Spec, ref_spec_8288

REFERENCE_SPEC_GIT_PATH = ref_spec_8288.git_path
REFERENCE_SPEC_VERSION = ref_spec_8288.version

pytestmark = pytest.mark.valid_from("Bogota")

STRIPPED = [
    dependency(KEYS[0], DIGESTS[1]),
    dependency(KEYS[1], DIGESTS[0]),
    dependency(KEYS[0], DIGESTS[1]),
]
"""
Claims the modified blocks strip: out of order and with a duplicate, so
neither stripping order nor duplicates survive into the digest.
"""

STRIPPED_DEPENDENCIES = sorted(set(STRIPPED))
OTHER = dependency(KEYS[2], DIGESTS[2])
"""A claim the modified blocks do not strip."""


def stripping_transactions(
    pre: Alloc, dependencies: List[Dependency]
) -> List[Transaction]:
    """
    Return one frame transaction per two of `dependencies`, each
    stripping the proofs of its claims.
    """
    by_key = {bytes(key): key for key in KEYS}
    proofs = [lean_proof(by_key[key], Hash(msg)) for msg, key in dependencies]
    return [
        frame_transaction(pre, proofs[index : index + 2])
        for index in range(0, len(proofs), 2)
    ]


def commitments(dependencies: List[Dependency]) -> Header:
    """
    Return the header commitments of a block stripping `dependencies`
    with the aggregate the framework proves for them.
    """
    if not dependencies:
        return Header(
            dependency_proof_hash=Hash(Spec.EMPTY_HASH),
            block_deps_hash=Hash(Spec.EMPTY_HASH),
        )
    return Header(
        dependency_proof_hash=keccak256(prove(dependencies)),
        block_deps_hash=deps_hash(dependencies),
    )


@pytest.mark.parametrize(
    "block_dependencies",
    [
        pytest.param([[]], id="no_transactions"),
        pytest.param([STRIPPED], id="stripped_claims"),
        pytest.param(
            [STRIPPED, [], STRIPPED[:1], [OTHER]], id="consecutive_blocks"
        ),
    ],
)
def test_block_commitments(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    block_dependencies: List[List[Dependency]],
) -> None:
    """
    Commit each block's header to the digest of its own stripped claims
    and to the aggregate of exactly those, or to the empty proof.
    """
    legacy_sender = pre.fund_eoa()
    blocks = []
    for dependencies in block_dependencies:
        txs = stripping_transactions(pre, dependencies)
        txs.append(Transaction(sender=legacy_sender, to=legacy_sender))
        blocks.append(
            Block(
                txs=txs,
                header_verify=commitments(sorted(set(dependencies))),
            )
        )
    blockchain_test(pre=pre, blocks=blocks, post={})


def test_recursive_dependency_proof(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
) -> None:
    """
    Accept a dependency proof merging two aggregates, one proving a
    claim the block does not strip, which the merge discards.
    """
    left = [STRIPPED_DEPENDENCIES[0]]
    right = [STRIPPED_DEPENDENCIES[1], OTHER]
    children = [
        (prove(left), [(key, msg) for msg, key in left]),
        (prove(right), [(key, msg) for msg, key in right]),
    ]
    proof = Bytes(
        prove_dependencies(
            [],
            children=children,
            claims=[(key, msg) for msg, key in STRIPPED_DEPENDENCIES],
        )
    )
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=stripping_transactions(pre, STRIPPED),
                dependency_proof=proof,
            )
        ],
        post={},
    )


def digest_of(entries: List[bytes]) -> Hash:
    """Return Keccak-256 over `entries`, concatenated."""
    return Hash(Bytes(b"".join(entries)).keccak256())


@pytest.mark.exception_test
@pytest.mark.parametrize(
    "stripped,block_deps_hash",
    [
        pytest.param(
            True,
            lambda: digest_of([msg + key for msg, key in STRIPPED]),
            id="digest_in_stripping_order",
        ),
        pytest.param(
            True,
            lambda: digest_of([msg + key for msg, key in sorted(STRIPPED)]),
            id="digest_with_duplicates",
        ),
        pytest.param(
            True,
            lambda: digest_of(
                [key + msg for msg, key in STRIPPED_DEPENDENCIES]
            ),
            id="key_before_msg",
        ),
        pytest.param(
            True,
            lambda: digest_of(
                [
                    bytes(31) + bytes([Spec.LEANSPHINCS_SCHEME]) + msg + key
                    for msg, key in STRIPPED_DEPENDENCIES
                ]
            ),
            id="digest_with_scheme_words",
        ),
        pytest.param(True, lambda: Hash(Spec.EMPTY_HASH), id="empty_digest"),
        pytest.param(
            False,
            lambda: deps_hash(STRIPPED),
            id="digest_without_stripped_frames",
        ),
    ],
)
def test_invalid_block_deps_hash(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    stripped: bool,
    block_deps_hash: Callable[[], Hash],
) -> None:
    """
    Reject a block whose `block_deps_hash` is not `get_deps_hash` of its
    deduplicated, sorted stripped claims, whatever proof it carries.
    """
    txs = stripping_transactions(pre, STRIPPED)
    if not stripped:
        txs = [frame_transaction(pre, [lean_proof(KEYS[0], strip=False)])]
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=txs,
                rlp_modifier=Header(block_deps_hash=block_deps_hash()),
                # An engine payload carries no `block_deps_hash`: the client
                # derives it, so the payload's `blockHash` does not match.
                exception=[
                    BlockException.INVALID_BLOCK_DEPS_HASH,
                    BlockException.INVALID_BLOCK_HASH,
                ],
            )
        ],
        post={},
    )


def flipped(data: Bytes, index: int) -> Bytes:
    """Return `data` with one bit of the byte at `index` flipped."""
    return Bytes(data[:index] + bytes([data[index] ^ 1]) + data[index + 1 :])


def discarding_shared() -> Bytes:
    """
    Return a recursive aggregate of the stripped claims that discards one
    of them, though a stripped frame still needs it.
    """
    claims = [(key, msg) for msg, key in STRIPPED_DEPENDENCIES]
    return Bytes(
        prove_dependencies(
            [], children=[(prove(STRIPPED), claims)], claims=claims[1:]
        )
    )


@pytest.mark.exception_test
@pytest.mark.parametrize(
    "stripped,proof",
    [
        pytest.param(
            True,
            lambda: Bytes(prove(STRIPPED) + b"\x00"),
            id="trailing_byte",
        ),
        pytest.param(
            True, lambda: Bytes(prove(STRIPPED)[:-1]), id="truncated_proof"
        ),
        pytest.param(
            True,
            lambda: flipped(prove(STRIPPED), len(prove(STRIPPED)) // 2),
            id="corrupted_proof",
        ),
        pytest.param(True, lambda: prove([OTHER]), id="proof_of_other_claim"),
        pytest.param(
            True,
            lambda: prove(STRIPPED_DEPENDENCIES[:1]),
            id="proof_omits_claim",
        ),
        pytest.param(
            True,
            lambda: prove([*STRIPPED, OTHER]),
            id="proof_adds_claim",
        ),
        pytest.param(True, discarding_shared, id="discards_shared_claim"),
        pytest.param(True, lambda: Bytes(b""), id="empty_proof"),
        pytest.param(
            True,
            lambda: Bytes(b"\x00" * (Spec.MAX_DEPENDENCY_PROOF_BYTES + 1)),
            id="oversized_proof",
        ),
        pytest.param(
            True,
            lambda: Bytes(
                prove(STRIPPED)
                + b"\x00"
                * (Spec.MAX_DEPENDENCY_PROOF_BYTES + 1 - len(prove(STRIPPED)))
            ),
            id="oversized_padded_proof",
        ),
        pytest.param(False, lambda: Bytes(b"\x01"), id="proof_without_strip"),
        pytest.param(
            False,
            lambda: prove([dependency(KEYS[0], DIGESTS[0])]),
            id="genuine_proof_without_strip",
        ),
    ],
)
def test_invalid_dependency_proof(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    stripped: bool,
    proof: Callable[[], Bytes],
) -> None:
    """
    Reject a block whose proof, committed by its header, is longer than
    `MAX_DEPENDENCY_PROOF_BYTES`, does not prove exactly its stripped
    claims, or is not empty when it strips nothing.
    """
    txs = stripping_transactions(pre, STRIPPED)
    if not stripped:
        txs = [
            frame_transaction(
                pre, [lean_proof(KEYS[0], DIGESTS[0], strip=False)]
            )
        ]
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=txs,
                dependency_proof=proof(),
                exception=BlockException.INVALID_DEPENDENCY_PROOF,
            )
        ],
        post={},
    )


@pytest.mark.exception_test
@pytest.mark.parametrize("stripped", [False, True])
def test_invalid_dependency_proof_hash(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    stripped: bool,
) -> None:
    """
    Reject a block whose `dependency_proof_hash` is not the hash of the
    proof it carries.
    """
    txs = stripping_transactions(pre, STRIPPED if stripped else [])
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=txs,
                rlp_modifier=Header(
                    dependency_proof_hash=keccak256(b"not the proof")
                ),
                # An engine payload carries no `dependency_proof_hash`: the
                # client derives it, so the payload's `blockHash` does not
                # match.
                exception=[
                    BlockException.INVALID_DEPENDENCY_PROOF_HASH,
                    BlockException.INVALID_BLOCK_HASH,
                ],
            )
        ],
        post={},
    )


@pytest.mark.blockchain_test_engine_only
@pytest.mark.exception_test
@pytest.mark.parametrize(
    "stripped,payload_proof",
    [
        pytest.param(True, lambda: Bytes(b""), id="empty_proof"),
        pytest.param(True, lambda: Bytes(b"\x01"), id="other_proof"),
        pytest.param(True, lambda: prove([OTHER]), id="other_genuine_proof"),
        pytest.param(False, lambda: Bytes(b"\x01"), id="proof_without_strip"),
        pytest.param(
            False, lambda: prove([OTHER]), id="genuine_proof_without_strip"
        ),
    ],
)
def test_payload_proof_not_committed(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    stripped: bool,
    payload_proof: Callable[[], Bytes],
) -> None:
    """
    Reject a payload whose `dependencyProof` is not the proof its header
    commits to: the header the client derives from the payload does not
    hash to its `blockHash`.
    """
    txs = stripping_transactions(pre, STRIPPED if stripped else [])
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=txs,
                engine_new_payload_dependency_proof=payload_proof(),
                exception=BlockException.INVALID_BLOCK_HASH,
            )
        ],
        post={},
    )


@pytest.mark.blockchain_test_engine_only
@pytest.mark.exception_test
@pytest.mark.parametrize("stripped", [False, True])
def test_payload_without_dependency_proof(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    stripped: bool,
) -> None:
    """
    Refuse a payload missing its `dependencyProof` field as invalid
    parameters, even when the block strips nothing.
    """
    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=stripping_transactions(pre, STRIPPED if stripped else []),
                engine_new_payload_without_dependency_proof=True,
                exception=BlockException.INCORRECT_BLOCK_FORMAT,
                engine_api_error_code=EngineAPIError.InvalidParams,
            )
        ],
        post={},
    )
