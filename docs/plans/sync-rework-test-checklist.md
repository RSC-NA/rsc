# Sync rework test checklist

Run these checks by hand to confirm the sync rework behaves on Discord. The PRs land on their offline checks, so nothing here blocks a merge. A sync that goes wrong is corrected by a later sync once the fix is in.

Each check names where to run it, what to do, and what you must see. Tick the box when you have seen it. The plan is [sync-rework.md](sync-rework.md).

## Before you start

- Use the test bot on the test server for every check marked **Test server**. Never use the production bot for those.
- Check out the commit you want to test, then restart the test bot. The bot no longer runs on Red, so there is no cog to reload. If the commit changes a command's options or description, run `/dev sync` once after the restart.
- Checks marked **Production** are things to watch after a deploy. They change nothing by themselves.

## After the first deploy, on production

These matter most. They cover PRs 34, 36 and 37.

- [ ] **The nightly run finishes.** After 07:00 UTC, search the bot log for `Sync summary. kind=nightly`. You must see one line. `Syncing discord roles` is logged before it, and one `Sync summary. kind=nonplaying` line follows it for the non-playing pass. Both summary lines come from the logger `rsc.transactions.writer`.
- [ ] **The run size is what the plan expects.** In that line, `visited` is about 1,500 and `changed` is small. A `changed` value in the hundreds on the first night means members were out of step, so read the debug lines for a few of them before the next night.
- [ ] **Failures are named.** If `failed` is above 0, search for `Discord refused the sync of`. Each line names one member. The run must still have finished.
- [ ] **An AGM with a Free Agent row keeps the franchise tag.** Pick one of the AGMs waiting to re-sign. After the nightly run their nickname starts with the franchise prefix, and they hold the franchise role, "Assistant GM", and "Free Agent".
- [ ] **A member who has not declared intent is untouched.** Pick a rostered S27 player with no S28 row. After the nightly run they still hold their franchise role, tier role, and prefix.
- [ ] **A member who declared "not returning" is non-playing.** Pick one of them. After `/admin sync member` on them, they hold no league roles and hold "Former Player".
- [ ] **Copy two lines into the plan.** Paste one `kind=nightly` line and one `kind=players` line into Appendix A of the plan. They are the first real timing of a sync.

Do not run `/admin sync nonplaying` on production after sign-ups close until the GM check has landed. Before that it strips a GM who has no new-season row.

## PR 34, season-aware reads

- [ ] **Test server.** Run `/admin sync member` on a member who has a league player row. The reply is the success card and their roles do not change.
- [ ] **Test server.** Run `/admin sync member` on a member with no row in any season. They lose league roles and get the welcome roles.
- [ ] **Test server.** Run `/admin sync nonplaying dryrun:True`. It finishes and nobody's roles change.
- [ ] **Test server.** Give one member a franchise role that sits above the bot's top role. Run `/admin sync players`. Note whether the run stops at that member. Before PR E it does, and that is expected. The nightly run does not stop.
- [ ] **Any machine.** Run `uv run python scripts/sync_season_probe.py` with `RSC_API_KEY` set. It sends GET requests only. Every lane prints `PASS`, and the line `stripped by nonplaying while sign-ups are open` shows 0.

## PR 36, AGM tag and role gaps

- [ ] **Test server.** Run `/admin sync member` on an AGM whose row is Free Agent. Their tag is the franchise prefix. They hold the franchise role, "Assistant GM", and "Free Agent".
- [ ] **Test server.** Run it again on the same member. The server audit log shows no second change.
- [ ] **Test server.** Run `/admin sync member` on a free agent who is not an AGM. Their tag is `FA |` and they hold no franchise role.
- [ ] **Test server.** Run `/admin sync member` on a rostered AGM. Their tag is their roster franchise's prefix.
- [ ] **Test server.** Give a Draft Eligible member "PermFA in Waiting", then sync them. The role is gone and "Draft Eligible" stays.
- [ ] **Test server.** Run `/admin sync freeagent` with an AGM among the free agents. The AGM keeps the franchise tag and role.
- [ ] **Test server.** Run `/intent declare` as a returning player. Their roles match their new row, and the reply is the success card.
- [ ] **Test server.** Run `/intent declare` and answer not returning, as a member whose only row is in a finished season. They lose league roles, get "Former Player", and see the success card.

## PR 37, run statistics

- [ ] **Test server.** Run `/admin sync players`. The bot log has one line that starts `Sync summary. kind=players`.
- [ ] **Test server.** Run `/admin sync freeagent`, `/admin sync drafteligible`, and `/admin sync member`. Each logs one summary line with its own `kind`.
- [ ] **Test server.** Run `/admin sync players` twice. On the second run `changed=0` and `requests={}`.
- [ ] **Test server.** Run one `/transactions` sign and one cut. Both still apply the roles and the nickname they did before.
- [ ] **Test server, optional.** Set `RSC_LAB_BOT_TOKEN`, `RSC_LAB_GUILD_ID`, and `RSC_LAB_MEMBER_ID`, stop the test bot, and run `uv run python scripts/sync_lab.py fresh-to-de`. It prints the member's starting roles, final roles, and the requests it sent, and exits with 0. The lab has only run against a stand-in for Discord so far.

