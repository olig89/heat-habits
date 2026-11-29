"""Leak index (HH-34)."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from custom_components.heat_habits.core.leak import LEAK_RATIO, leak_flags
from custom_components.heat_habits.core.thermal import loss_index, plannable
from custom_components.heat_habits.core.types import HeatingType, ThermalFit

NOW = datetime(2026, 12, 1, tzinfo=UTC)
SCREED, RAD = HeatingType.SCREED_UNDERFLOOR, HeatingType.RADIATORS


def fit(b, heating=SCREED, **kw):
    base = ThermalFit(fitted_at=NOW, heating_type=heating, reliable=True, r2=0.8, days_used=10.0, a=1.0, b=b,
                      c=0.0, d=0.0, lag=timedelta(hours=1))
    return replace(base, **kw)


def test_a_room_losing_heat_fast_among_three_similar_is_flagged():
    rooms = {"a": (SCREED, fit(0.02)), "b": (SCREED, fit(0.022)), "c": (SCREED, fit(0.04))}
    assert all(plannable(f) for _, f in rooms.values())
    flags = leak_flags(rooms)
    assert set(flags) == {"c"}
    assert flags["c"].ratio == round(loss_index(rooms["c"][1]) / loss_index(rooms["b"][1]), 2)
    assert flags["c"].peers == 3
    assert flags["c"].text == "loses heat about 1.8× faster than similar rooms: check windows, doors and vents"


def test_needs_three_plannable_rooms_of_the_same_type():
    two = {"a": (SCREED, fit(0.02)), "c": (SCREED, fit(0.06))}
    assert leak_flags(two) == {}
    # A third room that isn't plannable doesn't count; nor does one of another type.
    weak = two | {"x": (SCREED, fit(0.02, r2=0.3)), "r": (RAD, fit(0.02, heating=RAD)), "n": (SCREED, None)}
    assert leak_flags(weak) == {}


def test_types_are_compared_separately_and_the_ratio_is_a_threshold():
    rooms = {"a": (SCREED, fit(0.02)), "b": (SCREED, fit(0.02)), "c": (SCREED, fit(0.02 * 1.4)),
             "r1": (RAD, fit(0.1, heating=RAD)), "r2": (RAD, fit(0.1, heating=RAD)),
             "r3": (RAD, fit(0.1 * LEAK_RATIO, heating=RAD))}
    assert set(leak_flags(rooms)) == {"r3"}
