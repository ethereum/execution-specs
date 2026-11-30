"""
Engine API reference model used to annotate reorg tests.

The model simulates the forkchoice-relevant state of an execution client
(known blocks and their validity, head/safe/finalized) over the block DAG of a
reorg test, and derives the set of spec-legal outcomes for every
``newPayload`` / ``forkchoiceUpdated`` step whose ``expect`` was left empty.
It also prepends an ``assertHead`` step to each forkchoice outcome's
branch, so the head is verified after every forkchoice update.

Rules follow `execution-apis` ``paris.md`` as amended by PR #786:

- ``newPayload``: payload that does not hash to its own ``blockHash`` →
  ``INVALID_BLOCK_HASH`` from ``newPayloadV1``, INVALID from V2 on, both
  with a null ``latestValidHash`` and checked before the parent is looked
  up; unknown parent → SYNCING; execution-invalid → INVALID with
  ``latestValidHash`` = last valid ancestor, or ACCEPTED off the canonical
  chain, where the client may skip validation; child of a known-invalid
  block → INVALID (lvh = last valid ancestor) or SYNCING, and ACCEPTED too
  if that block was only received, never validated; extends head → VALID;
  known parent on a side chain → VALID or ACCEPTED. SYNCING always comes
  with a null ``latestValidHash``.
- ``forkchoiceUpdated``: head whose payload failed the block-hash check →
  INVALID or SYNCING; unknown head → SYNCING; received-but-unconfirmed
  ground-truth-invalid head → INVALID or SYNCING; confirmed-invalid head →
  INVALID; head is a VALID ancestor of the latest known finalized block →
  VALID no-op only (the spec's MAY skip is read as the answer, ahead of
  ``-38002``/``-38006``: execution-apis#891); safe or finalized not on
  head's chain → ``-38002``; head extends current head → VALID; otherwise
  (rewind or side-chain reorg) → VALID (applied) or ``-38006`` (refused,
  implementation-specific depth cap). An error leaves the forkchoice state
  untouched (updates are atomic), except ``-38003`` and, from
  ``forkchoiceUpdatedV3`` with payload attributes, ``-38005``: both come
  from validating the attributes, after the state is updated (step 8). Any
  other ``-38005`` is rejected: the spec does not order it against the
  update.

Authors may always provide ``expect`` explicitly; the model never widens an
author-provided set.
"""

from collections import Counter
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Callable, Dict, List, Optional, Set, Tuple

from execution_testing.base_types import Alloc, Hash, HexNumber, Number
from execution_testing.exceptions import EngineAPIError
from execution_testing.fixtures.blockchain import (
    PayloadAttributes,
    PayloadStatusEnum,
)
from execution_testing.fixtures.reorg import (
    GENESIS_LABEL,
    LATEST_VALID_HASH_NULL,
    ZERO_LABEL,
    AssertCanonicalStep,
    AssertHeadStep,
    AssertStateStep,
    AwaitHeadStep,
    ForkchoiceUpdatedStep,
    GetPayloadStep,
    NewPayloadStep,
    Outcome,
    OutcomeStep,
    ServePeerStep,
    Step,
)
from execution_testing.forks import Fork, TransitionFork

DISPUTED_HEAD_EQUALS_FINALIZED = (
    "execution-apis#891: whether head == finalized is covered by the "
    "no-reorg shortcut"
)


@dataclass(frozen=True)
class DagBlock:
    """What the model knows about one block of the DAG at fill time."""

    parent: str | None
    """Parent label; ``None`` for ``genesis``."""
    timestamp: int
    gas_limit: int
    slot: int
    """Slot number (0 before Amsterdam)."""
    fcu_version: int
    """``forkchoiceUpdated`` version of a request whose head is this block."""
    new_payload_version: int | None = None
    """``newPayload`` version delivering the block (``None`` for genesis)."""
    valid: bool = True
    """Whether the block passes execution validation."""
    hash_invalid: bool = False
    """
    Whether the engine payload does not hash to its own ``blockHash``.

    Such a payload is rejected by the block-hash check, which the client has
    to run in all cases, before and independently of any parent lookup or
    execution.
    """


@dataclass
class ModelDag:
    """Block DAG known at fill time."""

    blocks: Dict[str, DagBlock]
    """label -> block, ``genesis`` included."""
    post_state: Optional[Callable[[str], Optional[Alloc]]] = None
    """label -> that block's post-state (``None`` if unknown), if checked."""
    built: Set[str] = field(default_factory=set)
    """
    Labels bound by ``getPayload``: payloads the client built, which the
    fixture does not hold.
    """

    def parent(self, label: str) -> str:
        """Parent label of a block other than ``genesis``."""
        parent = self.blocks[label].parent
        assert parent is not None, f"{label!r} has no parent"
        return parent

    def hash_invalid(self, label: str) -> bool:
        """Whether ``label`` is a block whose payload fails the hash check."""
        block = self.blocks.get(label)
        return block is not None and block.hash_invalid

    def ancestors(self, label: str) -> List[str]:
        """Labels from ``label`` (inclusive) back to genesis."""
        chain = [label]
        while label != GENESIS_LABEL:
            label = self.parent(label)
            chain.append(label)
        return chain

    def is_ancestor(self, ancestor: str, label: str) -> bool:
        """Whether ``ancestor`` is a strict ancestor of ``label``."""
        return ancestor in self.ancestors(label)[1:]

    def last_valid_ancestor(self, label: str) -> str:
        """
        Closest ancestor (inclusive) that is valid and whose ancestors are.
        """
        for candidate in self.ancestors(label):
            if self.fully_valid(candidate):
                return candidate
        return GENESIS_LABEL

    def fully_valid(self, label: str) -> bool:
        """Block and all its ancestors are execution-valid."""
        return all(self.blocks[a].valid for a in self.ancestors(label))


