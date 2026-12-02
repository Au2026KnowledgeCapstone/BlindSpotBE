"""User-facing, project-scoped application discovery responses."""
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


DiscoveryStatusValue = Literal["queued", "running", "finished", "failed", "cancelled", "interrupted", "stale"]


class DiscoveryProgress(BaseModel):
    actions_completed: int = 0
    states_discovered: int = 0
    queue_remaining: int = 0
    current_step: str | None = None
    steps: list[dict] = Field(default_factory=list)


class DiscoveryUsage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    amount_usd: Decimal = Decimal("0")
    model: str | None = None


class DiscoveryEvidenceOut(BaseModel):
    id: str
    media_type: str
    sha256: str
    step_index: int | None
    url: str


class DiscoveryOut(BaseModel):
    id: str
    project_id: str
    environment_id: str
    revision: int
    status: DiscoveryStatusValue
    progress: DiscoveryProgress
    usage: DiscoveryUsage = Field(default_factory=DiscoveryUsage)
    application_map: dict | None = None
    evidence: list[DiscoveryEvidenceOut] = Field(default_factory=list)
    error: str | None = None
    created_at: datetime
    completed_at: datetime | None = None


class DiscoveryCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_actions: int = Field(default=80, ge=1, le=200)
    max_states: int = Field(default=80, ge=1, le=200)
    max_depth: int = Field(default=8, ge=1, le=16)
    max_duration_seconds: int = Field(default=900, ge=30, le=1800)
    max_cost_usd: Decimal = Field(default=Decimal("0.50"), gt=0, le=Decimal("2.00"), max_digits=5, decimal_places=2)
