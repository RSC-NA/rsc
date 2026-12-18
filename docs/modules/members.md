# Members

**Package:** [rsc/members/](../../rsc/members/) · **Mixin(s):** `MemberMixIn` · **Details:** [package README](../../rsc/members/README.md)

This module is how players get into the league. It runs the `/signup` and `/permfa` sign-up flows, the intent to play declaration for current players, and the status checks players use to see where they stand for next season. It also shows a player card (`/playerinfo`) and the waiver list.

Behind the commands it is the bot's wrapper for the RSC API's members endpoints: creating members, signing them up, declaring intent, activity checks, name changes, account transfers and staff ("elevated") roles. Other modules, mostly [admin](./admin.md) and [transactions](./transactions.md), call these helpers. The staff permission check used across the bot (`elevated_role_required` in `rsc/checks.py`) reads its answers from this module's elevated role cache.

## Using it

**New players**

1. Run `/signup` while signups are open. If signups are closed the bot says so and stops.
2. Step 1, "Before you start": confirm you can play on match nights (Monday and Wednesday at 10 PM ET for 3v3; Thursday for the 2v2 server) and agree to the behaviour rules. Both buttons must be green before Continue unlocks.
3. Step 2, "About you": choose Draft eligible or Permanent Free Agent, whether you have played in RSC before, your region, main platform, and how you heard about RSC.
4. A form opens for your in-game name (2 to 25 characters) and tracker links, one per line. If RSC already has your name or trackers on file, the form is filled in with them.
5. A review card shows every answer with Edit buttons. Bad tracker links are listed with a Fix button. Press **Submit sign-up**.
6. On success the bot updates your Discord roles and nickname, shows a sign-up banner, and tells you what happens next. Everything in the flow is visible only to you. A member banned from league play is told when they run the command, with the ban's end date, and never sees the form.

Tracker links must be `rocketleague.tracker.network/rocket-league/profile/<platform>/<id>` profile links on Steam, Epic, PlayStation, Xbox or Switch. Steam links need the 17-digit Steam64ID, not a custom name. Repeated links are dropped.

**Returning players**

- Players already in the league declare intent with `/intent declare`: pick "Returning next season" or "Not returning next season" and press Confirm. You have 30 seconds before the prompt times out. Your roles and nickname update before the confirmation appears. A member banned from league play gets a ban notice instead of the prompt.
- `/signup` tells a player who is already Draft Eligible for the signup season that they are already signed up, with no questions or buttons. It routes current players to the intent prompt automatically. It does this if you already have any other league player record for the signup season, or if you played last season and were not dropped or Former. Dropped and Former players go through the full sign-up again, with "played before" already answered.
- Check where you stand with `/signupstatus` (sign-up or intent, depending on your status) or `/intent status`.

**Permanent Free Agents**

- `/permfa` runs the same flow with Permanent Free Agent preselected. If you are already a PermFA, or your PermFA request is still waiting on staff, the bot tells you and stops.
- After you submit, staff process the request. The success message says so.

**Anyone**

- `/playerinfo <player>` shows a private card with the player's status, tier, team, franchise and MMR, plus buttons for the team roster, the franchise's teams, and the player's tracker accounts.
- `/waivers <tier>` posts the players on waivers in a tier and their waiver end dates.
- `/intent search` lists intent to play results filtered by player, franchise, team, returning or missing. GMs can use it to check their roster.

## Commands

**Top-level commands**

