"""Intent and activity-check DM runs (Red: Admin.*DmLastSeason / *DmLastRun / *DmLastExecutor).

Fixes the "claim the run" check-then-act. The command reads the last run to show a
warning (`last`), the admin confirms, and the claim is a compare-and-set on the
`run_no` the admin saw. If another admin claimed in between, the claim loses and the
command tells the second admin who ran it and when; they can run the command again and
will see the warning. A repeat run is still allowed, it just can't be a blind one.
"""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from sqlalchemy import text

from rsc.db._util import aware
from rsc.db.engine import Database


class DmRunKind(StrEnum):
    INTENT = "intent"
    ACTIVITY_CHECK = "activity_check"


@dataclass(frozen=True, slots=True)
class DmRun:
    season: int
    run_at: datetime  # aware
    executor_id: int | None
    run_no: int  # the compare-and-set token; callers treat it as opaque


@dataclass(frozen=True, slots=True)
class Claimed:
    run: DmRun


@dataclass(frozen=True, slots=True)
class Superseded:
    """Another run was claimed after the one the caller saw."""

    current: DmRun


_RETURNING = "RETURNING season, run_at, executor_id, run_no"


class DmRuns:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def last(self, guild_id: int, kind: DmRunKind) -> DmRun | None:
        async with self._db.begin() as tx:
            row = (
                await tx.execute(
                    text("SELECT season, run_at, executor_id, run_no FROM dm_runs WHERE guild_id = :g AND kind = :k"),
                    {"g": guild_id, "k": kind.value},
                )
            ).one_or_none()
        return DmRun(**row._mapping) if row else None

    async def claim(
        self,
        guild_id: int,
        kind: DmRunKind,
        *,
        seen: DmRun | None,
        season: int,
        executor_id: int,
        now: datetime,
    ) -> Claimed | Superseded:
        """Record this run if and only if the last run is still `seen`.

        `seen=None` means the admin saw no previous run, so the insert must not find one.
        Two concurrent claims with the same `seen` serialize on the row; exactly one wins.
        """
        params = {"g": guild_id, "k": kind.value, "s": season, "at": aware(now), "e": executor_id}
        async with self._db.begin() as tx:
            if seen is None:
                row = (
                    await tx.execute(
                        text(
                            "INSERT INTO dm_runs (guild_id, kind, season, run_at, executor_id) "
                            f"VALUES (:g, :k, :s, :at, :e) ON CONFLICT DO NOTHING {_RETURNING}"
                        ),
                        params,
                    )
                ).one_or_none()
            else:
                row = (
                    await tx.execute(
                        text(
                            "UPDATE dm_runs SET season = :s, run_at = :at, executor_id = :e, run_no = run_no + 1 "
                            f"WHERE guild_id = :g AND kind = :k AND run_no = :n {_RETURNING}"
                        ),
                        {**params, "n": seen.run_no},
                    )
                ).one_or_none()
        if row is not None:
            return Claimed(DmRun(**row._mapping))
        current = await self.last(guild_id, kind)
        if current is None:  # the row vanished between statements; treat as a fresh start
            return await self.claim(guild_id, kind, seen=None, season=season, executor_id=executor_id, now=now)
        return Superseded(current)
