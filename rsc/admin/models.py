from dataclasses import dataclass, field
from enum import Enum, auto

import discord
from pydantic import BaseModel, Field

from rsc.enums import MatchFormat, MatchType


@dataclass
class BulkRetireResult:
    """Per-player outcomes of a batch retire. Failures are collected, never raised."""

    retired: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


@dataclass
class DepartedReport:
    """League players who are active in the API but no longer in the discord server.

    `departed` only ever holds IDs Discord positively confirmed as gone via a
    `fetch_member` NotFound. `lookup_failed` is the "could not tell" bucket and is
    never actionable. `aborted` being set means a guardrail tripped and the run is
    not trustworthy -- report it and act on nobody.
    """

    departed: list[int] = field(default_factory=list)
    lookup_failed: list[int] = field(default_factory=list)
    labels: dict[int, str] = field(default_factory=dict)
    total_active: int = 0
    aborted: str | None = None


class NonPlayingChange(Enum):
    """What `/admin sync nonplaying` does to one member."""

    # Non-playing roles. A GM or AGM keeps their franchise role and prefix.
    RESET = auto()
    # Only the Assistant GM role comes off. The API has no AGM record for them.
    REMOVE_AGM_ROLE = auto()


@dataclass
class NonPlayingSyncPlan:
    """Everything `/admin sync nonplaying` would change, worked out before anyone confirms.

    A run strips the franchise prefix from every non-AGM it syncs, so staff see
    `losing_prefix` before confirming.
    """

    total: int = 0
    targets: list[discord.Member] = field(default_factory=list)
    losing_prefix: list[discord.Member] = field(default_factory=list)
    agm_role: discord.Role | None = None
    stale_agms: list[discord.Member] = field(default_factory=list)

    def changes(self) -> list[tuple[discord.Member, NonPlayingChange]]:
        reset = [(m, NonPlayingChange.RESET) for m in self.targets]
        return reset + [(m, NonPlayingChange.REMOVE_AGM_ROLE) for m in self.stale_agms]


class CreateMatchData(BaseModel):
    day: int
    match_type: MatchType = Field(alias="type")
    match_format: MatchFormat = Field(alias="format")
    home_team: str = Field(alias="home")
    away_team: str = Field(alias="away")
