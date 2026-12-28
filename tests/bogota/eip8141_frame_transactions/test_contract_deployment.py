"""
Contract deployment tests for
[EIP-8141: Frame Transaction](https://eips.ethereum.org/EIPS/eip-8141).

A frame can deploy code: a `DEFAULT` frame calling the EIP-7997
deterministic factory deploys the sender's own code (the EIP's Example
1b), charged to that frame's state gas budget, and `CREATE`/`CREATE2`
inside a `SENDER` or `DEFAULT` frame deploys contracts that later frames
can call.

The expiry verifier is an ordinary contract deployed by the pre-signed
creation transaction published in the EIP, from a synthetic sender whose
only transaction it is. The protocol does not install it at activation,
so these tests deploy it with that transaction before, at, and after the
fork block, and check that it lands at `Spec.EXPIRY_VERIFIER` with the
canonical runtime code and that an expiry frame then executes against
it.
"""

from os.path import realpath
from pathlib import Path
from typing import Generator

import pytest
from execution_testing import (
    Account,
    Address,
    Alloc,
    Block,
    Bytecode,
    Conditional,
    DeploymentTestType,
    Fork,
    Frame,
    FrameOutcome,
    Hash,
    Initcode,
    Op,
    StateTestFiller,
    Transaction,
    TransactionException,
    compute_create2_address,
    compute_create_address,
    generate_system_contract_deploy_test,
)
from execution_testing import (
    Macros as Om,
)
from execution_testing.checklists import EIPChecklist
from execution_testing.forks import Bogota, TransitionFork

from .helpers import (
    CURRENT_FRAME_INDEX,
    expiry_verifier_gas,
)
from .spec import Spec, ref_spec_8141

REFERENCE_SPEC_GIT_PATH = ref_spec_8141.git_path
REFERENCE_SPEC_VERSION = ref_spec_8141.version

SLOT_EXECUTED = 0x01
"""Storage slot used by target contracts to record execution."""

SLOT_CALLER = 0x02
"""Storage slot recording the caller of a `SENDER` frame's target."""

FAILED_DEPLOY_INDEX = 1
"""
Index of the failing deploy frame: right after the sponsor's proof
frame, since a sender without a key has no proof frame of its own.
"""


@pytest.fixture
def factory(fork: Fork) -> Address:
    """Return the deterministic factory that deploys senders' code."""
    address = fork.deterministic_factory_contract_address()
    assert address is not None, "the fork has no deterministic factory"
    return address


def factory_call_then(factory: Address, ending: Bytecode) -> Bytecode:
    """
    Return code forwarding its calldata to `factory`, which deploys, and
    then running `ending` to fail the frame and undo the deploy.

    The factory reverts when its create fails, so a deploy that never
    happened stops the frame successfully instead.
    """
    return Op.CALLDATACOPY(0, 0, Op.CALLDATASIZE) + Conditional(
        condition=Op.CALL(
            gas=Op.GAS,
            address=factory,
            args_offset=0,
            args_size=Op.CALLDATASIZE,
        ),
        if_true=ending,
        if_false=Op.STOP,
    )


