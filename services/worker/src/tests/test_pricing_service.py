"""Internal booking calculations with illustrative rates and confirmed assessment answers."""

from uuid import uuid4

import pytest

from backend_core.schemas.booking import BookingDraft, BookingRequest
from backend_core.schemas.booking_rules import BookingConfiguration, BookingRules
from backend_core.schemas.pricing_result import PricingResult
from backend_core.schemas.rules import MAX_AMOUNT_MINOR, MISSING
from backend_core.services.pricing_service import PricingService

from .test_assessment_rules import assessment_data
from .test_booking_configuration import booking_configuration
from .test_booking_draft import configuration, draft_data
from .test_pricing_rules import pricing_data
from .test_service_rules import catalogue


def _calculate(data, draft):
    selected = BookingConfiguration(BookingRules.model_validate(data), {key: uuid4() for key in data})
    request = BookingRequest.from_draft(BookingDraft.model_validate(draft), selected)
    return PricingService(selected).calculate(request)


def test_each_room_is_priced_independently_then_discount_and_setup_apply_once(catalogue, pricing_data):
    tables = pricing_data["plans"][0]["workload"]["minute_adjustments"]
    assessment = {
        "schema_version": 1,
        "profiles": [{"key": "bathroom_assessment", "factors": list(tables)}],
        "factors": [
            {"key": key, "label": key, "question": f"Which {key}?", "scope": "bathroom",
             "type": "choice", "required": True, "options": list(table)}
            for key, table in tables.items()
        ],
    }
    data = {"service_rules": catalogue, "assessment_rules": assessment, "pricing_rules": pricing_data}
    draft = {
        "service": "bathroom_cleaning", "frequency": "one_off",
        "assessment": {"bathrooms": [
            {"answers": {"size": "large", "condition": "moderate"}},
            {"answers": {"size": "small", "condition": "light"}},
        ]},
    }
    result = _calculate(data, draft)
    assert result.model_dump(mode="json") == {
        "currency": "AUD",
        "bathrooms": [
            {"index": 0, "estimated_minutes": 75, "amount_minor": 9000},
            {"index": 1, "estimated_minutes": 45, "amount_minor": 5400},
        ],
        "subtotal_minor": 14400,
        "adjustments": [{"key": "multiple_bathrooms", "amount_minor": -1000}],
        "total_minor": 13400, "estimated_duration_minutes": 130,
    }
    assert PricingResult.model_validate_json(result.model_dump_json()) == result


def test_review_does_not_supply_a_missing_price_or_override_an_exact_one(configuration, draft_data):
    service = PricingService(configuration)
    request = BookingRequest.from_draft(BookingDraft.model_validate(draft_data), configuration)
    with pytest.raises(LookupError, match="buildup"):
        service.calculate(request)
    request.assessment.bathrooms[0].answers["buildup"] = "heavy"
    assert request.validate_against(configuration).requires_review
    result = service.calculate(request)
    assert [room.estimated_minutes for room in result.bathrooms] == [70, 45]
    assert result.total_minor == 12800
    assert service.calculate(request) == result


@pytest.mark.parametrize("invalid", ["missing", "obsolete", "revision"])
def test_persisted_request_is_checked_before_pricing(configuration, draft_data, invalid):
    request = BookingRequest.from_draft(BookingDraft.model_validate(draft_data), configuration)
    if invalid == "missing":
        del request.assessment.bathrooms[0].answers["buildup"]
    elif invalid == "obsolete":
        request.assessment.bathrooms[0].answers["screen"] = False
    else:
        request.configuration.pricing_rules = uuid4()
    with pytest.raises(ValueError, match="Incomplete|inapplicable|revisions"):
        PricingService(configuration).calculate(request)


def test_unknown_prerequisite_is_not_an_exclusion(booking_configuration, assessment_data, pricing_data, draft_data):
    assessment_data["factors"][1]["required"] = False
    del pricing_data["plans"][0]["workload"]["minute_adjustments"]["screen"]
    draft_data["assessment"]["bathrooms"][0]["answers"] = {}
    with pytest.raises(LookupError, match="Missing workload factor buildup"):
        _calculate(booking_configuration, draft_data)
    draft_data["assessment"]["bathrooms"][0]["answers"]["screen"] = False
    result = _calculate(booking_configuration, draft_data)
    assert [room.estimated_minutes for room in result.bathrooms] == [45, 45]


def test_conditional_booking_adjustment_requires_a_known_answer_or_exclusion(
    booking_configuration, assessment_data, pricing_data, draft_data,
):
    assessment_data["factors"][0]["required"] = False
    assessment_data["factors"].append({
        "key": "stairs", "label": "Stairs", "question": "Stairs?", "scope": "booking",
        "type": "boolean", "required": True, "when": {"factor": "access", "operator": "equals", "value": True},
    })
    assessment_data["profiles"][0]["factors"].append("stairs")
    pricing_data["plans"][0]["booking"]["adjustments"].append({
        "key": "stairs_fee", "amount_minor": 500, "when": {"factor": "stairs", "operator": "equals", "value": True},
    })
    draft_data["assessment"]["bathrooms"][0]["answers"]["buildup"] = "light"
    assert _calculate(booking_configuration, draft_data).total_minor == 10400
    draft_data["assessment"]["booking"] = {}
    with pytest.raises(LookupError, match="Missing pricing factor stairs"):
        _calculate(booking_configuration, draft_data)
    draft_data["assessment"]["booking"] = {"access": True, "stairs": True}
    assert _calculate(booking_configuration, draft_data).total_minor == 10900


