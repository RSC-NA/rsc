# Ballchasing

**Package:** [rsc/ballchasing/](../../rsc/ballchasing/) · **Mixin(s):** `BallchasingMixIn`

Match reporting. After a series, a player or GM runs `/reportmatch`, enters each team's wins and attaches the replay files. The bot then:

1. finds the scheduled match in the RSC API;
2. sends the replays and the typed score to the RSC API, which parses the replays, records the games and files them into the match's [ballchasing.com](https://ballchasing.com) group on a worker;
3. posts a result card in the tier's score-reporting channel, pinging both GMs. When the result wins a tier's final, it posts the champions card instead: an animated confetti banner, then every champion by name, pinged.

The `/ballchasing` group holds the server settings for all of this.

## Using it

**Server admins (Administrator)** set it up once:

1. `/ballchasing category` with the category that holds the score-reporting channels. Each tier needs a text channel named `<tier>-score-reporting` (lowercase tier name, for example `elite-score-reporting`) in that category.
2. `/ballchasing log` with the stats committee channel, where the bot warns when replays were not archived.
3. `/ballchasing manager` with the stats committee role. Members with it may use `override` on `/reportmatch`.
4. Run `/ballchasing settings` to review everything.

`/ballchasing key`, `/ballchasing ping` and `/ballchasing toplevelgroup` still work, but `/reportmatch` no longer uses them: the RSC API owns the ballchasing groups now.

**Players and GMs** report matches:

1. Run `/reportmatch home:<team> away:<team>`. Team names autocomplete. Add `day:` if the same two teams meet more than once within a week.
2. The bot looks up the match. It searches a window of 7 days either side of today. If it finds nothing, it says so before the form opens. If the RSC API refuses the lookup, for example because it has no team by that name in the league, the reporter sees the API's message instead of the form. When the lookup is quick, the form shows the tier, match day and series format, for example "Best of 5" or "4-game series".
3. In the form, enter each team's games won and attach the `.replay` files: one per game, up to 10.
4. You get a private "Reporting Match" message. Once the API has taken the replays, it is replaced by your own copy of the result card, with a line such as "3 sent. The website is recording the games." The public card goes to the tier's score-reporting channel at the same time. It shows the score you typed, because the API records the games after the bot has answered.

Rules the bot enforces:

- The RSC API decides who may report: players rostered on either team (not subs covering for it), franchise staff of either franchise (GMs and AGMs), and league reporting staff. When it refuses, the reporter sees the API's reason.
- `override:True` is only for members with Manage Server or the ballchasing manager role, and the API also checks the reporter's staff position before it accepts an override.
- The wins must fit the series. In a best-of-N, the total must be between ceil(N/2) and N. In a fixed N-game series, the total must equal N. At least one game must have been won.
- Every file must end in `.replay`. The API parses the files, so a broken replay is reported on the website's match page, not to the reporter.
- It does not matter which team you put first. Scores are matched to the API's real home and away teams before reporting.

If two people report the same match, the API queues the second submission behind the first and keeps every replay from both. When the replays make a complete series, the API counts the score from them and the typed score is only a fallback, so the recorded result can differ from the card.

**Stats committee:** watch the log channel. A "Replays Not Archived" message means a match was reported while replay processing was switched off on the API: the score was recorded but the replays were dropped.

## Commands

**`/ballchasing`** (group default permission: Administrator, server only. Each subcommand also checks Administrator in code.)

| Command | Who can run it | What it does |
|---|---|---|
| `/ballchasing settings` | Administrator | Show whether a key is set, the manager role, log channel, report category and the top-level group link. |
| `/ballchasing key key` | Administrator | Check the ballchasing API key and save it if ballchasing accepts it. Takes effect immediately. |
| `/ballchasing ping` | Administrator | Test the key. Shows the Steam name, Steam ID and Patreon tier of the key's owner. |
| `/ballchasing manager role` | Administrator | Set the ballchasing management role, for example the Stats Committee. |
| `/ballchasing log channel` | Administrator | Set the channel for "Replays Not Archived" warnings. |
| `/ballchasing category category` | Administrator | Set the category that holds the `<tier>-score-reporting` channels. |
| `/ballchasing toplevelgroup group` | Administrator | Set the top-level ballchasing group ID. |
| `/ballchasing scanmissing [matchday] [matchtype]` | Administrator | Not implemented. It replies with a not-implemented message. |