@pytest.mark.parametrize(
    "sender_funded",
    [
        pytest.param(True, id="sender_funded"),
        pytest.param(False, id="sender_absent"),
    ],
)
@pytest.mark.parametrize(
    "failed_deploy",
    [
        "state_gas_one_short",
        "initcode_reverts",
        "reverts_after_deploy",
        "out_of_gas_after_deploy",
    ],
)
@pytest.mark.valid_from("Bogota")
def test_deploy_sender_code_after_failed_deploy(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    factory: Address,
    sender_funded: bool,
    failed_deploy: str,
) -> None:
    """
    Deploy the sender's code after an earlier deploy frame failed, which
    leaves the sender codeless and keeps no state gas.

    `test_account_deploys_itself` covers a first deploy that succeeds.
    """
    runtime = Op.APPROVE(0, 0, Spec.APPROVE_EXECUTION)
    if failed_deploy == "initcode_reverts":
        # Both deploy frames must send the same initcode to deploy at the
        # same address, so the initcode itself checks which frame runs it
        # and reverts only in the failing one.
        initcode = Initcode(
            deploy_code=runtime,
            initcode_prefix=Conditional(
                condition=Op.EQ(CURRENT_FRAME_INDEX, FAILED_DEPLOY_INDEX),
                if_true=Op.REVERT(0, 0),
            ),
        )
    else:
        initcode = Initcode(deploy_code=runtime)
    sponsor = pre.fund_eoa()
    # A fresh sponsor gives each run its own salt, and so its own sender.
    salt = Hash(sponsor, left_padding=True)
    data = bytes(salt) + bytes(initcode)
    sender = compute_create2_address(factory, salt, initcode)
    if sender_funded:
        pre.fund_address(sender, 10**18)
    writer_code = Op.SSTORE(SLOT_CALLER, Op.CALLER) + Op.STOP
    writer = pre.deploy_contract(code=writer_code)

    # Creating the sender's account is charged only where none exists;
    # the code deposit always is.
    deploy_state_gas = Op.CREATE2(account_new=not sender_funded).state_cost(
        fork
    ) + initcode.state_cost(fork)

    # The factory's own execution is not priced here, so the deploy
    # frames leave their execution gas unpinned.
    if failed_deploy == "state_gas_one_short":
        # The code deposit halts the create, and the factory reverts.
        failed = Frame.default(
            target=factory,
            data=data,
            state_gas_limit=deploy_state_gas - 1,
            outcome=FrameOutcome.REVERT,
            pin_gas=False,
        )
    elif failed_deploy == "initcode_reverts":
        failed = Frame.default(
            target=factory,
            data=data,
            outcome=FrameOutcome.REVERT,
            pin_gas=False,
        )
    elif failed_deploy == "reverts_after_deploy":
        # The factory deploys, charging the full deploy, and then the
        # frame reverts, undoing the deploy and its charge.
        failed = Frame.default(
            target=pre.deploy_contract(
                code=factory_call_then(factory, Op.REVERT(0, 0))
            ),
            data=data,
            state_gas_limit=deploy_state_gas,
            outcome=FrameOutcome.REVERT,
            pin_gas=False,
        )
    elif failed_deploy == "out_of_gas_after_deploy":
        # The factory deploys, charging the full deploy, and then the
        # frame runs out of gas, undoing the deploy and its charge.
        failed = Frame.default(
            target=pre.deploy_contract(
                code=factory_call_then(factory, Om.OOG)
            ),
            data=data,
            state_gas_limit=deploy_state_gas,
            outcome=FrameOutcome.HALT,
        )
    else:
        raise ValueError(f"unknown failure: {failed_deploy}")

    frames = [
        Frame.proof(sponsor),
        failed,
        # The sender still has no code, so this frame runs the default code
        # and succeeds. The deployed code would call `APPROVE` in a frame
        # allowing no approval, and revert.
        Frame.default(),
        Frame.default(
            target=factory,
            data=data,
            state_gas_limit=deploy_state_gas,
            state_gas_used=deploy_state_gas,
            pin_gas=False,
        ),
        Frame.verify(flags=Spec.APPROVE_EXECUTION, code=runtime),
        # The sender exists once its code is deployed, so approving
        # payment charges no account creation.
        Frame.verify(flags=Spec.APPROVE_PAYMENT, target=sponsor),
        Frame.sender(target=writer, code=writer_code),
    ]
    assert frames.index(failed) == FAILED_DEPLOY_INDEX
    tx = Transaction(sender=sender, frames=frames).resolve_frames(
        fork, payer=sponsor
    )

    state_test(
        pre=pre,
        tx=tx,
        post={
            # The deployment sets the new account's nonce to one, and the
            # payment approval increments it. The sponsor pays the fees.
            sender: Account(code=runtime, nonce=2, balance_change=0),
            writer: Account(storage={SLOT_CALLER: sender}),
        },
    )


@pytest.mark.parametrize(
    "deploy_ending,deploy_stands",
    [
        pytest.param(
            Op.REVERT(0, 0),
            False,
            id="reverts_after_deploy",
            marks=pytest.mark.exception_test,
        ),
        pytest.param(
            Om.OOG,
            False,
            id="out_of_gas_after_deploy",
            marks=pytest.mark.exception_test,
        ),
        pytest.param(Op.STOP, True, id="deploy_stands"),
    ],
)
@pytest.mark.valid_from("Bogota")
def test_verify_after_failed_deploy_runs_default_code(
    state_test: StateTestFiller,
    pre: Alloc,
    factory: Address,
    deploy_ending: Bytecode,
    deploy_stands: bool,
) -> None:
    """
    Reject a transaction whose sender's `VERIFY` frame follows a failed
    deploy of its code: the frame runs the default code, which cannot
    prove a claim for a sender without a key.

    The `deploy_stands` control keeps the same deploy and accepts the
    transaction, so a rejection can only come from the rollback.
    """
    runtime = Op.APPROVE(0, 0, Spec.APPROVE_EXECUTION)
    initcode = Initcode(deploy_code=runtime)
    sponsor = pre.fund_eoa()
    salt = Hash(sponsor, left_padding=True)
    sender = compute_create2_address(factory, salt, initcode)
    deploy = pre.deploy_contract(
        code=factory_call_then(factory, deploy_ending)
    )

    tx = Transaction(
        sender=sender,
        frames=[
            Frame.proof(sponsor),
            Frame.default(target=deploy, data=bytes(salt) + bytes(initcode)),
            Frame.verify(flags=Spec.APPROVE_EXECUTION),
            Frame.verify(flags=Spec.APPROVE_PAYMENT, target=sponsor),
        ],
        # Only the sender's `VERIFY` frame can fail: with the deploy
        # standing, its code approves execution and the sponsor approves
        # payment.
        error=(
            None
            if deploy_stands
            else TransactionException.TYPE_6_INVALID_FRAME_EXECUTION
        ),
    )

    post: dict[Address, Account] = {}
    if deploy_stands:
        # The deployment sets the new account's nonce to one, and the
        # payment approval increments it.
        post[sender] = Account(code=runtime, nonce=2)
    state_test(pre=pre, tx=tx, post=post)


