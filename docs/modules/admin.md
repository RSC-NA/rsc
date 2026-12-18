# Admin

**Package:** [rsc/admin/](../../rsc/admin/) · **Mixin(s):** `AdminMixIn`, `AdminAGMMixIn`, `AdminAuditMixIn`, `AdminFranchiseMixIn`, `AdminInactivityMixIn`, `AdminIntentsMixIn`, `AdminMatchMixIn`, `AdminMembersMixIn`, `AdminPermFAPollMixIn`, `AdminRetireMixIn`, `AdminStatsMixIn`, `AdminSyncMixIn` · **Details:** [package README](../../rsc/admin/README.md)

The admin module is the `/admin` command tree that league staff use to run the league from Discord. It creates and changes franchises, teams, members and matches in the RSC API, then brings Discord into line with them: roles, nicknames, franchise emoji and transaction channels. It also runs the season-transition chores: Intent to Play and activity check reminders (pings and DMs with answer buttons), PermFA-to-FA conversion polls, and finding and retiring players who have left the server.

Two jobs also run on a timer. A daily role sync re-applies API state to every league player and then resets members who are no longer playing, and a daily audit reports league players who are no longer in the server. Neither job retires anyone. Retiring is always a manual, confirmed command.

## Using it

Every command lives under `/admin` and, by default, needs the **Administrator** permission (see [Commands](#commands)). The usual work, roughly in season order:

1. **Setting up a new server or season.** Run `/admin sync requiredroles` to create the base roles, `/admin sync tiers` for tier roles, tier FA roles and (optionally) tier chat and score-reporting channels, `/admin sync franchiseroles` for franchise roles, and `/admin sync transactionchannels` for each franchise's `<franchise>-transactions` channel. Run that last command again when the franchise list changes. It sorts the category and renames each channel that matches no active franchise to `invalid-<name>`, which you can then move to an archive category by hand. It also opens each active franchise's channel to its GM when the GM cannot see it, whether the channel is new, already there or restored from `invalid-<name>`, then pings the GM with the transfer message. A GM who can already see the channel is not pinged again. The card lists the GMs it let in and any GM who is not in the server. Set the text for `/dates` with `/admin dates`, the AGM welcome text with `/admin agm message`, and the text posted to a new GM after a transfer with `/admin franchise transfermessage`.
2. **Franchises.** `/admin franchise create` makes a franchise with its GM and its transaction channel. `addteam` and `delteam` manage its teams per tier. `rebrand` renames the franchise, its prefix and its teams. `logo` uploads a logo and updates the franchise emoji and role icon. `transfer` hands the franchise to a new GM. `/admin agm add` and `/admin agm remove` manage Assistant GMs.
3. **Intent to Play (end of season, signups open).** Set the missing role, channel and message once (`/admin intents missingrole`, `missingchannel`, `missingmsg`). Then use `/admin intents populate` to tag players who have not declared, `/admin intents ping` to ping that role in the channel, or `/admin intents dm` to DM every missing player with Returning / Not Returning buttons. Use `/admin stats intents` and `/admin stats intentbyfranchise` to track progress, and `/admin intents set` to record a player's intent for them.
4. **Activity check (draft-eligible players).** `/admin inactivecheck start` creates an `#inactivity-check` channel in a category you pick, with "I'm active" / "Withdraw" buttons, and pings the Draft Eligible role. Set a missing role with `/admin inactivecheck role`, then use `populate`, `ping` or `dm` to chase players who have not answered. Use `/admin inactivecheck manual` to record an answer for a player, and `/admin inactivecheck stop` to delete the channel and end the check.
5. **PermFA conversion poll (a tier is short on Free Agents).** `/admin permfa poll` DMs every Permanent Free Agent in a tier, asking whether they want to become a regular Free Agent. The poll stays open for 72 hours. `/admin permfa responses` lists the answers, with Yes answers in first-come order and with MMR. `remind` re-DMs players who have not answered, and `close` ends the poll early. The poll only collects answers. Staff still change player statuses themselves.
6. **Fixing individual players.** `/admin members patch` edits a league player's status, tier, team, MMR, contract length or waiver date. `changename` renames them, `transfer` moves a membership to a new Discord account, `signup` signs someone up, and `/admin sync member` re-applies API roles and nickname to one person.
7. **Players who left the server.** The daily audit posts a report to the league events channel. `/admin retire departed` shows the same list (a dry run by default) and, with `apply: True` plus a confirmation, retires them. `/admin members notinserver` gives a similar report for the current season and prints Discord IDs ready to paste into `/admin bulkretire`.
8. **Banning a member.** `/admin members ban` stops a member signing up in every league, for good or until an end date. All their current and upcoming league player rows become Banned, and any team they are on releases them. The bot posts each release in this league in this server's transactions channel as a plain RELEASED card, the same as a cut, pinging the GM and never mentioning the ban. Releases in other leagues are not posted anywhere. Your result lists every release, whatever the league. A ban made on the website releases the player too, but nothing is posted for it. An unban restores neither their statuses nor their roster spot. `/admin members unban` lifts the ban, after which the member signs up again as usual. `/admin members bans` shows their ban history. Ban notes are staff only, so all three answer privately.
9. **The DM queue.** All bulk DMs go through the bot's single rate-limited queue. `/admin dmstatus` shows its progress and who could not be reached. `/admin dmcancel` drops everything still waiting.

## Commands

`/admin` and all its subgroups are `AdminGroup`s ([admin.py](../../rsc/admin/admin.py)), created with `guild_only=True` and `default_permissions=Administrator`. Discord applies that default only to the top-level `/admin` command, so members without Administrator do not see it. Server admins can change who sees it under Server Settings > Integrations, but `AdminGroup.interaction_check` still refuses anyone without Administrator. "Who can run it" below therefore means **Administrator**. The `override` option on `/admin inactivecheck manual` also checks Manage Server inside the command.

Several commands reply **publicly** in the channel rather than ephemerally: `members namehistory`, `elevatedroles`, `changename`, `transfer`, `patch`, `signup`, `signupstatus`, `intents set`/`setbyid`, `inactivecheck manual`, `matches create`/`playoff`/`bulk`, `sync member`, and the confirmation of `intents ping`.

### /admin (base)

| Command | Who can run it | What it does |
|---|---|---|
| `/admin settings` | Administrator | Shows the intent missing channel, role and message, the `/dates` text, the AGM message and the GM transfer message. |
| `/admin dates` | Administrator | Opens a modal and saves the text that the public `/dates` command shows. |
| `/admin dmstatus` | Administrator | Shows the shared DM queue: running or idle, sent, failed, pending, scheduled, skipped, cancelled, and recently undeliverable members. |
| `/admin dmcancel` | Administrator | Drops every pending and scheduled DM straight away, with no confirmation. A DM already being sent may still go out. |
| `/admin bulkretire` | Administrator | Opens a modal for Discord IDs (one per line; `<@id>` mentions are accepted). Retires each player with admin override, resets roles for those still in the server, and posts a transaction card for each. Reports retired, skipped and failed players. |
| `/admin directmessage member message [send_at]` | Administrator | DMs a member now, or at `send_at` (ISO 8601, read in the guild's timezone) through the DM queue. |

### /admin agm

| Command | Who can run it | What it does |
|---|---|---|
| `/admin agm message` | Administrator | Modal. Saves the message posted in the franchise transaction channel when an AGM is added. |
| `/admin agm add franchise agm` | Administrator | Adds the AGM in the API. If the member is an AGM of another franchise, that record is removed first. Then gives them the Assistant GM, League and franchise roles, sets their prefix, grants access to the franchise transaction channel and posts the AGM message there. Refuses if they are rostered on another franchise or if no AGM message is set. |
| `/admin agm remove franchise agm` | Administrator | Removes the AGM record, re-syncs the member's roles and prefix from the API, and removes their transaction channel access. Refuses if the API says they are an AGM of a different franchise. |

### /admin franchise

| Command | Who can run it | What it does |
|---|---|---|
| `/admin franchise create name prefix gm` | Administrator | After a confirmation, creates the franchise in the API, creates the `Name (GM name)` role (or reuses one that exists), then syncs the GM through the shared member sync, which gives them the franchise role, the General Manager role and the prefix. Then it creates the `<name>-transactions` channel in the category that holds the other transaction channels (or reuses one already named for the franchise), lets the GM in and pings them with the transfer message. If there are no other transaction channels, the card says to run `/admin sync transactionchannels`. `prefix` is 1 to 3 characters. |
| `/admin franchise addteam franchise tier name` | Administrator | Creates a team in the API. |
| `/admin franchise delteam franchise tier team` | Administrator | Deletes the matching team from the API. |
| `/admin franchise logo franchise logo` | Administrator | Uploads a PNG of at most 200 KB to the API. Then replaces the franchise emoji (named after the prefix), resizing to 128x128 if needed, and sets the franchise role icon if the server has role icons. |
| `/admin franchise rebrand franchise [override]` | Administrator | Modal for the new name, prefix and team names (one per line, highest tier first). The number of team names must match the franchise's tiers. After a confirmation, rebrands in the API, then renames the transaction channel (and re-sorts it alphabetically), the franchise role and the emoji, and re-prefixes every member who has the franchise role. `override` sets the API's `admin_override`. |
| `/admin franchise delete franchise` | Administrator | Replies privately that deleting a franchise has not been implemented in the RSC API. The full flow (confirm, delete, sync each released player and the GM through the shared member sync, give the GM Former GM, delete the franchise role) is kept in `_process_franchise_delete` and turns on with `FRANCHISE_DELETE_SUPPORTED`. |
| `/admin franchise transfer franchise gm` | Administrator | After a confirmation, transfers the franchise in the API. Renames the franchise role to the new GM's name, then syncs the new GM through the shared member sync. Gives the old GM Former GM and syncs them too, so they end up with whatever their player row says. Syncs the franchise's former AGMs, because the API drops them on transfer, and removes their channel access. Swaps transaction channel access from the old GM to the new one. A sync that fails does not stop the transfer, and the card lists who to run `/admin sync member` on. Then posts the GM transfer message in the transaction channel, pinging the new GM. If no message is set or the post fails, the transfer still completes and the reply says so. |
| `/admin franchise transfermessage` | Administrator | Modal, filled with the current text. Saves the message posted to the new GM after `/admin franchise transfer`, and to a GM that `/admin sync transactionchannels` lets into their channel, for example that the former AGMs were removed and where to find the transaction formats. |

### /admin members

| Command | Who can run it | What it does |
|---|---|---|
| `/admin members namehistory member` | Administrator | Lists the member's API name changes (old name, new name, date, who made the change). |
| `/admin members elevatedroles member` | Administrator | Shows the member's API staff positions, fetched live rather than from the permission cache. |
| `/admin members changename member name [tracker] [override]` | Administrator | Optionally adds a tracker, renames the member in the API, then re-syncs their roles and nickname. If they are a GM, also renames their franchise role. If the tracker link is already on another tracker, nothing changes and the reply names that tracker and its owner. |
| `/admin members transfer old new` | Administrator | Moves an RSC membership from an old Discord ID (typed as text) to a new member. |
| `/admin members ban player note [expires]` | Administrator | Bans the member from league play in every league, after a confirm. `player` is any Discord user, so someone who already left can be banned. `note` is staff only. `expires` is an end date such as `2027-01-05`, taken at midnight in the league's timezone; blank is permanent. All current and upcoming rows become Banned, and the API releases every row that was on a team. Each release is a `BAN` transaction. A release in this server's league is posted to the transactions channel as a RELEASED card like a cut. A release in another league is not posted anywhere. Every release is listed under Released in the result (league · tier · team · franchise). A release whose card cannot be built or posted adds "Announcement failed for Team: reason" to the result and does not stop the others. Then syncs their roles if they are in the server. Private. |
| `/admin members unban player [note]` | Administrator | Lifts the member's ban so they can sign up again. Their rows stay Banned until they do. Private. |
| `/admin members bans player` | Administrator | The member's ban history, newest five first: state, dates, who banned and lifted them, and the notes. Private. |
| `/admin members patch player [status] [tier] [team] [base_mmr] [current_mmr] [contract_length] [waiver_period]` | Administrator | Updates the league player in the API, then re-syncs their Discord roles and nickname. `status` suggests the statuses as you type and accepts a code (`DE`), the enum name (`DRAFT_ELIGIBLE`) or the display name (`Draft Eligible`). `contract_length` is 0 to 2. `waiver_period` is a date such as `2025-01-25`. |
| `/admin members create member [rsc_name]` | Administrator | Creates an RSC member in the API. If `rsc_name` is given, also sets it as their nickname. |
| `/admin members delete member` | Administrator | Permanently deletes the member from the API. |
| `/admin members list [rsc_name] [discord_username] [discord_id] [limit] [offset]` | Administrator | Searches API members (at least one filter is required). `limit` is 1 to 64. `offset` is 0 to 64. |
| `/admin members signup player_type member [rsc_name] [tracker] [platform] [override]` | Administrator | Signs a player up for the latest season. Region is fixed to East and referrer to Other. Then syncs their roles and nickname, adding the Dev League role if their new status gives it and the bot has never recorded them in `devleague_role_users`. If the tracker link is already on another tracker, the player is not signed up and the reply names that tracker and its owner. |
| `/admin members signupstatus member [season]` | Administrator | Shows whether the member is signed up for the signup season (or the current season if signups are closed). For returning players it shows their intent instead. The `season` option is accepted but not used. |
| `/admin members notinserver [status]` | Administrator | A read-only sweep of current-season league players who are not in the server. Each miss is checked over HTTP, up to 100 checks. Prints details, then the bare IDs ready for `/admin bulkretire`. `status` suggests the statuses as you type. Defaults to every status except Former, Banned and Dropped. |

### /admin intents

| Command | Who can run it | What it does |
|---|---|---|
| `/admin intents set member returning [override]` | Administrator | Records Intent to Play for a member. |
| `/admin intents setbyid member returning [override]` | Administrator | Same, using a Discord ID (integer option). |
| `/admin intents missingrole role` | Administrator | Sets the role used to tag players with a missing intent. |
| `/admin intents missingchannel channel` | Administrator | Sets the channel that `ping` posts in. This channel is also linked in the intent DM. |
| `/admin intents missingmsg` | Administrator | Modal. Sets the text that `ping` posts after the role mention, up to 1975 characters so the ping fits in one message. |
| `/admin intents populate` | Administrator | Adds the missing role to players with no intent for the signup season (or the current season if signups are closed) and removes it from players who have since declared. |
| `/admin intents ping` | Administrator | Posts `@missing-role <message>` in the missing channel. Refuses with an error, and posts nothing, if the saved message is too long for one post. |
| `/admin intents dmtest [message]` | Administrator | Sends you the intent DM, buttons included. |
| `/admin intents dm [member] [message]` | Administrator | With `member`, DMs that one player straight away. Without it, shows a recipient list and confirmation, then queues a DM with Returning / Not Returning buttons to every player still missing an intent. Warns if DMs were already sent this season. Refuses when signups are closed. |

### /admin inactivecheck

| Command | Who can run it | What it does |
|---|---|---|
| `/admin inactivecheck start category` | Administrator | Creates `#inactivity-check` in the category. Only Draft Eligible, GM and AGM can see it, and nobody can post. Posts the activity check message with "I'm active" / "Withdraw" buttons and pings Draft Eligible. |
| `/admin inactivecheck stop` | Administrator | Deletes `#inactivity-check` and ends the check. Buttons in DMs then say the check has ended. |
| `/admin inactivecheck manual player status [override]` | Administrator; `override` re-checks Manage Server | Records Active / NotActive for a player. |
| `/admin inactivecheck role role` | Administrator | Sets the role used to tag players missing the check. |
| `/admin inactivecheck populate` | Administrator | Adds or removes the missing role to match the players who have not completed the check this season. |
| `/admin inactivecheck ping` | Administrator | Runs `populate`, then pings the missing role in `#inactivity-check`. |
| `/admin inactivecheck testmsg` | Administrator | Sends you the activity check DM, buttons included. |
| `/admin inactivecheck dm` | Administrator | After a confirmation, queues an activity check DM with buttons to every player who has not completed the check. Warns if DMs were already sent this season. |

### /admin permfa

| Command | Who can run it | What it does |
|---|---|---|
| `/admin permfa poll tier` | Administrator | After a confirmation, opens a 72-hour poll and queues a Yes/No DM to every PermFA in the tier. Refuses while a poll for that tier is open or still closing. A new poll replaces the tier's previous results. |
| `/admin permfa dmtest member [reminder]` | Administrator | Sends a preview of the poll DM, using the member's own tier. The buttons work but nothing is recorded. |
| `/admin permfa responses tier` | Administrator | Shows the answers: Yes (first come, first served, with MMR and answer time), No, No Response, and Not Delivered. |
| `/admin permfa remind tier` | Administrator | After a confirmation, re-DMs players who have not answered. The original deadline still applies. |
| `/admin permfa close tier` | Administrator | Closes the poll now and removes the buttons from its DMs in the background. |

### /admin matches

| Command | Who can run it | What it does |
|---|---|---|
| `/admin matches create match_type format home_team away_team [day]` | Administrator | Creates a match in the API. Both teams must be in the same tier. `day` is 0 to 20. |
| `/admin matches playoff round format home_team away_team` | Administrator | Creates a postseason match. `round` (Playoff, Wildcard, Quarterfinals, Semifinals, Finals) is stored as the match day. |
| `/admin matches fix home away home_wins away_wins` | Administrator | Corrects a reported match this season: regular season, preseason or a playoff series. Finds the match by its two teams in either order, counting only meetings that have been reported. When more than one reported meeting matches, a dropdown lists them newest first with their recorded score and date, then turns into the confirmation. The confirmation shows the new score with the recorded one struck through, and on Save overwrites the result with `override`, keeping the stored ballchasing group. For a playoff series, the API moves a changed winner into the next series if that series has not been played. The confirmation names the round and opponent the new winner takes over, or warns when the old winner already played it, and the reply shows the next series and its start time, with a Match page link. For a regular season match, the confirmation warns that the API reseeds playoffs after every result, so if the tier's playoffs are already seeded the fix can change the seeds and repoint unplayed playoff matches. Your API account needs the Stats or Admin staff position. |
| `/admin matches bulk` | Administrator | Modal that takes a JSON list such as `[{"day":1,"type":"REG","format":"BO3","home":"Team1","away":"Team2"}]` and creates each match in order. |

Match types are `REG`, `PRE`, `PST`, `FNL` and `ANY`. Formats are `GMS`, `BO3`, `BO5` and `BO7`.

### /admin retire

| Command | Who can run it | What it does |
|---|---|---|
| `/admin retire departed [apply]` | Administrator | Runs the departed-player audit now. Without `apply` it only lists the players. With `apply: True` and a confirmation it retires them through the same path as `bulkretire`, and mirrors the result to the league events channel. |
| `/admin retire audit` | Administrator | Turns the daily departed-player audit on or off. It is on by default. |

### /admin stats

| Command | Who can run it | What it does |
|---|---|---|
| `/admin stats intents` | Administrator | Counts of Returning, Not Returning and Missing intents for the signup season (or the current season if signups are closed). |
| `/admin stats intentbyfranchise` | Administrator | Completed and missing intents per franchise, with the most missing first. |
| `/admin stats current` | Administrator | Count of current-season league players by status. |
| `/admin stats signups` | Administrator | Number of Draft Eligible players for the signup season. |

### /admin sync

| Command | Who can run it | What it does |
|---|---|---|
| `/admin sync requiredroles` | Administrator | Creates any missing base roles: League, General Manager, Assistant GM, Free Agent, Captain, Former Player, Former Admin, Former Staff, Spectator, Subbed Out, IR, Muted, PermFA and PermFA in Waiting. |
| `/admin sync tiers [chatcategory] [scorecategory]` | Administrator | Previews, then after a confirmation creates each missing tier role and `<Tier>FA` role, and recolours a role whose colour differs from the API. If categories are given, creates missing `<tier>-chat` and `<tier>-score-reporting` channels and resets the overwrites of a channel whose overwrites differ from the standard set. It writes only what differs, so a re-run with everything in place shows a blue "Nothing to confirm" card and sends no Discord request. Refused while another sync runs in the server. |
| `/admin sync transactionchannels category [delete_stale]` | Administrator | Shows the plan, then after a confirmation brings the franchise transaction channels in `category` into line with the active franchises. Creates each missing `<franchise>-transactions` channel, gives the transactions role and the GM access to it, and pings the GM. Renames each text channel in the category that ends in `-transactions` and matches no active franchise to `invalid-<name>`. The channel keeps its messages and permissions. Renames a marked channel back when its franchise is active again and has no channel. Then sorts the category, with active franchises first in alphabetical order and marked channels after them. Every other channel keeps its place. The preview lists the channels to delete, create and rename, the GMs to let in, the GMs not in the server and whether the category will be re-sorted, with a count of the channels left alone. A plan with nothing to change shows no Confirm button. Confirm carries out the plan that was shown. If the category's channels were added, removed, renamed or moved after the preview, it shows "Category Changed" and changes nothing. The result card uses the same sections. With `delete_stale`, deletes every text channel in the category that matches no active franchise, marked ones included, and marks none. The Confirm button then turns red and reads "Delete N and sync". Refused while another sync runs in the server. |
| `/admin sync franchiseroles` | Administrator | Previews the roles to create and the roles to rename (`old → new`, with "GM changed", "GM name changed" when the API's GM already holds the role, or "Franchise name changed"), then after a confirmation creates missing `Franchise (GM name)` roles and renames the out-of-date ones. Nothing to change shows no Confirm button. Refused while another sync runs in the server. |
| `/admin sync players [dryrun]` | Administrator | Reads the league first, then shows how many playing members were read, how many in the server will be synced and how many are not in the server, with Confirm, Dry run and Cancel. Confirm re-applies roles and nickname from the API to every league player in the server, as a sync job (see *Sync jobs* below). Each member is synced from their effective row (see *Season-aware reads* below). A member whose row is Dropped, Former or Banned is left to `/admin sync nonplaying`. A franchise's GM is synced as the GM, never as an AGM, whatever AGM record the API has for them. A GM holds General Manager whatever their row says, and a GM off a roster is synced as an Unsigned GM, so a GM whose row is Free Agent keeps their franchise role and prefix. Anyone the franchise list does not name as a GM loses General Manager. The daily role sync does the same. Dry run, or `dryrun:True` with no confirmation, runs the job from the same read, changes nobody, and lists each member it would change. Slow. |
| `/admin sync nonplaying [dryrun]` | Administrator | Resets to non-playing roles every server member who holds a league role or a nickname prefix and has no effective league player row, or one that is Dropped, Former or Banned. It finds them from their Discord roles, so a member the API has no record for is included. League roles are League, Free Agent, PermFA, PermFA in Waiting, Draft Eligible, IR, Captain, Subbed Out, Assistant GM, General Manager, the tier and tier FA roles, and the franchise roles. Former Player, Spectator and the welcome roles do not count, and only these members get the welcome roles. The reset strips the franchise role and nickname prefix from anyone who is not staff. A General Manager without a playing row is always synced as a non-playing GM and keeps, or gets back, the League role, the franchise role and the franchise prefix, and loses Assistant GM even when the API also lists them as an AGM. An Assistant GM the API lists keeps the same. Anyone the franchise list does not name as a GM loses General Manager. A playing member's stale Assistant GM role is left to the player sync. Before confirming it previews how many members it will sync and lists who would lose a prefix. Runs as a sync job (see *Sync jobs* below). `dryrun:True` shows the preview without a confirmation, changes nobody, and lists each member it would change and how. When the league player read holds no playing member, the command replies with an error and changes nobody. Slow. |
| `/admin sync member member` | Administrator | Re-applies API roles and nickname to one member from their effective row, including non-playing GMs and AGMs. A franchise's GM is synced as the GM, never as an AGM, whatever AGM record the API has for them. A Dropped, Former or Banned row is synced as non-playing, so a GM keeps their franchise role and prefix. General Manager follows the franchise list, as in `/admin sync players`. Replies publicly with a summary card. Refused while another sync runs in the server. |
| `/admin sync freeagent [dryrun]` | Administrator | Reads the FAs and PermFAs first and shows the same counts card as `players`. Confirm re-syncs each of them as a sync job (see *Sync jobs* below). An AGM in the list keeps their franchise role and prefix. A GM in the list is synced as an Unsigned GM, with their franchise role and prefix and no FA roles. Dry run, or `dryrun:True` with no confirmation, changes nobody and lists each member it would change. |
| `/admin sync drafteligible [dryrun]` | Administrator | Reads the Draft Eligible players first and shows the same counts card as `players`. Confirm re-syncs each of them as a sync job (see *Sync jobs* below). An AGM in the list keeps their franchise role and prefix. A GM in the list is synced as an Unsigned GM. Dry run, or `dryrun:True` with no confirmation, changes nobody and lists each member it would change. |

### /admin audit

| Command | Who can run it | What it does |
|---|---|---|
| `/admin audit search [action] [before] [after] [user] [limit]` | Administrator | Lists up to `limit` (at most 100) entries of one action type from the server's Discord audit log, privately: when, who, the target and the reason. `action` is required. |

## Configuration

Per-guild settings are stored in PostgreSQL as the `AdminSettings` document ([docs.py](../../rsc/db/settings/docs.py)). The Red key is the name the settings importer reads from Red's data.

| Field | Red key | Default | Set by |
|---|---|---|---|
| `dates` | `Dates` | `None` | `/admin dates` (read by `/dates` in the leagues module and by the LLM agent's league tool) |
| `agm_message` | `AgmMessage` | `None` | `/admin agm message` |
| `gm_transfer_message` | none | `None` | `/admin franchise transfermessage` |
| `intent_channel` | `IntentChannel` | `None` | `/admin intents missingchannel` |
| `intent_missing_role` | `IntentMissingRole` | `None` | `/admin intents missingrole` |
| `intent_missing_msg` | `IntentMissingMsg` | `None` | `/admin intents missingmsg` |
| `activity_check_missing_role` | `ActivityCheckMissingRole` | `None` | `/admin inactivecheck role` |
| `activity_check_msg_id` | `ActivityCheckMsgId` | `None` | Set by `/admin inactivecheck start`, cleared by `stop`. Its presence means "an activity check is running". |
| `retire_audit_enabled` | `RetireAuditEnabled` | `True` | `/admin retire audit` (toggle) |

The last run of `/admin intents dm` and of `/admin inactivecheck dm` is state, one row per (guild, kind) in the `dm_runs` table through `store.dm_runs` ([dm_runs.py](../../rsc/db/state/dm_runs.py)). It replaces the Red keys `IntentDmLastSeason`, `IntentDmLastRun`, `IntentDmLastExecutor` and the three `ActivityCheckDmLast*` keys. A confirm records the season, the time and the admin before any DM is queued, and the confirm prompt reads it for the "already sent this season" warning. The record only succeeds if the last run is still the one the admin was warned about. If another admin confirmed in between, nothing is queued and the reply names who just queued them.

PermFA polls are state in three tables through `store.permfa_polls` ([permfa.py](../../rsc/db/state/permfa.py)). `permfa_polls` holds one poll per (guild, tier) with its tier name, season, start, deadline, who started it, when and by whom it closed, the last reminder and whether its DMs are cleaned up. `permfa_recipients` holds each recipient's name, MMR, delivery state, answer and answer time. `permfa_dm_messages` holds the DM message IDs until the poll is cleaned up. They replace the Red custom group `PermFAPoll`, keyed by (guild ID, tier ID). These rows are written by the `/admin permfa` commands, the DM queue's delivery callback and the DM buttons.

The module also reads settings owned by other modules:

- The league events channel ([events](./events.md)): where the departed-player audit posts.
- The welcome roles ([welcome](./welcome.md)): the default roles given to non-playing members.
- The transactions role and transaction log channel ([transactions](./transactions.md)).
- The ModMail bot ID: linked in DMs.
- The guild timezone: used by `directmessage send_at`.
- The per-guild API configuration and league ID ([../configuration.md](../configuration.md)).

## Background work

- **Daily Discord role sync** (`sync_discord_roles`, [sync.py](../../rsc/admin/sync.py)). A `tasks.loop` at 07:00 UTC. For every member whose effective league player row counts as playing, it re-applies roles, nickname and AGM franchise state with `update_league_player_discord`, and adds the Dev League role to a member whose status gives it (Free Agent, PermFA, a waiver status or Draft Eligible) and whom the bot has never recorded in `devleague_role_users`, recording them so it is added only once. A member whose status gives no Dev League role is not recorded, so they still get it once their status does. It runs as a sync job with no progress message (see *Sync jobs* below). When the change fails for one member, the job logs a warning that names the member and goes on to the next. It ends with a `Sync summary. kind=nightly` log line (see *Sync summary line* below). Then, in the same run and with the same rows, it runs the `/admin sync nonplaying` job with no confirmation and no preview, and logs a `Sync summary. kind=nonplaying` line. That pass reads nothing more from the API, and it finds its members in the server's member cache. While sign-ups are open it resets only members who declared "not returning", members whose row is Dropped, Former or Banned, and members with league roles and no row at all. On the first night after sign-ups close it resets every member with league roles and no new-season row. When the player read holds no playing member, the pass logs a warning and changes nobody. When another sync is running in the guild at 07:00, it logs a warning and skips that night. **It only runs for guild `395806681994493964`, the `NIGHTLY_GUILD_ID` constant.** It restarts itself if it crashes.
- **Daily departed-player audit** (`retire_audit_loop`, [retire.py](../../rsc/admin/retire.py)). A `tasks.loop` at 09:00 UTC. For every guild that has the audit on, the API configured and an events channel set, it posts a report of active league players who are no longer in the server. It only reports and never retires. For every guild, whether or not the audit is on, the same loop then deletes `llm_usage` rows older than 90 days (`prune_llm_usage`). A failure in one guild's audit or pruning is logged and the loop moves on to the next guild. It restarts itself if it crashes.
- **PermFA poll close timers** ([permfa_poll.py](../../rsc/admin/permfa_poll.py)). These are one-off `asyncio` tasks rather than a loop: one per open poll, sleeping until the deadline. At expiry, or after `/admin permfa close`, a sweep edits every poll DM to show the final answer and remove the buttons, pausing 1 second between edits. `setup()` re-arms the timers on each start, and sweeps straight away any poll that expired while the bot was down. `cog_unload` cancels them.
- **Persistent activity check view.** On startup, `setup_persistent_activity_check` re-attaches `InactiveCheckView` to the stored `activity_check_msg_id`, so the channel buttons keep working after a restart. If `#inactivity-check` no longer exists, it clears the stored ID instead. [`/dev refreshcache`](../operations.md#refreshing-the-caches-with-dev-refreshcache) runs it again.
- **Dynamic DM buttons**, registered once at startup with `bot.add_dynamic_items()` in [core.py](../../rsc/core.py):
  - `IntentDMButton` (`intent_dm:<guild>:<season>:<yes|no>`) declares intent from a DM. It checks that signups are still open and that the season matches, and answers "out of date" otherwise.
  - `ActivityCheckDMButton` (`activity_dm:<guild>:<season>:<yes|no>`) submits the activity check. It checks that the check is still running (`activity_check_msg_id`) and the season matches.
  - `PermFAPollButton` (`pfa_poll:<guild>:<tier>:<poll>:<yes|no>`) records a poll answer. Poll ID `0` is the `dmtest` preview, which records nothing.
- **DMs sent:**
  - Bulk intent, activity check and PermFA poll DMs and reminders are queued on the bot's single `DMHelper` (1.5 s base rate). Each carries a send-time precheck, so a player who answers while the batch is draining is skipped. PermFA DMs also report delivery back into the poll record.
  - `/admin directmessage` with `send_at` is also queued.
  - Sent directly, outside the queue: `directmessage` without `send_at`, the single-player `/admin intents dm member:`, and the `dmtest`/`testmsg` previews.
- **Channel posts:** the AGM message in the franchise transaction channel; retirement transaction cards from `bulkretire` and `retire departed` in the transaction log channel; audit reports and `retire departed` results in the events channel; intent pings and activity check pings.

## How it works

**Files**

- [admin.py](../../rsc/admin/admin.py): `AdminMixIn`, the root. It defines the top-level `/admin` group and holds the base commands (`settings`, `dates`, `dmstatus`, `dmcancel`, `bulkretire`, `directmessage`). It also has the shared helpers used across the package:
  - `bulk_retire_players` and `build_bulk_retire_embed`.
  - `_ensure_chunked`, which chunks the guild member cache with a 30 s timeout.
  - `_resolve_members_by_id`, which splits IDs into members, left-the-guild and lookup-failed. It checks the cache first and falls back to `fetch_member`, capped at 25 lookups by default.
  - `_format_truncated_list`, which fits a list into the 1024-character embed field limit.
- [agm.py](../../rsc/admin/agm.py): `/admin agm`.
- [audit.py](../../rsc/admin/audit.py): `/admin audit search`, and an indexable `RSCAuditLogAction` enum for autocomplete.
- [franchise.py](../../rsc/admin/franchise.py): `/admin franchise`, including `rebrand_length_errors` (prefix at most 3 characters, team names at most 16) and `_clear_former_agms`.
- [inactivity.py](../../rsc/admin/inactivity.py): `/admin inactivecheck`, the role populate logic and the persistent-view setup.
- [intents.py](../../rsc/admin/intents.py): `/admin intents`, including the DM flow.
- [match.py](../../rsc/admin/match.py): `/admin matches`.
- [members.py](../../rsc/admin/members.py): `/admin members`.
- [permfa_poll.py](../../rsc/admin/permfa_poll.py): `/admin permfa`, the `PermFAPoll` and `PollRecipient` records, click handling, close timers and the results renderer.
- [retire.py](../../rsc/admin/retire.py): the departed-player audit loop and `/admin retire`.
- [stats.py](../../rsc/admin/stats.py): `/admin stats`.
- [sync.py](../../rsc/admin/sync.py): the daily role sync loop and `/admin sync`. Each player sync command has a `_prepare_*` method that reads the API, builds the job once and asks for a confirmation on the counts card, and `_run_sync` runs it. `_hold` holds the server for every `/admin sync` command except `requiredroles`. Every reply after the prompt is a Components V2 card, sent with no pings.
- [sync_plans.py](../../rsc/admin/sync_plans.py): the plans of the structural syncs, built from one API read and the bot's cache with no Discord request: `TransactionChannelPlan` (with the category's fingerprint), `FranchiseRolePlan` and `TierPlan`. The preview card and the result card are both drawn from the plan by `transaction_channel_card`, `franchise_role_card` and `tier_card`. `PlanCard` caps each list at 20 lines and the card at Discord's 4,000 characters, ending a cut list with "...and N more".
- [transaction_channels.py](../../rsc/admin/transaction_channels.py): `plan_channels`, which `/admin sync transactionchannels` runs before it changes anything. It takes the category's channels and the active franchises' channel names, and returns which channels to create, rename and delete, and the order of the category afterwards. It makes no Discord call. `INVALID_PREFIX` is the mark.
- [sync_job.py](../../rsc/admin/sync_job.py): `SyncJob`, the per-guild hold (`hold_guild`), the progress message (`SyncProgress`), the summary card and the dry run pages.
- [views.py](../../rsc/admin/views.py): `InactiveCheckView` (channel buttons, which call the API with their own `ApiClient`), the three dynamic DM buttons and their `build_*_view` helpers, No confirmation views: every staff confirm in this package (sync, the intent, activity check and PermFA DMs, retire departed, and franchise create, rebrand, delete and transfer) is a `ConfirmLayoutView` from [rsc/views.py](../../rsc/views.py) with the default 30 s timeout. Its first click locks the prompt, and every later edit of that message is a Components V2 card.
- [modals.py](../../rsc/admin/modals.py): the bulk match, bulk retire, AGM message, league dates, intent missing message and franchise rebrand modals. They time out after 600 s.
- [models.py](../../rsc/admin/models.py): `BulkRetireResult`, `DepartedReport`, `NonPlayingSyncPlan` (the members a non-playing sync changes and who loses a prefix), and the `CreateMatchData` pydantic model for bulk matches.

**RSC API calls** go through wrapper methods that other mixins own. The admin code itself only calls those wrappers. The underlying `rscapi` endpoints are:

- Franchises: `franchises_create`, `franchises_rebrand_update`, `franchises_upload_logo_update`, `franchises_transfer_franchise_update`, `franchises_add_agm_update`, `franchises_remove_agm_update`, and the franchise list.
- Teams: `teams_create`, `teams_destroy`.
- Members: `members_create`, `members_destroy`, `members_list`, `members_signup_create`, `members_name_change_partial_update`, `members_name_changes_list`, `members_elevated_roles_list`, `members_transfer_account_create`, `members_intent_to_play_create`, `members_activity_check_create`.
- Trackers: `tracker_links_create`.
- League players: `league_players_list`, `league_players_partial_update`.
- Seasons: `seasons_signup_season_retrieve`, `seasons_player_intents_list`, `seasons_activity_check_list`.
- Matches: `matches_create`.
- Transactions: `transactions_retire_create`.

All role and nickname changes go through `rsc.transactions.roles` (`update_league_player_discord`, `update_nonplaying_discord`). Every sync command calls `sync_league_member` in [sync.py](../../rsc/admin/sync.py), which passes the member's GM and AGM franchise from `franchise_staff` to `update_league_player_discord`.

**Main flows**

- *Bulk DM (intents, activity check, PermFA).* The flow runs in this order:
  1. Get the missing set from the API.
  2. Resolve it to members with `_resolve_members_by_id`.
  3. Show a recipient list on a `ConfirmLayoutView` prompt.
  4. On confirm, record the run (the `dm_runs` row, or the poll) *before* queueing. The record only succeeds if nothing changed since the warning, so a second admin confirming at the same time is told who just queued them and nothing is queued twice.
  5. Enqueue one fresh view per DM, with a precheck.

  The missing activity check set is always `completed=False, missing=True` via `_fetch_missing_activity_checks`. The API keeps `missing=True` on records that are already completed, so filtering on `missing` alone would return the whole roster.
- *Transaction channel sync.* The command reads the franchises once, reads the category, calls `plan_channels`, and works out which GMs cannot see their channel with the same `permissions_for` test `_grant_gm_access` makes. That is the `TransactionChannelPlan` the preview shows. On Confirm it compares the category's channels (ID, name, position) with the ones it planned from, and carries the plan out only if they match. It deletes, then creates and renames, then sends one request that sets the position of every text and forum channel in the category, counted from 0 at the top. It sends that request only when the category does not already show the planned order, so a second run changes nothing. Voice and stage channels are not part of the order. A franchise whose channel sits outside the category counts as found, because `get_franchise_transaction_channel` searches the whole server.
- *Departed-player audit* (`find_departed_players`). It aborts rather than guess when:
  - the gateway is unhealthy;
  - chunking fails;
  - the cache holds less than 90% of `member_count`;
  - more than 5% of active players appear to have left (and at least 10 do).

  A player only counts as departed when `fetch_member` returns NotFound, with up to 250 lookups. Every status except Former, Dropped and Banned counts as active. This sweep catches leavers that the `on_raw_member_remove` listener in [transactions](./transactions.md) missed because the bot was offline.
- *PermFA poll state.* Each change to a poll is one short transaction that locks the poll's row, so clicks, delivery callbacks, reminders, closing and the sweep never overwrite each other, even across processes. `PermFAPoll.is_open()` alone decides whether answers are accepted. Pressing the same answer again keeps the original answer time, so the player keeps their first-come position. The close sweep closes the poll in one transaction, then edits the DMs with no transaction open and forgets each message ID as it goes, so an interrupted sweep resumes where it stopped. A new poll is blocked until the old one's DMs are cleaned up. When two admins start a poll for the same tier at once, one starts it and the other is told it is already open.
- *Season-aware reads.* The daily role sync and `/admin sync players`, `nonplaying` and `member` read league players through `effective_players` and `effective_player` in [leagues](./leagues.md). The API's default listing holds one season, and around a season change a member who has not answered the intent prompt has a row only in the season that just ended. The rule picks one row for each member:
  1. A rostered row (Rostered, Renewed, IR, AGM IR, Unsigned GM) holds until its season's end date.
  2. Otherwise the row in the newest season applies.
  3. Otherwise the older row holds until its season's end date, whatever the member declared for the next season.
  4. After that end date the older row holds only while sign-ups are open, and not after the member declared "not returning".

  A member with no row after these steps is non-playing. So a member with an active older row becomes non-playing only after that row's season has ended, and then only after a declared "not returning" or when sign-ups close.
- *Sync jobs.* The daily role sync and `/admin sync players`, `nonplaying`, `member`, `freeagent` and `drafteligible` each read the API first, then hand a `SyncJob` the list of (member, row) pairs to sync. The daily non-playing pass reuses the daily sync's read. The job works through them one at a time:
  - **One sync per server.** A second sync started while one runs, the daily one included, is refused with a reply that names who started the first and when. `transactionchannels`, `franchiseroles` and `tiers` take the same hold, from the command to its result card. The hold is in memory, so a restart clears it.
  - **A failure stays with its member.** When the API data or Discord refuses one member, the job records why and goes on to the next. A member whose nickname Discord would not let the bot write counts as a failure too, after their roles were written.
  - **Progress is one message in the channel the command ran in**, with a Cancel button. It is edited at most once every 15 seconds. The command's own reply only says the sync started, because a slash command reply cannot be edited after 15 minutes and a run can take longer. Cancel is open to the staff member who started the run and to anyone with Manage Server. The run stops before the next member.
  - **A summary card replaces the progress message at the end.** It shows how many members were checked, changed and failed, the Discord requests, the members not in the server and the time taken, and lists the first 20 failures. The stripe is red when a member failed or the run was cancelled, blue for a dry run, and green otherwise. Mentions on the card never ping. `/admin sync member` posts the card as its reply instead.
  - **League players who are not in the server are listed in a file.** When the API lists playing members whose Discord account is not in the server, a second message follows the card with `not-in-server.txt` attached. It has one line a player, by name, with the Discord ID, the status and the name. A dry run and a live run both post it. The daily sync has no channel, so it only logs them, one WARNING line a player.
  - **A dry run writes nothing.** The writer in [transactions](./transactions.md) records each member update it would send. The card says how many members a live run would change. Each change is written to the log at DEBUG, one line a member, with the roles added and removed and the nickname: `Dry run. Member <id>. Adds ... Removes ... Nickname '<old>' to '<new>'.` To see them, start the bot in debug mode or run `/rsc loglevel DEBUG` first. Nothing more is posted in the channel.
  - **Running a sync twice is safe.** Each member update is worked out from the member's roles at that moment, so a member already in step costs no request. A run that stopped half way is finished by running it again.
- *Sync summary line.* The daily role sync and `/admin sync players`, `nonplaying`, `member`, `freeagent` and `drafteligible` each log one INFO line when they end, also when they end with an error. The daily role sync logs two, `kind=nightly` for its players and then `kind=nonplaying` for its non-playing pass. An example:

  ```
  [RSC 3v3] Sync summary. kind=players visited=369 changed=12 requests={'edit': 13} failed=1 api_s=4.210 discord_s=31.774 elapsed_s=37.102 changed_ids=[139840122317434880, 281962334452023296]
  ```

  `kind` is `nightly`, `nonplaying` for the daily non-playing pass, or the command's name. `visited` counts the server members the run looked at, on a dry run too. `changed` counts the members it sent at least one Discord request for. `requests` counts Discord requests by type. The only type is `edit`, one member update that carries the member's roles and nickname together, so `edit` equals `changed` unless a nickname was refused. A member whose nickname Discord refuses costs a second `edit` that carries the roles alone. `failed` counts the members a request raised for and the members whose nickname the bot could not write. The bot does not send a nickname for a member whose top role is not below its own, so such a member is in `failed` whenever their nickname is out of date, and in `changed` only when their roles changed. The server owner's nickname is never sent either, since no bot may rename the owner, and it is not counted as a failure. `api_s` is the time spent waiting on RSC API reads, `discord_s` the time spent in those Discord requests, and `elapsed_s` the whole run without the wait for the confirm button. `changed_ids` lists the ids of the members in `changed`, lowest first, up to 20 and then `+N more`, so a member the sync rewrites on every run can be spotted in the INFO log. Progress message edits and other replies are in `elapsed_s` only. A command that staff decline at the prompt still logs a line, with `visited=0`. The counting lives in [writer.py](../../rsc/transactions/writer.py) in [transactions](./transactions.md).
- *AGM add and remove* change the API before touching Discord, so a failure leaves Discord untouched and the command can simply be re-run. `add_agm` is idempotent.

## Gotchas

- **`/admin franchise delete` only says it isn't implemented.** The website's franchise endpoint has no DELETE. When it does, set `FRANCHISE_DELETE_SUPPORTED = True` in [franchise.py](../../rsc/admin/franchise.py) and check `delete_franchise` in [franchises.py](../../rsc/franchises/franchises.py) calls the new endpoint.
- **The progress message needs the bot to post in the channel.** Run a sync from a channel where the bot can send messages. Otherwise the command replies that the sync did not start, and nobody is changed.
- **The daily role sync only covers one guild.** `sync_discord_roles` skips every guild except `NIGHTLY_GUILD_ID` in [sync.py](../../rsc/admin/sync.py), which is `395806681994493964`.
- **The daily role sync strips every member without a new-season row on the first night after sign-ups close.** No staff member confirms it, and there is no limit on how many members it resets. `/admin sync nonplaying` does the same when run. General Managers and Assistant GMs are the exception and keep their franchise role and prefix. While sign-ups are open, a member whose only row is in the season that just ended keeps their roles. The sign-up close date comes from the website, so check it before that night. A wrong date is put right by correcting it and running a sync, which restores each member from their older row.
- **`/admin sync transactionchannels delete_stale:True` deletes every text channel in the category that is not named after an active franchise.** The messages of a deleted channel are gone. Point it only at the dedicated transactions category. Without the option nothing is deleted.
- **`/admin sync transactionchannels` marks every text channel in the category that ends in `-transactions` and matches no active franchise.** A shared channel named `trade-transactions` in that category becomes `invalid-trade-transactions`. Keep such a channel in another category, or give it a name with another ending.
- **A marked channel is renamed back only while it is in the category.** After you move `invalid-<name>` to an archive, a returning franchise gets a new, empty channel.
- **Discord limits how often one channel is renamed.** When a rename reaches that limit, the bot waits until Discord allows it, and the card stays on "Syncing Transaction Channels" for that time. A normal run renames each channel once. The limit matters when the same channel is marked, restored and marked again within a few minutes.
- **Franchise roles are found by prefix match.** `franchise_role_from_name` returns the first role whose name starts with the franchise name, case-insensitive. A franchise whose name is a prefix of another role's name can match the wrong role.
- **`#inactivity-check` is found by name anywhere in the guild.** `stop`, `ping`, startup re-attach and the DM jump link all look it up by name, while `start` only checks the chosen category for duplicates.
- **The intent and activity check DM buttons stay on the message forever.** They answer "signups are closed", "check has ended" or "out of date" rather than disappearing. Only PermFA poll DMs have their buttons removed, by the close sweep.
- **`/admin intents dm` refuses once signups close**, while `populate`, `stats intents` and `members signupstatus` fall back to the current season.
- **`/admin intents setbyid` takes the Discord ID as an integer option.** Discord integer options cannot hold full snowflakes. The code comment in `/admin members transfer` gives this as the reason that command takes its ID as a string.
- **`/admin matches bulk` stops at the first failure.** Matches created before the failure stay in the API. The error lists them, so you know where to resume.
- **`/admin matches fix` cannot undo a played next round.** When the old winner already played their next series, the API leaves it alone and the reply warns you to fix that round by hand.
- **A regular season `/admin matches fix` can reshuffle a seeded bracket.** Seeds come from standings, so the API recomputes them after the corrected result and repoints any unplayed playoff match.
- **`/admin dmcancel` drops everything** in the shared queue, including DMs from other features such as lobby notifications. There is no confirmation.
- **The PermFA poll only collects answers.** It changes no player status. Its tier argument is matched by name (capitalised) against the stored polls.
- **`/admin bulkretire` and `/admin retire departed` retire with `admin_override=True`.**
