"""PermFA conversion polls (Red: the PermFAPoll group, identifiers (guild, tier_id)).

Red kept one whole-record dict per (guild, tier) and an `asyncio.Lock` per key around every
read-modify-write. Here a poll is a row, its recipients and DM refs are child rows, and the
lock is the poll row's `FOR UPDATE` in a short transaction. The lock now also covers a
second process, and it is not held across Discord I/O because no transaction is.

The pieces that used to be one long locked section are separate calls:

  answer / record_delivery / mark_reminded / close   one short transaction each
  begin_sweep                                        transaction: close the poll, return DM refs
  (caller edits the DMs; Discord I/O, no transaction)
  forget_dm                                          one statement per edited DM
  finish_sweep                                       one statement

Every statement after `begin_sweep` is keyed by `poll_id`. If an admin starts a new poll for
the tier meanwhile, the old poll's rows are gone (ON DELETE CASCADE) and those statements
match nothing. The old "re-read under the lock and compare poll_id" step is the key itself.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from rsc.db._util import aware, require_not_awaitable, require_sync
from rsc.db.engine import Database


class PollResponse(StrEnum):
    YES = "yes"
    NO = "no"


class PollDelivery(StrEnum):
    QUEUED = "queued"
    SENT = "sent"
    FAILED = "failed"
    SKIPPED = "skipped"


class DeliveryOutcome(StrEnum):
    """What happened to one DM. 1:1 with `DMOutcome`; the feature maps it."""

    SENT = "sent"
    FAILED = "failed"
    SKIPPED = "skipped"


def next_delivery(current: PollDelivery, outcome: DeliveryOutcome) -> PollDelivery:
    """Pure. A failed reminder must not hide that the original DM arrived; a skip only
    applies to a DM that was still queued."""
    match outcome:
        case DeliveryOutcome.SENT:
            return PollDelivery.SENT
        case DeliveryOutcome.FAILED:
            return current if current == PollDelivery.SENT else PollDelivery.FAILED
        case DeliveryOutcome.SKIPPED:
            return PollDelivery.SKIPPED if current == PollDelivery.QUEUED else current


@dataclass(frozen=True, slots=True)
class DmRef:
    channel_id: int
    message_id: int


@dataclass(frozen=True, slots=True)
class PollRecipient:
    name: str
    mmr: int | None = None
    delivery: PollDelivery = PollDelivery.QUEUED
    response: PollResponse | None = None
    responded_at: datetime | None = None  # aware
    messages: tuple[DmRef, ...] = ()


@dataclass(frozen=True, slots=True)
class PermFAPoll:
    poll_id: int
    guild_id: int
    tier_id: int
    tier_name: str
    season: int | None
    created_at: datetime
    expires_at: datetime
    created_by: int
    closed_at: datetime | None = None
    closed_by: int | None = None
    last_remind_at: datetime | None = None
    dms_cleaned: bool = False
    recipients: Mapping[int, PollRecipient] = field(default_factory=lambda: MappingProxyType({}))

    def is_open(self, now: datetime) -> bool:
        """The single authority on whether answers are still accepted."""
        return self.closed_at is None and now < self.expires_at

    def closed_time(self) -> datetime:
        return self.closed_at if self.closed_at is not None else self.expires_at

    def with_recipient(self, user_id: int, recipient: PollRecipient) -> "PermFAPoll":
        return replace(self, recipients=MappingProxyType({**self.recipients, user_id: recipient}))


# Each call's outcomes are a closed set the caller matches on.


@dataclass(frozen=True, slots=True)
class Blocked:
    reason: str


@dataclass(frozen=True, slots=True)
class Inactive:
    """The poll was replaced or never existed."""


@dataclass(frozen=True, slots=True)
class NotRecipient:
    poll: PermFAPoll


@dataclass(frozen=True, slots=True)
class Closed:
    poll: PermFAPoll
    recipient: PollRecipient


@dataclass(frozen=True, slots=True)
class Answered:
    poll: PermFAPoll
    recipient: PollRecipient


AnswerResult = Inactive | NotRecipient | Closed | Answered


@dataclass(frozen=True, slots=True)
class Recorded:
    poll: PermFAPoll


@dataclass(frozen=True, slots=True)
class CloseThisDm:
    """The DM went out just as the poll closed: the caller edits it now, nothing is stored."""

    poll: PermFAPoll
    recipient: PollRecipient


DeliveryResult = Inactive | Recorded | CloseThisDm


@dataclass(frozen=True, slots=True)
class SweepPlan:
    poll: PermFAPoll
    refs: Mapping[int, tuple[DmRef, ...]]  # user id -> DMs still to edit


@dataclass(frozen=True, slots=True)
class StillOpen:
    seconds_left: float


SweepStart = SweepPlan | StillOpen | None  # None: nothing to do (no poll, or already cleaned)


class PermFAPolls:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def get(self, guild_id: int, tier_id: int) -> PermFAPoll | None:
        async with self._db.begin() as tx:
            return await _load(tx, "guild_id = :g AND tier_id = :t", {"g": guild_id, "t": tier_id})

    async def in_guild(self, guild_id: int) -> list[PermFAPoll]:
        """Every tier's poll in the guild, newest first."""
        async with self._db.begin() as tx:
            ids = (
                await tx.execute(text("SELECT poll_id FROM permfa_polls WHERE guild_id = :g ORDER BY created_at DESC"), {"g": guild_id})
            ).all()
            polls = [await _load(tx, "poll_id = :p", {"p": r.poll_id}) for r in ids]
        return [p for p in polls if p is not None]

    async def find(self, guild_id: int, tier_name: str) -> PermFAPoll | None:
        """Case-insensitive tier-name lookup from the database alone, without the league API."""
        async with self._db.begin() as tx:
            return await _load(tx, "guild_id = :g AND lower(tier_name) = lower(:name)", {"g": guild_id, "name": tier_name})

    async def start(self, poll: PermFAPoll, blocked: Callable[[PermFAPoll | None], str | None]) -> PermFAPoll | Blocked:
        """Replace the tier's poll with `poll`, unless `blocked(existing)` gives a reason.

        `blocked` is the feature's policy (is the old poll still open or still being swept).
        It runs under the tier's row lock, so two admins confirming at once cannot both pass.
        When no old row exists the unique (guild, tier) key arbitrates the same race, and the
        loser runs once more so `blocked` judges the winner's poll.
        `blocked` must be synchronous: a coroutine function or an awaitable result raises TypeError.
        """
        require_sync(blocked, "permfa start's blocked check")
        try:
            return await self._start(poll, blocked)
        except IntegrityError:
            # The second run sees the winner's row and takes its lock, so it cannot lose
            # the same race. Any other constraint failure repeats, and is raised.
            return await self._start(poll, blocked)

    async def _start(self, poll: PermFAPoll, blocked: Callable[[PermFAPoll | None], str | None]) -> PermFAPoll | Blocked:
        async with self._db.begin() as tx:
            existing = await _load(tx, "guild_id = :g AND tier_id = :t", {"g": poll.guild_id, "t": poll.tier_id}, lock=True)
            reason = blocked(existing)
            require_not_awaitable(reason, "permfa start's blocked check")
            if reason:
                return Blocked(reason)
            if existing:
                await tx.execute(text("DELETE FROM permfa_polls WHERE poll_id = :p"), {"p": existing.poll_id})
            await tx.execute(
                text(
                    "INSERT INTO permfa_polls (poll_id, guild_id, tier_id, tier_name, season, created_at, expires_at, created_by) "
                    "VALUES (:p, :g, :t, :name, :season, :c, :e, :by)"
                ),
                {
                    "p": poll.poll_id,
                    "g": poll.guild_id,
                    "t": poll.tier_id,
                    "name": poll.tier_name,
                    "season": poll.season,
                    "c": aware(poll.created_at),
                    "e": aware(poll.expires_at),
                    "by": poll.created_by,
                },
            )
            if poll.recipients:
                await tx.execute(
                    text("INSERT INTO permfa_recipients (poll_id, user_id, name, mmr) VALUES (:p, :u, :name, :mmr)"),
                    [{"p": poll.poll_id, "u": uid, "name": r.name, "mmr": r.mmr} for uid, r in poll.recipients.items()],
                )
        return poll

    async def answer(self, guild_id: int, poll_id: int, user_id: int, response: PollResponse, now: datetime) -> AnswerResult:
        """Record a DM button press. Re-pressing the same answer keeps its first time, so it
        does not cost the player their first-come position."""
        async with self._db.begin() as tx:
            poll = await _load(tx, "poll_id = :p AND guild_id = :g", {"p": poll_id, "g": guild_id}, lock=True)
            if poll is None:
                return Inactive()
            recipient = poll.recipients.get(user_id)
            if recipient is None:
                return NotRecipient(poll)
            if not poll.is_open(now):
                return Closed(poll, recipient)
            if recipient.response != response:
                await tx.execute(
                    text("UPDATE permfa_recipients SET response = :r, responded_at = :at WHERE poll_id = :p AND user_id = :u"),
                    {"r": response.value, "at": aware(now), "p": poll_id, "u": user_id},
                )
                recipient = replace(recipient, response=response, responded_at=now)
                poll = poll.with_recipient(user_id, recipient)
            return Answered(poll, recipient)

    async def record_delivery(
        self,
        guild_id: int,
        poll_id: int,
        user_id: int,
        outcome: DeliveryOutcome,
        message: DmRef | None,
        now: datetime,
    ) -> DeliveryResult:
        """DMHelper's `on_result`. Updates delivery state and keeps the DM ref while the poll is open."""
        async with self._db.begin() as tx:
            poll = await _load(tx, "poll_id = :p AND guild_id = :g", {"p": poll_id, "g": guild_id}, lock=True)
            recipient = poll.recipients.get(user_id) if poll else None
            if poll is None or recipient is None:
                return Inactive()
            delivery = next_delivery(recipient.delivery, outcome)
            await tx.execute(
                text("UPDATE permfa_recipients SET delivery = :d WHERE poll_id = :p AND user_id = :u"),
                {"d": delivery.value, "p": poll_id, "u": user_id},
            )
            recipient = replace(recipient, delivery=delivery)
            if message and not poll.is_open(now):
                return CloseThisDm(poll.with_recipient(user_id, recipient), recipient)
            if message:
                await tx.execute(
                    text(
                        "INSERT INTO permfa_dm_messages (poll_id, user_id, channel_id, message_id) "
                        "VALUES (:p, :u, :c, :m) ON CONFLICT DO NOTHING"
                    ),
                    {"p": poll_id, "u": user_id, "c": message.channel_id, "m": message.message_id},
                )
            return Recorded(poll.with_recipient(user_id, recipient))

    async def mark_reminded(self, guild_id: int, poll_id: int, now: datetime) -> PermFAPoll | None:
        """Stamp `last_remind_at` if the poll is still open. None if it closed or was replaced."""
        async with self._db.begin() as tx:
            poll = await _load(tx, "poll_id = :p AND guild_id = :g", {"p": poll_id, "g": guild_id}, lock=True)
            if poll is None or not poll.is_open(now):
                return None
            await tx.execute(text("UPDATE permfa_polls SET last_remind_at = :at WHERE poll_id = :p"), {"at": aware(now), "p": poll_id})
        return replace(poll, last_remind_at=now)

    async def close(self, guild_id: int, poll_id: int, closed_by: int, now: datetime) -> PermFAPoll | None:
        """`/admin permfa close`. None if the poll is no longer open."""
        async with self._db.begin() as tx:
            poll = await _load(tx, "poll_id = :p AND guild_id = :g", {"p": poll_id, "g": guild_id}, lock=True)
            if poll is None or not poll.is_open(now):
                return None
            await tx.execute(
                text("UPDATE permfa_polls SET closed_at = :at, closed_by = :by WHERE poll_id = :p"),
                {"at": aware(now), "by": closed_by, "p": poll_id},
            )
        return replace(poll, closed_at=now, closed_by=closed_by)

    async def begin_sweep(self, guild_id: int, tier_id: int, now: datetime) -> SweepStart:
        """Close an expired poll (natural expiry closes at the deadline, not when noticed)
        and return the DM refs to edit. No Discord I/O in here."""
        async with self._db.begin() as tx:
            poll = await _load(tx, "guild_id = :g AND tier_id = :t", {"g": guild_id, "t": tier_id}, lock=True)
            if poll is None or poll.dms_cleaned:
                return None
            if poll.is_open(now):
                return StillOpen((poll.expires_at - now).total_seconds())
            if poll.closed_at is None:
                await tx.execute(text("UPDATE permfa_polls SET closed_at = expires_at WHERE poll_id = :p"), {"p": poll.poll_id})
                poll = replace(poll, closed_at=poll.expires_at)
            refs = {uid: r.messages for uid, r in poll.recipients.items() if r.messages}
            return SweepPlan(poll, MappingProxyType(refs))

    async def forget_dm(self, poll_id: int, user_id: int, ref: DmRef) -> None:
        """One statement after a DM edit. Matches nothing if the poll was replaced meanwhile."""
        async with self._db.begin() as tx:
            await tx.execute(
                text("DELETE FROM permfa_dm_messages WHERE poll_id = :p AND user_id = :u AND message_id = :m"),
                {"p": poll_id, "u": user_id, "m": ref.message_id},
            )

    async def finish_sweep(self, poll_id: int) -> None:
        async with self._db.begin() as tx:
            await tx.execute(text("UPDATE permfa_polls SET dms_cleaned = true WHERE poll_id = :p"), {"p": poll_id})