class Validity(Enum):
    """
    What the model has learned about a block via ``newPayload`` responses.

    ``ACCEPTED`` never establishes execution validity by itself — it only
    means the client has *received* the payload, not validated it (e.g. an
    unlinked side-chain block). ``RECEIVED`` tracks that distinction so a
    later step targeting that block still gets the right legal outcomes;
    ``VALID``/``INVALID`` are the confirmed states.
    """

    RECEIVED = "received"
    VALID = "valid"
    INVALID = "invalid"


@dataclass
class ClientModel:
    """Simulated client forkchoice state."""

    dag: ModelDag
    known: Dict[str, Validity] = field(default_factory=dict)
    """label -> what the model has learned about it (see ``Validity``)."""
    diverged: Dict[str, str] = field(default_factory=dict)
    """
    label -> the step whose outcomes leave that block in different states;
    generating an outcome that depends on it is rejected.
    """
    syncing: Set[str] = field(default_factory=set)
    """
    Blocks answered SYNCING and not learned since, in any outcome of the
    steps so far. Once a block's parent is known a client may have connected
    it, so generating an outcome that depends on it is rejected.
    """
    head: str = GENESIS_LABEL
    safe: str = ZERO_LABEL
    finalized: str = ZERO_LABEL
    build: Optional[Tuple[str, PayloadAttributes]] = None
    """
    Parent label and attributes of the build ``getPayload`` retrieves: the
    consumer keeps the ``payloadId`` of the last ``forkchoiceUpdated`` that
    did not error, so that response decides it.
    """
    build_diverged: Optional[str] = None
    """
    The step whose outcomes leave different builds; a ``getPayload`` that
    depends on it is rejected.
    """
    served: Optional[str] = None
    """
    Tip of the chain the peer serves now, from which it answers requests by
    block number.
    """
    servable: Set[str] = field(default_factory=set)
    """
    Blocks of every chain the peer has served, which it answers requests for
    by hash.
    """
    pending: Optional[Tuple[str, str, str]] = None
    """
    Head, safe and finalized of the last ``forkchoiceUpdated`` answered
    SYNCING; the client makes that head its head once it has synced the
    chain.
    """
    announced: Set[str] = field(default_factory=set)
    """
    Head of the last ``forkchoiceUpdated`` answered SYNCING that no applied
    update has replaced since, in any outcome of the steps so far. While the
    peer serves the blocks of its chain the client lacks, the client may make
    it its head at any moment.
    """
    served_diverged: Optional[str] = None
    """
    The step whose outcomes leave the peer serving different chains; an
    ``awaitHead`` that depends on it is rejected.
    """
    pending_diverged: Optional[str] = None
    """
    The step whose outcomes leave different pending ``forkchoiceUpdated``
    calls; an ``awaitHead`` that depends on it is rejected.
    """

    def __post_init__(self) -> None:
        """Genesis is always known and valid."""
        self.known.setdefault(GENESIS_LABEL, Validity.VALID)

    # -- sync from the peer --------------------------------------------

    def serve(self, head: str) -> None:
        """Record that the peer serves the chain from genesis to ``head``."""
        if not self.dag.fully_valid(head):
            raise ValueError(
                f"servePeer({head!r}): the peer serves only valid chains"
            )
        built = [b for b in self.dag.ancestors(head) if b in self.dag.built]
        if built:
            raise ValueError(
                f"servePeer({head!r}): the client built {built[0]!r}, so "
                "the fixture holds no payload the peer could serve for it"
            )
        self.served = head
        self.served_diverged = None
        self.servable.update(self.dag.ancestors(head))

    def await_head(self, head: str) -> None:
        """
        Record that the client made ``head`` its head, as the
        ``forkchoiceUpdated`` it answered SYNCING asked: once it has synced
        the blocks it lacked from the peer, or from blocks it already holds.
        """
        for reason in (self.served_diverged, self.pending_diverged):
            if reason is not None:
                raise ValueError(
                    f"{reason}; awaitHead({head!r}) depends on which "
                    "occurred: move it into each branch"
                )
        if not self.dag.fully_valid(head):
            raise ValueError(
                f"awaitHead({head!r}): its chain holds an invalid block, so "
                "the client never makes it its head"
            )
        serves = self.served is not None and head in self.dag.ancestors(
            self.served
        )
        if not serves and not self._held(head):
            raise ValueError(
                f"awaitHead({head!r}): the client lacks "
                f"{self._newest_lacking(head)!r} and the peer does not "
                "serve it"
            )
        if self.pending is None or self.pending[0] != head:
            raise ValueError(
                f"awaitHead({head!r}): no forkchoiceUpdated to it is pending"
            )
        if self.pending[1:] != (self.safe, self.finalized):
            raise ValueError(
                f"awaitHead({head!r}): the pending forkchoiceUpdated moves "
                "safe or finalized, which a client may apply with the head "
                "or only on a later update; move them after awaitHead"
            )
        if not self._on_chain(self.safe, head) or not self._on_chain(
            self.finalized, head
        ):
            raise ValueError(
                f"awaitHead({head!r}): safe {self.safe!r} or finalized "
                f"{self.finalized!r} is not on its chain, so a client must "
                "refuse the pending forkchoiceUpdated once it has synced "
                "the head (paris.md forkchoiceUpdated point 5)"
            )
        for label in self.dag.ancestors(head):
            self.known[label] = Validity.VALID
            self.syncing.discard(label)
        self.head = head
        self.pending = None
        self.announced = set()

    def sync_may_finish(self) -> Optional[str]:
        """
        A head the client may make its head at any moment, because a
        ``forkchoiceUpdated`` to it was answered SYNCING and the peer serves
        the blocks of its chain the client lacks; ``None`` if there is none.

        A head whose blocks the client already holds is left out: whether
        it completes that update without a peer is what a test asserts,
        with ``awaitHead`` or with an unchanged ``assertHead``.
        """
        return next(
            (
                head
                for head in sorted(self.announced)
                if self._newest_lacking(head) in self.servable
            ),
            None,
        )

    def _held(self, head: str) -> bool:
        """
        Whether the client holds every block of ``head``'s valid chain, so
        it can make ``head`` its head without a peer: the blocks above the
        newest one it has connected were answered SYNCING.
        """
        return self.dag.fully_valid(head) and self.known.get(
            self._newest_lacking(head)
        ) in (Validity.VALID, Validity.RECEIVED)

    def _newest_lacking(self, label: str) -> str:
        """
        The newest block at or below ``label`` that the client lacks,
        skipping the blocks it holds unconnected (``syncing``).
        """
        while label in self.syncing:
            label = self.dag.parent(label)
        return label

    def _unknown_ancestors(self, label: str, where: str) -> List[Outcome]:
        """
        SYNCING, for a block the client cannot connect: ``label`` is the
        parent of a new payload or a forkchoice head. Refused when the peer
        serves the newest block the client lacks there, which it may then
        download within the call (payload validation 1).
        """
        lacking = self._newest_lacking(label)
        if lacking in self.servable:
            raise ValueError(
                f"{where}: the peer serves {lacking!r}, which a client may "
                "download within the call; announce the block before "
                "servePeer"
            )
        return [Outcome(id="syncing", status=PayloadStatusEnum.SYNCING)]

    # -- newPayload -----------------------------------------------------

    def _known(self, label: str) -> Optional[Validity]:
        """What the model has learned about ``label``, if unambiguous."""
        if label in self.diverged:
            raise ValueError(
                f"{self.diverged[label]}; a later step's generated outcomes "
                "depend on it: author that step's expect or move it into "
                "each branch"
            )
        state = self.known.get(label)
        if state is None and self._connectable(label):
            raise ValueError(
                f"block {label!r} was answered SYNCING and its parent is "
                "known now, so a client may have connected it: author the "
                "expect of the later step that depends on it"
            )
        return state

    def _connectable(self, label: str) -> bool:
        """Whether ``label`` was answered SYNCING and its parent is known."""
        if label not in self.syncing:
            return False
        parent = self.dag.parent(label)
        return parent in self.known or self._connectable(parent)

    def new_payload_outcomes(self, block: str) -> List[Outcome]:
        """Legal outcomes of ``newPayload(block)``."""
        parent = self.dag.parent(block)
        if self.dag.blocks[block].hash_invalid:
            # The block-hash check runs in all cases, so the answer does not
            # depend on the parent being known. newPayloadV1 reports
            # INVALID_BLOCK_HASH; shanghai.md supplants it from V2 on with
            # INVALID and a null latestValidHash, since no ancestor of an
            # unhashable payload can be determined.
            if self.dag.blocks[block].new_payload_version == 1:
                return [
                    Outcome(
                        id="invalid_block_hash",
                        status=PayloadStatusEnum.INVALID_BLOCK_HASH,
                        latest_valid_hash=LATEST_VALID_HASH_NULL,
                    )
                ]
            return [
                Outcome(
                    id="invalid",
                    status=PayloadStatusEnum.INVALID,
                    latest_valid_hash=LATEST_VALID_HASH_NULL,
                )
            ]
        if (
            block not in self.diverged
            and self.known.get(block) == Validity.VALID
        ):
            # Validation is idempotent: a VALID payload stays VALID, and
            # ACCEPTED needs a payload that was not fully validated.
            return [
                Outcome(
                    id="valid",
                    status=PayloadStatusEnum.VALID,
                    latest_valid_hash=block,
                )
            ]
        parent_state = self._known(parent)
        if parent_state is None:
            return self._unknown_ancestors(parent, f"newPayload({block!r})")
        # ACCEPTED: the payload does not extend the canonical chain, was not
        # fully validated, and its ancestors are known (paris.md
        # newPayload 6); off the canonical chain the client may skip
        # validation altogether (newPayload 5).
        accepted = Outcome(
            id="accepted",
            status=PayloadStatusEnum.ACCEPTED,
            latest_valid_hash=LATEST_VALID_HASH_NULL,
        )
        if parent_state == Validity.INVALID or (
            parent_state == Validity.RECEIVED
            and not self.dag.fully_valid(parent)
        ):
            lva = self.dag.last_valid_ancestor(parent)
            outcomes = [
                Outcome(
                    id="invalid",
                    status=PayloadStatusEnum.INVALID,
                    latest_valid_hash=lva,
                ),
                Outcome(id="syncing", status=PayloadStatusEnum.SYNCING),
            ]
            # The child is INVALID through its parent, and a client may
            # answer SYNCING or ACCEPTED for a payload that stays INVALID
            # (paris.md payload validation 4), or store it unvalidated when
            # it only received the parent.
            return [*outcomes, accepted]
        extends_head = parent == self.head
        if not self.dag.blocks[block].valid:
            # The spec only says validationError MAY be set; required here
            # (unlike the propagated-invalid-parent and FCU-invalid-head
            # cases) because this is the block a client itself executed and
            # rejected, matching the stricter check test_via_engine.py and
            # test_via_sync.py already apply to every own-block INVALID.
            invalid = Outcome(
                id="invalid",
                status=PayloadStatusEnum.INVALID,
                latest_valid_hash=parent,
                validation_error="required",
            )
            return [invalid] if extends_head else [invalid, accepted]
        valid = Outcome(
            id="valid",
            status=PayloadStatusEnum.VALID,
            latest_valid_hash=block,
        )
        return [valid] if extends_head else [valid, accepted]

    def apply_new_payload(self, block: str, outcome: Outcome) -> None:
        """
        Record what ``outcome`` reveals about ``block``: VALID and INVALID
        confirm it, ACCEPTED only that it was received, SYNCING that the
        client holds it unconnected.
        """
        if outcome.status == PayloadStatusEnum.SYNCING:
            self.syncing.add(block)
            return
        if outcome.status == PayloadStatusEnum.VALID:
            self.known[block] = Validity.VALID
        elif outcome.status == PayloadStatusEnum.INVALID:
            self.known[block] = Validity.INVALID
        elif outcome.status == PayloadStatusEnum.ACCEPTED:
            self.known[block] = Validity.RECEIVED
        else:
            return
        self.syncing.discard(block)
        self.diverged.pop(block, None)

    # -- forkchoiceUpdated ----------------------------------------------

    def _on_chain(self, label: str, head: str) -> bool:
        """Whether ``label`` is ``zero``, ``head`` or an ancestor of it."""
        return (
            label == ZERO_LABEL
            or label == head
            or self.dag.is_ancestor(label, head)
        )

    def forkchoice_outcomes(
        self, step: ForkchoiceUpdatedStep
    ) -> List[Outcome]:
        """
        Legal outcomes of a ``forkchoiceUpdated`` step.

        When payload attributes are supplied, an applied VALID outcome must
        return a ``payloadId``; a no-op must not start a build.
        """
        outcomes = self._forkchoice_outcomes(step)
        if step.payload_attributes is not None:
            for outcome in outcomes:
                if outcome.status == PayloadStatusEnum.VALID:
                    applied = self._forkchoice_effect(step, outcome)
                    outcome.payload_id = "nonNull" if applied else "null"
        return outcomes

    def _forkchoice_outcomes(
        self, step: ForkchoiceUpdatedStep
    ) -> List[Outcome]:
        head = step.head
        if self.dag.hash_invalid(head):
            # No block is stored under the payload's claimed hash; the client
            # answers INVALID only if it remembers rejecting that hash.
            return [
                Outcome(id="invalid", status=PayloadStatusEnum.INVALID),
                Outcome(id="syncing", status=PayloadStatusEnum.SYNCING),
            ]
        head_state = self._known(head)
        if head_state is None:
            return self._unknown_ancestors(
                head, f"forkchoiceUpdated(head={head!r})"
            )
        if head_state == Validity.RECEIVED:
            if not self.dag.fully_valid(head):
                lva = self.dag.last_valid_ancestor(head)
                return [
                    Outcome(
                        id="invalid",
                        status=PayloadStatusEnum.INVALID,
                        latest_valid_hash=lva,
                    ),
                    Outcome(id="syncing", status=PayloadStatusEnum.SYNCING),
                ]
            # Ground-truth valid: SYNCING is never legal once received, so
            # this falls through to the same outcomes as a confirmed VALID.
            head_state = Validity.VALID
        if head_state == Validity.INVALID:
            return [
                Outcome(
                    id="invalid",
                    status=PayloadStatusEnum.INVALID,
                    latest_valid_hash=self.dag.last_valid_ancestor(head),
                )
            ]
        # Step 2: no-reorg shortcut for ancestors of the latest known
        # finalized.
        if self.finalized != ZERO_LABEL:
            if self.dag.is_ancestor(head, self.finalized):
                return [
                    Outcome(
                        id="noop",
                        status=PayloadStatusEnum.VALID,
                        latest_valid_hash=head,
                    )
                ]
            if head == self.finalized and head != self.head:
                return [
                    Outcome(
                        id="applied",
                        status=PayloadStatusEnum.VALID,
                        latest_valid_hash=head,
                        head_moved=True,
                    ),
                    Outcome(
                        id="noop",
                        status=PayloadStatusEnum.VALID,
                        latest_valid_hash=head,
                        head_moved=False,
                        disputed=DISPUTED_HEAD_EQUALS_FINALIZED,
                    ),
                ]
        # Step 5: consistency of safe/finalized with head.
        if not self._on_chain(step.safe, head) or not self._on_chain(
            step.finalized, head
        ):
            return [
                Outcome(
                    id="inconsistent",
                    error_code=EngineAPIError.InvalidForkchoiceState,
                )
            ]
        # Extending the current head (or re-sending it): always applied.
        if head == self.head or self.dag.is_ancestor(self.head, head):
            return [
                Outcome(
                    id="applied",
                    status=PayloadStatusEnum.VALID,
                    latest_valid_hash=head,
                )
            ]
        # Rewind to a canonical ancestor, or a side-chain reorg: the update is
        # applied, or refused with the client's own depth limit. Skipping it is
        # only legal for an ancestor of finalized, handled above.
        return [
            Outcome(
                id="applied",
                status=PayloadStatusEnum.VALID,
                latest_valid_hash=head,
            ),
            Outcome(id="refused", error_code=EngineAPIError.TooDeepReorg),
        ]

    def _forkchoice_effect(
        self, step: ForkchoiceUpdatedStep, outcome: Outcome
    ) -> bool:
        """
        Whether ``outcome`` means the requested update was applied.

        Derived from the outcome's constraints and the no-reorg shortcut
        (step 2), never from ``outcome.id``. ``-38003`` still applies, and
        so does ``-38005`` from ``forkchoiceUpdatedV3`` or later with
        payload attributes: both come from validating the attributes, after
        the state is updated (step 8 of ``paris.md``, extended by
        ``cancun.md``, ``prague.md`` and ``amsterdam.md``). The other
        ``-38005`` rules, added to earlier method versions by later forks,
        are not ordered against the update.
        """
        if outcome.error_code == EngineAPIError.InvalidPayloadAttributes:
            return True
        if outcome.error_code == EngineAPIError.UnsupportedFork:
            if step.payload_attributes is None or int(step.version or 0) < 3:
                raise ValueError(
                    f"forkchoiceUpdated(head={step.head!r}): outcome "
                    f"{outcome.id!r} expects -38005, which the spec orders "
                    "after the update only for forkchoiceUpdatedV3 and "
                    "later with payload attributes; otherwise the head "
                    "after it is unknown"
                )
            return True
        if outcome.any_error and step.payload_attributes is not None:
            raise ValueError(
                f"forkchoiceUpdated(head={step.head!r}): outcome "
                f"{outcome.id!r} accepts any error, but -38003/-38005 "
                "apply the update and other errors do not; set errorCode "
                "instead"
            )
        if outcome.error_code is not None or outcome.any_error:
            return False
        if outcome.status in (
            PayloadStatusEnum.SYNCING,
            PayloadStatusEnum.INVALID,
        ):
            return False
        if outcome.head_moved is not None:
            return outcome.head_moved
        # VALID with no explicit headMoved: apply step 2's no-reorg
        # shortcut for a validated ancestor of finalized; head == finalized
        # is genuinely ambiguous (see DISPUTED_HEAD_EQUALS_FINALIZED) and
        # needs headMoved to disambiguate.
        if self.finalized != ZERO_LABEL and self.dag.is_ancestor(
            step.head, self.finalized
        ):
            return False
        if step.head == self.finalized and step.head != self.head:
            raise ValueError(
                f"forkchoiceUpdated(head={step.head!r}): outcome "
                f"{outcome.id!r} is VALID with no headMoved, but applying "
                "and skipping the update are both legal when head == "
                "finalized; set headMoved to disambiguate"
            )
        return True

    def apply_forkchoice(
        self, step: ForkchoiceUpdatedStep, outcome: Outcome
    ) -> None:
        """
        Update model state assuming ``outcome`` happened. A response that is
        not an error replaces the build ``getPayload`` retrieves: with this
        request's if it returns a ``payloadId``, else with none.
        """
        applied = self._forkchoice_effect(step, outcome)
        attrs = step.payload_attributes
        if outcome.error_code is None and not outcome.any_error:
            self.build = None
            self.build_diverged = None
            if attrs is not None and (
                outcome.payload_id == "nonNull"
                or (outcome.payload_id is None and applied)
            ):
                self.build = (step.head, attrs)
        if outcome.status == PayloadStatusEnum.SYNCING:
            self.pending = (step.head, step.safe, step.finalized)
            self.pending_diverged = None
            self.announced = {step.head}
        elif applied:
            self.head = step.head
            self.safe = step.safe
            self.finalized = step.finalized
            self.pending = None
            self.pending_diverged = None
            self.announced = set()

    def head_assertion(self) -> AssertHeadStep:
        """``assertHead`` for the current model state."""
        return AssertHeadStep(
            latest=self.head,
            safe=None if self.safe == ZERO_LABEL else self.safe,
            finalized=None if self.finalized == ZERO_LABEL else self.finalized,
        )

    def assign(self, other: "ClientModel") -> None:
        """Take over another model's state (same DAG), in place."""
        vars(self).update(vars(other.copy()))

    def copy(self) -> "ClientModel":
        """Independent copy for branch exploration."""
        return replace(
            self,
            known=dict(self.known),
            diverged=dict(self.diverged),
            syncing=set(self.syncing),
            servable=set(self.servable),
            announced=set(self.announced),
        )


