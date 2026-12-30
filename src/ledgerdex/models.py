"""The ontology: every typed object that business logic passes around."""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    model_validator,
)

TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def utc_now() -> str:
    return datetime.now(UTC).strftime(TIMESTAMP_FORMAT)


def _check_timestamp(value: str) -> str:
    # strptime accepts unpadded fields, so compare the round trip as well.
    if datetime.strptime(value, TIMESTAMP_FORMAT).strftime(TIMESTAMP_FORMAT) != value:
        raise ValueError("timestamp must look like 2026-01-31T09:00:00Z")
    return value


Timestamp = Annotated[str, AfterValidator(_check_timestamp)]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
# SQLite integers are 64-bit. A larger one from the model must fail validation, not crash a query.
PositiveInt = Annotated[int, Field(gt=0, lt=2**63)]


class Condition(StrEnum):
    NM = "NM"
    LP = "LP"
    MP = "MP"
    HP = "HP"
    DMG = "DMG"


class EventType(StrEnum):
    RECEIVE = "RECEIVE"
    SELL = "SELL"
    LIST = "LIST"
    DELIST = "DELIST"
    ADJUST = "ADJUST"


class RootCause(StrEnum):
    UNRECORDED_SALE = "unrecorded_sale"
    DOUBLE_LISTED = "double_listed"
    WRONG_CONDITION = "wrong_condition"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"


class Confidence(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class ProposalStatus(StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"  # accepted, with nothing to change in the ledger (NoAction)
    REJECTED = "REJECTED"
    APPLIED = "APPLIED"  # accepted, and the ledger was corrected


class Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Card(Model):
    id: Text
    name: Text
    set_code: Text
    number: Text
    rarity: Text


class Sku(Model):
    id: PositiveInt
    card_id: Text
    condition: Condition


class LedgerEvent(Model):
    """One entry in the books. `id` is None until the event is stored."""

    id: PositiveInt | None = None
    sku_id: PositiveInt
    type: EventType
    qty: int
    channel: Text | None = None
    ref: Text | None = None
    reason: Text | None = None
    actor: Literal["seed", "approver"]
    occurred_at: Timestamp
    recorded_at: Timestamp

    @model_validator(mode="after")
    def _check_event(self) -> Self:
        if self.type is EventType.ADJUST:
            if self.qty == 0 or self.reason is None:
                raise ValueError("ADJUST needs a non-zero qty and a reason")
        elif self.qty <= 0:
            raise ValueError(f"{self.type} needs qty > 0")
        if self.type in (EventType.LIST, EventType.DELIST) and self.channel is None:
            raise ValueError(f"{self.type} needs a channel")
        if self.recorded_at < self.occurred_at:
            raise ValueError("recorded_at cannot be before occurred_at")
        return self


class PhysicalCount(Model):
    id: PositiveInt | None = None
    sku_id: PositiveInt
    counted_qty: int = Field(ge=0)
    counted_at: Timestamp
    counted_by: Text


class ChannelOrder(Model):
    id: PositiveInt | None = None
    channel: Text
    order_ref: Text
    sku_id: PositiveInt
    qty: PositiveInt
    ordered_at: Timestamp


class Variance(Model):
    """Latest count of one SKU against the ledger as of that count."""

    count_id: PositiveInt
    sku_id: PositiveInt
    condition: Condition
    counted_at: Timestamp
    counted: int
    on_hand: int

    @property
    def variance(self) -> int:
        return self.counted - self.on_hand


class AuditEntry(Model):
    id: PositiveInt | None = None
    ts: Timestamp
    actor: Literal["seed", "agent", "approver"]
    action: Text
    entity_type: Text
    entity_id: Text
    before: dict[str, Any] | None = None
    after: dict[str, Any] | None = None


class Evidence(Model):
    source: Literal["ledger_event", "channel_order", "physical_count"]
    id: PositiveInt
    note: Text


class _Proposal(Model):
    root_cause: RootCause  # each action below allows exactly one
    confidence: Confidence
    rationale: Text


class RecordMissingSale(_Proposal):
    type: Literal["record_missing_sale"] = "record_missing_sale"
    root_cause: Literal[RootCause.UNRECORDED_SALE]
    sku_id: PositiveInt
    quantity: PositiveInt
    order_ref: Text
    evidence: list[Evidence] = Field(min_length=1)


class ResolveOversell(_Proposal):
    type: Literal["resolve_oversell"] = "resolve_oversell"
    root_cause: Literal[RootCause.DOUBLE_LISTED]
    sku_id: PositiveInt
    quantity: PositiveInt
    order_refs: list[Text] = Field(min_length=1)
    evidence: list[Evidence] = Field(min_length=1)


class Reclassify(_Proposal):
    type: Literal["reclassify"] = "reclassify"
    root_cause: Literal[RootCause.WRONG_CONDITION]
    from_sku_id: PositiveInt
    to_sku_id: PositiveInt
    quantity: PositiveInt
    evidence: list[Evidence] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_skus(self) -> Self:
        if self.from_sku_id == self.to_sku_id:
            raise ValueError("from_sku_id and to_sku_id must differ")
        return self


class NoAction(_Proposal):
    type: Literal["no_action"] = "no_action"
    root_cause: Literal[RootCause.INSUFFICIENT_EVIDENCE]
    evidence: list[Evidence] = Field(default_factory=list)


ProposedAction = Annotated[
    RecordMissingSale | ResolveOversell | Reclassify | NoAction,
    Field(discriminator="type"),
]


class StoredProposal(Model):
    """A proposal in the queue, with the decision on it once there is one."""

    id: PositiveInt
    card_id: Text
    proposal: ProposedAction
    status: ProposalStatus
    created_by: Literal["agent"]
    created_at: Timestamp
    decided_by: Literal["approver"] | None = None
    decided_at: Timestamp | None = None
    decision_reason: Text | None = None


proposed_action_adapter: TypeAdapter[ProposedAction] = TypeAdapter(ProposedAction)
