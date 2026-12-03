from dataclasses import dataclass
from typing import TypedDict

import math
from rsc.const import DEV_LEAGUE_EMOJI, STAR_EMOJI, TROPHY_EMOJI, COOKIE_EMOJI, COMBINE_CUP_EMOJI


# Number of dev league trophies before conversion to cookie
COOKIE_COUNT = 4


class RebrandTeamDict(TypedDict):
    name: str
    tier: str
    tier_id: int


@dataclass
class Accolades:
    trophy: int = 0
    star: int = 0
    devleague: int = 0
    combine_cup: int = 0

    @property
    def total(self) -> int:
        return self.trophy + self.star + self.devleague + self.combine_cup

    def __str__(self) -> str:
        dev_count = self.devleague % 4
        cookie_count = math.floor(self.devleague / 4)

        return (
            f"{TROPHY_EMOJI * self.trophy}"
            f"{STAR_EMOJI * self.star}"
            f"{DEV_LEAGUE_EMOJI * dev_count}"
            f"{COOKIE_EMOJI * cookie_count}"
            f"{COMBINE_CUP_EMOJI * self.combine_cup}"
        )

    def __eq__(self, other: object):
        if isinstance(other, int):
            return self.total == other
        if isinstance(other, Accolades):
            return (
                self.trophy == other.trophy
                and self.star == other.star
                and self.devleague == other.devleague
                and self.combine_cup == other.combine_cup
            )
        return NotImplemented

    def __hash__(self) -> int:
        return hash((self.trophy, self.star, self.devleague, self.combine_cup))

    def __gt__(self, other: object):
        if isinstance(other, int):
            return self.total > other
        if isinstance(other, Accolades):
            return self.total > other.total
        return NotImplemented

    def __lt__(self, other: object):
        if isinstance(other, int):
            return self.total < other
        if isinstance(other, Accolades):
            return self.total < other.total
        return NotImplemented

    def __ge__(self, other: object):
        if isinstance(other, int):
            return self.total >= other
        if isinstance(other, Accolades):
            return self.total >= other.total
        return NotImplemented

    def __le__(self, other: object):
        if isinstance(other, int):
            return self.total <= other
        if isinstance(other, Accolades):
            return self.total <= other.total
        return NotImplemented