def _reject_unmatched_branches(step: OutcomeStep, where: str) -> None:
    """
    Reject a ``branches`` key that names no outcome id, once ``expect`` is
    final. A typo or partial rename here would otherwise silently drop the
    authored assertions under that key.
    """
    ids = {o.id for o in step.expect}
    unmatched = sorted(set(step.branches) - ids)
    if unmatched:
        raise ValueError(
            f"{where}: branches key(s) {unmatched} match no outcome id "
            f"(outcomes: {sorted(ids)})"
        )


def _refuse_genesis_lvh(step: OutcomeStep, where: str) -> None:
    """
    Reject an INVALID outcome naming genesis as latestValidHash: a client
    may also answer zero, the value payload validation 3 gives for a PoW
    ancestor, which a post-merge genesis arguably is.
    """
    if any(
        o.status == PayloadStatusEnum.INVALID
        and o.latest_valid_hash == GENESIS_LABEL
        for o in step.expect
    ):
        raise ValueError(
            f"{where}: an INVALID outcome names genesis as latestValidHash, "
            "which a client may also answer with zero; build the invalid "
            "payload on a block after genesis"
        )


def _reject_duplicate_outcome_ids(step: OutcomeStep, where: str) -> None:
    """
    Reject two outcomes sharing an id in the same step's ``expect``, once it
    is final. Both would modify the same ``branches`` entry, producing a
    branch that asserts the state each of them leaves, so whichever
    matched, its other checks fail.
    """
    duplicates = sorted(
        oid for oid, n in Counter(o.id for o in step.expect).items() if n > 1
    )
    if duplicates:
        raise ValueError(f"{where}: repeated outcome id(s) {duplicates}")