## PR 40, sign-ups closed

Run these after sign-ups close on 2026-12-30 21:59 ET, or on the test server against a league with no open sign-ups.

- [ ] **Production.** Run `/signup` as a member. The reply says sign-ups are closed. It is not an API error.
- [ ] **Production.** Run the sign-up status and intent status commands. Each reports on the current season. Neither shows an API error.
- [ ] **Production.** Run `/admin stats intents` and `/admin stats signups`. Both report on the current season.
- [ ] **Production.** Before running `/admin intents populate`, confirm the current season is the one you mean. After sign-ups close it falls back to the current season and then adds and removes the "Intent Missing" role.

## PR 41 and PR 42, captain and GM cut

- [ ] **Test server.** Set a team's captain twice in a row. The captain holds the Captain role after both.
- [ ] **Test server.** Change the captain to another player. The old captain loses the role and the new one gains it.
- [ ] **Test server.** Cut a GM who holds "Free Agent" or a tier FA role. The command shows no error. The GM keeps the franchise role and tag and holds no FA role.
- [ ] **Test server.** Cut a player who is not a GM. They get "Free Agent", the tier FA role, and the `FA |` tag, as before.

## PR 44, GM check in the non-playing sync

- [ ] **Test server.** Run `/admin sync nonplaying` with a GM who has no player row. The GM keeps the franchise role, the League role, and the franchise tag.
- [ ] **Test server.** Remove that GM's franchise role and tag by hand, then run the command again. Both come back.
- [ ] **Test server.** Run it with a plain member who has no row. They lose league roles, as before.

## PR 49, one request per changed member

- [ ] **Production.** After the first nightly run with PR 49, read the `Sync summary. kind=nightly` line. `requests` holds only `edit`, and its count is close to `changed`.
- [ ] **Production.** Open the server audit log for one member the run changed. It shows one member update entry, not one per role.
- [ ] **Production.** Check one member who holds a booster role or a role above the bot and was changed by the run. They still hold that role.
- [ ] **Test server.** Run `/admin sync member` on a member who needs several role changes and a new nickname. The audit log shows one entry, and the roles and nickname are right.
- [ ] **Test server.** Run `/admin sync member` on the server owner with a stale nickname. Their roles update, their nickname does not, and the reply is still the success card.
- [ ] **Test server.** Sync a member whose API name is too long for a nickname. Their roles update and staff see the "Nickname Too Long" notice.
- [ ] **Test server, optional.** With the three `RSC_LAB_*` variables set, run `uv run python scripts/sync_lab.py fresh-to-de`. It prints 1 request.

A `failed` count above 0 on a quiet night is expected after PR 49. The owner and members ranked above the bot count as failed while their nickname is out of date, and no request is sent for them.

## PR 52, non-playing sync preview

PR 52 landed on `master` before the stack and was merged into it with PR 34.

- [ ] **Test server.** Run `/admin sync nonplaying dryrun:True`. The reply is the "Non-Playing Sync Preview" card with a member count, and nobody's roles change.
- [ ] **Test server.** Give a member with no player row a franchise prefix, then run the command again. The card's "Losing a Prefix" field names them.
- [ ] **Test server.** Run it with a GM who has no player row and a franchise prefix. The GM is not under "Losing a Prefix".
- [ ] **Test server.** Run it without `dryrun`. The preview shows above the confirm prompt. Cancel changes nobody.

## PR 53, one role table (D)

Each check covers one of the six approved differences. Set the member's starting roles by hand, then run `/admin sync member` on them.

- [ ] **Test server.** A Free Agent who still holds "Draft Eligible" and "PermFA". Both come off. A PermFA who holds "Free Agent" and "Draft Eligible" loses both.
- [ ] **Test server.** A member on Waivers, Waiver Claim or Waiver Release who holds "Free Agent", "PermFA" and "Draft Eligible". All three come off.
- [ ] **Test server.** An Unsigned GM who holds "PermFA in Waiting". It comes off. A non-playing GM who holds "PermFA in Waiting" and "IR" loses both.
- [ ] **Test server.** A rostered player who holds "Subbed Out" while their row's sub status is not 1. "Subbed Out" comes off.
- [ ] **Test server.** A member who is not an AGM, has a non-rostered status, and holds "Assistant GM". The role comes off.
- [ ] **Test server.** A player on IR. Run `/admin sync member` twice. They hold "IR" after both runs, and the second run changes nothing.
- [ ] **Production.** After the first nightly run with D, `changed` in the `Sync summary. kind=nightly` line may be higher than usual for one night while the old leftover roles come off. The next night it drops back.

## Later PRs

The checks for E and F are added to this file when each is built.
