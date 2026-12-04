"""Validated settings shared by the local dashboard and the budget guard."""

import json
import os
import tempfile
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

Count = Annotated[int, Field(ge=0, le=2**53 - 1, strict=True)]
Amount = Annotated[
    float, Field(ge=0, le=1_000_000_000, allow_inf_nan=False, strict=True)
]
ModelName = Annotated[
    str, Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:/@-]*$")
]


class BudgetSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["warn", "block"]
    rpm: Count
    daily_req: Count
    daily_tokens: Count
    daily_uncached: Count
    daily_cost: Amount
    hard_mult: Amount


class ModelListSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    models: list[ModelName] = Field(max_length=200)


class ModelPriceSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: ModelName
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
    input: Amount
    output: Amount
    cached_input: Amount | None = None


def write_json_atomic(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as stream:
            pending = Path(stream.name)
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
        os.replace(pending, path)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)