def _refuse_during_sync(step: Step, model: ClientModel) -> None:
    """
    Refuse a step whose result depends on whether the client has finished
    a sync from the peer.

    Between ``servePeer`` and ``awaitHead`` the client may make the synced
    block its head at any moment, so only steps that do not rely on the
    model's head are accepted: ``servePeer``, ``awaitHead``, and a
    ``newPayload`` or ``forkchoiceUpdated`` whose ``expect`` is authored.
    """
    head = model.sync_may_finish()
    if head is None or isinstance(step, (ServePeerStep, AwaitHeadStep)):
        return
    if isinstance(step, OutcomeStep) and step.expect:
        return
    raise ValueError(
        f"{step.type}: a forkchoiceUpdated to {head!r} was answered SYNCING "
        "and the peer serves the blocks the client lacks for it, so the "
        "client may make it its head at any moment; before awaitHead only "
        "servePeer, and a newPayload or forkchoiceUpdated with an authored "
        "expect, are accepted"
    )


def _state_class(model: ClientModel, label: str) -> Optional[Validity]:
    """``model.known[label]``, counting a truly valid RECEIVED as VALID."""
    state = model.known.get(label)
    if state == Validity.RECEIVED and model.dag.fully_valid(label):
        return Validity.VALID
    return state


def _continue(
    model: ClientModel,
    where: str,
    branches: List[Tuple[str, ClientModel]],
    has_continuation: bool,
) -> None:
    """
    Continue from the first outcome's branch.

    When a later step follows, every branch must leave the same
    head/safe/finalized; a block they leave in different states is marked
    diverged, and so is the build when they leave different ones.
    """
    ids = [oid for oid, _ in branches]
    states = {(m.head, m.safe, m.finalized) for _, m in branches}
    if has_continuation and len(states) > 1:
        raise ValueError(
            f"{where}: outcomes {ids} leave different forkchoice states "
            f"{sorted(states)}, but a later step depends on which one "
            "occurred; restructure so each branch's own continuation is "
            "self-contained"
        )
    model.assign(branches[0][1])
    for _, other in branches[1:]:
        model.diverged = {**other.diverged, **model.diverged}
    labels = set().union(*(m.known.keys() for _, m in branches))
    for label in labels - model.diverged.keys():
        if len({_state_class(m, label) for _, m in branches}) > 1:
            model.diverged[label] = (
                f"{where}: outcomes {ids} leave block {label!r} in "
                "different states"
            )
    reasons = [m.build_diverged for _, m in branches if m.build_diverged]
    if reasons:
        model.build_diverged = reasons[0]
    elif any(m.build != model.build for _, m in branches[1:]):
        model.build_diverged = (
            f"{where}: outcomes {ids} leave different payload builds"
        )
    # Whatever any outcome lets the peer serve or the client sync can make a
    # later generated outcome wrong, so those sets are joined, and so are
    # the blocks an outcome leaves the client holding unconnected: they
    # decide which block the client still lacks. An awaitHead needs every
    # outcome to agree on the served chain and the pending update.
    for _, other in branches[1:]:
        model.servable |= other.servable
        model.announced |= other.announced
        model.syncing |= other.syncing
    reasons = [m.served_diverged for _, m in branches if m.served_diverged]
    if reasons:
        model.served_diverged = reasons[0]
    elif any(m.served != model.served for _, m in branches[1:]):
        model.served_diverged = (
            f"{where}: outcomes {ids} leave the peer serving different chains"
        )
    reasons = [m.pending_diverged for _, m in branches if m.pending_diverged]
    if reasons:
        model.pending_diverged = reasons[0]
    elif any(m.pending != model.pending for _, m in branches[1:]):
        model.pending_diverged = (
            f"{where}: outcomes {ids} leave different pending "
            "forkchoiceUpdated calls"
        )


