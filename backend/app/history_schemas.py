"""Pydantic contracts for /api/history."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

# R7: a real entry (22 inputs + prediction + SHAP) is a few KB.
MAX_RECORD_BYTES = 256 * 1024


class HistoryRecord(BaseModel):
    """One history entry, as the app shows it."""

    model_config = ConfigDict(extra="allow")

    id: str = Field(..., min_length=1, max_length=100)
    savedAt: datetime
    assessmentData: dict[str, Any]
    predictionResult: dict[str, Any]

    @model_validator(mode="after")
    def _bounded_size(self):
        size = len(json.dumps(self.model_dump(mode="json"), ensure_ascii=False).encode("utf-8"))
        if size > MAX_RECORD_BYTES:
            raise ValueError(f"history record is too large (max {MAX_RECORD_BYTES // 1024} KB)")
        return self


class HistoryList(BaseModel):
    records: list[dict[str, Any]]
