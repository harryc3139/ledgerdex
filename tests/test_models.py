import pytest
from pydantic import ValidationError

from conftest import event
from ledgerdex.models import Evidence, NoAction, Reclassify, RootCause, proposed_action_adapter

SHARED = {
    "root_cause": "wrong_condition",
    "confidence": "high",
    "rationale": "Equal and opposite variance.",
    "evidence": [{"source": "physical_count", "id": 1, "note": "NM is one over"}],
}
RECLASSIFY = SHARED | {"type": "reclassify", "from_sku_id": 1, "to_sku_id": 2, "quantity": 1}


def test_type_field_selects_the_action():
    assert isinstance(proposed_action_adapter.validate_python(RECLASSIFY), Reclassify)


def test_no_action_needs_no_evidence():
    action = proposed_action_adapter.validate_python(
        {
            "type": "no_action",
            "root_cause": "insufficient_evidence",
            "confidence": "low",
            "rationale": "Nothing explains the gap.",
        }
    )
    assert isinstance(action, NoAction)


@pytest.mark.parametrize(
    "bad",
    [
        {"type": "adjust"},
        {"to_sku_id": 1},
        {"quantity": 0},
        {"evidence": []},
        {"evidence": [{"source": "hunch", "id": 1, "note": "x"}]},
        {"confidence": 0.9},
        {"root_cause": "theft"},
        {"order_ref": "A-1"},
    ],
    ids=str,
)
def test_invalid_proposal_is_rejected(bad):
    with pytest.raises(ValidationError):
        proposed_action_adapter.validate_python(RECLASSIFY | bad)


@pytest.mark.parametrize(
    ("type_", "qty", "fields"),
    [
        ("SELL", -1, {}),
        ("ADJUST", 0, {}),
        ("ADJUST", 1, {"reason": None}),
        ("LIST", 1, {"channel": None}),
        ("SELL", 1, {"actor": "agent"}),
    ],
)
def test_invalid_event_is_rejected(type_, qty, fields):
    with pytest.raises(ValidationError):
        event(type_, qty, 1, **fields)


def test_event_cannot_be_recorded_before_it_happened():
    with pytest.raises(ValidationError, match="recorded_at"):
        event("SELL", 1, on=5, recorded=4)


@pytest.mark.parametrize("bad", ["2026-01-01", "2026-1-1T12:00:00Z", "2026-02-30T12:00:00Z"])
def test_bad_timestamp_is_rejected(bad):
    with pytest.raises(ValidationError):
        event("SELL", 1, 1).model_validate(event("SELL", 1, 1).model_dump() | {"occurred_at": bad})


def test_ids_too_big_for_sqlite_are_rejected():
    with pytest.raises(ValidationError):
        Evidence(source="ledger_event", id=2**63, note="x")


ACTIONS = {
    "unrecorded_sale": {"type": "record_missing_sale", "sku_id": 1, "quantity": 1, "order_ref": "A-1"},
    "double_listed": {"type": "resolve_oversell", "sku_id": 1, "quantity": 1, "order_refs": ["A-1"]},
    "wrong_condition": {"type": "reclassify", "from_sku_id": 1, "to_sku_id": 2, "quantity": 1},
    "insufficient_evidence": {"type": "no_action"},
}


@pytest.mark.parametrize("cause", RootCause)
@pytest.mark.parametrize("matching_cause", ACTIONS)
def test_root_cause_must_match_the_action(matching_cause, cause):
    payload = SHARED | ACTIONS[matching_cause] | {"root_cause": cause.value}
    if cause == matching_cause:
        action = proposed_action_adapter.validate_python(payload)
        assert action.root_cause is cause
        assert proposed_action_adapter.validate_json(action.model_dump_json()) == action
    else:
        with pytest.raises(ValidationError) as error:
            proposed_action_adapter.validate_python(payload)
        assert [e["loc"][-1] for e in error.value.errors()] == ["root_cause"]