def _fork_taking_fcu_version(
    fork: Fork | TransitionFork, attrs_fork: Fork, version: int
) -> Fork:
    """
    The fork whose ``forkchoiceUpdated`` takes ``version``: the attributes'
    fork, either side of a transition, or the nearest fork before or after
    the attributes'.
    """
    candidates: List[Fork] = [
        attrs_fork,
        fork.transitions_from(),
        fork.transitions_to(),
    ]
    parent = attrs_fork.parent()
    while parent is not None:
        candidates.append(parent)
        parent = parent.parent()
    later = sorted(attrs_fork.children(), key=lambda f: f.name())
    while later:
        child = later.pop(0)
        candidates.append(child)
        later += sorted(child.children(), key=lambda f: f.name())
    for candidate in candidates:
        if candidate.engine_forkchoice_updated_version() == version:
            return candidate
    raise ValueError(f"no fork takes forkchoiceUpdatedV{version}")


def _default_build_request(
    step: ForkchoiceUpdatedStep,
    dag: ModelDag,
    fork: Fork | TransitionFork,
) -> None:
    """
    Fill a build request's unset attribute fields, and its version.

    The timestamp defaults to 12 seconds after the head block, and its fork
    gives the version. The fields follow the method sent: a pinned version
    shapes them by a fork whose ``forkchoiceUpdated`` takes it, so a test
    can send a method that does not match the timestamp. Authored fields
    pass through unchanged.
    """
    attrs = step.payload_attributes
    assert attrs is not None
    head = dag.blocks[step.head]
    timestamp = int(attrs.timestamp) or head.timestamp + 12
    attrs_fork = fork.fork_at(block_number=0, timestamp=timestamp)
    if step.version is None:
        version = attrs_fork.engine_forkchoice_updated_version()
        assert version is not None
        step.version = Number(version)
    shape = _fork_taking_fcu_version(fork, attrs_fork, int(step.version))
    defaults = PayloadAttributes.for_fork(
        shape,
        timestamp=timestamp,
        target_gas_limit=head.gas_limit,
        slot_number=head.slot + 1,
        parent_beacon_block_root=(
            Hash(0xBEAC0) if shape.header_beacon_root_required() else None
        ),
    )
    step.payload_attributes = attrs.model_copy(
        update={
            name: getattr(defaults, name)
            for name in PayloadAttributes.model_fields
            if getattr(attrs, name) is None
        }
        | {"timestamp": HexNumber(timestamp)}
    )


