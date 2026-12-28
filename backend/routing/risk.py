"""Pure weather & load risk classification + route recommendation engine.

Matches exact thresholds from Spotter Labs `fs-assessment-spotter.pdf`:
- Wind (mph):   <25 Low | 25-34 Moderate | 35-44 High | 45-54 Severe | >=55 No Travel
- Rain (in/hr): <0.10 Low | 0.10-0.25 Moderate | 0.25-0.50 High | 0.50-1.00 Severe | >1.00 No Travel
- Snow (in/hr): <0.5 Low | 0.5-1.0 Moderate | 1.0-2.0 High | 2.0-3.0 Severe | >3.0 No Travel

Load rules:
- Wind >= 55 mph -> No Travel for any load
- Wind 45-54 mph AND load > 30,000 lb -> No Travel
- Wind 35-44 mph AND load > 40,000 lb -> Severe
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
from typing import Iterable


class RiskLevel(IntEnum):
    LOW = 0
    MODERATE = 1
    HIGH = 2
    SEVERE = 3
    NO_TRAVEL = 4

    @property
    def label(self) -> str:
        return {
            RiskLevel.LOW: "Low",
            RiskLevel.MODERATE: "Moderate",
            RiskLevel.HIGH: "High",
            RiskLevel.SEVERE: "Severe",
            RiskLevel.NO_TRAVEL: "No Travel",
        }[self]


def classify_wind(wind_mph: float) -> RiskLevel:
    if wind_mph >= 55.0:
        return RiskLevel.NO_TRAVEL
    if wind_mph >= 45.0:
        return RiskLevel.SEVERE
    if wind_mph >= 35.0:
        return RiskLevel.HIGH
    if wind_mph >= 25.0:
        return RiskLevel.MODERATE
    return RiskLevel.LOW


def classify_rain(rain_in_hr: float) -> RiskLevel:
    if rain_in_hr > 1.00:
        return RiskLevel.NO_TRAVEL
    if rain_in_hr >= 0.50:
        return RiskLevel.SEVERE
    if rain_in_hr >= 0.25:
        return RiskLevel.HIGH
    if rain_in_hr >= 0.10:
        return RiskLevel.MODERATE
    return RiskLevel.LOW


def classify_snow(snow_in_hr: float) -> RiskLevel:
    if snow_in_hr > 3.0:
        return RiskLevel.NO_TRAVEL
    if snow_in_hr >= 2.0:
        return RiskLevel.SEVERE
    if snow_in_hr >= 1.0:
        return RiskLevel.HIGH
    if snow_in_hr >= 0.5:
        return RiskLevel.MODERATE
    return RiskLevel.LOW


def classify_checkpoint(
    wind_mph: float,
    rain_in_hr: float,
    snow_in_hr: float,
    load_weight_lb: float,
) -> tuple[RiskLevel, list[str]]:
    """Return (overall RiskLevel, reasons list) for one route checkpoint."""
    reasons: list[str] = []
    wind_risk = classify_wind(wind_mph)
    rain_risk = classify_rain(rain_in_hr)
    snow_risk = classify_snow(snow_in_hr)

    level = max(wind_risk, rain_risk, snow_risk)

    if wind_risk > RiskLevel.LOW:
        reasons.append(f"Wind {wind_mph:.1f} mph ({wind_risk.label})")
    if rain_risk > RiskLevel.LOW:
        reasons.append(f"Rain {rain_in_hr:.2f} in/hr ({rain_risk.label})")
    if snow_risk > RiskLevel.LOW:
        reasons.append(f"Snow {snow_in_hr:.2f} in/hr ({snow_risk.label})")

    # Load-weight escalation rules
    if wind_mph >= 55.0:
        level = RiskLevel.NO_TRAVEL
        reasons.append("Load rule: >=55 mph wind is No Travel for any load")
    elif 45.0 <= wind_mph < 55.0 and load_weight_lb > 30_000:
        level = RiskLevel.NO_TRAVEL
        reasons.append(f"Load rule: 45-54 mph wind + {load_weight_lb:,.0f} lb (>30,000 lb) -> No Travel")
    elif 35.0 <= wind_mph < 45.0 and load_weight_lb > 40_000 and level < RiskLevel.SEVERE:
        level = RiskLevel.SEVERE
        reasons.append(f"Load rule: 35-44 mph wind + {load_weight_lb:,.0f} lb (>40,000 lb) -> Severe")

    if not reasons:
        reasons.append("Clear conditions")

    return level, reasons


@dataclass(frozen=True)
class RouteSummary:
    route_id: str
    no_travel_miles: float
    severe_miles: float
    high_miles: float
    average_risk: float
    duration_minutes: float


def rank_routes(summaries: Iterable[RouteSummary]) -> list[RouteSummary]:
    """Sort routes from best (recommended) to worst per original PDF (page 2).

    Exact priority order:
    1. Fewest Severe miles
    2. Fewest High miles
    3. Lowest average risk
    4. Shortest travel time
    Final tie-break (only when all 4 criteria are equal): route_id (deterministic).
    """
    return sorted(
        summaries,
        key=lambda r: (
            round(r.severe_miles, 2),
            round(r.high_miles, 2),
            round(r.average_risk, 4),
            round(r.duration_minutes, 2),
            r.route_id,
        ),
    )
