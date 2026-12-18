# Trackers

**Package:** [rsc/trackers/](../../rsc/trackers/) · **Mixin(s):** `TrackerMixIn`

Players' Rocket League accounts are recorded in RSC as tracker links (rocketleague.tracker.network profiles). The Numbers Committee pulls MMR from them to place players. This module lets Numbers staff and admins add, link, unlink, delete and merge tracker links, check how current the pulls are, and look up a tracker by ID. Anyone can see a player's accounts with `/accounts`.

## Using it

- **Anyone:** `/accounts <player>` posts a card with the player's tracker accounts grouped by platform, each linked to its profile. Steam accounts are shown by Steam64ID, others by account name. The card also links the RSC tracker links spreadsheet.
- **Numbers staff and admins:**
  1. A player is missing a tracker: `/trackers add player tracker` with the profile link. If the link is already on another tracker, the bot does not add it. It posts a red card naming the tracker ID and the player who has it, with a link to their player page, and says how to move it.
  2. Check what a player has: `/trackers list player`. Every tracker shows its ID, which the other commands take.
  3. A tracker belongs to someone else: `/trackers unlink tracker_id player`, then `/trackers link tracker_id player` for the right person.
  4. A duplicate tracker: move its pulls with `/trackers merge source dest`, or delete it with `/trackers delete tracker_id` if it has no pulls.
  5. Monitoring pulls: `/trackers stats` for counts by status, `/trackers recent` for the latest 25 updates, `/trackers old` for how many have not been updated in N days.

Players add their own trackers during `/signup` (see [members](./members.md)).

## Commands

**`/trackers`**

"Numbers staff" below means a member with the Discord **Manage Server** permission, or a member the RSC API lists with the Admin, Numbers or Numbers Head staff position in this league. Everyone else gets "You do not have permission to run this command." The group is visible to all members.

| Command | Who can run it | What it does |
|---|---|---|
| `/trackers add player tracker` | Numbers staff | Create a tracker link for `player`. Replies with a card showing the new tracker's ID, or, if the link is already on another tracker, a card naming that tracker and its owner. |
| `/trackers list player` | Numbers staff | The player's trackers grouped by status, problems first (Failed, Invalid, Missing, Repull, Stale, New, then Pulled). Each shows its ID, platform, last pull date and pull count. |
| `/trackers link tracker_id player` | Numbers staff | Link an existing tracker to `player`. |
| `/trackers unlink tracker_id player` | Numbers staff | Unlink a tracker from `player`. |
| `/trackers delete tracker_id` | Numbers staff | Delete a tracker. Refused if it has any MMR pulls; unlink it instead. |
| `/trackers recent [status]` | Numbers staff | The 25 most recently updated trackers of active members with the given status (default Pulled). |
| `/trackers stats` | Numbers staff | Count of trackers of active members in each status. |
| `/trackers old [status] [days]` | Numbers staff | How many trackers of active members with `status` (default Pulled) have not been updated in `days` (default 90). |
| `/trackers merge source dest` | Numbers staff | Move all MMR pulls from tracker `source` into tracker `dest`. |
| `/trackers byid tracker_id` | Numbers staff | Player (mentioned, without a ping, beside their name), Discord ID, platform, platform name and ID, link, status and last update for one tracker. When the tracker has an owner, Player Info, Team and Trackers buttons open that player's `/playerinfo` card, team roster and tracker accounts privately. The team is looked up when Team is clicked. |

Tracker statuses are New, Stale, Pulled, Failed, Missing, Repull and Invalid.

**Top-level command**

| Command | Who can run it | What it does |
|---|---|---|
| `/accounts player` | Anyone | Post the player's tracker accounts. The player is named but not pinged. |

## Configuration

None. Permission comes from Discord's Manage Server permission or the player's staff positions in the RSC API.

## Background work

None of its own. The card built by `tracker_accounts_card` is also used by the Trackers button on the `/playerinfo` card in [members](./members.md). The `/trackers byid` buttons are the members module's `PlayerCardButton`, `PlayerTeamButton` and `PlayerTrackersButton`.

## How it works

- [trackers.py](../../rsc/trackers/trackers.py): `TrackerMixIn`, the commands, and the `TrackerLinksApi` wrappers.
- [views.py](../../rsc/trackers/views.py): the Components V2 cards. `tracker_accounts_card()` is shared by `/accounts` and the player card, and shows at most 25 accounts. `tracker_list_card()` is `/trackers list`. It shows at most 20 trackers, fewer if long account names would pass Discord's 4000 characters of text, and counts the rest. `tracker_added_card()` is the `/trackers add` reply. `tracker_conflict_card()` and `send_tracker_conflict()` answer a link that is already taken. `/trackers add`, `/admin members changename` and `/admin members signup` all use it.

**A link that is already taken.** The API refuses to create a tracker whose link is already on another tracker, with the error code `tracker_link_conflict`. `TrackerLinkConflictError` in [rsc/exceptions.py](../../rsc/exceptions.py) parses the conflicting trackers from the error into `TrackerLink`s. The card groups them by owner. An owned tracker has to be unlinked before `/trackers link` will move it, because the API refuses to link a tracker that already has an owner. Two or more trackers with the same link are duplicates to merge or delete. A player signing themselves up with `/signup` never sees who owns a link: the API leaves the owner out on that path.

API calls (`TrackerLinksApi`): `tracker_links_list` (single page via `trackers()`, every page via `paged_trackers()`), `tracker_links_links_stats_list`, `tracker_links_next_list`, `tracker_links_create`, `tracker_links_destroy`, `tracker_links_link_create`, `tracker_links_unlink_create`, `tracker_links_retrieve`, `tracker_links_migrate_pulls_create`. Link and unlink send the running staff member as `executor`.

The permission gate is `elevated_role_required(ADMIN, NUMBERS, NUMBERS_HEAD)` from `rsc/checks.py`. It checks Manage Server first, then asks `elevated_positions()` (cached for 5 minutes in [members](./members.md)). If the API call fails, access is denied.

`/trackers recent` and `/trackers old` count active members only, as `/trackers stats` does, because the pullers only pull active members. They fetch every such tracker with the given status before filtering, so they can be slow on large statuses. `/trackers old` uses the guild's configured timezone for the cutoff date.

## Gotchas

- Almost every `/trackers` reply is public in the channel, including errors. Run them in a staff channel.
- `/trackers merge` takes tracker IDs, not players. Get them from `/trackers list player`.