def _refuse_attribute_errors(
    step: ForkchoiceUpdatedStep,
    dag: ModelDag,
    fork: Fork | TransitionFork,
) -> None:
    """
    Refuse to generate the outcomes of a build request whose attributes the
    spec rejects: a timestamp not after the head's (-38003), or a method
    that does not take attributes at that timestamp (-38005 from
    ``forkchoiceUpdatedV3``). The author sets ``expect`` instead.
    """
    attrs = step.payload_attributes
    assert attrs is not None and step.version is not None
    where = f"forkchoiceUpdated(head={step.head!r})"
    timestamp = int(attrs.timestamp)
    head_timestamp = dag.blocks[step.head].timestamp
    if timestamp <= head_timestamp:
        raise ValueError(
            f"{where}: payloadAttributes.timestamp {timestamp} is not after "
            f"the head's {head_timestamp} (-38003); set expect"
        )
    version = fork.fork_at(
        block_number=0, timestamp=timestamp
    ).engine_forkchoice_updated_version()
    if int(step.version) != version:
        raise ValueError(
            f"{where}: attributes at timestamp {timestamp} take "
            f"forkchoiceUpdatedV{version}, not V{int(step.version)}; set "
            "expect"
        )


def _bind_payload(
    step: GetPayloadStep,
    model: ClientModel,
    fork: Fork | TransitionFork,
) -> None:
    """
    Add the payload ``getPayload`` binds to the DAG as a valid child of its
    parent (the client built it), with the timestamp, slot and gas limit
    of the build it retrieves, and take its ``getPayload`` and
    ``forkchoiceUpdated`` versions from that build's fork.
    """
    where = f"getPayload({step.bind!r})"
    if model.build_diverged is not None:
        raise ValueError(
            f"{model.build_diverged}; {where} depends on which occurred: "
            "move it into each branch"
        )
    if model.build is None:
        raise ValueError(
            f"{where}: no build in progress; the last forkchoiceUpdated "
            "that did not error started none"
        )
    parent, attrs = model.build
    if parent != step.parent:
        raise ValueError(
            f"{where}: the build in progress is on {parent!r}, not "
            f"{step.parent!r}"
        )
    build_fork = fork.fork_at(block_number=0, timestamp=int(attrs.timestamp))
    fcu_version = build_fork.engine_forkchoice_updated_version()
    assert fcu_version is not None
    model.dag.built.add(step.bind)
    model.dag.blocks[step.bind] = DagBlock(
        parent=parent,
        timestamp=int(attrs.timestamp),
        gas_limit=(
            model.dag.blocks[parent].gas_limit
            if attrs.target_gas_limit is None
            else int(attrs.target_gas_limit)
        ),
        slot=0 if attrs.slot_number is None else int(attrs.slot_number),
        fcu_version=fcu_version,
        new_payload_version=build_fork.engine_new_payload_version(),
    )
    if step.version is None:
        version = build_fork.engine_get_payload_version()
        assert version is not None
        step.version = Number(version)


