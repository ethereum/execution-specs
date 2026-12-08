"""
Proof of possession tests for
[EIP-8483: Post-Quantum Material Registration](https://eips.ethereum.org/EIPS/eip-8483).

A registration carries a leanXMSS signature by the registered key over that
key, the BLS key and the chain id, and the predeploys only queue it if that
proof verifies.
"""

from dataclasses import replace
from typing import List

import pytest
from execution_testing import (
    Account,
    Alloc,
    Block,
    BlockchainTestFiller,
    EIPChecklist,
    FeeSystemContractRequest,
    Header,
    ParameterSet,
    PQBuilderRegistrationRequest,
    PQValidatorRegistrationRequest,
    Requests,
    SystemContractInteractionContract,
    Transaction,
)

from .helpers import (
    PQRequestClass,
    call_results_relay,
    record_storage,
    with_both_registrations,
)
from .spec import (
    PROOFS_OF_POSSESSION,
    ProofOfPossession,
    ref_spec_8483,
)

REFERENCE_SPEC_GIT_PATH = ref_spec_8483.git_path
REFERENCE_SPEC_VERSION = ref_spec_8483.version

pytestmark = [
    pytest.mark.valid_from("Bogota"),
    pytest.mark.execute(
        pytest.mark.skip(reason="Assumes the predeploys' genesis state")
    ),
]

VALID_PROOF = PROOFS_OF_POSSESSION.proofs[0]


def every_proof_scenarios() -> List[ParameterSet]:
    """Register every valid proof with each predeploy from one relay."""
    return [
        pytest.param(
            request_class,
            [
                [
                    SystemContractInteractionContract(
                        requests=[
                            request_class.from_proof(proof)
                            for proof in PROOFS_OF_POSSESSION.proofs
                        ]
                    )
                ]
            ],
            id=name,
        )
        for request_class, name in (
            (PQValidatorRegistrationRequest, "validator"),
            (PQBuilderRegistrationRequest, "builder"),
        )
    ]


@pytest.mark.parametrize(
    "request_class,system_contract_interactions_per_block",
    every_proof_scenarios(),
)
@EIPChecklist.SystemContract.Test.Inputs.Valid()
def test_every_proof_accepted(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    blocks: List[Block],
    included_requests: List[List[FeeSystemContractRequest]],
    request_class: type[FeeSystemContractRequest],
) -> None:
    """
    Every proof in the vectors registers its key with either predeploy,
    since a proof doesn't depend on the role.
    """
    blockchain_test(
        pre=pre,
        blocks=blocks,
        post={
            request_class.system_contract_address: Account(
                balance=sum(
                    request.value
                    for block in included_requests
                    for request in block
                )
            )
        },
    )


def invalid_proofs() -> List[ParameterSet]:
    """
    Return proofs the predeploys must reject, one for each thing that a
    proof has to be.
    """
    other_proof = PROOFS_OF_POSSESSION.proofs[1]
    return [
        # Rejected by the predeploy's own check of the leaf index.
        pytest.param(PROOFS_OF_POSSESSION.wrong_leaf, id="at_leaf_one"),
        # The predeploy computes another message than the one signed: with
        # this chain's id, another BLS key, or another XMSS key.
        pytest.param(PROOFS_OF_POSSESSION.other_chain, id="for_other_chain"),
        pytest.param(
            replace(VALID_PROOF, bls_pubkey=other_proof.bls_pubkey),
            id="other_bls_pubkey",
        ),
        pytest.param(
            replace(VALID_PROOF, signature=other_proof.signature),
            id="signature_of_other_proof",
        ),
        # The right message, rejected by the verifier's check of the digest.
        pytest.param(PROOFS_OF_POSSESSION.not_codeword, id="not_codeword"),
        # The right message, rejected by the verifier's check of the root.
        pytest.param(
            PROOFS_OF_POSSESSION.wrong_root,
            id="wrong_root",
            marks=EIPChecklist.SystemContract.Test.Inputs.Invalid.Corrupted(),
        ),
    ]


@pytest.mark.parametrize("invalid_proof", invalid_proofs())
@with_both_registrations
@EIPChecklist.SystemContract.Test.Inputs.Invalid(exact=True)
@EIPChecklist.SystemContract.Test.Inputs.Invalid.Crypto()
def test_invalid_proof_rejected(
    blockchain_test: BlockchainTestFiller,
    pre: Alloc,
    request_class: PQRequestClass,
    invalid_proof: ProofOfPossession,
) -> None:
    """
    A registration whose proof doesn't verify reverts and writes nothing:
    the same relay's registration with the valid proof is then stored as the
    queue's first item.
    """
    predeploy = request_class.system_contract_address
    fee = request_class.get_fee(0)
    rejected = request_class.from_proof(invalid_proof).copy(fee=fee)
    accepted = request_class.from_proof(VALID_PROOF).copy(fee=fee)
    relay, data, relay_storage = call_results_relay(
        pre,
        [
            (predeploy, rejected.calldata, fee, False),
            (predeploy, accepted.calldata, fee, True),
        ],
    )
    record = accepted.with_source_address(relay)

    blockchain_test(
        pre=pre,
        blocks=[
            Block(
                txs=[Transaction(sender=pre.fund_eoa(), to=relay, data=data)],
                header_verify=Header(requests_hash=Requests(record)),
            )
        ],
        post={
            relay: Account(storage=relay_storage, balance=fee),
            predeploy: Account(balance=fee, storage=record_storage(record, 0)),
        },
    )