@pytest.mark.with_all_create_opcodes
@pytest.mark.parametrize(
    "creating_frame_mode",
    [
        pytest.param(Spec.MODE_SENDER, id="sender_frame"),
        pytest.param(Spec.MODE_DEFAULT, id="default_frame"),
    ],
)
@pytest.mark.valid_from("Bogota")
def test_created_contract_visible_to_later_frames(
    state_test: StateTestFiller,
    pre: Alloc,
    fork: Fork,
    create_opcode: Op,
    creating_frame_mode: int,
) -> None:
    """
    Run a later frame against a contract an earlier frame created, its
    creation charged to the creating frame's state gas.
    """
    runtime = Op.SSTORE(SLOT_EXECUTED, 1) + Op.STOP
    initcode = Initcode(deploy_code=runtime)
    create = create_opcode(
        value=0,
        offset=0,
        size=len(initcode),
        init_code_size=len(initcode),
    )
    creator = pre.deploy_contract(
        code=Om.MSTORE(initcode, 0) + Op.POP(create) + Op.STOP
    )
    created = compute_create_address(
        address=creator, nonce=1, initcode=initcode, opcode=create_opcode
    )

    tx = Transaction(
        sender=pre.fund_eoa(),
        frames=[
            Frame.verify(),
            Frame(
                mode=creating_frame_mode,
                target=creator,
                pin_gas=False,
                state_gas_used=(
                    create.state_cost(fork) + initcode.state_cost(fork)
                ),
            ),
            # The creation leaves the new address warm.
            Frame.default(target=created, code=runtime, warm=True),
        ],
    ).resolve_frames(fork)

    state_test(
        pre=pre,
        tx=tx,
        post={
            creator: Account(nonce=2),
            created: Account(
                code=runtime, nonce=1, storage={SLOT_EXECUTED: 1}
            ),
        },
    )


@EIPChecklist.SystemContract.Test.Deployment.Address()
@EIPChecklist.SystemContract.Test.Deployment.Missing()
@generate_system_contract_deploy_test(
    fork=Bogota,
    tx_json_path=Path(realpath(__file__)).parent
    / "expiry_verifier_deploy_tx.json",
    expected_deploy_address=Spec.EXPIRY_VERIFIER,
    fail_on_empty_code=False,
)
def test_expiry_verifier_deployment(
    *,
    fork: TransitionFork,
    pre: Alloc,
    post: Alloc,
    test_type: DeploymentTestType,
) -> Generator[Block, None, None]:
    """
    Verify the expiry verifier deployment and exercise the contract.

    Once the deployment transaction has run, a frame transaction
    carrying an expiry frame with a far-future expiry succeeds, which
    shows the deployed code is reachable as an expiry verifier frame
    target. A missing verifier makes no block invalid: nothing in the
    protocol calls it, so a block without the contract is valid.
    """
    sender = pre.fund_eoa()
    target_code = Op.SSTORE(SLOT_EXECUTED, 1) + Op.STOP
    target = pre.deploy_contract(code=target_code)
    # The frame transaction runs in a block past the transition.
    post_fork = fork.transitions_to()
    tx = Transaction(
        sender=sender,
        frames=[
            Frame.verify(),
            Frame.expiry(execution_gas=expiry_verifier_gas(post_fork)),
            Frame.sender(target=target, code=target_code),
        ],
    ).resolve_frames(post_fork)

    yield Block(txs=[tx])

    post[target] = Account(storage={SLOT_EXECUTED: 1})