def annotate_steps(
    steps: List[Step],
    model: ClientModel,
    fork: Fork | TransitionFork,
    more_follow: bool = False,
) -> List[Step]:
    """
    Fill empty ``expect`` lists and ``version`` fields in ``steps`` using the
    model, and prepend to every forkchoice outcome branch an ``assertHead``
    for the state that outcome leaves.

    Each outcome's branch is annotated with its own copy of the model;
    ``more_follow`` says a step follows in an enclosing list (see
    ``_continue``). Build requests get their unset attribute fields and
    version from ``fork``. ``getPayload`` binds the build its preceding
    steps leave in progress (see ``ClientModel.build``). Authored
    ``assertHead``, ``assertCanonical`` and ``assertState`` steps are checked
    against the model, ``assertState`` values against the DAG's post-states
    where they are known.
    """
    for i, step in enumerate(steps):
        has_continuation = i + 1 < len(steps) or more_follow
        _refuse_during_sync(step, model)
        if isinstance(step, NewPayloadStep):
            if not step.expect:
                step.expect = model.new_payload_outcomes(step.block)
            _refuse_genesis_lvh(step, f"newPayload({step.block!r})")
            _reject_unmatched_branches(step, f"newPayload({step.block!r})")
            _reject_duplicate_outcome_ids(step, f"newPayload({step.block!r})")
            branches: List[Tuple[str, ClientModel]] = []
            for outcome in step.expect:
                branch_model = model.copy()
                branch_model.apply_new_payload(step.block, outcome)
                if outcome.id in step.branches:
                    annotate_steps(
                        step.branches[outcome.id],
                        branch_model,
                        fork,
                        has_continuation,
                    )
                branches.append((outcome.id, branch_model))
            _continue(
                model,
                f"newPayload({step.block!r})",
                branches,
                has_continuation,
            )
        elif isinstance(step, ForkchoiceUpdatedStep):
            if step.payload_attributes is not None:
                _default_build_request(step, model.dag, fork)
            if step.version is None:
                # A zero head has no block: take the current head's method.
                head = model.head if step.head == ZERO_LABEL else step.head
                step.version = Number(model.dag.blocks[head].fcu_version)
            if not step.expect:
                if step.payload_attributes is not None:
                    _refuse_attribute_errors(step, model.dag, fork)
                step.expect = model.forkchoice_outcomes(step)
            _refuse_genesis_lvh(step, f"forkchoiceUpdated(head={step.head!r})")
            _reject_unmatched_branches(
                step, f"forkchoiceUpdated(head={step.head!r})"
            )
            _reject_duplicate_outcome_ids(
                step, f"forkchoiceUpdated(head={step.head!r})"
            )
            branches = []
            for outcome in step.expect:
                branch_model = model.copy()
                branch_model.apply_forkchoice(step, outcome)
                branch = step.branches.setdefault(outcome.id, [])
                if (
                    outcome.status != PayloadStatusEnum.SYNCING
                    and branch_model.sync_may_finish() is None
                ):
                    branch.insert(0, branch_model.head_assertion())
                annotate_steps(branch, branch_model, fork, has_continuation)
                branches.append((outcome.id, branch_model))
            _continue(
                model,
                f"forkchoiceUpdated(head={step.head!r})",
                branches,
                has_continuation,
            )
        elif isinstance(step, AssertHeadStep):
            for tag, want, have in (
                ("latest", step.latest, model.head),
                ("safe", step.safe, model.safe),
                ("finalized", step.finalized, model.finalized),
            ):
                # What a client reports for a zero safe or finalized hash is
                # open (execution-apis#892).
                if want is not None and have != ZERO_LABEL and want != have:
                    raise ValueError(
                        f"assertHead {tag}={want!r} contradicts the model, "
                        f"which has {have!r}"
                    )
        elif isinstance(step, AssertCanonicalStep):
            canonical = model.dag.ancestors(model.head)[::-1]
            for number, want in step.blocks.items():
                height = int(number)
                block = canonical[height] if height < len(canonical) else None
                if want != block:
                    raise ValueError(
                        f"assertCanonical {height}={want!r} contradicts the "
                        f"model's canonical chain, which has {block!r}"
                    )
        elif isinstance(step, AssertStateStep):
            label = model.head if step.at == "latest" else step.at
            if label not in model.dag.ancestors(model.head):
                raise ValueError(
                    f"assertState at {step.at!r}: not canonical in the model "
                    f"(head {model.head!r})"
                )
            if model.dag.post_state is not None:
                state = model.dag.post_state(label)
                if state is not None:
                    step.verify(label, state)
        elif isinstance(step, GetPayloadStep):
            _bind_payload(step, model, fork)
        elif isinstance(step, ServePeerStep):
            model.serve(step.head)
        elif isinstance(step, AwaitHeadStep):
            model.await_head(step.latest)
    return steps


__all__ = [
    "ClientModel",
    "DagBlock",
    "ModelDag",
    "annotate_steps",
]