**Match reporting**

| Command | Who can run it | What it does |
|---|---|---|
| `/reportmatch home away [day] [override]` | Anyone (server only). The RSC API refuses reporters who are not on either team, franchise staff or reporting staff. `override` needs Manage Server or the ballchasing manager role. | Opens the report form, sends the replays and score to the RSC API and posts the result card. |

## Configuration

Stored in PostgreSQL as the `BallchasingSettings` document ([docs.py](../../rsc/db/settings/docs.py)), one per guild. The Red key is the name the settings importer reads from Red's data.

| Field | Red key | Default | Set by |
|---|---|---|---|
| `auth_token` | `AuthToken` | `None` | `/ballchasing key` |
| `top_level_group` | `TopLevelGroup` | `None` | `/ballchasing toplevelgroup` |
| `log_channel` | `LogChannel` | `None` | `/ballchasing log` |
| `manager_role` | `ManagerRole` | `None` | `/ballchasing manager` |
| `report_category` | `ReportCategory` | `None` | `/ballchasing category` |

A change to `auth_token`, from the command or from a script writing the database, rebuilds the guild's ballchasing client. Only `/ballchasing ping` uses that client now; `auth_token` and `top_level_group` no longer affect reporting.

No environment variables.

Constants in [ballchasing.py](../../rsc/ballchasing/ballchasing.py):

| Constant | Value | Meaning |
|---|---|---|
| `EARLY_MATCH_LOOKUP` | 2.0s | How long `/reportmatch` waits for the match lookup before opening the form anyway |
| `REPORT_TIMEOUT` | 120s | Ceiling on reading the attachments and sending them to the RSC API |

The form itself times out after `MODAL_TIMEOUT` (600 seconds, from `rsc/const.py`).

## Background work

- **Startup**: `prepare_ballchasing(guild)` runs from the cog's per-guild setup in [core.py](../../rsc/core.py), only for guilds that have RSC API configuration. It builds a `ballchasing.Api` from the saved key, pings it, and keeps the client in memory. Setup runs again on every `on_ready`, but the client is only rebuilt when the key has changed.
- **Unload**: `close_ballchasing_sessions()` closes every client.
- **Channel posts**, all triggered by `/reportmatch`: the result card in `<tier>-score-reporting`, which pings the two GMs (user mentions allowed, role and `@everyone` mentions blocked), and "Replays Not Archived" warnings in the log channel. A won final posts the champions card there instead, which also pings every champion.
- There are no task loops, listeners, persistent views or DMs. Both cards are Components V2 `LayoutView`s that hold only link buttons ("Match page", "Ballchasing" once the API has a group for the match, and "Bracket" on the champions card), so nothing needs to listen for clicks.

## How it works

### Files

- [ballchasing.py](../../rsc/ballchasing/ballchasing.py): `BallchasingMixIn`. Settings commands, `/reportmatch`, the result cards, channel announcements and the channel, role and category lookups.
- [modals.py](../../rsc/ballchasing/modals.py): `ReportMatchModal` (score inputs and a `FileUpload`) and `score_error()` for series validation.
- [views.py](../../rsc/ballchasing/views.py): `MatchResultCard`, the V2 result card; `ChampionsCard`, the card a won final gets instead; `ResultCard`, the union of the two; and `match_label()`.
- [validation.py](../../rsc/ballchasing/validation.py): `is_replay_file()`, which only checks the `.replay` extension.

### `/reportmatch` flow