@pytest.mark.parametrize("mode, room_price, rounded", [
    ("down", 5401, 10800), ("half_up", 5402, 10805), ("up", 5402, 10805),
])
def test_round_each_room_to_cents_then_the_booking_to_its_increment(
    booking_configuration, pricing_data, draft_data, mode, room_price, rounded,
):
    plan = pricing_data["plans"][0]
    plan["bathroom_pricing"]["hourly_rate_minor"] = 7202  # 45 minutes costs 5401.5 cents.
    plan["constraints"].update(rounding_mode=mode, rounding_minor=5)
    plan["booking"]["adjustments"] = []
    draft_data["assessment"]["bathrooms"][0]["answers"] = {"screen": False}
    result = _calculate(booking_configuration, draft_data)
    assert [room.amount_minor for room in result.bathrooms] == [room_price, room_price]
    assert result.subtotal_minor == 2 * room_price
    assert result.rounding_adjustment_minor == rounded - result.subtotal_minor
    assert result.total_minor == rounded


@pytest.fixture
def fixed_configuration(booking_configuration, catalogue):
    catalogue["services"][0]["pricing_plan"] = "flat"
    return booking_configuration


def test_fixed_booking_rate_never_invents_a_split_or_duration(fixed_configuration, draft_data, pricing_data):
    result = _calculate(fixed_configuration, draft_data)
    assert result.bathrooms == [] and result.adjustments == []
    assert result.subtotal_minor == result.total_minor == 15000
    assert result.estimated_duration_minutes == 115
    pricing_data["plans"][1]["booking"] = pricing_data["plans"][0]["booking"]
    result = _calculate(fixed_configuration, draft_data)
    assert result.estimated_duration_minutes == 125 and result.total_minor == 14000
    draft_data["assessment"]["bathrooms"].pop()
    draft_data["bathroom_count"] = 1
    single = _calculate(fixed_configuration, draft_data)
    assert single.total_minor == 9000 and not single.adjustments
    assert single.estimated_duration_minutes is MISSING
    assert "estimated_duration_minutes" not in single.model_dump(mode="json")


def test_missing_fixed_rate_blocks_calculation(fixed_configuration, draft_data):
    draft_data["assessment"]["bathrooms"].append({"answers": {"screen": False}})
    draft_data["bathroom_count"] = 3
    with pytest.raises(LookupError, match="No exact rate"):
        _calculate(fixed_configuration, draft_data)


def test_signed_amount_percentage_and_multiplier_use_the_running_total(fixed_configuration, draft_data, pricing_data):
    plan = pricing_data["plans"][1]
    plan["booking"] = {"setup_minutes": 0, "adjustments": [
        {"key": "charge", "amount_minor": 1000, "when": {"factor": "access", "operator": "equals", "value": False}},
        {"key": "discount", "percentage": "-7.25",
         "when": {"factor": "frequency", "operator": "equals", "value": "one_off"}},
        {"key": "scale", "multiplier": "1.05"},
    ]}
    plan["constraints"] = {"rounding_minor": 100, "rounding_mode": "down", "minimum_total_minor": 15550}
    result = _calculate(fixed_configuration, draft_data)
    assert [(item.key, item.amount_minor) for item in result.adjustments] == [
        ("charge", 1000), ("discount", -1160), ("scale", 742),
    ]
    assert result.rounding_adjustment_minor == -82
    assert result.minimum_adjustment_minor == 50
    assert result.total_minor == 15550


@pytest.mark.parametrize("mode, expected", [("down", 15187), ("half_up", 15188), ("up", 15188)])
def test_fractional_adjustment_rounds_to_cents(fixed_configuration, draft_data, pricing_data, mode, expected):
    plan = pricing_data["plans"][1]
    plan["booking"] = {"setup_minutes": 0, "adjustments": [{"key": "fee", "percentage": "1.25"}]}
    plan["constraints"] = {"rounding_minor": 1, "rounding_mode": mode}
    result = _calculate(fixed_configuration, draft_data)
    assert result.total_minor == expected
    assert result.adjustments[0].amount_minor == expected - 15000


def test_no_float_conversion_or_premature_rounding(fixed_configuration, draft_data, pricing_data):
    plan = pricing_data["plans"][1]
    plan["booking"] = {"setup_minutes": 0, "adjustments": [
        {"key": "scale", "multiplier": "1.00000000000000000001"},
        {"key": "double", "multiplier": "2"},
    ]}
    plan["constraints"] = {"rounding_minor": 1, "rounding_mode": "up"}
    result = _calculate(fixed_configuration, draft_data)
    assert [item.amount_minor for item in result.adjustments] == [1, 15001]
    assert result.total_minor == 30002


@pytest.mark.parametrize("amount, mode", [(1, "down"), (MAX_AMOUNT_MINOR, "up")])
def test_final_rounding_must_produce_a_storable_total(fixed_configuration, draft_data, pricing_data, amount, mode):
    plan = pricing_data["plans"][1]
    plan["rates"][1]["total_minor"] = amount
    plan["constraints"] = {"rounding_minor": 100, "rounding_mode": mode}
    with pytest.raises(ValueError, match="total_minor"):
        _calculate(fixed_configuration, draft_data)


@pytest.mark.parametrize("amount", [-15000, -15001, MAX_AMOUNT_MINOR])
def test_invalid_adjusted_total_cannot_be_masked_by_a_minimum(fixed_configuration, pricing_data, draft_data, amount):
    plan = pricing_data["plans"][1]
    plan["booking"] = {"setup_minutes": 0, "adjustments": [{"key": "change", "amount_minor": amount}]}
    plan["constraints"] = {"rounding_minor": 1, "rounding_mode": "down", "minimum_total_minor": 100}
    with pytest.raises(ValueError, match="change"):
        _calculate(fixed_configuration, draft_data)
