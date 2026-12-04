"""
input_limits.py
=======================================================================
R6 (v1.1 hardening): plausible-value limits for the 22 model inputs.

Evidence (2026-12-05):
  * numeric ranges = the assessment form's own min/max bounds
    (age 18-120, height 50-250, weight 20-300, waist/hip 40-200,
    sitting 0-1440); BMI 10-100 is derived from those.
  * category codes = the codes the deployed pipeline was fitted on
    (OneHotEncoder categories): race_ethnicity NHANES RIDRETH3
    {1,2,3,4,6}; gender {1,2}; alcohol_frequency = NHANES ALQ111
    "ever had a drink" {1 yes, 2 no}; yes/no answers {0,1}.
  * alcohol_drinks_per_day = NHANES ALQ121 frequency code, whole
    numbers 0-10 (the form's 11 options).
  * all 744 historical test rows fall inside these limits.

Empty values (None) stay allowed: the model imputes them, as before.
Values that cannot be read as numbers are left to the existing
handling. Nothing here changes how a valid input is predicted.
=======================================================================
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

ERROR_TYPE = "feature_out_of_range"

# field: (min, max, message)
_RANGES: dict[str, tuple[float, float, str]] = {
    "age": (18, 120, "Age must be between 18 and 120 years."),
    "bmi": (10, 100, "BMI must be between 10 and 100. Please check the height and weight."),
    "weight_kg": (20, 300, "Weight must be between 20 and 300 kg."),
    "height_cm": (50, 250, "Height must be between 50 and 250 cm."),
    "waist_cm": (40, 200, "Waist circumference must be between 40 and 200 cm."),
    "hip_cm": (40, 200, "Hip circumference must be between 40 and 200 cm."),
    "sedentary_minutes": (0, 1440, "Sitting time must be between 0 and 1440 minutes per day."),
}

# field: (allowed codes, message)
_CODES: dict[str, tuple[frozenset[float], str]] = {
    "gender": (frozenset({1, 2}), "Gender must be one of the listed options."),
    "race_ethnicity": (frozenset({1, 2, 3, 4, 6}), "Race/ethnicity must be one of the listed options."),
    "alcohol_frequency": (frozenset({1, 2}), "Alcohol use must be Yes or No."),
    "alcohol_drinks_per_day": (frozenset(range(0, 11)), "How often you drink alcohol must be one of the listed options."),
}

_YES_NO_LABELS = {
    "other_bone_fracture_after_20": "Previous fracture after age 20",
    "long_term_steroid_use": "Long-term steroid use",
    "parent_osteoporosis_history": "Parent osteoporosis history",
    "mother_hip_fracture": "Mother's hip fracture",
    "father_hip_fracture": "Father's hip fracture",
    "smoked_100_cigarettes": "Smoking history",
    "vigorous_work_activity": "Vigorous work activity",
    "moderate_work_activity": "Moderate work activity",
    "walk_or_bicycle": "Walking or cycling",
    "vigorous_recreation": "Vigorous recreational activity",
    "moderate_recreation": "Moderate recreational activity",
}
for _field, _label in _YES_NO_LABELS.items():
    _CODES[_field] = (frozenset({0, 1}), f"{_label} must be Yes or No.")

LIMITED_FEATURES = frozenset(_RANGES) | frozenset(_CODES)


def check_features(values: Mapping[str, Any]) -> list[str]:
    """Return one readable message per out-of-range input (empty list = all fine)."""

    messages: list[str] = []

    for field, raw in values.items():
        if field not in LIMITED_FEATURES or raw is None or isinstance(raw, bool):
            continue

        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue  # unchanged behaviour: the predictor coerces it to missing

        if field in _RANGES:
            low, high, message = _RANGES[field]
            ok = math.isfinite(value) and low <= value <= high
        else:
            allowed, message = _CODES[field]
            ok = math.isfinite(value) and value in allowed

        if not ok and message not in messages:
            messages.append(message)

    return messages


async def _validation_error(request: Request, exc: RequestValidationError):
    """
    Out-of-range answers get one plain sentence as `detail` (the frontend
    shows string details as-is). Every other validation error keeps
    FastAPI's standard response, unchanged.
    """

    errors = exc.errors()

    if errors and all(e.get("type") == ERROR_TYPE for e in errors):
        detail = " ".join(e.get("ctx", {}).get("detail", "") for e in errors).strip()
        return JSONResponse(status_code=422, content={"detail": detail})

    return await request_validation_exception_handler(request, exc)


def install(app: FastAPI) -> None:
    app.add_exception_handler(RequestValidationError, _validation_error)