1. If `override` is set, check `has_bc_permissions` (Manage Server or the manager role).
2. Look up the match within `EARLY_MATCH_LOOKUP`: `find_match()` from the [matches](./matches.md) module, over today ±7 days, then `get_match_from_list()`, which accepts the two teams in either order. A slow lookup opens the form without match details and the lookup runs again after submit.
3. Open the form and wait for it. Check that there are replays, that the score is above zero, and that every file ends in `.replay`.
4. Check that the match has an id and a tier, run `score_error()`, and normalize home and away.
5. Within `REPORT_TIMEOUT`, read each attachment and call `report_match_replays()` (matches module), which posts the files, the scores, the reporter's Discord id and `override` to `POST /matches/{id}/score_report_replays/`. Any `RscException`, including the API's refusal of a reporter, is shown to the reporter as an API error.
6. The API answers in one of two ways:
   - **201 `ScoreReportAccepted`**: the replays are staged and a worker will parse, record and archive them. The card uses the typed score and links `ballchasing_url` when the API already has a group for the match (`group_status` `ready`). On a match's first report the group is still `pending`, so the card has no ballchasing button.
   - **202 `MatchResults`**: replay processing is switched off on the API. It recorded the typed score and dropped the files. The card uses the recorded score, and `warn_replays_not_archived()` posts to the log channel.
7. `match_result_card()` gathers the tier colour, the winning franchise's logo (else the server icon, else the bundled `rsc_logo.png`), the GM mentions, the website match page link and the ballchasing link. The card is rendered twice: once for the score-reporting channel, and once (with the replay summary) to replace the reporter's message.

The generated client types `matches_score_report_replays_create` as returning only `ScoreReportAccepted`, but it deserializes a 202 into `MatchResults`, so `report_match_replays()` declares both.

### Champions card

When the score clinches a final (`final_win()` in [matches/series.py](../../rsc/matches/series.py): a `FINALS` match, or a postseason match on the finals day, that a team has won), `match_result_card()` returns a `ChampionsCard` instead of a `MatchResultCard`. It holds, in the tier colour:

- the banner from [utils/champions_banner.py](../../rsc/utils/champions_banner.py), an animated WebP in a Media Gallery, with alt text giving the result;
- "Congratulations to the Season N Tier champions";
- every champion on their own line: each player on the winner's match roster whose status `/match` lists (`MATCH_ROSTER_STATUSES`: rostered, renewed, free-agent subs, IR and AGM IR). A player in the server is mentioned and pinged; anyone else is shown by name. A GM is listed only if they're on that roster;
- a small "Runner-up" line with both GMs, the winner's first;
- "Match page", "Ballchasing" and "Bracket" link buttons.

The banner takes about two seconds of CPU to draw, so it doesn't add to the wait. When the submitted score clinches a final, `/reportmatch` starts `champions_banner()` as a task before sending the replays: it fetches the winner's logo (10 s timeout, 8 MiB cap) and renders the banner in a worker thread during the upload. `match_result_card()` uses that banner only for the same score; when replay processing is off and the API recorded another score, it renders one for that. Every early exit cancels the task. If the logo can't be fetched, the banner shows the RSC logo. If the banner can't be drawn, the card goes out without it and the error is logged.

### Services called

- **ballchasing.com** through `python-ballchasing`: only `ping`, for `/ballchasing key` and `/ballchasing ping`.
- **RSC API**: `report_match_replays` and `find_match` (matches), `franchises` and `franchise_logo`, `season_id_for_number`, and `timezone`.
- The **league website** match page URL comes from the guild's API host via `rsc/utils/website.py` (the API URL with `/api/...` removed): `/matches/<id>/?league=..&season=..&source=matches`.

## Gotchas

- `/ballchasing key` pings ballchasing with the new key and refuses it, keeping the old one, if ballchasing rejects it or can't be reached. An accepted key replaces the guild's client straight away.
- At startup, a saved key that ballchasing rejects (revoked or regenerated) is logged as a warning and ballchasing stays off for that guild until `/ballchasing key` sets a working one. The library raises `MissingAPIKey` for any 401, so that name means "rejected", not "missing".
- Setup only builds a client for guilds with RSC API configuration. `/ballchasing key` builds one regardless.
- The per-tier channel must be named exactly `<tier name lowercased>-score-reporting` and must be in the configured category. Otherwise the public card is skipped with only a log warning.
- The score check only looks at the total number of games. In a best of 5, 2–1 passes because 3 games falls within 3 to 5.
- The public card shows the typed score. If the replays make a complete series with a different score, the API records theirs and the card is not corrected. [web-rsc-website#372](https://github.com/RSC-NA/web-rsc-website/issues/372) asks for a way to read the result back.
- `/ballchasing scanmissing` is a stub.
- The permission error for `override` sent before the form opens is not ephemeral, so the channel sees it.