| Command | Who can run it | What it does |
|---|---|---|
| `/signup` | Anyone | Sign up for the season currently accepting signups. Routes current and last-season players to intent declaration instead. |
| `/permfa` | Anyone | Sign up as a Permanent Free Agent. |
| `/signupstatus` | Anyone | Your sign-up or intent status for next season (private). |
| `/playerinfo player` | Anyone | Private player card with Team, Franchise and Trackers buttons. |
| `/waivers tier` | Anyone | Public list of players on waivers in `tier`, with end dates. |
| `/staff` | Anyone | Not implemented. Replies with a "not implemented" message. Not registered with Discord, so it cannot be run. See [command sync](../architecture.md#slash-command-sync). |

**`/intent`**

| Command | Who can run it | What it does |
|---|---|---|
| `/intent declare` | Anyone | Declare whether you are returning next season. Syncs your roles and nickname from the row the answer leaves you with. |
| `/intent status` | Anyone | Your intent to play status for next season (private). |
| `/intent search [player] [missing] [returning] [franchise] [team]` | Anyone | Intent results matching the filters, up to 50 shown (private). At least one filter is required. |

## Configuration

This module stores no settings. It needs the guild's API settings and league ID to be configured (see [../configuration.md](../configuration.md)); without a league ID the status commands reply "Not Configured".

## Background work

- **`on_member_join` listener.** When someone joins a guild with API settings configured, the bot looks them up in the RSC API by Discord ID. If no member exists, it creates one. If one exists, it sets their server nickname to their RSC name. Failures are logged and ignored. This runs alongside the [welcome](./welcome.md) module's own join listener.
- **Dynamic buttons on the `/playerinfo` card.** `PlayerInfoButton` (Team and Franchise), `PlayerTrackersButton` (Trackers) `PlayerCardButton` (Player Info, which sends the `/playerinfo` card itself) and `PlayerTeamButton` (a Team button that finds the player's team when clicked) are `DynamicItem`s registered once in `rsc/core.py` with `bot.add_dynamic_items()`. `/trackers byid` in [trackers](./trackers.md) also uses them. The team name, franchise name or Discord ID is stored in the button's `custom_id`, so the buttons keep working after a restart. A click that arrives before the cog has finished setup gets "The bot is still starting up".
- **Elevated role cache.** Staff positions looked up from the API are cached per guild and member for 300 seconds. Granting or deleting a role through this module clears that member's entry. [`/dev refreshcache`](../operations.md#refreshing-the-caches-with-dev-refreshcache) clears every entry of each server it refreshes, which is the way to apply a position changed on the website at once.

The module sends no DMs.

## How it works

- [members.py](../../rsc/members/members.py): `MemberMixIn`. Commands, the join listener, the sign-up and intent flows, the elevated role cache, and all `MembersApi` wrappers.
- [views/signup.py](../../rsc/members/views/signup.py): `SignupFlowView` (the three-step flow on one ephemeral message), the name/tracker form, the fix-trackers form, the review card, `SignupSuccessView`, and `AlreadySignedUpView`.
- [views/intent.py](../../rsc/members/views/intent.py): `IntentToPlayView`, the returning/not returning prompt.
- [views/player_info.py](../../rsc/members/views/player_info.py): `PlayerCard` and its dynamic buttons.
- [tracker_links.py](../../rsc/members/tracker_links.py): parses and validates the tracker links field.

**Sign-up flow.** `/signup` and `/permfa` defer first (`safe_defer`), because their API lookups can take longer than the 3 seconds Discord waits for an answer. Everything they show after that is a followup on the deferred response. `/signup` then calls `next_signup_season` (the [seasons](./seasons.md) module). If the API answers that no season is taking signups (a 404 `no_signup_season`, caught as `SignupsClosedError`), signups are closed. Otherwise it checks for a ban, then for a league player in the signup season, then in season number minus one, to decide between sign-up and intent. `_signup_flow` starts the view and, at the same time, starts `_signup_prefill` as a task. The prefill looks up the RSC member (creating one if missing) and their existing trackers. The form waits at most 1.5 seconds for it, because Discord needs a modal within 3 seconds; after that it opens empty. On submit the bot calls `members_signup_create` or `members_permfa_signup_create`, depending on the kind the player picked in step 2, not on which command they ran. A 409 shows the "already signed up" card, a 405 shows the API's reason, a 403 `member_banned` (`MemberBannedError`) shows the API's ban notice in red, and anything else shows an API error. After a successful sign-up the bot runs `update_league_player_discord` (in `rsc/transactions/roles.py`) to sync roles and nickname. It also adds the Dev League interest role if the new row's status gives it and the player has never been recorded in `devleague_role_users`, and records them in the same step. A status that gives no Dev League role, such as PermFA in waiting, records nothing. A nickname that is too long for Discord does not fail the sign-up; the success card asks the player to open a modmail ticket. The banner image comes from `rsc/utils/images.py`, and a render failure only drops the banner.

**Ban check.** A league ban is checked twice: when the command opens and again at submit. `/signup` (after the season lookup, before the "already signed up" lookup, because a ban turns the member's row into Banned and would route them into the intent flow), `/permfa` (before the PermFA status check) and `/intent declare` (which defers first for this lookup) call `_active_league_ban`, which reads `member_bans` and returns the ban whose state is `active`. A ban shows a red card, titled "RSC Sign-up", "RSC PermFA Sign-up" or "Intent to Play", saying the member is banned until the end date or permanently. The ban note is staff-only and never shown. The check fails open: a 404 (no RSC member yet) means not banned, and any other API error is logged as a warning and the command carries on, since the API refuses a banned member at submit anyway (the `MemberBannedError` handling above).

**Intent flow.** After `members_intent_to_play_create` succeeds, `_intent_to_play_flow` looks the member up with `effective_player` (the [leagues](./leagues.md) module) and applies that row with `update_league_player_discord`. A returning player gets the roles of their new row. A player who answered "not returning" keeps the row of a season that has not ended until its end date, and becomes non-playing otherwise. A GM is synced as the GM of their franchise. The declaration is already recorded when the sync runs, so a nickname that is too long or a failed sync is logged and the reply is still the success card. The Intent to Play DM buttons and `/admin intents set` record the answer without this sync. A banned member who answers "returning" gets the API's ban notice in red and no sync. The sync itself is `sync_member`: it reads the member's effective row, the tiers, the welcome roles and the franchises they are GM or AGM of (`staff_of`), then calls `update_league_player_discord`. It raises on failure. `_best_effort_sync_member` wraps it and logs a failure instead, and `/admin members ban`, `/admin members unban` and the `MBN` event handler reuse that wrapper.

**Status commands** fall back to the current season when signups are closed. `/signupstatus` treats a player whose status is PermFA, Free Agent, Rostered, Unsigned GM, IR, AGM IR or Renewed as a current player and reports their intent instead. A Draft Eligible player is reported as signed up.

**API endpoints used.** `MembersApi`: `members_list`, `members_create`, `members_destroy`, `members_signup_create`, `members_permfa_signup_create`, `members_intent_to_play_create`, `members_activity_check_create`, `members_elevated_roles_list/create/destroy`, `members_name_change_partial_update`, `members_name_changes_list`, `members_stats_retrieve`, `members_transfer_account_create`, `members_ban_create`, `members_unban_create`, `members_bans_list`, `members_make_player_create`, `members_member_league_drop_create`. `ElevatedRolesApi.elevated_roles_list`. It also uses `players()` from [leagues](./leagues.md), `player_intents()` and `next_signup_season()` from [seasons](./seasons.md), and `trackers()` from [trackers](./trackers.md).

**Elevated roles.** `elevated_positions()` returns the set of `StaffPositions` codes a member holds. The API returns display labels such as "Numbers", so they are parsed to codes such as `NUMS` first. GMs and AGMs are not elevated roles; they are franchise staff records on the franchise.

## Gotchas

- `/signup` lets a player pick Permanent Free Agent in step 2, and that submits a PermFA sign-up even though they ran `/signup`.
- The intent prompt times out after 30 seconds. The sign-up flow allows 14 minutes of inactivity.
- `/intent search` has no permission check, so any member can search anyone's intent.
- `/playerinfo` replies privately, but `/waivers` posts publicly.
- `/playerinfo` hides the Team or Franchise button when the name does not fit in Discord's 100-character `custom_id`.
- Starting the sign-up flow creates an RSC member for the player if none exists, even if they then cancel. The prefill task starts as soon as step 1 is shown.
- The 2v2 league is detected by a hard-coded guild ID in `views/signup.py`, which sets the match nights shown.