# Explicit column lists only (tests/test_no_select_star.py). asyncpg caches prepared statements per
# connection, and a star-select fails once after a migration adds a column under a running process.
_POLL_COLS = (
    "poll_id, guild_id, tier_id, tier_name, season, created_at, expires_at, created_by, closed_at, closed_by, last_remind_at, dms_cleaned"
)


async def _load(tx: AsyncConnection, where: str, params: dict[str, object], *, lock: bool = False) -> PermFAPoll | None:
    """One poll with its recipients and DM refs. `lock` takes the poll row `FOR UPDATE`."""
    row = (
        await tx.execute(
            text(f"SELECT {_POLL_COLS} FROM permfa_polls WHERE {where}{' FOR UPDATE' if lock else ''}"),
            params,
        )
    ).one_or_none()
    if row is None:
        return None
    pid = {"p": row.poll_id}
    recipients = (
        await tx.execute(text("SELECT user_id, name, mmr, delivery, response, responded_at FROM permfa_recipients WHERE poll_id = :p"), pid)
    ).all()
    messages = (
        await tx.execute(text("SELECT user_id, channel_id, message_id FROM permfa_dm_messages WHERE poll_id = :p ORDER BY message_id"), pid)
    ).all()
    refs: dict[int, list[DmRef]] = {}
    for m in messages:
        refs.setdefault(m.user_id, []).append(DmRef(m.channel_id, m.message_id))
    return PermFAPoll(
        poll_id=row.poll_id,
        guild_id=row.guild_id,
        tier_id=row.tier_id,
        tier_name=row.tier_name,
        season=row.season,
        created_at=row.created_at,
        expires_at=row.expires_at,
        created_by=row.created_by,
        closed_at=row.closed_at,
        closed_by=row.closed_by,
        last_remind_at=row.last_remind_at,
        dms_cleaned=row.dms_cleaned,
        recipients=MappingProxyType(
            {
                r.user_id: PollRecipient(
                    name=r.name,
                    mmr=r.mmr,
                    delivery=PollDelivery(r.delivery),
                    response=PollResponse(r.response) if r.response else None,
                    responded_at=r.responded_at,
                    messages=tuple(refs.get(r.user_id, ())),
                )
                for r in recipients
            }
        ),
    )
