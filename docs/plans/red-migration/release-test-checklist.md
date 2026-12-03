# Release test checklist

This copy is the record of the release test. The operator ticked it on the dev bot from 2026-12-01 to 2026-12-03, and the orchestrator ran the items a shell could settle on 2026-12-03, marked "Run by Claude". 78 of 199 items were ticked before production moved off Red on 2026-12-03. The open items were left for production or could not be run on the dev box. Notes in parentheses at the end of an item are the operator's.

Everything to test on the final build before the bot is cut over from Red. This is a running list. Items are added as the migration finds things worth checking, and nothing is ticked until it has passed on the final build, even if it was seen working earlier.

Run sections 1 to 11 and section 14 on the dev bot or a staging bot. Section 11 also needs a machine with systemd and `sudo`. Sections 12 and 13 need the production host. Where an item was already seen working during development, the note says when and on what.

How to read an item. The first line says what is being checked. `Do` gives the steps, `Expect` says what a pass looks like, and `Needs` is there only when the dev bot and a bot owner's account are not enough. Write a note in brackets after an item you leave unticked, so the reason is on record.

The commands assume the dev setup. Change them to fit another one.

- The dev bot runs from a clone of the release branch, started in a terminal from the clone's folder with `uv run python -m rsc --debug`. Stop it with Ctrl+C.
- Its log folder is `logs/` in the clone. `rsc.log` is the main log.
- Its database is a Docker Compose project of its own. Where a command below says `docker compose`, add `-p <project>` when the project is not the default `rsc-bot`.
- Only one process may use a bot token. Stop the running bot before any step that starts another.
- An item that needs a second account needs a real one. Discord's "View Server As Role" is a preview in your own client. A command you run there still runs as you, with your real permissions, so a permission check passes for a server owner or an administrator whatever role is being viewed.

## 1. Automated gates, on a clean checkout of the release commit

Run each command from the root of a fresh clone of the release commit. A command passes when it exits 0 and prints what the item names.

- [x] `uv sync --locked --all-groups` succeeds.
- [x] `uv run ruff check .` and `uv run ruff format --check .` pass.
- [x] `uvx pre-commit run --all-files` passes. Its `ty` hook is the type check gate, at the version `.pre-commit-config.yaml` pins. `uv run ty check` runs whatever `ty` is on `PATH`.
- [x] `uv run pytest -n auto` passes. Record the test count. (4021 items passed, 0 failures)
- [x] `uv run python -m rsc --check` prints "Preflight passed".
- [x] `uv run python scripts/red_remaining.py --gate` exits 0.
- [x] `uvx pre-commit run --all-files` passes, `uv-audit` included.
- [x] CI is green on the pull request.
  - Do: `gh pr checks <number>`, or open the pull request's Checks tab.
  - Expect: `image`, `lint`, `runtime`, `test` and `typing` all pass.

## 2. Startup and shutdown

- [x] With no `.env` and an empty environment, the bot prints one line naming `DISCORD_TOKEN`, `DATABASE_URL` and `OWNER_IDS`, and exits with code 2.
  - Do: stop the bot. Run `\mv -f .env .env.off`, then `env -u DISCORD_TOKEN -u DATABASE_URL -u OWNER_IDS uv run python -m rsc; echo "exit $?"`, then `\mv -f .env.off .env`.
  - Expect: one line that starts "Cannot start the bot." and says the three variables are not set, then `exit 2`. No traceback. Check afterwards that `.env` is back and that no `.env.off` or other copy is left, because an untracked file in the checkout makes `/dev update` refuse.
- [x] With a wrong token, the bot prints one line saying Discord rejected the token, and exits with code 2. No traceback.
  - Do: stop the bot. Run `DISCORD_TOKEN=wrong uv run python -m rsc; echo "exit $?"`. The variable in the environment wins over `.env`.
  - Expect: "Cannot start the bot. Discord rejected DISCORD_TOKEN." and the rest of that line, then `exit 2`. No traceback.
- [ ] With a privileged intent switched off in the developer portal, the bot prints one line naming the three intents, and exits with code 2. Seen as a traceback on 2026-11-10, before the fix. (My comment: This is too much work to test)
  - Do: stop the bot. In the Discord developer portal, open the application, then Bot, then Privileged Gateway Intents, and switch one intent off. Run `uv run python -m rsc; echo "exit $?"`. Switch the intent back on afterwards.
  - Expect: "Cannot start the bot. Discord refused the privileged intents. Turn on the Presence, Server Members and Message Content intents" and the rest of that line, then `exit 2`. No traceback.
  - Needs: the developer portal for the bot's application. Do this on the dev or staging application, never on production's.
  - Reply to your note: Fine to skip. An automated test covers this line with discord.py's real error (`tests/test_entrypoint.py`, `TestFailedStart`). Do it once on the dev application only if you want to see it.
- [x] A normal start connects and logs "Finished preparing caches." within a few seconds. Seen on the dev bot on 2026-11-10.
  - Do: `uv run python -m rsc`.
  - Expect: `rsc.core: Finished preparing caches.` a few seconds after `logging in using static token`. The line appears twice, once when the cog loads and once when Discord reports ready.
- [x] A start with `--sync` connects just as fast, and the sync result is logged when Discord answers. Before the fix, a second `--sync` inside a minute held the bot offline for up to 60 seconds.
  - Do: `uv run python -m rsc --sync`. Stop it and run the same command again inside a minute.
  - Expect: both starts reach "Finished preparing caches." as fast as a normal start, and commands answer at once. `rsc.bot: Synced <n> commands with Discord.` follows when Discord answers, which on the second start can be up to a minute later.
- [x] `--debug` turns on DEBUG logging whatever `LOG_LEVEL` says.
  - Do: `LOG_LEVEL=WARNING uv run python -m rsc --debug`.
  - Expect: DEBUG lines from the start, such as `rsc.core: In cog_load()`.
- [x] No PyNaCl or davey warning is printed at start.
  - Do: read the first lines of any start.
  - Expect: no line that says "PyNaCl is not installed" or "davey is not installed".
- [x] Ctrl+C closes the bot cleanly. The log shows the task loops cancelled and the process exits by itself.
  - Do: press Ctrl+C once in the bot's terminal.
  - Expect: "Stop signal received. Closing the bot.", then `rsc.core: Cancelling task loops due to cog_unload()`, then the shell prompt. No `ERROR` line and no traceback.
- [x] `systemctl stop` (SIGTERM) closes the bot the same way. (Not a valid test in dev environment)
  - Do: `sudo systemctl stop rsc-bot.service`, then `journalctl -u rsc-bot.service -n 20`. On a machine with no systemd, send the same signal from a second terminal with `pkill -TERM -f 'python -m rsc'`.
  - Expect: the same lines as for Ctrl+C, and the process ends by itself. Under systemd the unit ends as `inactive`, not `failed`.
  - Needs: systemd for the real check. The `pkill` line stands in for it on the dev box.
  - Reply to your note: Right, the dev box has no systemd. The `pkill -TERM` line above sends the same signal and is a fair stand-in. The real check is in section 11, under the systemd unit.
- [x] A second copy started while the first is running logs that it cannot bind the web port. Stop it at once, because two copies on one token answer every command twice.
  - Do: with the bot running, start a second one from another terminal with `uv run python -m rsc`. Stop the second copy with Ctrl+C as soon as you have read its log.
  - Expect: the second copy logs `rsc.core: Unable to bind web app to localhost:8008` with "address already in use". The line appears twice, once when the cog loads and once when Discord reports ready. Nothing else happens. The second copy keeps running and answers commands, without webhooks or `/healthz`, which is why it has to be stopped by hand.
- [x] F5 in VS Code starts the bot with the "RSC bot" launch entry.
  - Do: open the clone's folder in VS Code. `.vscode/` is git-ignored, so create `.vscode/launch.json` first with the content in [docs/development.md](../../development.md) when the clone has none. Open Run and Debug (Ctrl+Shift+D), pick "RSC bot" in the list at the top and press F5.
  - Expect: the list shows "RSC bot" and "RSC bot: sync commands, then run". F5 starts the bot at DEBUG in the integrated terminal. A list that shows "Python: RedBot" means VS Code has the old Red checkout open.
  - Needs: VS Code with the Python Debugger extension.

## 3. Logging

- [x] In a terminal, the console shows the rich layout (aligned time, coloured level, boxed tracebacks).
  - Do: `uv run python -m rsc --debug` in a terminal.
  - Expect: the time, a coloured level and the message in columns.
- [x] Piped or under systemd, the console lines are plain text.
  - Do: stop the bot, then `uv run python -m rsc --debug | cat`. The pipe makes stdout something other than a terminal, as it is under systemd.
  - Expect: every line has the shape `[2026-12-03 12:46:03] [INFO] rsc.core: Preparing API connector and local caches`, with no colour and no columns.
- [x] `logs/rsc.log` exists and is readable only by the bot's user (mode 0600).
  - Do: `stat -c '%a %U %n' logs/rsc.log`.
  - Expect: `600`, the bot's user and the file name.
- [x] Started without `--debug` and without `LOG_LEVEL=DEBUG`, the bot creates no `logs/llm-debug.log`. Delete any part an earlier start left before checking.
  - Do: stop the bot. Run `\rm -f logs/llm-debug.log*`. Check that `.env` does not set `LOG_LEVEL=DEBUG`. Start with `uv run python -m rsc`, run `/ask question:<anything>`, then `ls logs/`.
  - Expect: `ls` shows `rsc.log` and its older parts, and no `llm-debug.log`.
- [x] Still without debug mode, `/rsc loglevel DEBUG` turns on DEBUG lines for the rest of the bot and writes no LLM payload anywhere.
  - Do: on the bot from the item above, run `/rsc loglevel level:DEBUG`, then `/roster` for a team, then `/ask question:<a sentence with one unusual word>`. Then run `grep -c '<the unusual word>' logs/rsc.log` and `ls logs/`.
  - Expect: `/roster` writes a DEBUG line from `rsc.teams` ("Total Rostered Players") to `rsc.log`, which shows the level changed. The question adds only two INFO lines, from `httpx` and `rsc.llm.usage`, and no DEBUG line from `rsc.llm` or `openai`. The `grep` prints `0`, the word is not in the terminal, and there is still no `llm-debug.log`. An LLM question that leaves no DEBUG line here is the pass, not a failure.
- [x] Started with `--debug`, a question to the LLM writes the full payload to `llm-debug.log` (mode 0600), and no payload appears in the console or in `rsc.log`.
  - Do: stop the bot and start it with `uv run python -m rsc --debug`. Run `/ask question:<a sentence with another unusual word>`. Then run `grep -c '<the word>' logs/llm-debug.log logs/rsc.log` and `stat -c '%a' logs/llm-debug.log`.
  - Expect: a count above 0 for `llm-debug.log` and `0` for `rsc.log`. The mode is `600`. The word is not in the terminal.
- [x] Started with `LOG_LEVEL=DEBUG` and no flag, the same happens.
  - Do: stop the bot and start it with `LOG_LEVEL=DEBUG uv run python -m rsc`. Repeat the question and the two commands from the item above with a new word.
  - Expect: the same result as with `--debug`.
- [x] In debug mode, `/rsc loglevel INFO` does not stop the payloads. Only a restart without debug mode does.
  - Do: on a bot started in debug mode, run `/rsc loglevel level:INFO`, then `/ask` with a new unusual word, then `grep -c '<the word>' logs/llm-debug.log`.
  - Expect: a count above 0. After a restart with plain `uv run python -m rsc`, a further question adds nothing to `llm-debug.log`.
- [x] `/rsc loglevel` changes the level at runtime and writes one line for each change.
  - Do: on a bot started without debug mode, run `/rsc loglevel level:DEBUG`, then `/rsc loglevel level:WARNING`, then `/rsc loglevel level:INFO`. Then `grep 'Log level changed' logs/rsc.log | tail -3`.
  - Expect: each command replies "Logging level is now" with the level, visible only to you. The log has three lines, `Log level changed from INFO to DEBUG by user <id>.`, then `from DEBUG to WARNING`, then `from WARNING to INFO`. The line is there whichever way the level moves.
- [x] `/logs tail` shows the end of `rsc.log`.
  - Do: run `/logs tail`.
  - Expect: a reply only you can see, with the newest lines of `rsc.log`.
- [x] `/logs traceback` shows the last error after a command is made to fail.
  - Do: stop the database with `docker compose stop db`. Run a command that saves a setting, such as `/rsc timezone timezone:America/New_York`. Start the database again with `docker compose start db`. Then run `/logs traceback`.
  - Expect: the settings command fails and changes nothing, because every settings write opens a database transaction first. `/logs traceback` shows `Exception in command 'rsc timezone'` with a connection error. The next settings command works with no restart of the bot.
- [ ] With `SENTRY_DSN` set, a failed command arrives in Sentry as an event. (Note: will test this in prod)
  - Do: set `SENTRY_DSN` in `.env` and restart the bot. Make a command fail as in the item above.
  - Expect: within a minute the Sentry project shows a new event for that exception, from this process.
  - Needs: a Sentry project and its DSN.
  - Reply to your note: Fine. Section 13 has the same check on production.
- [x] `rsc.log` rolls over at 5 MB and keeps its backups. (will test this in prod)
  - Do: on the host, after a few days, run `ls -l logs/`. To force it on a test bot, pad the file while the bot runs with `head -c 5300000 /dev/zero | tr '\0' 'x' >> logs/rsc.log && echo >> logs/rsc.log`, then run any command so the bot logs a line, then `ls -l logs/`.
  - Expect: `rsc.log` is under 5 MB and `rsc.log.1` holds the older lines. Both have mode `-rw-------`. At most 10 older parts are kept, `rsc.log.1` to `rsc.log.10`. Delete the padded `rsc.log.1` on a test bot afterwards.
  - Reply to your note: Fine. The forced version above takes about a minute on the dev bot, if you want it ticked before production.
  - Run by Claude, 2026-12-03, on f0b2735: The bot's own logging setup, pointed at a scratch folder, was padded past 5 MB 13 times. It left `rsc.log` and `rsc.log.1` to `rsc.log.10`, all mode 600, and no eleventh part. This was a scratch process, not the bot, so your production check still stands.
- [x] In debug mode, an LLM question adds no `httpcore` line to `rsc.log`. Before 2026-12-03 each request added about 14, one of them with every response header.
  - Do: on a bot started in debug mode, run `grep -c httpcore logs/rsc.log`, then `/ask question:<anything>`, then the same `grep` again.
  - Expect: the count is the same before and after. The question's `httpx: HTTP Request: POST` line at INFO is still written.
  - Run by Claude, 2026-12-03, on f0b2735: The bot's own logging setup at DEBUG, in a scratch process, with a real `httpx` request to the dev bot's `/healthz`. `rsc.log` got 0 `httpcore` lines and the `httpx: HTTP Request` line. Not an `/ask` on the bot, because the dev bot runs 79eb211, from before this fix. The `grep` in Do takes a minute once the dev bot is updated.

## 4. Command list and `/dev sync`

- [x] Discord lists 62 commands for the bot. Seen on the dev bot on 2026-11-10.
  - Do: run `/dev sync`.
  - Expect: the card says "Discord now lists 62 commands for the bot."
- [ ] `clearallavailability`, `clearavailability`, `devtest`, `leagueinfo`, `mod` and `staff` are not in Discord, and `intenttoplay` is gone.
  - Do: in a channel, type `/` and then each of the seven names in turn. Restart the Discord client first (Ctrl+R) so its command list is fresh.
  - Expect: none of the seven is offered for this bot.
- [x] `/dev sync` replies with the "Commands synced" card. The operator approved the card on 2026-11-10.
  - Do: run `/dev sync` when no sync has run in the last minute.
  - Expect: a green card titled "Commands synced" with the number of commands and the names added and removed, or "No commands were added or removed."
- [x] `/dev sync` inside a minute of another sync shows the "Waiting for Discord" card with a countdown, and the same message then becomes the result.
  - Do: run `/dev sync` twice, the second time within a minute of the first.
  - Expect: the second reply is a blurple card titled "Waiting for Discord" with a relative time. When the time is up, that same message turns into the "Commands synced" card. Discord takes one such update a minute, so the wait is not an error.
- [x] A second `/dev sync` while one is waiting replies "Already syncing".
  - Do: while the "Waiting for Discord" card from the item above is showing, run `/dev sync` again.
  - Expect: a red card titled "Already syncing". The first message still becomes the result.
- [x] `/dev` is not visible to a member without Administrator.
  - Do: with an account that does not have Administrator in the server, type `/dev`.
  - Expect: Discord does not offer the command.
  - Needs: a second account without Administrator.
- [ ] An administrator who is not a bot owner can see `/dev` but is refused when they run it. (Test in prod when it's easier)
  - Do: with an account that has Administrator and is not in `OWNER_IDS`, run `/dev sync`.
  - Expect: the reply "You are not permitted to use this command.", and no sync runs.
  - Needs: a second account with Administrator that is not a bot owner.
  - Reply to your note: Fine. It needs an administrator who is not a bot owner, which production has.

## 5. Behaviour Red used to provide

Red gave every command an error reply, a permission check and safe mentions. The new bot does these itself. These checks show it does them the same way.

Before you start:

- A second Discord account with no roles and no permissions is needed for the member half of item 1 and for item 2. If you have none, do the owner half of item 1, and leave item 2 with a note for production, where any member can run the command for you. Items 4 and 5 need only your own account.
- The bot's role in the test server needs Manage Roles and "Mention @everyone, @here and All Roles". Without the mention permission Discord never pings @everyone from the bot, and item 4 proves nothing.
- Run the bot in the clone with `uv run python -m rsc --debug`. SQL and `docker compose` commands run from the clone.

- [x] A command that raises an error replies "Error in command '<name>'." to a member, and adds "Check your console or logs for details." for an owner. In plain words, when a command crashes, the user is told so and the full error goes to `rsc.log`. Only a bot owner is pointed at the logs.
  - Do: 1. In the clone, stop the database with `docker compose -p rsc-migrate-off-red stop db`. 2. On your account, run `/rsc timezone timezone:America/New_York`. 3. On the second account, run `/devleague optin`. 4. Start the database with `docker compose -p rsc-migrate-off-red start db`. 5. Run `grep "Exception in command" logs/rsc.log | tail -2`. 6. On the second account, run `/devleague optout` and remove the Dev League Interest role from it if it has the role.
  - Expect: Step 2 replies `Error in command 'rsc timezone'. Check your console or logs for details.` in code font, visible only to you. Step 3 replies `Error in command 'devleague optin'.` with no second sentence, visible only to the second account. Step 5 shows `Exception in command 'rsc timezone'` and `Exception in command 'devleague optin'`. The next command after step 4 works with no restart.
  - Needs: The second account.
- [ ] A member without the needed permission gets "You are not permitted to use this command." In plain words, a command that every member can see but only staff may use refuses a member with this sentence.
  - Do: On the second account, run `/numbers settings`.
  - Expect: The reply is "You are not permitted to use this command.", visible only to the second account. Nothing else happens.
  - Needs: The second account.
- [ ] A command the bot lacks a permission for replies that the bot requires that permission. In plain words, when the bot's own role is missing a permission a command needs, the command says which one instead of failing.
  - Do: 1. In **Server Settings > Roles**, open the bot's role and turn off **Manage Roles**. If the role has **Administrator**, turn that off too, because it grants every permission. 2. Run `/addrole role:<any role below the bot's role> member:<yourself>`. 3. Turn the permissions from step 1 back on.
  - Expect: Step 2 replies `I require the "Manage Roles" permission to execute that command.`, visible only to you. You do not get the role.
- [x] A staff-written message that contains `@everyone` is sent without pinging everyone. In plain words, the bot posts the text as staff wrote it, and Discord notifies nobody for the `@everyone` in it. One account is enough for this.
  - Do: 1. In **Server Settings > Roles**, create a role named `Ping test` and turn on **Allow anyone to @mention this role**. Do not give it to yourself yet. 2. Run `/admin settings` and note **Intent Missing Channel**, **Intent Missing Role** and **Intent Missing Message**, so you can put them back. 3. Run `/admin intents missingrole role:@Ping test`. 4. Run `/admin intents missingchannel channel:<a test channel>`. 5. Run `/admin intents missingmsg` and type `Release test @everyone` in the form. 6. Run `/admin intents ping`.
  - Expect: Step 6 replies "Pinged @Ping test in `<channel>`". The test channel gets "@Ping test Release test @everyone". For you, the message is **not** highlighted and the channel shows no mention badge. That is the pass. You do not hold the role, so the only thing that could have pinged you is `@everyone`, and it did not. Leave the settings as they are for the next item.
  - Needs: Nothing but your own account. Never run `/admin intents ping` on production for a test, because it pings the real Intent Missing role.
- [x] A command that should ping a role still pings it. In plain words, the safe default from the item above must not stop the pings the bot is meant to send. One account is enough for this.
  - Do: 1. Give yourself the `Ping test` role from the item above. 2. Run `/admin intents ping` again. 3. Put the three settings back with `/admin intents missingrole`, `/admin intents missingchannel` and `/admin intents missingmsg`, using the values you noted, and delete the `Ping test` role.
  - Expect: This time the message in the test channel **is** highlighted for you and the channel shows a mention badge, because you now hold the role it pings. Same message, same command. The only change is that you hold the role.
- [x] `/userinfo` shows the member's real status and activity, for yourself and for another member. It showed everyone as offline before the fix on 2026-11-10, and the same bug is expected on the Red bot.
  - Do: Run `/userinfo` and `/userinfo member:<another member who is online>`.
  - Expect: Each card's name line starts with the member's real status colour, and the card shows their activity or custom status.
- [x] `/serverinfo` works and shows the online count.
  - Do: Run `/serverinfo`.
  - Expect: **Users online** shows `<online>/<total>`.
- [x] Mentioning the bot with a question gets an LLM answer.
  - Do: Post `@<bot> What tier am I in?` in a channel that is not on the LLM blacklist.
  - Expect: The bot shows it is typing, then replies to your message.
- [ ] Optional experiment on staging only. Switch the Message Content intent off in the portal and in the code, and see whether mentions still get answers. This decides whether the intent can be dropped later. In plain words, the bot may not need to read every message, only those that mention it. This item is optional and can be skipped. Skipping it changes nothing for the cutover, and the bot keeps the intent. (Note: TOo hard to ccomplete)
  - Do: 1. Stop the bot. 2. In the clone, change `intents.message_content = True` to `False` in `rsc/bot.py`. 3. In the Discord developer portal, open the application's **Bot** page and turn off **Message Content Intent**. 4. Start the bot and mention it with a question, as in the previous item. 5. Stop the bot, run `git checkout rsc/bot.py` in the clone, turn the intent back on in the portal, and start the bot.
  - Expect: Record whether the mention got an answer. Either result is a pass for this item. If it answers, the intent can be dropped later.
  - Needs: The dev bot or a staging bot. Never production. Step 2 must be undone in step 5, or `/dev update` refuses the checkout.
  - Reply to your note: Agreed, skip it. It is an optional experiment and nothing in the cutover depends on it.
- [x] `!help` and other prefix commands get no reply. This is expected and should be announced to staff.
  - Do: Post `!help` in a channel.
  - Expect: No reply.

## 6. Buttons on messages posted before the switch

These buttons carry their meaning in the button itself, so a message that Red posted keeps working when the new bot answers the click. The button formats are the same on `master` and on this branch.

Before you start:

- Have one message of each kind that the Red build posted. If none is left, stop the new bot, start the Red dev instance (`rsc`) from a `master` checkout as before the migration (`python -m redbot rsc`), post them, and stop Red. Never run Red and the new bot at the same time.
- Start the new bot in the clone with `uv run python -m rsc --debug`.

- [x] An Intent to Play DM button.
  - Do: Click **Returning** or **Not Returning** on an Intent to Play DM from Red.
  - Expect: The DM changes to one of "Intent to Play Declared", "Signups Are Closed", "This Message Is Out Of Date", or a yellow "Intent to Play" card. Any of them is a pass.
- [x] An activity check DM button.
  - Do: Click **I'm active** or **Withdraw** on an activity check DM from Red.
  - Expect: The DM changes to "Marked Active", "Marked In-Active", "Activity Check Has Ended", "This Message Is Out Of Date" or "Activity Check". Any of them is a pass.
- [x] A PermFA poll DM button.
  - Do: Click **Yes** or **No** on a PermFA poll DM from Red.
  - Expect: The DM shows your answer, or says the poll is closed or no longer active.
- [x] The buttons on a `/playerinfo` card.
  - Do: Click **Team**, **Franchise** and **Trackers** on a `/playerinfo` card from Red.
  - Expect: Each answers with a card visible only to you.
- [ ] Refresh on a `/match` pending card. The card exists only during playoffs, for a team whose next opponent is the winner of a series not yet played. (Note: Season is over, impossible to test)
  - Do: 1. Run `/match team:<a team with a bye whose opponent is still TBD>`. The card's title reads "`<team>` vs TBD". 2. Keep Discord open, because the card is visible only to you and goes away when the client reloads. 3. Restart the bot with Ctrl+C and `uv run python -m rsc --debug`. 4. Click **Refresh**.
  - Expect: The same card is redrawn in place. If the feeder series has been reported since, the full match card replaces it, or "You do not have any upcoming matches." does.
  - Needs: A staging playoff bracket with a pending series. The staging season is over, so this item waits for the next playoffs. Nothing else stands in for it, because Refresh appears only on this card. Leave it unticked until then.
  - Reply to your note: Agreed. Leave it unticked and check it in the first playoff week after the cutover. The button is registered the same way as the `/playerinfo` buttons, which passed.
- [x] A click in the first seconds after a restart is handled. It no longer replies that the bot is still starting up. In plain words, a button pressed right after the bot comes back online does its normal job. Red could answer such an early click with "The bot is still starting up. Please try again in a minute." because it was still loading settings. The new bot loads its settings before it connects to Discord, so there is no such window.
  - Do: 1. Run `/playerinfo player:<a rostered player>` in a channel. The card is public and has a **Team** button. 2. In the terminal, stop the bot with Ctrl+C. 3. Start it with `uv run python -m rsc --debug`. 4. Watch the bot in the server's member list. Click **Team** the moment its status dot turns green. Do not wait for `Finished preparing caches.` in the console. 5. Run `grep 'Button clicked before RSC was ready' logs/rsc.log` in the clone.
  - Expect: The click shows the team's roster card, visible only to you. It does not show "The bot is still starting up. Please try again in a minute." The `grep` prints nothing.

## 7. Settings and state in PostgreSQL

Before you start:

- Find the test server's ID. `/serverinfo` shows it in the footer as "Server ID: `<id>`". Items below write it as `<guild id>`.
- Every SQL statement below runs from the clone `/home/xentrick/dev/rsc-live-test` like this. Replace `<statement>` with the statement in the item.

  ```sh
  docker compose -p rsc-migrate-off-red exec db psql -U rsc -d rsc -c "<statement>"
  ```

- Settings are one JSON document per server and feature, in the table `guild_settings` with the columns `guild_id`, `kind`, `doc` and `version`. The `kind` is `guild` for the `/rsc` settings, `llm` for the AI settings, and so on.

- [x] `/rsc settings` and two or three other settings commands show the imported values.
  - Do: Run `/rsc settings`, `/admin settings` and `/welcome settings`.
  - Expect: The values match what Red showed for the server.
- [x] A setting changed by command is still there after a restart.
  - Do: Change one setting, restart, and run its settings command again.
  - Expect: The changed value is shown.
- [x] A setting changed directly in the database reaches the running bot within about 5 seconds. The bot keeps settings in memory and reads the table again every 5 seconds, so a change made with `psql` or a script needs no restart.
  - Do: 1. Run `/rsc settings` and note the **Time Zone**. 2. With the bot running, run the statement below. It prints `UPDATE 1`. 3. Wait 5 seconds and run `/rsc settings` again. 4. Put the old value back with `/rsc timezone timezone:<the old zone>`.

    ```sql
    UPDATE guild_settings SET doc = jsonb_set(doc, '{time_zone}', to_jsonb('America/Chicago'::text)) WHERE guild_id = <guild id> AND kind = 'guild';
    ```

  - Expect: After step 3, **Time Zone** shows `America/Chicago`, with no restart. Step 4 replies "Time zone set to **`<the old zone>`**".
- [x] `/rsc key` with a new API key takes effect on the next command, with no restart. In plain words, the bot drops its connection to the RSC API when the key changes, and the next command uses the new key.
  - Do: 1. Keep a copy of the real key in the same row with the first statement below, so you never need to see or paste it. It prints `UPDATE 1`. 2. Run `/season`. It shows the current season. 3. Run `/rsc key key:not-a-real-key`. 4. Run `/season` again. 5. Put the real key back with the second statement. It prints `UPDATE 1`. 6. Wait 5 seconds and run `/season` once more.

    ```sql
    UPDATE guild_settings SET doc = doc || jsonb_build_object('api_key_backup', doc->'api_key') WHERE guild_id = <guild id> AND kind = 'guild';
    ```

    ```sql
    UPDATE guild_settings SET doc = (doc - 'api_key_backup') || jsonb_build_object('api_key', doc->'api_key_backup') WHERE guild_id = <guild id> AND kind = 'guild' AND doc ? 'api_key_backup';
    ```

  - Expect: Step 3 replies "RSC API key has been successfully configured." Step 4 fails at once, with no restart. The reply is `Error in command 'season'. Check your console or logs for details.` and `rsc.log` has `Exception in command 'season'` with the API's refusal. Step 6 shows the current season again. If step 4 still shows the season, the staging API answers that read without checking the key. Note that on the item and go on to step 5, because the key must be put back either way.
- [x] Free agent check-in and check-out. A check-in is now a row in the table `fa_checkins`, so it must survive a restart.
  - Do: 1. Run `/freeagent checkin` and press **Confirm**. 2. Run the first statement below. 3. Restart the bot. 4. Run `/freeagent availability tier:<your tier>`. 5. Run `/freeagent checkout` and press **Confirm**. 6. Run the first statement again.

    ```sql
    SELECT player_id, tier, checked_in_at FROM fa_checkins WHERE guild_id = <guild id>;
    ```

  - Expect: Step 1 shows "Checked In". Step 2 shows one row with your Discord ID and tier. After the restart, step 4 lists you under **Players**. Step 5 shows "Checked Out". Step 6 shows no row for you. A check-in outside a match day is refused with "There are no matches today!", and a member who is not a free agent gets "You are not a free agent."
  - Needs: An account that is a Free Agent or PermFA in the staging league, on a day with staging matches.
- [x] `/devleague optin` grants the role once. In plain words, the bot records each member it has given the Dev League Interest role, so the automatic grant never gives it to them again.
  - Do: 1. Run `/devleague optin`. 2. Run it a second time. 3. Run the statement below. 4. Run `/devleague optout`. 5. Run the statement again. 6. Run `/devleague optin` if you want the role back.

    ```sql
    SELECT user_id, recorded_at FROM devleague_role_users WHERE guild_id = <guild id>;
    ```

  - Expect: Both opt-ins reply "Opted In" with "You are now **opted in** to Dev League notifications." You hold the Dev League Interest role once. Step 3 shows one row for you, and step 5 still shows that row after the opt-out removed the role.
  - Needs: A role named exactly `Dev League Interest` on the test server.
- [ ] A substitute is recorded and expires. In plain words, `/transactions sub` saves the sub in the table `substitutes`, and a daily task at 17:00 UTC posts "CONTRACT EXPIRED" for every sub made before today and removes it. ( can't do we aren't in season)
  - Do: 1. Run `/transactions sub player_in:<a free agent> player_out:<a rostered player>`. 2. Run `/transactions sublist`. 3. Run the first statement below. 4. Restart the bot. 5. To make the sub due today, move it back one day with the second statement. 6. After the next 17:00 UTC, look in the transactions channel and run the first statement again.

    ```sql
    SELECT id, player_in_id, player_out_id, team, subbed_at FROM substitutes WHERE guild_id = <guild id>;
    ```

    ```sql
    UPDATE substitutes SET subbed_at = subbed_at - interval '1 day' WHERE guild_id = <guild id>;
    ```

  - Expect: Step 1 replies "`<player out>` has been subbed out for `<player in>`" and posts the sub in the transactions channel. The player subbed out gets the Subbed Out role. Step 2 lists the pair. Step 3 shows one row, and it is still there after the restart. After 17:00 UTC a "CONTRACT EXPIRED" card is posted, the row is gone, and the Subbed Out role is removed. `rsc.log` shows `Finished expire substitute daily loop.`
  - Needs: Two members in the staging league, one a free agent and one rostered, on a day the staging API accepts a sub. A role named `Subbed Out` on the test server. The sub is written to the staging API.
  - Reply to your note: Agreed. The staging API takes a sub only in season. Leave it unticked and check it in the first match week after the cutover. Automated tests cover the table and the expiry (`tests/test_db_state.py`, `tests/test_transactions.py`).
- [ ] A trade is announced once, not twice after a restart. In plain words, the bot records each trade it announces in the table `announced_trades`, so a trade event read again is not posted again. ( can't do we aren't in season)
  - Do: 1. Make a trade on the staging website. 2. Wait up to one poll interval (60 seconds by default). 3. In the league events channel, find the trade's event and note its **Event ID** and **Object ID**. If no event is posted there, the event is not public. Run `/rsc events private` until it replies "Private league events are now **posted** to the log channel.", and make another trade. 4. Restart the bot and wait two poll intervals. 5. Within 6 hours of the trade, run `/rsc events cursor id:<the Event ID minus 1>` and confirm. 6. Wait one poll interval. 7. Run `grep 'Not announcing trade' logs/rsc.log` in the clone.
  - Expect: Step 2 posts one trade card in the transactions channel. Steps 4 and 6 post no second card. Step 7 prints `Not announcing trade <Object ID>: it was already announced`. Step 5 posts the events above the cursor in the league events channel again, which is expected.
  - Needs: The staging website, with league events on for the test server (`/rsc events settings` shows them enabled).
  - Reply to your note: Agreed, if the staging website refuses a trade out of season. Leave it unticked and check it in the first match week after the cutover. Automated tests cover the once-only rule (`tests/test_trade_announce.py`).
- [ ] The league events poller resumes after a restart without replaying old events. In plain words, the poller's place in the event feed is a row in `event_cursors`, so a restart carries on from it.
  - Do: 1. Run `/rsc events status` and note **Confirmed Event ID** and **Lifetime Processed**. 2. Restart the bot. 3. Wait one poll interval and run `/rsc events status` again. 4. Look at the league events channel.
  - Expect: After the restart, **Confirmed Event ID** is the same or higher, and never 0. **Lifetime Processed** is the same or higher. **Consecutive Failures** is 0. No event from before the restart is posted again.
- [ ] An Intent to Play DM run and an activity check DM run each start once when two admins confirm at the same time. In plain words, the bot records each DM run before it sends anything, so when two admins confirm the same run, only one run goes out.
  - Do: 1. Both accounts run `/admin intents dm` with no options. Each sees "Confirm Intent DMs". 2. Both press **Confirm**, one after the other. Neither may press it before both prompts are open. 3. Run `/admin dmcancel` if you do not want the DMs to go out. 4. Repeat steps 1 to 3 with `/admin inactivecheck dm`, which shows "Confirm Activity Check DMs".
  - Expect: The first confirm shows "Intent DMs Queued" with "**`<n>`** DMs queued." The second shows "`<first admin>` just queued these DMs. Run the command again to see the warning and resend." The activity check run behaves the same, with "Activity Check DMs Queued". Only the first admin's DMs are queued.
  - Needs: A second account with Manage Server. Sign-ups open on staging for the intent run, and a running activity check (`/admin inactivecheck start`) for the other. Both runs DM every test-server member the staging API lists as missing. Never run this on production.
- [ ] A PermFA poll through its whole life (start, DM, answers, reminder, close).
  - Do: 1. Run `/admin permfa poll tier:<tier>` and press **Confirm**. 2. Before anyone answers, run `/admin permfa remind tier:<tier>` and press **Confirm**. 3. On the PermFA account, press **Yes** in the poll DM. 4. Run `/admin permfa responses tier:<tier>`. 5. Restart the bot. 6. Press **No** in the same DM. 7. Run `/admin permfa close tier:<tier>`. 8. Run `/admin permfa responses tier:<tier>` again.
  - Expect: Step 1 shows "PermFA Poll Started", and the PermFA gets a DM titled "Free Agent Conversion - `<tier>`" with **Yes** and **No**. Step 2 shows "PermFA Poll Reminders Queued", and a DM titled "Reminder: Free Agent Conversion - `<tier>`" arrives. Step 3 adds "Your current answer" with **Yes**, and the buttons stay. Step 4 lists the player under Yes. Step 6 changes the answer to **No** after the restart. Step 7 shows "PermFA Poll Closed". Each poll DM then turns orange, its title ends "(Closed)", it says "Your final answer: **No**", and its buttons are gone. Step 8 lists the player under No.
  - Needs: A test-server member who is a PermFA in that tier on staging. The poll DMs every PermFA of the tier who is in the test server.
- [x] The LLM daily caps. The cap message appears at the cap, `/llm usage` counts questions in flight, and a failed answer gives the question back. In plain words, each question is counted when it is asked, and taken back if the answer fails. Members with Manage Server are never capped, so the cap needs the second account.
  - Do, the cap: 1. Run `/llm settings` and note **User Cooldown** and **Daily Cap (user)**. 2. Run `/llm cooldown seconds:0`. 3. Run `/llm usage member:<second account>` and note the questions. 4. Run `/llm dailycap per_user:<that number plus 1>`. 5. On the second account, run `/ask question:What tier am I in?` twice. 6. Mention the bot with a question from the second account.
  - Do, in flight: 7. On your account, run `/ask question:Who is on my team and when is our next match?`. While the bot is still thinking, run `/llm usage member:<you>`.
  - Do, a failed answer: 8. Keep a copy of the OpenAI key with the first statement below. 9. Run `/llm apikey key:not-a-real-key`. 10. Run `/llm usage member:<you>` and note the questions. 11. Run `/ask question:test`. 12. Run `/llm usage member:<you>` again. 13. Put the key back with the second statement, and the cooldown and cap back with `/llm cooldown seconds:<old>` and `/llm dailycap per_user:<old>`.

    ```sql
    UPDATE guild_settings SET doc = doc || jsonb_build_object('openai_key_backup', doc->'openai_key') WHERE guild_id = <guild id> AND kind = 'llm';
    ```

    ```sql
    UPDATE guild_settings SET doc = (doc - 'openai_key_backup') || jsonb_build_object('openai_key', doc->'openai_key_backup') WHERE guild_id = <guild id> AND kind = 'llm' AND doc ? 'openai_key_backup';
    ```

  - Expect: In step 5 the first question is answered. The second gets "Daily limit reached" with "You have used all of your AI questions for today. It resets tomorrow." In step 6 the bot reacts to the mention and replies with the same sentence, and the reply deletes itself. In step 7, **Questions** already counts the question that is still being answered. Step 11 replies with "The AI service returned an error" and the service's reason. Step 12 shows the same count as step 10.
  - Needs: A second account with no Manage Server and no staff position in the staging league, because staff positions skip the per-user cap.

## 8. Webhooks on port 8008

The combines and Dev League websites start and end game lobbies by calling the bot on port 8008. The routes are `POST /combines_match`, `POST /combines_event`, `GET /combines_open`, and the same three with `devleague_` in place of `combines_`. They take no password. Whatever calls them acts on real lobbies, channels and DMs in whichever server the guild ID names, so point them only at the test server's ID.

Before you start:

- `<guild id>` is the test server's ID, from the footer of `/serverinfo`. `<your discord id>` is your own account's ID (right-click your name, **Copy User ID**).
- The scripts below stand in for the website. Each sample lobby gives a Discord ID only to the player named with `-d`, so only you are pinged and sent a DM. Run them from the clone with `uv run --group scripts`. The bot must be running in the same clone.
- The `curl` commands give the same requests by hand, with the smallest body the bot accepts. They have the same shape as `data/combines/combines_webhook.json` and `data/combines/combines_event_game_finished.json`.
- Never run these against production. A lobby started there DMs and pings the players in it.

- [x] The website's combines webhook creates a lobby, DMs the players and ends it. In plain words, a "start" call makes two voice channels and a LIVE card, and a "finished" call turns the card Final and deletes the channels.
  - Do: 1. Run `/combinemanager settings` and note whether combines are active. 2. If they are not, run `/combinemanager category category:<a test category>` and `/combinemanager start`. 3. Run `uv run --group scripts scripts/combines_lobby.py start <guild id> -d <your discord id>`. 4. Look in the category, in `#combines-announcements` and in your DMs. 5. Run `uv run --group scripts scripts/combines_lobby.py teardown <guild id> 81`. 6. Wait 30 seconds. 7. If combines were off in step 1, run `/combinemanager stop`.
  - Do, without the scripts: send step 3 and step 5 with `curl`.

    ```sh
    curl -s -o /dev/null -w '%{http_code}\n' -H 'Content-Type: application/json' localhost:8008/combines_match -d '{"9001": {"id": 9001, "lobby_user": "rsc9001", "lobby_pass": "test", "home_wins": 0, "away_wins": 0, "completed": false, "cancelled": false, "tier": "veteran", "guild_id": "<guild id>", "home": [{"discord_id": <your discord id>, "match_id": 9001, "team": "home", "name": "Tester"}], "away": [{"match_id": 9001, "team": "away", "name": "Opponent"}]}}'
    curl -s -o /dev/null -w '%{http_code}\n' -H 'Content-Type: application/json' localhost:8008/combines_event -d '{"actor": {"nickname": "tester", "discord_id": <your discord id>}, "status": "success", "message_type": "Finished Game", "message": "Release test", "match_id": 9001, "guild_id": "<guild id>"}'
    ```

  - Expect: Step 2 replies "Combines Started". Step 3 prints `Response Status: 200`, and `rsc.log` shows `Combines: queued 1 new lobby (81), 0 already queued or up` and then `Started combine lobby 81`. The category gets the voice channels `veteran-81-home` and `veteran-81-away`. `#combines-announcements` gets a LIVE card that pings you, and you get a DM copy that names your team. Step 5 prints `Response Status: 200`. The card and the DM turn Final at once, and both voice channels are gone 30 seconds later. With `curl`, each command prints `200`, and the lobby is 9001 with channels `veteran-9001-home` and `veteran-9001-away`. A `503` means combines are not active in the server.
- [x] The same for a Dev League lobby.
  - Do: 1. Run `/devleaguemanager settings` and note what it shows. 2. If Dev League is off, run `/devleaguemanager category category:<a test category>`, `/devleaguemanager announcements channel:<a test channel>` and `/devleaguemanager enable`. 3. Run `uv run --group scripts scripts/devleague_lobby.py start <guild id> -d <your discord id>`. 4. Look in the category, the announcement channel and your DMs. 5. Run `uv run --group scripts scripts/devleague_lobby.py teardown <guild id> --all`. 6. Wait 30 seconds. 7. If Dev League was off in step 1, run `/devleaguemanager disable`.
  - Do, without the scripts: the `curl` commands of the previous item work with `/devleague_match` and `/devleague_event` in place of `/combines_match` and `/combines_event`.
  - Expect: Step 3 prints `Response Status: 200`, and `rsc.log` shows `Dev League: queued 2 new matches (101, 102), 0 already queued or up`, then `Started Dev League match 101` and `Started Dev League match 102`. The category gets a home and an away voice channel for each match. The announcement channel gets a LIVE card for each, and you get a DM for the match you are in. Step 5 sends a finished event for each open match and prints `Response Status: 200` for each. The cards and the DM turn Final, and the voice channels are gone 30 seconds later.
- [x] `GET /combines_open?guild_id=<id>` lists the open lobbies. In plain words, the bot answers with the IDs of the lobbies it still has up in that server.
  - Do: 1. Start a lobby as in the first item of this section. 2. Run the first command below. 3. Run the second and the third. 4. End the lobby with `uv run --group scripts scripts/combines_lobby.py teardown <guild id> --all`, wait 30 seconds, and run the first command again.

    ```sh
    curl -s 'localhost:8008/combines_open?guild_id=<guild id>'; echo
    curl -s 'localhost:8008/devleague_open?guild_id=<guild id>'; echo
    curl -s -o /dev/null -w '%{http_code}\n' 'localhost:8008/combines_open?guild_id=1'
    ```

  - Expect: Step 2 prints `{"lobbies": [81]}`. In step 3 the Dev League route prints `{"lobbies": []}` when no match is open, and the last command prints `503`, because the bot is in no server with that ID. Step 4 prints `{"lobbies": []}`.
  - Partly run by Claude, 2026-12-03, on f0b2735: Only the unknown-server case. Both routes print `503` for `guild_id=1` on the dev bot. Still open: the lobby list, which needs a lobby started in Discord.
- [x] The listener is bound to loopback only (`ss -ltn` shows `127.0.0.1:8008`). The endpoints do not authenticate their caller, so this bind is their only protection. In plain words, only programs on the same machine can reach port 8008.
  - Do: 1. Run `ss -ltn 'sport = :8008'`. 2. Run `grep '^WEB_HOST=' .env` in the clone. 3. Run `curl -s -m 3 "http://$(hostname -I | awk '{print $1}'):8008/healthz"; echo "exit $?"`.
  - Expect: Step 1 lists `127.0.0.1:8008`, and may list `[::1]:8008`. It lists no `0.0.0.0:8008`, `*:8008` or `[::]:8008`. Step 2 prints nothing, or `WEB_HOST=localhost`, or `WEB_HOST=127.0.0.1`. Step 3 prints `exit 7`, which means the connection was refused on the machine's network address.
  - Run by Claude, 2026-12-03, on f0b2735: On the dev bot. `ss` lists `127.0.0.1:8008` and nothing else, `.env` has no `WEB_HOST` line, and the request to the machine's network address ended `exit 7`.

## 9. Import from Red

`scripts/import_red_settings.py` reads Red's `cogs/RSC/settings.json` and writes it to PostgreSQL. These checks run it on production's data, into a throwaway database. Production's guild IDs are not the test server's, so no bot reads that database.

Before you start:

- Get a fresh production backup of the Red instance. It is the `.tar.gz` that Red's backup writes, or `rsc_bot_backup.tar.gz` from `scripts/bot_backup.sh`.
- The archive holds the bot token and every API key. Take only the settings file out of it, into a folder that only you can read and that is outside every checkout. Leave the archive where your backups live, and never copy it into a checkout. Never print the settings file or open it in an editor while someone can see your screen.

  ```sh
  install -d -m 700 ~/rsc-import
  member=$(tar -tzf <path to the backup> | grep 'cogs/RSC/settings.json$' | head -1); echo "$member"
  (umask 077 && tar -xzOf <path to the backup> "$member" > ~/rsc-import/settings.json); echo "exit $?"
  stat -c '%a %s' ~/rsc-import/settings.json
  ```

  The first line prints the file's path inside the archive, which ends in `cogs/RSC/settings.json`. Then come `exit 0`, and `600` with a size above 0.
- Start a throwaway database. It is its own compose project, with its own port, volume and password. Run this from the clone. Check first that port 55432 is free (`ss -ltn 'sport = :55432'` lists no socket).

  ```sh
  POSTGRES_PASSWORD=throwaway POSTGRES_PORT=55432 docker compose -p rsc-import-test up -d db
  docker compose -p rsc-import-test exec -T db pg_isready -U rsc -d rsc
  DATABASE_URL=postgresql://rsc:throwaway@127.0.0.1:55432/rsc uv run alembic upgrade head
  DATABASE_URL=postgresql://rsc:throwaway@127.0.0.1:55432/rsc uv run alembic current
  ```

  `pg_isready` ends with `accepting connections`. `alembic current` prints a revision followed by `(head)`. Every command in this section that writes names port 55432. Never point `--apply` at port 5433, which is the dev bot's database.
- When the section is done, delete the throwaway database and the copy, because both hold production's keys.

  ```sh
  docker compose -p rsc-import-test down -v
  rm -rf ~/rsc-import
  ```

- [x] A dry run of `scripts/import_red_settings.py` on a fresh production export reports every key as imported, default or stale, with 0 anomalies. The 2026-11-04 export gave 552 keys, 546 imported, 4 default and 2 stale. The 2026-12-01 export gave 567 keys, 560 imported, 5 default and 2 stale.
  - Do: Run `uv run python scripts/import_red_settings.py ~/rsc-import/settings.json` from the clone. A dry run reads only the file and needs no database.
  - Expect: The report starts with `leaf keys stored: <n>`, then the counts for `imported`, `default`, `stale` and `anomaly`, then `unaccounted 0`. `stale` is 2 and `anomaly` is 0. Under `stale (2):` the two keys are `LLM[<guild ID>].SimilarityCount` and `LLM[<guild ID>].SimilarityThreshold`. The report ends with `anomalies (0):`. It names keys and counts and prints no value. Record the counts here. The sum of the numbers under `rows to write:` is needed in the next item.
- [x] `--apply` into an empty database writes the rows.
  - Do: Run `DATABASE_URL=postgresql://rsc:throwaway@127.0.0.1:55432/rsc uv run python scripts/import_red_settings.py ~/rsc-import/settings.json --apply` from the clone. Check that the command names port 55432 before you press Enter.
  - Expect: The dry-run report prints again, followed by `applied. rows changed: <n>` and the rows per table. `<n>` equals the sum of the rows under `rows to write:`.
- [x] A second `--apply` is refused and names the tables. In plain words, the importer never writes over a database that already holds data, so a second run by mistake cannot undo what the bot has saved since the first.
  - Do: Run the command of the previous item again, then `echo "exit $?"`.
  - Expect: After the report it prints `The database already holds rows in <tables>. Nothing was written.` and `Pass --force to import over them. Settings the bot has changed since are reset to the export.` Then `exit 1`.
- [x] Spot check one guild's settings in Discord against what Red shows for the same guild. In plain words, the values the importer wrote for one production server are the values production's Red shows today.
  - Do: 1. In one production server, run `/rsc settings`, `/transactions settings` and `/welcome settings` on Red. Each reply is visible only to you. 2. Find that server's ID in the throwaway database with `docker compose -p rsc-import-test exec db psql -U rsc -d rsc -c "SELECT guild_id, count(*) FROM guild_settings GROUP BY guild_id;"`. 3. Print its documents with the keys that hold secrets removed. 4. Copy a channel's ID in Discord (right-click the channel, **Copy Channel ID**) to compare it with the number in the database.

    ```sql
    SELECT kind, doc - 'api_key' - 'openai_key' - 'auth_token' AS doc FROM guild_settings WHERE guild_id = <guild id> AND kind IN ('guild', 'transactions', 'welcome') ORDER BY kind;
    ```

    Run it with `docker compose -p rsc-import-test exec db psql -U rsc -d rsc -c "<statement>"`.
  - Expect: `api_url`, `league` and `time_zone` match `/rsc settings`. The transactions `channel`, `log_channel` and switches match `/transactions settings`. The welcome `channel`, `message` and `status` match `/welcome settings`. A key Red never stored is absent from the document, and the bot reads its default.
  - Needs: Staff access to a production server where Red runs. The commands only read.

## 10. `/dev update`

Run these on the dev bot unless an item's Needs line says otherwise. The dev bot runs from the clone `~/dev/rsc-live-test`, started in a terminal with `uv run python -m rsc --debug`. No service manager runs it there. So a successful update stops the bot, the cards say so, and you start it again by hand with the same command. The report is posted on that start.

Every reply and the report are cards titled "Bot update", visible to the channel. Check the stripe on each one. Green is good news, blurple is the plan while the steps run, and red means nothing was changed or the update was undone. The wording depends on where the bot runs. Under systemd the plan ends "The bot restarts when every step passes." and the second card says "Every step passed. Restarting on `<commit>` now. The report follows in this channel." With no service manager the plan ends "The bot stops when every step passes. No service manager runs it here, so you start it again yourself." and the second card says "Every step passed. `<commit>` is installed and the bot is stopping now. No service manager runs it here, so start it again yourself. The report follows in this channel when it starts."

The automated tests and `tools/e2e_dev_update.py` cover the same paths with no Discord connection, so these checks are the first with a real one.

If time is short. The first item below, the end-to-end script, takes a few minutes and runs a good update, a failed step with its rollback, and a build that does not start, all for real except Discord. The automated tests run every refusal against real git repositories. So the items that matter most by hand are the ones a script cannot see: the cards in Discord for a normal update, the report after the restart, and a clean stop. Those need no scratch repository. Any commit on the branch the bot follows will do. The scratch repository below is for seeing the refusals, the failed steps and the rollbacks in Discord too. Leave those items with a note if you do not set it up.

Before you start. The test commits must never land on `migrate-off-red`. So the clone is pointed at a scratch repository of its own, on a branch called `release-test`, and every test commit is pushed there. No branch is made in `~/dev/rsc`, nothing is pushed to GitHub, and the clone's own `migrate-off-red` branch does not move. `tests/test_update.py` sets up its checkouts the same way.

1. Bring the dev bot to the commit under test. In `~/dev/rsc-live-test`, `git status --short` prints nothing, `git branch --show-current` prints `migrate-off-red`, and `git log -1 --oneline` shows the commit under test. If it shows an older commit, run `/dev update` now, while `origin` is still `~/dev/rsc`, and start the bot again.
2. Run `/dev sync` once. The bot then holds a record of the last sync in its state folder (`state/` in the clone, unless `.env` sets `STATE_DIRECTORY`). Without it every report says "There is no record of a command sync. Run `/dev sync` if a command changed."
3. Make the scratch repository and a second clone to commit from. The bot can keep running, because nothing here changes a file in its clone.

   ```sh
   cd ~/dev/rsc-live-test || exit 1
   mkdir -p -m 700 ~/rsc-release-test
   git init --quiet --bare --initial-branch=release-test ~/rsc-release-test/origin.git
   git push ~/rsc-release-test/origin.git HEAD:refs/heads/release-test
   git clone --quiet --branch release-test ~/rsc-release-test/origin.git ~/rsc-release-test/upstream
   ```

4. Point the bot's clone at the scratch repository, and move it to the `release-test` branch at the same commit. The `origin` URL stays a GitHub one, and `insteadOf` makes git fetch from the scratch repository. The plan card then shows a GitHub comparison link, as it does on production. The link names commits GitHub does not have, so the page it opens is empty.

   ```sh
   cd ~/dev/rsc-live-test || exit 1
   git remote set-url origin https://github.com/RSC-NA/rsc.git
   git config "url.$HOME/rsc-release-test/origin.git.insteadOf" https://github.com/RSC-NA/rsc.git
   git fetch origin
   git switch --track origin/release-test
   git branch --show-current
   git status --short
   ```

   `git branch --show-current` prints `release-test`, and `git status --short` prints nothing. The `.git/config` changes are not files in the checkout, so `/dev update` does not count them as changes.

5. To push a test commit, make the change the item names in the second clone, then commit and push it.

   ```sh
   cd ~/rsc-release-test/upstream || exit 1
   git add -A
   git commit -m "Release test: <what the commit does>"
   git push origin HEAD
   ```

   After an item whose commit was refused or rolled back, take the commit back, so the next item does not bring it in again.

   ```sh
   cd ~/rsc-release-test/upstream || exit 1
   git revert --no-edit HEAD
   git push origin HEAD
   ```

The test commits. Each item names one by its letter. Make the change in `~/rsc-release-test/upstream`, then commit and push it as step 5 says.

- A. An empty commit. `git commit --allow-empty -m "Release test: an empty commit"`, then `git push origin HEAD`.
- B. A dependency change. `uv add --no-sync idna`. It adds `idna`, which the lock already holds because `httpx` needs it, to `pyproject.toml`, and updates `uv.lock` to match. Nothing new is installed.
- C. A migration that adds a table. Create `rsc/db/migrations/versions/rt01_release_test.py` with this text.

  ```python
  """Release test: one new table.

  Revision ID: rt01
  """

  import sqlalchemy as sa
  from alembic import op

  revision = "rt01"
  down_revision = "0001"


  def upgrade() -> None:
      op.create_table("release_test_demo", sa.Column("id", sa.Integer(), primary_key=True))


  def downgrade() -> None:
      op.drop_table("release_test_demo")
  ```

- D. A changed command description. `sed -i "s/Register the bot's slash commands with Discord/Register the bot's slash commands with Discord (release test)/" rsc/dev.py`
- E. A new Python version. `echo 3.11.14 > .python-version`
- F. A `uv.lock` that does not match `pyproject.toml`. `sed -i 's/^    "validators>=0.35.0",$/&\n    "six",/' pyproject.toml`, and do not run `uv lock`.
- G. A syntax error in a feature module. `printf '\ndef broken(:\n' >> rsc/welcome/welcome.py`
- H. A migration that raises. It needs C to have landed first. Create `rsc/db/migrations/versions/rt02_release_test.py` with this text.

  ```python
  """Release test: a migration that fails.

  Revision ID: rt02
  """

  revision = "rt02"
  down_revision = "rt01"


  def upgrade() -> None:
      raise RuntimeError("release test: this migration fails")


  def downgrade() -> None:
      pass
  ```

- I. A check that takes 90 seconds and then fails. `printf '\nimport time\ntime.sleep(90)\nraise RuntimeError("release test: a slow check that fails")\n' >> rsc/welcome/welcome.py`. `python -m rsc --check` imports the module, so the update spends 90 seconds in that step and is then rolled back.
- J. A build that passes the check and crashes on every start, as `tools/e2e_dev_update.py` makes it. `printf '\n\nasync def _refuse_to_start(self):\n    raise RuntimeError("this build cannot start")\n\n\nStore.start = _refuse_to_start\n' >> rsc/db/store.py`
- K. A build that needs a setting the host does not have. `sed -i 's/^    owner_ids: Annotated\[frozenset\[int\], NoDecode\]$/&\n    release_test_setting: str/' rsc/config.py`. The check builds its settings without reading the environment, so it passes. A real start stops on the missing `RELEASE_TEST_SETTING`.
- L. A build whose `RSC` cog fails to load at a real start. `sed -i 's/^    await bot.add_cog(RSC(bot))$/    if bot.settings.web_port:\n        raise RuntimeError("release test: the cog fails at a real start")\n&/' rsc/cog.py`. The check loads the cog with `web_port` 0, so it passes. A real start has port 8008, unless `.env` sets `WEB_PORT=0`.

When you are done, put everything back. Do these with the bot stopped.

1. If commit C landed, take the table out while the clone still holds the migration. In `~/dev/rsc-live-test`, run `env "$(grep '^DATABASE_URL=' .env)" .venv/bin/alembic downgrade 0001`.
2. Point the clone back at `~/dev/rsc` and remove the scratch branch and folder.

   ```sh
   cd ~/dev/rsc-live-test || exit 1
   git config --unset "url.$HOME/rsc-release-test/origin.git.insteadOf"
   git remote set-url origin ~/dev/rsc
   git switch migrate-off-red
   git branch -D release-test
   git branch -d -r origin/release-test
   uv sync --locked
   \rm -rf ~/rsc-release-test
   ```

3. Start the bot. `env "$(grep '^DATABASE_URL=' .env)" .venv/bin/alembic current` prints `0001 (head)`. Run `/dev sync`, because commit D changed a description in Discord. `/dev update` then replies "Already up to date. `migrate-off-red` is at `<commit>`."
4. Give back any channel permission that the last item of this section took away.

The command and its replies:

- [x] `python3 -I docs/plans/red-migration/tools/e2e_dev_update.py --work <an empty folder outside the repo>` passes every check on the release commit.
  - Do: In `~/dev/rsc-migrate-off-red` with the release commit checked out, run `python3 -I docs/plans/red-migration/tools/e2e_dev_update.py --work ~/rsc-e2e-work`. It copies the committed HEAD only, so commit first. It starts its own PostgreSQL on a Unix socket and its bot uses no port, so it is safe beside the running dev bot. Afterwards run `\rm -rf ~/rsc-e2e-work`.
  - Expect: Every check line is indented and reads `ok` and then the check, and the last line is `Every check passed.` A line with `FAIL` stops the run.
  - Needs: PostgreSQL's `initdb` and `pg_ctl`, on `PATH` or under `/usr/lib/postgresql`.
  - Run by Claude, 2026-12-03, on f0b2735: 26 checks `ok`, no `FAIL`, last line `Every check passed.` It covered nothing new on origin, a good commit with a migration, a syntax error rolled back, and a build that cannot start rolled back by the guard. Run it once more on the final commit if more commits land before release.
- [ ] An administrator who is not a bot owner is told "You are not permitted to use this command.", and the checkout is not fetched.
  - Do: 1. Push commit A. 2. Note `git -C ~/dev/rsc-live-test rev-parse --short origin/release-test`. 3. The second account runs `/dev update`. 4. Run the `rev-parse` command again.
  - Expect: The second account gets "You are not permitted to use this command." The `rev-parse` output is the same both times, so git did not fetch the new commit. Leave commit A for the item after next.
  - Needs: A second Discord account with Administrator in the test server whose ID is not in `OWNER_IDS`.
- [ ] With nothing new on the branch, the reply is a green card that starts "Already up to date." and names the branch and the commit.
  - Do: Right after Before you start, before you push anything, run `/dev update`. Or run it after an update has brought in everything on the scratch branch.
  - Expect: A green card, "Already up to date. `release-test` is at `<commit>`." The commit is the one `git -C ~/dev/rsc-live-test log -1 --oneline` shows. Nothing else happens, and the bot keeps running.
- [ ] With new commits, the first reply is a blurple card. It lists the commits, links the comparison on GitHub, and says whether dependencies or the database schema change.
  - Do: With commit A on the scratch branch (push it if the second item did not), run `/dev update`.
  - Expect: A blurple card, "Updating `release-test` from `<old>` to `<new>`, 1 commit.", then a code block with the line `<new> Release test: an empty commit`, then the link `<https://github.com/RSC-NA/rsc/compare/<old>...<new>>` with full hashes, then "No dependency changes. The database schema does not change.", then "Installing, checking and migrating now." and the no-service-manager sentence from the intro.
- [ ] The second reply is a green card that says "Every step passed. Restarting on `<commit>` now." The bot then stops and the service manager starts it.
  - Do: Under systemd, push a commit and run `/dev update`, as section 11 does. On the dev bot, stand in for the service manager. 1. Stop the bot with Ctrl+C. 2. Start it with `INVOCATION_ID=release-test uv run python -m rsc --debug`, which is the variable the bot reads to decide that systemd started it. 3. Push commit A and run `/dev update`. 4. When the bot stops, start it again with `uv run python -m rsc --debug`.
  - Expect: The plan ends "Installing, checking and migrating now. The bot restarts when every step passes." The second card is green, "Every step passed. Restarting on `<commit>` now. The report follows in this channel." The log has `Update to <full commit> applied by user <your ID>. Closing the bot, so the service manager restarts it.` and the process exits by itself with code 0.
  - Needs: systemd for the real restart. On the dev bot the variable changes only the wording, and you do the restart.
- [ ] On a bot started in a terminal, with no service manager, the plan card ends "The bot stops when every step passes. No service manager runs it here, so you start it again yourself." and the second card says "`<commit>` is installed and the bot is stopping now." Under systemd both keep the "restarts" and "Restarting" wording.
  - Do: Start the bot with `uv run python -m rsc --debug`, push commit A and run `/dev update`.
  - Expect: The blurple plan ends "Installing, checking and migrating now. The bot stops when every step passes. No service manager runs it here, so you start it again yourself." The second card is green, "Every step passed. `<commit>` is installed and the bot is stopping now. No service manager runs it here, so start it again yourself. The report follows in this channel when it starts." The bot then stops. The systemd wording is the previous item.
- [ ] The bot's last log lines before it stops hold no `ERROR` and no traceback. Before 2026-12-03 the stop logged `Exception closing connection` with a `CancelledError`, because the process ended while the database pool was still closing.
  - Do: After an update stops the bot, read the end of the terminal, or run `tail -n 30 logs/rsc.log` in `~/dev/rsc-live-test`.
  - Expect: The last lines run from `Update to <full commit> applied by user <your ID>. Closing the bot, and no service manager will start it again.` to the end of the shutdown. No line has `ERROR`, `CRITICAL` or `Traceback`, and none has `Exception closing connection`.
- [ ] After the restart, a green card in the same channel mentions the owner who ran the command, names the commit range and says how long the restart took. That owner gets a notification for the mention.
  - Do: After an update stops the bot, start it with `uv run python -m rsc --debug` and wait for it to connect.
  - Expect: A green card in the channel where you ran `/dev update`, "@you Updated `<old>..<new>`, 1 commit. The restart took <n> s.", then the GitHub link, then "No dependency changed. No migration ran.", then "The command list matches the last sync." `<n>` includes the time you took to start the bot. Discord shows you a notification for the mention.
- [ ] A second start of the bot posts no second report.
  - Do: After the report, stop the bot with Ctrl+C and start it again.
  - Expect: No card is posted. `ls state` in the clone lists no `pending_update.json`.
- [ ] A second `/dev update` while one is running is told privately "An update is already running."
  - Do: Push commit I, run `/dev update`, and run `/dev update` again within 90 seconds of the plan card. Then revert commit I.
  - Expect: The second run gets "An update is already running.", visible only to you. After about 90 seconds the first ends with a red card, "The update failed at `python -m rsc --check` and was rolled back to `<old>`. The bot is still running the code it had.", with `RuntimeError: release test: a slow check that fails` in the output.
- [ ] A commit that changes a dependency in `pyproject.toml` and `uv.lock` makes the plan say dependencies change, and the report say they were installed.
  - Do: Push commit B, run `/dev update`, and start the bot again when it stops.
  - Expect: The plan says "Dependencies change, so `uv sync` installs them." The report says "Dependencies changed and were installed." The commit stays on the scratch branch until you put everything back.
- [ ] A commit that adds a migration makes the plan say the schema changes, and the report say a migration ran. The new table or column is in the database.
  - Do: Push commit C, run `/dev update`, and start the bot again when it stops. Then run `env "$(grep '^DATABASE_URL=' .env)" .venv/bin/alembic current` in `~/dev/rsc-live-test`.
  - Expect: The plan says "The database schema changes, so a migration runs." The report says "A database migration ran." `alembic current` prints `rt01 (head)`. The commit stays until you put everything back, whose first step takes the table out.
- [ ] A commit that changes a command's description makes the report say the command list differs from the last sync and to run `/dev sync`. After `/dev sync`, the next report says the list matches.
  - Do: 1. Push commit D, run `/dev update`, and start the bot again. 2. Run `/dev sync`. 3. Push commit A, run `/dev update`, and start the bot again.
  - Expect: The first report ends "The command list differs from the last sync. Run `/dev sync`." `/dev sync` replies with a green "Commands synced" card that says "No commands were added or removed." The second report ends "The command list matches the last sync."
- [ ] On a machine with no service manager, a successful update stops the bot. Started by hand, it posts the report.
  - Do: Any update in the items above on the dev bot. After the second card, wait without touching the terminal, then start the bot with `uv run python -m rsc --debug`.
  - Expect: The process exits by itself after the second card, and `echo $?` in that terminal prints `0`. Nothing starts it. The start by hand posts the report.

Refusals. Each is a red card, the checkout stays on its commit, and the bot keeps running. After each, `git -C ~/dev/rsc-live-test log -1 --oneline` shows the same commit as before the item, and the bot answers commands:

- [ ] A tracked file edited on the host, or an untracked file that git does not ignore, gives "Not updated. The checkout has changes that are not committed" with the files listed.
  - Do: 1. `echo release-test >> ~/dev/rsc-live-test/README.md` 2. `touch ~/dev/rsc-live-test/release-test-notes.txt` 3. Run `/dev update`. Afterwards run `git -C ~/dev/rsc-live-test checkout -- README.md` and `\rm -f ~/dev/rsc-live-test/release-test-notes.txt`.
  - Expect: "Not updated. The checkout has changes that are not committed, and an update could overwrite them." followed by a code block with ` M README.md` and `?? release-test-notes.txt`. The edited `README.md` still holds your line until you restore it.
- [ ] After `git checkout --detach` on the host, the reply is "Not updated. The checkout is on a detached HEAD".
  - Do: Run `git -C ~/dev/rsc-live-test checkout --detach`, which changes no file, then `/dev update`. Afterwards run `git -C ~/dev/rsc-live-test switch release-test`.
  - Expect: "Not updated. The checkout is on a detached HEAD, so there is no branch to follow. Check out a branch on the host first."
- [ ] With a commit on the host that `origin` does not have, the reply is "Not updated. History diverged."
  - Do: Run `git -C ~/dev/rsc-live-test commit --allow-empty -m "Release test: a commit only on the host"`, then `/dev update`. Afterwards run `git -C ~/dev/rsc-live-test reset --hard HEAD~1`, which drops only that empty commit.
  - Expect: "Not updated. History diverged. `release-test` is at `<the empty commit>`, which `origin/release-test` at `<the commit before it>` does not contain, so it cannot be fast-forwarded. Fix the checkout on the host."
- [ ] With `origin` set to an address that cannot be reached, the reply is "Not updated. `git fetch` failed" with the end of git's output.
  - Do: Run `git -C ~/dev/rsc-live-test remote set-url origin ~/rsc-release-test/gone.git`, then `/dev update`. Afterwards run `git -C ~/dev/rsc-live-test remote set-url origin https://github.com/RSC-NA/rsc.git`.
  - Expect: "Not updated. `git fetch` failed and nothing was changed." followed by a code block with git's error, which names `gone.git`.
- [ ] With `uv` taken off the bot's `PATH`, the reply names `uv` and says an update needs `git` and `uv`.
  - Do: 1. Run `command -v uv git` and note the folders. 2. Stop the bot. 3. In `~/dev/rsc-live-test`, start it with a `PATH` that holds the folder of `git` and not the folder of `uv`. When `uv` is in `~/.local/bin` and `git` in `/usr/bin`, that is `env PATH=/usr/bin:/bin .venv/bin/python -m rsc --debug`. 4. Run `/dev update`. Afterwards stop the bot and start it the usual way.
  - Expect: "Not updated. `uv` is not on the bot's `PATH`. An update needs `git` and `uv`." Nothing new on the branch is needed, because the bot looks for both programs before it fetches.
- [ ] A commit that changes `.python-version` is refused. The reply says `uv sync` would rebuild the virtual environment the bot is running from, and to stop the bot, run `git pull` and `uv sync --locked`, and start the bot. `uv` was not run and `.venv` is untouched.
  - Do: 1. Run `stat -c %y ~/dev/rsc-live-test/.venv/pyvenv.cfg`. 2. Push commit E and run `/dev update`. 3. Run the `stat` command again. 4. Revert commit E.
  - Expect: "Not updated. `origin/release-test` at `<commit E>` changes `.python-version`, and `uv sync` would rebuild the virtual environment the bot is running from. Update on the host instead. Stop the bot, run `git pull` and `uv sync --locked`, then start the bot." Both `stat` lines print the same time.

Failed steps. Each is a red card that names the step and shows the end of its output. `git log -1` on the host shows the old commit, `git status` is clean, and the bot still answers commands. Check with `git -C ~/dev/rsc-live-test log -1 --oneline` and `git -C ~/dev/rsc-live-test status --short`, then revert the item's commit:

- [ ] A commit whose `uv.lock` does not match `pyproject.toml` fails at `uv sync --locked` and is rolled back.
  - Do: Push commit F and run `/dev update`. Then revert commit F.
  - Expect: The plan says dependencies change. The second card is red, "The update failed at `uv sync --locked` and was rolled back to `<old>`. The bot is still running the code it had.", followed by uv's complaint about the lock file. The checkout is on `<old>` and clean.
- [ ] A commit with a syntax error in a feature module fails at `python -m rsc --check` and is rolled back.
  - Do: Push commit G and run `/dev update`. Then revert commit G.
  - Expect: A red card, "The update failed at `python -m rsc --check` and was rolled back to `<old>`. The bot is still running the code it had.", with `SyntaxError` in the output. The checkout is on `<old>` and clean.
- [ ] A commit with a migration that raises fails at `alembic upgrade head` and is rolled back.
  - Do: After commit C has landed, push commit H and run `/dev update`. Then revert commit H, and run `env "$(grep '^DATABASE_URL=' .env)" .venv/bin/alembic current` in the clone.
  - Expect: A red card, "The update failed at `alembic upgrade head` and was rolled back to `<old>`. The bot is still running the code it had.", with `RuntimeError: release test: this migration fails` in the output. `alembic current` still prints `rt01 (head)`.
- [ ] No reply or log line shows the bot token or the database password.
  - Do: After the items above, read every card in the channel. Then, in `~/dev/rsc-live-test`, run `grep -cF -f <(grep -E '^(DISCORD_TOKEN|POSTGRES_PASSWORD)=' .env | cut -d= -f2-) logs/rsc.log`. It compares the log with the two values without printing them.
  - Expect: No card holds the token or a password. A card shows `[redacted]` where a program printed one. The `grep` prints `0`.

Builds that do not start. The old build posts a red card that mentions the owner who ran the command:

- [ ] A build that passes the check and crashes on every start gets two start attempts. The third start puts the old commit back, and the report says "failed to start and was rolled back", with the reason "It did not come up in 2 starts." and the last error.
  - Do: 1. Push commit J and run `/dev update`. Every step passes and the bot stops. 2. Start the bot by hand four times with `uv run python -m rsc --debug`, one after the other. Each start counts, which is what systemd's restarts do. 3. Revert commit J.
  - Expect: Starts 1 and 2 log `The bot stopped on an error.` with `RuntimeError: this build cannot start` and exit. Start 3 prints `rsc update guard: The update to <new> was rolled back to <old>. It did not come up in 2 starts.` and exits. Start 4 runs the old build and posts a red card, "@you The update to `<new>` failed to start and was rolled back to `<old>`.", "Reason: It did not come up in 2 starts." and "Last error: `RuntimeError: this build cannot start`". The checkout is on `<old>` and clean.
  - Needs: Under systemd the starts are automatic. Section 11 runs this there.
- [ ] A build that needs a process setting the host does not have is rolled back on its first start, and the service manager then starts the old build.
  - Do: 1. Push commit K and run `/dev update`. The bot stops. 2. Start it with `uv run python -m rsc --debug`, then run `echo $?`. 3. Start it again, which is what the service manager does. 4. Revert commit K.
  - Expect: Start 1 prints "Cannot start the bot. RELEASE_TEST_SETTING is not set. Fix the environment or the .env file, as docs/configuration.md describes.", then `rsc update guard: The update to <new> was rolled back to <old>.` with the same text as the reason, and exits with `1`, not `2`. Start 2 runs the old build and posts a red card, "@you The update to `<new>` failed to start and was rolled back to `<old>`." with "Reason: Cannot start the bot. RELEASE_TEST_SETTING is not set." and the rest of that line.
- [ ] A build whose `RSC` cog fails to load at a real start is rolled back on that first start.
  - Do: 1. Push commit L and run `/dev update`. The check passes and the bot stops. 2. Start it with `uv run python -m rsc --debug`. 3. Start it again. 4. Revert commit L.
  - Expect: Start 1 logs "The RSC cog failed to load on the updated code. The update was rolled back and the bot is stopping." and exits. Start 2 runs the old build with its cog and posts a red card that says the update "failed to start and was rolled back", with "Reason: The RSC cog failed to load. Extension 'rsc.cog' raised an error: RuntimeError: release test: the cog fails at a real start".
- [ ] The bot killed with `kill -9` while an update step runs, such as `uv sync`, is put back on the old commit by its next start, and the report says the update "did not finish and was rolled back".
  - Do: 1. Push commit I and run `/dev update`. Commit I holds the update in its check step for 90 seconds, which leaves time to act. 2. In another terminal, run `pgrep -af 'python -m rsc'`. It lists the bot, the `uv run` that started it and the `--check` process. 3. Run `kill -9 <PID>` on the bot's own line, the one that ends in `--debug` and does not start with `uv`. 4. Wait until `pgrep -af 'rsc --check'` prints nothing. The step's process is not killed with the bot and runs out its 90 seconds. 5. Start the bot, then start it again. 6. Revert commit I.
  - Expect: Start 1 prints `rsc update guard: The update to <new> was rolled back to <old>. The bot stopped while the update was being applied.` and exits. Start 2 posts a red card, "@you The update to `<new>` did not finish and was rolled back to `<old>`." with "Reason: The bot stopped while the update was being applied." The checkout is on `<old>` and clean.
  - Needs: Under systemd, `sudo kill -9 "$(systemctl show -p MainPID --value rsc-bot.service)"` while the steps run. systemd stops the step's processes with the bot and does both starts itself.
- [ ] With the bot's permission to post in the channel removed before the restart, the report is written to `rsc.log` and the bot runs normally.
  - Do: 1. Push commit A and run `/dev update`. 2. When the bot has stopped, open that channel's settings and turn off Send Messages for the bot's role or the bot. 3. Start the bot. 4. Run `grep -A3 'The update report could not be posted' logs/rsc.log` in the clone. 5. Turn the permission back on. A channel override does not limit a role with Administrator, so if the bot's role has Administrator, use a channel where it does not, or take Administrator off for the test.
  - Expect: No card is posted. `rsc.log` has an `ERROR` line, `The update report could not be posted to channel <channel ID>. It said:` followed by the report text and a traceback. The bot connects and answers commands, and `ls state` lists no `pending_update.json`, so no later start posts the report.

## 11. Deployment files

The automated tests cover the unit file as text, the compose file as Docker resolves it, the backup script with stand-ins for `docker` and `gcloud`, `/healthz` and the schema check. None of them starts a real systemd unit, uploads to the bucket or logs in to Discord. The checks below are the first that do. Run the unit checks on a machine with systemd where you have `sudo`. A staging host or a virtual machine is enough. The dev box runs systemd under WSL (`ps -p 1 -o comm=` prints `systemd`), so it can run them too, with the dev bot stopped first. [docs/deployment.md](../../deployment.md) has every command, and each item names the part of it that it exercises.

If the machine's bot uses the same token as the dev bot, stop the dev bot first, and keep it stopped while this section runs. Two bots on one token answer every command twice. For the items that need new commits, set up a scratch repository for the machine's checkout as section 10's Before you start does, with `~/repos/rsc` in place of `~/dev/rsc-live-test` and the branch the checkout follows in place of `migrate-off-red`. Push test commits there, never to GitHub.

Automated, on the release commit:

- [x] `python3 -I docs/plans/red-migration/tools/mutate_deploy.py --image` reports every mutation as caught.
  - Do: In `~/dev/rsc-migrate-off-red`, with `git status --short` printing nothing, run `python3 -I docs/plans/red-migration/tools/mutate_deploy.py --image`, then `echo $?`. It rewrites files while it runs and puts each back, so do not edit the worktree until it ends.
  - Expect: Every result line starts with `CAUGHT:`, the last line is `<n>/<n> caught`, and `echo $?` prints `0`. A line that starts with `SURVIVED:` is a failure. `git status --short` prints nothing afterwards.
  - Needs: Docker, for the image mutations.
  - Run by Claude, 2026-12-03, on f0b2735: In a fresh clone. Every result line was `CAUGHT:`, the last line was `67/67 caught`, `echo $?` printed `0`, and `git status --short` printed nothing afterwards. Run it once more on the final commit if more commits land before release.
- [x] `systemd-analyze verify deploy/rsc-bot.service` exits 0 and prints no line that names `rsc-bot.service`.
  - Do: In a checkout of the release commit, run `systemd-analyze verify deploy/rsc-bot.service; echo "exit $?"`.
  - Expect: `exit 0`. Lines about other units may appear and are not about this one.
  - Needs: systemd.
  - Run by Claude, 2026-12-03, on f0b2735: `exit 0`. The only line printed was about `snapd.service`.
- [x] `docker build -t rsc-bot . && scripts/check_image.sh rsc-bot` ends with `check_image: rsc-bot passed`.
  - Do: In `~/dev/rsc-migrate-off-red`, run `docker build -t rsc-bot . && scripts/check_image.sh rsc-bot`. It logs in to nothing.
  - Expect: The last line is `check_image: rsc-bot passed`.
  - Needs: Docker.
  - Run by Claude, 2026-12-03, on f0b2735: Built under the tag `rsc-bot-claude-check`, so no image of yours was replaced. Last line `check_image: rsc-bot-claude-check passed`.
- [x] The `image` job is green in CI.
  - Do: Open the pull request's checks on GitHub, or run `gh pr checks <pull request number>`.
  - Expect: The `image` check has passed on the release commit.
  - Needs: The branch pushed to GitHub with its pull request open.
  - Run by Claude, 2026-12-03, on f0b2735: `gh pr checks 66` shows `image`, `lint`, `runtime`, `test` and `typing` passed on f0b2735.

The systemd unit:

- [ ] Following "Install from nothing" in the deployment guide from step 1 on a clean user account ends with a running bot.
  - Do: Follow [Install from nothing](../../deployment.md#install-from-nothing) steps 1 to 8 as a user that has never run the bot. Step 1 clones `master`. Until the branch is merged, run `git -C ~/repos/rsc switch migrate-off-red` right after the clone and before `uv sync`. Use the staging token in `.env`.
  - Expect: Each step prints what the guide says. Step 8 prints `active`, then `{"status": "ok", "failed": []} 200` once the bot is connected.
  - Needs: systemd and `sudo`, Docker, a clean user account, and the branch on GitHub.
- [ ] After `sudo cp` and the two edits, `git status` in the checkout is clean.
  - Do: After step 6 of Install from nothing, run `git -C ~/repos/rsc status --short`.
  - Expect: It prints nothing. The edits are in `/etc/systemd/system/rsc-bot.service` only.
  - Needs: The machine from the item above.
- [ ] `systemctl is-active rsc-bot.service` prints `active`, and `systemctl show rsc-bot.service -p MainPID` names a `python -m rsc` process that runs as the bot's user.
  - Do: Run `systemctl is-active rsc-bot.service`, then `ps -o user=,args= -p "$(systemctl show -p MainPID --value rsc-bot.service)"`.
  - Expect: `active`, then one line with the bot's user and `.venv/bin/python -m rsc`.
  - Needs: systemd.
- [ ] `/var/lib/rsc-bot` and `/var/log/rsc-bot` exist, belong to the bot's user and have mode 0700. `rsc.log` is in the log folder, with mode 0600. No `llm-debug.log` is there, because the unit does not start the bot in debug mode.
  - Do: Run `ls -ld /var/lib/rsc-bot /var/log/rsc-bot` and `ls -l /var/log/rsc-bot` as the bot's user.
  - Expect: Both folders show `drwx------` and the bot's user. The listing has `rsc.log` with `-rw-------` and no `llm-debug.log`.
  - Needs: systemd.
- [ ] `journalctl -u rsc-bot.service` shows the same lines as `rsc.log`, as plain text.
  - Do: Run `journalctl -u rsc-bot.service -n 20 --no-pager` and `tail -n 20 /var/log/rsc-bot/rsc.log`.
  - Expect: The same records in both. The journal lines have no colour codes and no box drawing, because stdout is not a terminal under the unit.
  - Needs: systemd.
- [ ] `sudo systemctl stop rsc-bot.service` logs "Stop signal received. Closing the bot." and the unit ends as inactive, not failed.
  - Do: Run `sudo systemctl stop rsc-bot.service`, `systemctl is-active rsc-bot.service` and `journalctl -u rsc-bot.service -n 20 --no-pager`. Then `sudo systemctl start rsc-bot.service`.
  - Expect: `is-active` prints `inactive`. The journal has `Stop signal received. Closing the bot.` and no traceback.
  - Needs: systemd and `sudo`.
- [ ] `sudo kill -9` on the bot's process is followed by a new start about 5 seconds later.
  - Do: Run `sudo kill -9 "$(systemctl show -p MainPID --value rsc-bot.service)"`, wait 10 seconds, then `systemctl status rsc-bot.service --no-pager`.
  - Expect: The unit is `active (running)` with a new main PID and a start time about 5 seconds after the kill.
  - Needs: systemd and `sudo`.
- [ ] With `DISCORD_TOKEN` removed from `.env`, a start prints the one line that names it and the unit stays stopped, with no restart loop. `systemctl status` shows exit code 2.
  - Do: 1. `sudo systemctl stop rsc-bot.service` 2. In `~/repos/rsc`, `sed -i 's/^DISCORD_TOKEN=/#DISCORD_TOKEN=/' .env`, which keeps the file's mode. 3. `sudo systemctl start rsc-bot.service`, wait 15 seconds, then `systemctl status rsc-bot.service --no-pager`. 4. Put it back with `sed -i 's/^#DISCORD_TOKEN=/DISCORD_TOKEN=/' .env` and start the unit.
  - Expect: The journal has one line, "Cannot start the bot. DISCORD_TOKEN is not set. Fix the environment or the .env file, as docs/configuration.md describes." `systemctl status` shows `status=2` and the unit is not running. No second start follows.
  - Needs: systemd and `sudo`.
- [ ] `/dev update` with nothing new replies "Already up to date." This proves the unit's `PATH` reaches `git` and `uv`. A reply that names `uv` means `${HOME}` in `ExecStart=` did not resolve to the user's home.
  - Do: Run `/dev update` in a channel of the machine's bot's server.
  - Expect: A green card, "Already up to date. `<branch>` is at `<commit>`." A red card that says "Not updated. `uv` is not on the bot's `PATH`." fails this item.
  - Needs: The systemd machine.
- [ ] A `/dev update` with new commits restarts the bot under systemd and posts the report, and `.venv/bin/python -c "import pytest"` still fails afterwards, which shows `UV_NO_DEV=1` reached `uv sync`.
  - Do: Push commit A from section 10 to the machine's scratch repository and run `/dev update`. After the report, run `~/repos/rsc/.venv/bin/python -c "import pytest"`.
  - Expect: The plan ends "The bot restarts when every step passes." The second card is "Every step passed. Restarting on `<commit>` now. The report follows in this channel." systemd starts the bot, and the green report follows with no action from you. The Python command fails with `ModuleNotFoundError: No module named 'pytest'`. This is section 10's systemd wording check too.
  - Needs: The systemd machine and its scratch repository.
- [ ] A `/dev update` to a build that crashes on every start is rolled back on the third start, and the unit is active on the old commit afterwards, not failed. This is the check that no start limit stops the rollback.
  - Do: Push commit J from section 10, run `/dev update`, and follow `journalctl -u rsc-bot.service -f`. After the report, run `systemctl is-active rsc-bot.service` and `git -C ~/repos/rsc log -1 --oneline`. Revert commit J.
  - Expect: Two starts end with `The bot stopped on an error.`, the third prints `rsc update guard: The update to <new> was rolled back to <old>. It did not come up in 2 starts.`, and the next start runs the old build. The red report says the update "failed to start and was rolled back". `is-active` prints `active`, and `git log` shows `<old>`.
  - Needs: The systemd machine and its scratch repository.
- [ ] `sudo systemctl restart rsc-bot.service` five times in ten seconds leaves the unit active.
  - Do: Run `for i in 1 2 3 4 5; do sudo systemctl restart rsc-bot.service; done; systemctl is-active rsc-bot.service`.
  - Expect: The last line is `active`. The unit is not `failed`, because `StartLimitIntervalSec=0` sets no start limit.
  - Needs: systemd and `sudo`.
- [ ] After a host reboot, the database container and the bot both come back by themselves. The journal may show one or two failed starts before PostgreSQL accepts connections.
  - Do: Run `sudo reboot`. When the host is back, run `systemctl is-active rsc-bot.service`, `docker compose ps db` in `~/repos/rsc`, `curl -s -w ' %{http_code}\n' localhost:8008/healthz` and `journalctl -u rsc-bot.service -b --no-pager | tail -n 40`.
  - Expect: `active`, the database `Up` and `(healthy)`, and `{"status": "ok", "failed": []} 200`. The journal may end one or two early starts with a database connection error, each followed by a start 5 seconds later.
  - Needs: A host you may reboot.

The schema check:

- [ ] With the bot stopped, pointing `DATABASE_URL` at an empty database and starting the unit prints one line that says to run `alembic upgrade head`, and the unit stays stopped with exit code 2.
  - Do: Run these in `~/repos/rsc`. 1. `sudo systemctl stop rsc-bot.service` 2. `docker compose exec -T db createdb -U rsc rsc_empty` 3. `sed -i '/^DATABASE_URL=/s|/rsc$|/rsc_empty|' .env` 4. `sudo systemctl start rsc-bot.service`, wait 15 seconds, then `systemctl status rsc-bot.service --no-pager` and `journalctl -u rsc-bot.service -n 5 --no-pager`.
  - Expect: "Cannot start the bot. The database schema is at no revision and this code needs 0001. Run `alembic upgrade head` in the checkout with DATABASE_URL set, as docs/deployment.md describes, then start the bot." `systemctl status` shows `status=2` and no restart follows.
  - Needs: systemd and `sudo`.
- [ ] After `alembic upgrade head`, the unit starts.
  - Do: Still pointed at `rsc_empty`, run `env "$(grep '^DATABASE_URL=' .env)" .venv/bin/alembic upgrade head` and `sudo systemctl start rsc-bot.service`. Then put it back. 1. `sudo systemctl stop rsc-bot.service` 2. `sed -i '/^DATABASE_URL=/s|/rsc_empty$|/rsc|' .env` 3. `docker compose exec -T db dropdb -U rsc rsc_empty` 4. `sudo systemctl start rsc-bot.service`.
  - Expect: `alembic` prints nothing and exits 0. `systemctl is-active rsc-bot.service` prints `active`. The bot runs with no server settings until you put it back, which is expected on an empty database.
  - Needs: systemd and `sudo`.
- [ ] After a `/dev update` that adds a migration is rolled back, the old build starts and logs one line that begins "The database schema is at".
  - Do: In the scratch repository's second clone, make commit C and commit K of section 10 as one commit, push it, and run `/dev update`. The migration runs, and the first start stops on the missing setting and rolls back. Afterwards put the database back with `docker compose exec -T db psql -U rsc -d rsc -c "DROP TABLE release_test_demo; UPDATE alembic_version SET version_num = '0001';"` in `~/repos/rsc`, and revert the commit.
  - Expect: The red report says the update "failed to start and was rolled back". The old build's log has one line, "The database schema is at rt01, which is newer than this code's 0001. That is what a rollback leaves. Migrations only add, so the bot runs on it." After the clean-up, `env "$(grep '^DATABASE_URL=' .env)" .venv/bin/alembic current` prints `0001 (head)`.
  - Needs: The systemd machine and its scratch repository. The dev bot can run it too, with two starts by hand and `-p rsc-migrate-off-red` on the `docker compose` command.

`/healthz`:

- [x] `curl -s -w ' %{http_code}\n' localhost:8008/healthz` prints `{"status": "ok", "failed": []} 200` once the bot is connected.
  - Do: On the host, after the log has `Finished preparing caches.`, run `curl -s -w ' %{http_code}\n' localhost:8008/healthz`.
  - Expect: `{"status": "ok", "failed": []} 200`.
  - Run by Claude, 2026-12-03, on f0b2735: On the dev bot, not a host. It printed `{"status": "ok", "failed": []} 200`.
- [ ] In the first seconds after a start it prints a `503` that names `gateway`.
  - Do: Run `sudo systemctl restart rsc-bot.service; for i in $(seq 20); do curl -s -w ' %{http_code}\n' localhost:8008/healthz; sleep 1; done`.
  - Expect: A few lines of ` 000` while nothing listens, then `{"status": "unavailable", "failed": ["gateway"]} 503`, then `{"status": "ok", "failed": []} 200`.
  - Needs: systemd and `sudo`. On the dev bot, start it by hand and run the loop in a second terminal.
- [ ] With `docker compose stop db`, it prints a `503` that names `database` within about 2 seconds. Settings commands still answer. After `docker compose start db` it prints `200` again with no restart of the bot.
  - Do: Run these in `~/repos/rsc`. 1. `docker compose stop db` 2. `curl -s -w ' %{http_code}\n' localhost:8008/healthz` 3. Run `/rsc settings` in Discord. 4. `docker compose start db`, wait 15 seconds, and run the `curl` again.
  - Expect: Step 2 prints `{"status": "unavailable", "failed": ["database"]} 503` within about 2 seconds. `/rsc settings` answers. Step 4 prints `{"status": "ok", "failed": []} 200`, and `systemctl status` shows the same main PID as before.
  - Needs: On the dev bot, add `-p rsc-migrate-off-red` to both `docker compose` commands.
- [ ] The reply holds no guild name, ID or count.
  - Do: Read the replies from the three items above.
  - Expect: Each holds only `status` and `failed`.
  - Partly run by Claude, 2026-12-03, on f0b2735: The `200` reply held only `status` and `failed`. Still open: the two `503` replies, which were not produced here.

The database container and the network:

- [x] `docker compose up -d db` starts only `rsc-bot-db-1`. `docker compose config --services` lists only `db`.
  - Do: In `~/repos/rsc`, run `docker compose up -d db`, `docker compose ps` and `docker compose config --services`.
  - Expect: `docker compose ps` lists `rsc-bot-db-1` alone, and `config --services` prints `db` alone.
  - Run by Claude, 2026-12-03, on f0b2735: `config --services` printed `db` alone. `up -d db` under a throwaway project name started `rsc-rehearsal-db-1` alone. Not run under the name `rsc-bot`, because port 5432 on this box belongs to another PostgreSQL.
- [ ] `docker volume ls` shows `rsc-bot_pgdata`. In a copy of the checkout under another folder name, `docker compose config` still begins with `name: rsc-bot`.
  - Do: Run `docker volume ls | grep pgdata`. Then `git clone --quiet ~/repos/rsc ~/rsc-name-check && cd ~/rsc-name-check && POSTGRES_PASSWORD=x docker compose config | head -1`, and afterwards `\rm -rf ~/rsc-name-check`. The copy has no `.env`, and compose refuses to read the file without `POSTGRES_PASSWORD`, so the command passes a dummy value.
  - Expect: `rsc-bot_pgdata`, then `name: rsc-bot`.
  - Partly run by Claude, 2026-12-03, on f0b2735: The second half only. A clone under another folder name still printed `name: rsc-bot`. Still open: the volume name, which needs the host's database.
- [ ] `ss -ltn | grep -E ':(8008|5432)\b'` shows only `127.0.0.1:` and `[::1]:` addresses.
  - Do: Run `ss -ltn | grep -E ':(8008|5432)\b'` on the host while the bot and the database run.
  - Expect: Every local address starts with `127.0.0.1:` or `[::1]:`.
  - Partly run by Claude, 2026-12-03, on f0b2735: On the dev box, 8008 listens on `127.0.0.1` only, and the throwaway database published `127.0.0.1:15432` only. Still open on the host.
- [ ] From another machine, `curl http://<host address>:8008/healthz` and a connection to port 5432 are both refused.
  - Do: From another machine on the same network, run `curl -s -m 5 http://<host address>:8008/healthz; echo "exit $?"` and `nc -zv -w 5 <host address> 5432`.
  - Expect: `curl` prints no reply and a non-zero exit. `nc` reports the connection refused or timed out.
  - Needs: A second machine that can reach the host.
- [ ] `stat -c '%a %U' ~/repos/rsc/.env` prints `600` and the bot's user.
  - Do: Run `stat -c '%a %U' ~/repos/rsc/.env`.
  - Expect: `600 <the bot's user>`.

Backups:

- [ ] `scripts/db_backup.sh` exits 0, writes `~/backup/rsc_bot_db.dump` with mode 0600, and uploads it. `gcloud storage ls -l gs://rsc-storage-bucket/rsc_bot_db.dump` shows the new object. The upload was never run during development, because the dev box has no `gcloud`.
  - Do: Off production, send the upload to an object of its own, so it never replaces production's dump. Run `mkdir -p -m 700 ~/backup`, then `RSC_BACKUP_OBJECT=gs://rsc-storage-bucket/rsc_bot_db-staging.dump ~/repos/rsc/scripts/db_backup.sh; echo "exit $?"`, `ls -l ~/backup/rsc_bot_db.dump` and `gcloud storage ls -l gs://rsc-storage-bucket/rsc_bot_db-staging.dump`. Afterwards run `gcloud storage rm gs://rsc-storage-bucket/rsc_bot_db-staging.dump`.
  - Expect: `exit 0`, the dump with `-rw-------`, and one object with this minute's time. Without `gcloud` the script writes the dump and then exits non-zero.
  - Needs: `gcloud` signed in with write access to the bucket.
  - Partly run by Claude, 2026-12-03, on f0b2735: Without `gcloud`, against a throwaway database. The dump and one dated copy were written with mode 600, then the script stopped at `gcloud: command not found` with exit 127, as Expect says. Still open: the upload.
- [ ] The cron line runs it, and `~/backup/db_backup.log` shows the run.
  - Do: Run `date`. With `crontab -e`, add a line for two minutes ahead, `<minute> <hour> * * * RSC_BACKUP_OBJECT=gs://rsc-storage-bucket/rsc_bot_db-staging.dump $HOME/repos/rsc/scripts/db_backup.sh >> $HOME/backup/db_backup.log 2>&1`. After that minute, run `tail -5 ~/backup/db_backup.log` and `ls -l ~/backup/rsc_bot_db.dump`. Remove the line afterwards.
  - Expect: The dump has the cron run's time and the log shows no error. A log line that says `docker` or `gcloud` was not found means cron's `PATH` lacks it.
  - Needs: `gcloud` signed in, as above.
- [x] With the database container stopped, the script exits non-zero and the previous dump is unchanged (compare `sha256sum` before and after).
  - Do: Run these in `~/repos/rsc`. 1. `sha256sum ~/backup/rsc_bot_db.dump` 2. `docker compose stop db` 3. `RSC_BACKUP_OBJECT=gs://rsc-storage-bucket/rsc_bot_db-staging.dump scripts/db_backup.sh; echo "exit $?"` 4. `sha256sum ~/backup/rsc_bot_db.dump` 5. `docker compose start db`.
  - Expect: A non-zero exit, and the same hash in steps 1 and 4. No `rsc_bot_db.dump.*` part file is left in `~/backup`.
  - Run by Claude, 2026-12-03, on f0b2735: Against a throwaway database. The script printed `service "db" is not running` and exited 1. The dump's `sha256sum` was the same before and after, and no part file was left.
- [x] "Check that a dump restores" in the deployment guide loads the dump into `rsc_restore`, and the settings rows are there.
  - Do: Run the four commands of [Check that a dump restores](../../deployment.md#check-that-a-dump-restores) in `~/repos/rsc`. The bot keeps running.
  - Expect: `pg_restore` prints nothing. The `SELECT` lists one row for each guild and settings kind. `dropdb` removes `rsc_restore`.
  - Run by Claude, 2026-12-03, on f0b2735: Against a throwaway database that held the imported production settings. `pg_restore` printed nothing and exited 0, `guild_settings` in `rsc_restore` had 19 rows, and `dropdb` removed it. I counted the rows instead of listing them.
- [ ] The full restore in the guide, run on staging, brings back a setting that was changed after the dump to its dumped value.
  - Do: Never on production. 1. Note a setting in `/rsc settings`, such as the time zone. 2. Take a dump as in the first Backups item. 3. Change the setting, for example `/rsc timezone timezone:America/Chicago`. 4. Follow [Restore](../../deployment.md#restore) steps 2 and 3. 5. Run `/rsc settings`.
  - Expect: The setting shows its value from step 1. The bot starts with no schema error.
  - Needs: A staging host with systemd and `sudo`.
- [ ] The Red backup, `scripts/bot_backup.sh`, still runs from its own cron line.
  - Do: On the production host, run `crontab -l | grep bot_backup.sh` and `ls -l ~/backup/rsc_bot_backup.tar.gz`.
  - Expect: The cron line is there, and the archive has today's date, or yesterday's before the line's time of day.
  - Needs: Production.

The bot in a container. Run these on staging with the unit stopped, never beside a running bot on the same token. Before the first item, run `sudo systemctl disable --now rsc-bot.service`. When the last one is done, run `docker compose --profile bot rm -sf bot` and `sudo systemctl enable --now rsc-bot.service`:

- [ ] `docker compose --profile bot up -d --build` starts `rsc-bot-bot-1`, and `docker compose --profile bot ps` shows it `healthy` once the bot is connected.
  - Do: In `~/repos/rsc`, run `docker compose --profile bot up -d --build`, wait two minutes, and run `docker compose --profile bot ps`.
  - Expect: `rsc-bot-db-1` and `rsc-bot-bot-1` are listed, and the bot shows `(healthy)`. The health check allows 90 seconds before it counts.
  - Needs: Staging with Docker.
- [ ] Against an empty database, the container migrates it and then starts.
  - Do: 1. `docker compose --profile bot stop bot` 2. Start a second project with a database of its own, `POSTGRES_PORT=15433 docker compose -p rsc-container-test --profile bot up -d --build`. 3. Wait two minutes, then run `docker compose -p rsc-container-test --profile bot ps` and `docker compose -p rsc-container-test --profile bot exec bot alembic current`. 4. Remove it with `docker compose -p rsc-container-test --profile bot down -v`, and start the first bot again with `docker compose --profile bot start bot`.
  - Expect: `rsc-container-test-bot-1` shows `(healthy)`, and `alembic current` prints `0001 (head)`. The bot runs with no server settings, which is expected on an empty database.
  - Needs: Staging with Docker. Only one of the two bots may run at a time.
- [ ] `docker compose --profile bot exec bot id` shows uid 10001, not root.
  - Do: Run `docker compose --profile bot exec bot id`.
  - Expect: `uid=10001(rsc)`.
- [ ] `ss -ltn` on the host shows the bot's port on `127.0.0.1` only, and the website's webhook still reaches it.
  - Do: Run `ss -ltn | grep 8008` and `curl -s 'localhost:8008/combines_open?guild_id=<test server ID>'` on the host.
  - Expect: The listener is `127.0.0.1:8008`. `curl` prints `{"lobbies": [...]}`. A real webhook needs the website on the same host.
  - Needs: The website on the same host, for the webhook part.
- [ ] `/dev update` in Discord replies that the bot is not running from a git checkout and is updated with a new image.
  - Do: Run `/dev update`.
  - Expect: A red card, "Not updated. The bot is not running from a git checkout, so it cannot update itself. A bot in a container is updated by pulling or building a new image and starting the container again."
- [ ] `docker compose --profile bot stop bot` logs "Stop signal received. Closing the bot." and the container exits with code 0.
  - Do: Run `docker compose --profile bot stop bot`, `docker compose --profile bot logs --tail 10 bot` and `docker compose --profile bot ps -a bot`.
  - Expect: The log has `Stop signal received. Closing the bot.` and no traceback. `ps -a` shows `Exited (0)`.
- [ ] After `docker compose --profile bot up -d --force-recreate bot`, `/logs tail` still shows lines from before, which shows that the log volume persists.
  - Do: Run `docker compose --profile bot up -d --force-recreate bot`, wait for `(healthy)`, then `/logs tail` in Discord.
  - Expect: The tail shows the `Stop signal received. Closing the bot.` line from the item above, and the new start after it.

## 12. Cutover rehearsal

Run [Move the production bot off Red-DiscordBot](../../migration-from-red.md) once from top to bottom, then its rollback, on a staging host. Never on the production host, because the rehearsal's database would make the real import refuse to write. The four import items can run on the dev box, because they start no bot. The rest need systemd and `sudo`, Docker, and a Red instance that runs `master` from before the merge under a unit of its own.

Use the staging or dev token. Stop the dev bot whenever the rehearsal starts a bot on the same token, because two bots on one token answer every command twice. Replace `rscbot2`, its data path, its unit `red2@rscbot2.service` and the `!` prefix with the rehearsal instance's own. Below they are written `<instance>`, `<red unit>` and `<prefix>`. The dev instance is `rsc` and its prefix is `?`. The guide's commands write the production owner ID into `.env`. Put your own in its place. The guide clones `master`. Until the branch is merged, run `git switch migrate-off-red` in each new clone before `uv sync`. Each item names the part of the guide it rehearses.

The import, with production's data. The guild IDs in production's export are not the staging bot's servers, so these run against a throwaway database and no bot. Run them in a clone of the release commit with its environment built (`uv sync --locked --no-dev`), called the import checkout below. When the four are done, run `docker compose -p rsc-rehearsal down -v` in the import checkout and `\rm -rf ~/rsc-rehearsal`, because the settings file holds every server's API keys:

- [x] Extract `cogs/RSC/settings.json` from a fresh production backup into a folder with mode 0700. Run "Prepare without downtime" step 6 on it. The dry run reports `unaccounted 0`, `anomaly 0`, and only the two `LLM` keys as stale.
  - Do: 1. Copy production's latest Red backup, `~/backup/rsc_bot_backup.tar.gz` or `gs://rsc-storage-bucket/rsc_bot_backup.tar.gz`, into a new folder made with `install -d -m 700 ~/rsc-rehearsal`. 2. In that folder, take out only the settings file and delete the archive with `(umask 077 && tar -xzOf rsc_bot_backup.tar.gz "$(tar -tzf rsc_bot_backup.tar.gz | grep 'cogs/RSC/settings.json$' | head -1)" > settings.json) && \rm -f rsc_bot_backup.tar.gz`. 3. In the import checkout, run `.venv/bin/python scripts/import_red_settings.py ~/rsc-rehearsal/settings.json`.
  - Expect: The report starts `leaf keys stored: <n>`, with `anomaly 0` and `unaccounted 0`. `stale` is `2`, and the stale keys are `LLM[<guild ID>].SimilarityCount` and `LLM[<guild ID>].SimilarityThreshold`. It ends with `anomalies (0):` and prints no value.
  - Needs: Access to production's backup, on the host or in the bucket.
  - Run by Claude, 2026-12-03, on f0b2735: From your 2026-12-01 backup, read in place and not copied. `leaf keys stored: 567`, imported 560, default 5, stale 2 (the two `LLM` similarity keys), `anomaly 0`, `unaccounted 0`, last line `anomalies (0):`. The extract is deleted.
- [x] "Prepare without downtime" steps 4 and 5 on a throwaway compose project (`docker compose -p <name>` with its own `POSTGRES_PORT`). The database is healthy, and `alembic current` prints the head revision.
  - Do: Run these in the import checkout. 1. Check that port 15432 is free with `ss -ltn 'sport = :15432'`. 2. Write a `.env` for the throwaway database, `password=$(openssl rand -hex 24); (umask 077 && printf 'POSTGRES_PASSWORD=%s\nPOSTGRES_PORT=15432\nDATABASE_URL=postgresql://rsc:%s@127.0.0.1:15432/rsc\n' "$password" "$password" > .env); unset password`. 3. `docker compose -p rsc-rehearsal up -d db`, then `docker compose -p rsc-rehearsal ps db` and `docker compose -p rsc-rehearsal exec -T db pg_isready -U rsc -d rsc`. 4. `env "$(grep '^DATABASE_URL=' .env)" .venv/bin/alembic upgrade head` and the same with `current`.
  - Expect: `ss` lists no listener. `rsc-rehearsal-db-1` is `Up` and, after about 10 seconds, `(healthy)`. `pg_isready` ends with `accepting connections`. `upgrade head` prints nothing, and `current` prints `0001 (head)`.
  - Run by Claude, 2026-12-03, on f0b2735: Project `rsc-rehearsal` on port 15432. `rsc-rehearsal-db-1` was `(healthy)` after 11 seconds, `pg_isready` said accepting connections, `upgrade head` printed nothing and `current` printed `0001 (head)`. The project and its volume are removed.
- [x] "The cutover" step 5. `--apply` prints `applied. rows changed:` with the sum of the rows to write. A second `--apply` is refused and names the tables.
  - Do: In the import checkout, run `env "$(grep '^DATABASE_URL=' .env)" .venv/bin/python scripts/import_red_settings.py ~/rsc-rehearsal/settings.json --apply`, then the same command again with `; echo "exit $?"` after it.
  - Expect: The first prints the report, then `applied. rows changed: <n>`, where `<n>` is the sum of the rows under `rows to write`. The second prints `The database already holds rows in <tables>. Nothing was written.`, then one line about `--force`, then `exit 1`. With the output sent to a file, the `applied` line lands above the end of the report.
  - Run by Claude, 2026-12-03, on f0b2735: `applied. rows changed: 505`, the sum of the rows to write. The second `--apply` named the ten tables, said `Nothing was written.` and ended `exit 1`.
- [x] "The importer refuses to write". The `dropdb`, `createdb`, `alembic` and `--apply` lines leave a database that imports cleanly.
  - Do: Run the four lines of [The importer refuses to write](../../migration-from-red.md#the-importer-refuses-to-write) in the import checkout, with `-p rsc-rehearsal` after `docker compose` and `~/rsc-rehearsal/settings.json` as the file.
  - Expect: `dropdb` and `createdb` print nothing, `alembic` prints nothing, and `--apply` prints `applied. rows changed: <n>` with the same `<n>` as the item above.
  - Run by Claude, 2026-12-03, on f0b2735: `dropdb`, `createdb` and `alembic` printed nothing, and `--apply` printed `applied. rows changed: 505` again.

The whole procedure, with the rehearsal instance's data:

- [ ] "Before the day" step 1. `?cog pin rsc` pins the cog, and `?cog update` then leaves it at its commit.
  - Do: In a staff channel of the rehearsal server, run `<prefix>cog pin rsc`, then `<prefix>cog update`. Then run the second command of "Pre-flight on the host" step 4, with `rscbot2` replaced by `<instance>`.
  - Expect: Red replies that it pinned `rsc`. After the update, the `commit` in the Downloader output has not changed and `pinned` is `True`.
  - Needs: The rehearsal host and its Red instance.
- [ ] "Pre-flight on the host". Every step prints what the guide says it prints. Note each place where it does not.
  - Do: Run [Pre-flight on the host](../../migration-from-red.md#pre-flight-on-the-host) steps 1 to 12 with the replacements above. Step 5 checks Red instances other than `<instance>`. If the host has none, note that and skip it.
  - Expect: Each step prints what the guide says, such as `active (running)` and `enabled` in step 1, `JSON` in step 3, `1` from the `grep` in step 6, and `501` from the `curl` in step 7. Write down each difference.
  - Needs: The rehearsal host.
- [ ] "Prepare without downtime" step 3. The `.env` one-liner prints the five names and no value, `.env` has mode 600, and `grep -c '<the first characters of the token>' .env` prints 1.
  - Do: Run step 1 to make the clone, then the step 3 command with `red2@rscbot2.service` replaced by `<red unit>` and `data/rscbot2` by `data/<instance>`. Then run `sed -i 's/^OWNER_IDS=.*/OWNER_IDS=<your Discord ID>/' .env`, `stat -c '%a %U' .env` and `grep -c '<the first 10 characters of the token>' .env`. The start of a token is the bot's user ID in base64, so it is safe to type.
  - Expect: `Wrote .env with DISCORD_TOKEN, OWNER_IDS, POSTGRES_PASSWORD, DATABASE_URL, SENTRY_DSN`, without `SENTRY_DSN` when the unit has none. Then `600 <your user>` and `1`. No value is printed.
  - Needs: The rehearsal host.
- [ ] "Prepare without downtime" step 7. The edited unit passes `systemd-analyze verify`, `is-enabled` prints `disabled`, and `git status` is empty.
  - Do: Run the six commands of step 7 in the rehearsal clone.
  - Expect: `grep` shows your user and the clone's folder. `systemd-analyze verify` exits 0 and prints no line that names `rsc-bot.service`. `is-enabled` prints `disabled`. `git status --short` prints nothing.
  - Needs: The rehearsal host, with `sudo`.
- [ ] "The cutover" step 2. Red is `inactive` and disabled, nothing listens on 8008, and any other Red instance on the machine is still active.
  - Do: Run `sudo systemctl disable --now <red unit>`, `systemctl is-active <red unit>`, `ss -ltn 'sport = :8008'`, and `systemctl is-active` on any other Red units. Start the timer for the outage now.
  - Expect: `inactive`, no listener on 8008, and the other units print what they printed in pre-flight.
  - Needs: The rehearsal host, with `sudo`.
- [ ] "The cutover" step 6. The `--sync` start logs `Synced <n> commands with Discord.` with `dev` added, and `/healthz` prints `200`. Ctrl+C logs "Stop signal received. Closing the bot."
  - Do: After steps 3 to 5, run `.venv/bin/python -m rsc --sync` in the rehearsal clone. In a second session run `curl -s -w ' %{http_code}\n' localhost:8008/healthz`. Then press Ctrl+C. Never while the dev bot runs on the same token.
  - Expect: `Syncing the commands with Discord in the background.`, then `Synced <n> commands with Discord. Added: dev. Removed: <names>.`, then `Finished preparing caches.` `curl` prints `{"status": "ok", "failed": []} 200`. Ctrl+C logs `Stop signal received. Closing the bot.` and the process exits.
  - Needs: The rehearsal host.
- [ ] "The cutover" steps 7 and 8. The unit is `active`, `/healthz` prints `200`, and `db_backup.sh` exits 0. Time the outage from step 2 to step 7.
  - Do: Run the three commands of step 7. For step 8, run the backup once by hand with the upload sent to an object of its own, `RSC_BACKUP_OBJECT=gs://rsc-storage-bucket/rsc_bot_db-rehearsal.dump ~/repos/rsc-new/scripts/db_backup.sh; echo "exit $?"`. Skip the cron line, or give it the same variable. Remove the object afterwards with `gcloud storage rm`.
  - Expect: `active`, then `{"status": "ok", "failed": []} 200` about 20 seconds after the start, then `exit 0` and a dump with `-rw-------`. Write down the minutes from step 2 to `active`.
  - Needs: The rehearsal host, and `gcloud` signed in for the upload. Without `gcloud` the script exits non-zero after it writes the dump.
- [ ] "Checks after the switch". Every step passes. `/dev sync` says no commands were added or removed, and `/dev update` says "Already up to date."
  - Do: Run [Checks after the switch](../../migration-from-red.md#checks-after-the-switch) steps 1 to 7 in the rehearsal server. Step 8 is the next morning, and step 9 does not apply.
  - Expect: What each step says. `/dev sync` replies with a green "Commands synced" card that says "No commands were added or removed." `/dev update` replies "Already up to date. `<branch>` is at `<commit>`."
  - Needs: The rehearsal host, and the branch under test on GitHub for `/dev update` to fetch.
- [ ] "Roll back to Red". The new bot is stopped and disabled, Red starts and answers a prefix command, and `?slash sync` replies `Synced <n> commands.` Discord then lists Red's commands again, without `/dev`. Record `<n>`.
  - Do: Run [Roll back to Red](../../migration-from-red.md#roll-back-to-red) steps 1 to 5 with the replacements. Step 1 notes the cursor ID for the next item. For step 5, run `<prefix>slash sync`. Reload Discord with Ctrl+R before you look at the command list.
  - Expect: `pgrep -af 'python -m rsc'` prints nothing and nothing listens on 8008. Red logs `Finished preparing caches.` and answers `<prefix>help`. The `curl` prints `501`. Red replies `Synced <n> commands.` and `/dev` is gone from the list.
  - Needs: The rehearsal host.
- [ ] "Roll back to Red" step 6. `/rsc events cursor` on Red takes the ID that `/rsc events status` showed on the new bot.
  - Do: Before the rollback, run `/rsc events status` on the new bot and note "Confirmed Event ID". After it, run `/rsc events cursor` with that ID on Red and confirm.
  - Expect: Red accepts the ID, and its own events status shows it.
  - Needs: The rehearsal host, with the events feed turned on in the rehearsal server.
- [ ] Start the cutover again after the rollback. "The importer refuses to write" empties the database, and the second cutover ends like the first.
  - Do: Run [The cutover](../../migration-from-red.md#the-cutover) from step 1. At step 5 the import is refused, so run the four lines of [The importer refuses to write](../../migration-from-red.md#the-importer-refuses-to-write), with the new bot stopped. Then go on from step 6.
  - Expect: Step 5 first ends `The database already holds rows in <tables>. Nothing was written.` After the four lines, `applied. rows changed: <n>`. Steps 6 to 8 print what they printed the first time.
  - Needs: The rehearsal host.
- [ ] "After the rollback window". The unit runs from the original checkout, `/dev update` says "Already up to date.", the temporary checkout is gone, and the `~/bin` backup script is a file and not a symlink.
  - Do: Run [After the rollback window](../../migration-from-red.md#after-the-rollback-window), "Move the bot to `~/repos/rsc`" steps 1 to 7 and "Keep the Red backup for the other two instances". Then run `grep '^WorkingDirectory=' /etc/systemd/system/rsc-bot.service`, `ls -d ~/repos/rsc-new`, and `[ -L ~/bin/bot_backup.sh ] && echo symlink || echo file`.
  - Expect: `WorkingDirectory=` names `~/repos/rsc` in full. `/dev update` replies "Already up to date." `ls` says the folder does not exist. The test prints `file`. If the rehearsal host has no `~/bin/bot_backup.sh`, note that and skip that part.
  - Needs: The rehearsal host.
- [ ] "A rollback after `/dev update` did not finish". Run a `/dev update` to a build that crashes on every start, and rename `uv` as soon as the bot says it is restarting. The journal repeats the guard's line. Follow the steps, with renaming `uv` back as the fix. The bot ends on the old commit and posts the rollback report.
  - Do: 1. Set up a scratch repository for the rehearsal checkout as section 10's Before you start does, and push commit J there. 2. Run `/dev update`. 3. As soon as the second card says "Restarting", run `\mv -f "$(command -v uv)" "$(command -v uv).off"` and note the folder. 4. Follow `journalctl -u rsc-bot.service -f` for a minute. 5. Follow [A rollback after `/dev update` did not finish](../../migration-from-red.md#a-rollback-after-dev-update-did-not-finish) steps 1 to 4, with `\mv -f <folder>/uv.off <folder>/uv` as step 2. 6. Revert commit J and put the checkout's `origin` back.
  - Expect: After two crashed starts, each start prints `rsc update guard: The update to <new> cannot be rolled back. uv not found on PATH. The next start tries again.` and systemd starts it again 5 seconds later. After step 4 of the guide, the old build starts and posts a red card, "@you The update to `<new>` failed to start and was rolled back to `<old>`.", with "Reason: It did not come up in 2 starts." and "Last error: `RuntimeError: this build cannot start`". `git log -1` shows `<old>`.
  - Needs: The rehearsal host, with `sudo`.

## 13. On production, after the cutover

Every item here runs on the production host or in production's servers, and changes nothing unless it says so. [Checks after the switch](../../migration-from-red.md#checks-after-the-switch) in the cutover guide is the same list in the order to run it.

- [ ] The start logs "Finished preparing caches." with no setup error for either server. The Ballchasing key warning for one server is known and was there under Red.
  - Do: Run the command of "Checks after the switch" step 2, `journalctl -u rsc-bot.service -b --no-pager | grep -E 'Finished preparing caches|Setup Error|Unhandled error preparing guild|has no league configured|Unable to bind|failed to load'`.
  - Expect: `Finished preparing caches.` and none of the other patterns. A line that Ballchasing rejected one server's saved API key may be in the journal. It is not matched here and is known.
  - Needs: Production.
- [ ] One command per feature area answers in each server.
  - Do: In a staff channel of each server, run each command in the table of "Checks after the switch" step 4, from `/rsc settings` to `/logs tail`.
  - Expect: Each answers without an error. Two or three settings match what Red showed for the same server. A command that should ping a member still pings them. A staff message with `@everyone` does not ping everyone.
  - Needs: Production.
- [ ] The website's webhook reaches the bot.
  - Do: Run the two `curl` commands of "Checks after the switch" step 5 with each server's ID. Then watch the first real Combines or Dev League lobby after the switch.
  - Expect: Each `curl` prints `{"lobbies": [...]}`. The first lobby gets its channels and its players get their DMs. The webhook's own log line is at DEBUG, so the lobby appearing in Discord is the check.
  - Needs: Production, and a Combines or Dev League night.
- [ ] Sentry receives events from the new process.
  - Do: After the first error, open the bot's Sentry project, as "Checks after the switch" step 6 says.
  - Expect: The event is there, and its logger starts with `rsc.`, not `red.rsc.`. Errors are rare, so this can take a few days.
  - Needs: Production and Sentry.
- [ ] `RSCBot` and `RSC6Mans` are still active, as they were in pre-flight.
  - Do: Run `systemctl is-active red@RSCBot.service red@RSC6Mans.service`.
  - Expect: The same two words that pre-flight step 5 printed.
  - Needs: Production.
- [ ] Before the day, the new bot's command list matches Red's `!slash list` except for `dev` and `intenttoplay` (guide, "Prepare without downtime" step 2).
  - Do: In `~/repos/rsc-new`, run `.venv/bin/python -c 'from rsc.tree import SYNCED_COMMANDS; print(*sorted(SYNCED_COMMANDS))'` and compare it with the `!slash list` output saved in pre-flight step 12.
  - Expect: The only differences are `dev`, in the new list only, and `intenttoplay`, in Red's list only.
  - Needs: Production, before the cutover.
- [ ] After a week, `~/backup` holds seven dated dumps beside the latest one, and no more.
  - Do: Run `ls -l ~/backup/rsc_bot_db*.dump`.
  - Expect: `rsc_bot_db.dump` and seven files named `rsc_bot_db.<date>.dump`, one for each of the last seven days.
  - Needs: Production, a week after the cutover.
- [ ] The morning after, the scheduled `db_backup.sh` run left a new dump and a clean log. Cron's `PATH` is shorter than the shell's, so the run by hand does not prove it.
  - Do: After 09:30 host time on the day after the cutover, run `ls -l ~/backup/rsc_bot_db.dump` and `tail -5 ~/backup/db_backup.log` ("Checks after the switch" step 8).
  - Expect: The dump has that morning's time, and the log names no missing program. If it says `docker` or `gcloud` was not found, fix the crontab's `PATH` as step 8 says.
  - Needs: Production.
- [ ] Watch the first match night, and keep the Red data folder and the old unit until it has passed.
  - Do: An hour before the first match, run the table of [Check before a match night](../../deployment.md#check-before-a-match-night). After the night, run `journalctl -u rsc-bot.service -p warning --since -6h`. Until then, leave `~/.local/share/Red-DiscordBot/data/rscbot2`, `red2@rscbot2.service` and `~/repos/rsc` as they are.
  - Expect: Every row of the table gives its good result. The journal has no error you do not recognise. The Red data folder and unit are still there the next morning.
  - Needs: Production, on the first match night.
- [ ] Before the bot is moved back to `~/repos/rsc`, neither other Red instance is started from that folder. If one is, the bot stays in `~/repos/rsc-new`.
  - Do: Run the first two commands of [After the rollback window](../../migration-from-red.md#after-the-rollback-window), "Move the bot to `~/repos/rsc`" step 1, while both instances run.
  - Expect: The first prints `0`, and the loop prints `0` after each unit. Any other number means the bot stays in `~/repos/rsc-new` for good.
  - Needs: Production.

## 14. What `master` brought in December 2026

The branch was caught up with `master` on 2026-12-01 ([master-catchup.md](master-catchup.md)). Production already runs these features on Red, so each check here is that the new bot does what production does today. Run them on the dev bot on the test server, which is wired to the staging RSC API, unless an item's Needs line says otherwise. The sync checks in detail are in the [sync rework test checklist](../sync-rework-test-checklist.md). Run its **Test server** checks too, and do not copy them here.

Role sync as a job:

- [ ] `/admin sync players` replies that the sync started, then posts one progress message with a Cancel button in the same channel. The message changes at most once every 15 seconds.
  - Do: Run `/admin sync players` in a channel where the bot can post, and press Confirm.
  - Expect: The prompt becomes a blue "League Player Sync Started" card, "Progress and the summary card are posted in this channel." One message follows with a red Cancel button, "**League Player Sync** started by @you", "Checked <k> of <n> members." and "Updates every 15 seconds." On a run that lasts longer than 15 seconds, the count changes no more often than that.
- [ ] Cancel on the progress message stops the run before the next member. The summary card that replaces the message has a red stripe.
  - Do: Start `/admin sync players` and press Cancel on the progress message as soon as it appears.
  - Expect: The button turns to "Cancelling" and the line reads "Cancelling after the member being synced now." The message then becomes a red summary card, "League Player Sync" and "Cancelled. Checked <k> of <n> members." If the run finished first, the test server is too small to cancel in time, and the item needs a larger server.
- [ ] A run left to finish replaces the progress message with a summary card. It shows the members checked, changed and failed, the Discord requests and the time taken. The stripe is green when no member failed.
  - Do: Run `/admin sync players`, press Confirm, and wait.
  - Expect: The progress message becomes a card titled "League Player Sync", "Finished. Checked <n> of <n> members.", with **Changed**, **Discord requests**, **Failed** and **Took**, and "Started by @you" at the foot. The stripe is green when **Failed** is 0, and red otherwise.
- [ ] `rsc.log` has one line `Sync summary. kind=players` for that run, from the logger `rsc.transactions.writer`, not `red.rsc.transactions.writer`.
  - Do: In `~/dev/rsc-live-test`, run `grep 'Sync summary. kind=players' logs/rsc.log | tail -n 3`.
  - Expect: One line for each run, with `rsc.transactions.writer` and no `red.` in front. It carries `visited=`, `changed=`, `requests=`, `failed=` and the three times.
- [ ] Run `/admin sync players` twice in a row. The second run's line has `changed=0` and `requests={}`.
  - Do: Run `/admin sync players` and confirm, wait for its summary card, then do it again. Run the `grep` of the item above.
  - Expect: The last line has `changed=0 requests={}`, and the second card shows **Changed** 0.
- [ ] Start a second `/admin sync` command while one runs. It is refused with a reply that names who started the first one and when.
  - Do: Run `/admin sync players` and leave its confirm prompt open. The server is held from the moment the prompt opens. Within 30 seconds, run `/admin sync member member:<any member>` in another channel. Then press Decline on the first prompt.
  - Expect: A red "Sync Already Running" reply, "A league player sync started by @you <time ago> is still running. Wait for its summary card, or press Cancel on its progress message." Nobody is changed.
- [ ] `/admin sync players dryrun:True` changes no member. Its card has a blue stripe and a "Would change" count, and no list of changes follows it. With the bot at DEBUG, `rsc.log` has one `Dry run. Member <id>.` line for each member it would change. Production on Red posts a paged list instead, which the operator dropped on 2026-12-03.
  - Do: Start the bot with `--debug`, or run `/rsc loglevel level:DEBUG`. Run `/admin sync players dryrun:True`. Then run `grep -c 'Dry run. Member' logs/rsc.log` in the clone before and after. Afterwards run `/rsc loglevel level:INFO` if you changed the level.
  - Expect: No confirm prompt. A blue "Dry Run Started" card, "Nobody is changed. Progress and the summary card are posted in this channel." The summary card is titled "League Player Sync Dry Run", "Nothing was changed. Checked <n> of <n> members.", with **Would change** <k>, and a blue stripe when **Failed** is 0. The count of `Dry run. Member` lines grows by <k>. The only message that can follow the card is the `not-in-server.txt` one of the next item.
- [ ] When the card's "Not in this server" count is above zero, a second message follows it with `not-in-server.txt` attached. The file opens in Discord and has one line for each player with the Discord ID, the status and the name, and its first line gives the same count as the card. Production on Red shows only the count.
  - Do: Run `/admin sync players dryrun:True`, which also counts the league players who are not in the server and changes nobody. Open the attached file.
  - Expect: When the card shows **Not in this server** <m>, a message "Not in this server (<m>)" follows, "League players whose Discord account is not in this server.", with `not-in-server.txt`. The file's first line is `League players not in this server: <m>`, then a blank line, then a header `Discord ID  Status  Name`, then one line for each player, by name. When the card has no such count, no message follows, and the staging API has no such player for this server.
- [ ] Restart the bot while a sync runs. After the restart a new sync starts at once and is not refused, and it finishes what the first left.
  - Do: Run `/admin sync players` and confirm. While the progress message still counts, stop the bot with Ctrl+C and start it again. As soon as it is ready, run `/admin sync players` and confirm.
  - Expect: The first progress message stays as it was when the bot stopped. The new run is not refused and ends with a summary card. Its **Changed** counts only the members the first run had not reached.
  - Needs: A run long enough to stop in the middle. A small test server can finish first.

The nightly sync:

- [ ] After 07:00 UTC, `rsc.log` has `Syncing discord roles`, then one `Sync summary. kind=nightly` line, then one `Sync summary. kind=nonplaying` line for the non-playing pass. The nightly sync runs for one server only (`NIGHTLY_GUILD_ID` in `rsc/admin/sync.py`), so check this on the bot that is in that server, which is production in section 13.
  - Do: After 07:00 UTC on the production host, run `grep -E 'Syncing discord roles|Sync summary. kind=(nightly|nonplaying)' /var/log/rsc-bot/rsc.log | tail -n 3`.
  - Expect: The three lines in that order, with this morning's date. Both summary lines come from `rsc.transactions.writer`.
  - Needs: Production.
- [ ] A staff sync that is running at 07:00 UTC makes the nightly sync log `Skipping the nightly sync.` as a warning and run nothing.
  - Do: This skips that night's sync on production, so pick a night when that does no harm. In the nightly server, run `/admin sync players` at about 06:59:45 UTC and leave its confirm prompt open. The prompt holds the server until it times out after 30 seconds, and nobody is changed. Then run `grep 'Skipping the nightly sync.' /var/log/rsc-bot/rsc.log | tail -n 1`.
  - Expect: A `WARNING` line, `Skipping the nightly sync. A players sync started by <your mention> is running.`, at 07:00, and no `Sync summary. kind=nightly` line that morning.
  - Needs: Production, in the server `NIGHTLY_GUILD_ID` names.

Sign-up bans. These need a second Discord account that is a league player on the staging API, on a team in this league. The bans change the staging API, and an unban does not put the player back:

- [ ] `/admin members ban` on a test member, after the confirm, turns their rows to Banned. Each release in this league posts a plain RELEASED card in the transactions channel, and the card does not mention the ban.
  - Do: Run `/admin members ban player:<second account> note:Release test` and confirm. Then run `/playerinfo player:<second account>`.
  - Expect: The private result lists each release under Released. The transactions channel gets one RELEASED card for each release in this league. It pings the GM and does not mention a ban. `/playerinfo` shows the status Banned. Put the player back after the unban item with `/admin members patch player:<second account> status:<old status> team:<old team>`.
  - Needs: The second account.
- [ ] The banned member runs `/signup`, `/permfa` and `/intent declare`. Each shows the ban notice with the end date, or "permanently" for a ban with no end date. None shows the staff note.
  - Do: As the second account, run `/signup`, `/permfa` and `/intent declare`. Then run `/admin members unban player:<second account>`, ban again with `expires:<a date next month>`, and run the three commands again.
  - Expect: Red cards titled "RSC Sign-up", "RSC PermFA Sign-up" and "Intent to Play", each "You are banned from RSC league play permanently." After the dated ban, each says "You are banned from RSC league play until <date>." None shows "Release test". If sign-ups are closed on staging, `/signup` says so before it checks the ban.
  - Needs: The second account.
- [ ] `/admin members bans` shows the ban with who made it and the note, visible only to the staff member.
  - Do: Run `/admin members bans player:<second account>`.
  - Expect: A reply only you can see, newest ban first, with its state, its dates, who banned and who lifted it, and "Release test".
- [ ] `/admin members unban` lifts the ban. The member can then open `/signup`.
  - Do: Run `/admin members unban player:<second account>`, then `/signup` as the second account.
  - Expect: The unban replies privately. `/signup` opens the sign-up flow instead of the ban notice, or says sign-ups are closed when they are.
  - Needs: The second account.
- [ ] The ban's `MBN` event re-syncs the member's roles. With `/rsc events private` off, nothing is posted in the events channel for it.
  - Do: Check that `/rsc events settings` shows Enabled `True`, a log channel and Post Private `False`. If not, set them with `/rsc events toggle`, `/rsc events channel` and `/rsc events private`. Ban the second account with `/admin members ban`, after `/admin members unban` if a ban is active. Straight after the reply, give them the League role by hand. Wait one poll interval, which `/rsc events settings` shows.
  - Expect: The League role comes off again with no command run, which is the `MBN` handler's sync. Nothing is posted in the events log channel for the ban. If the poll ran before you added the role, ban on the website instead and watch the roles change without a command.
  - Needs: The second account, and a test server API key with admin rights, because only such a key sees private events.

League events:

- [ ] With `/rsc events private` off, a private event is still read. `/rsc events status` shows the cursor moving past it, and it is not posted. With the setting on, the next private event is posted.
  - Do: 1. With Post Private `False`, note "Confirmed Event ID" and "Lifetime Processed" in `/rsc events status`. 2. Make a private event by banning the second account, after `/admin members unban` if a ban is active. 3. Run `/rsc events status` after one poll interval, and again 5 minutes later. 4. Run `/rsc events private`, so Post Private is `True`, and ban the second account again after an unban. 5. Run `/rsc events private` again to turn it off, and unban.
  - Expect: In step 3, "Lifetime Processed" has gone up after one interval, and "Confirmed Event ID" is higher about 5 minutes later. Nothing is posted in the log channel. After step 4, the `MBN` event is posted in the log channel within one interval.
  - Needs: The second account, and a test server API key with admin rights.

Smaller fixes:

- [ ] A member with neither Manage Server nor the Numbers role runs `/numbers peaks`. The reply is "You do not have permission to run this command." A member with the role gets the result.
  - Do: Check the Numbers Committee role with `/numbers settings`, and set one with `/numbers role role:<test role>` if none is set. As the second account, run `/numbers peaks player:<any player>`. Give the second account that role and run it again. Take the role away afterwards.
  - Expect: First a red reply, "You do not have permission to run this command." With the role, the peaks result.
  - Needs: A second account without Manage Server.
- [ ] `/addrole` and `/removerole` answer within Discord's 3 seconds and then show the result, on a member in a large server.
  - Do: Run `/addrole role:<a harmless role> member:<a member>`, then `/removerole` with the same options.
  - Expect: No "The application did not respond" message. The replies are "Added @role role to @member" and "Removed @role role to @member". The member has the role after the first and not after the second.
  - Needs: A large server for the timing to mean anything, which is production with Manage Roles. Use a role that does nothing and take it off again.
- [ ] `/admin intents ping` posts the role mention and the saved message as one message. With a saved message too long for one message, it replies with an error and posts nothing.
  - Do: 1. Set `/admin intents missingrole role:<test role>`, `/admin intents missingchannel channel:<test channel>` and a short text with `/admin intents missingmsg`. 2. Run `/admin intents ping`. 3. The modal refuses more than 1975 characters, so write a long message into the database instead. Run `docker compose -p rsc-migrate-off-red exec -T db psql -U rsc -d rsc -c "UPDATE guild_settings SET doc = jsonb_set(doc, '{intent_missing_msg}', to_jsonb(repeat('x', 2000))) WHERE guild_id = <test server ID> AND kind = 'admin'"` where you run the other `docker compose -p rsc-migrate-off-red` commands, and wait 10 seconds. 4. Run `/admin intents ping`. 5. Set the short text again with `/admin intents missingmsg`.
  - Expect: Step 2 posts one message, "@test role <text>", and replies "Pinged @role in #channel". Step 3 prints `UPDATE 1`. Step 4 replies privately, "The intent missing message is 2000 characters, over the 1975 that fit in one ping. Shorten it with `/admin intents missingmsg`.", and nothing is posted.
- [ ] `/admin members signup` on a member who has never had the Dev League Interest role adds it, because a new sign-up is Draft Eligible. Remove the role by hand and run `/admin sync member` on them. The role does not come back, because `/admin sync` never adds it.
  - Do: Run `/admin members signup player_type:NEW member:<an account that has never signed up>`. Remove "Dev League Interest" from them by hand. Run `/admin sync member member:<the same account>`.
  - Expect: After the sign-up the member holds "Dev League Interest". After the sync the "Member Sync" card says "Synced @member." and the role is still off.
  - Needs: An account the staging API has never signed up and the bot has never given the role, with sign-ups open on staging.
- [ ] The Dev League grant in the nightly sync runs only on the bot in the nightly server, so check it on production in section 13. A rostered player who has never had the role does not get it from the nightly sync. After they are cut to free agent, the next nightly sync gives it once.
  - Do: Pick a rostered player in the nightly server who has never held "Dev League Interest". Check them after the next nightly sync. When they are cut to free agent, check them after the nightly sync that follows. Take nothing off them by hand.
  - Expect: No role while rostered. The role after the first nightly sync once they are a free agent. A later removal by the player is not undone by the nightly sync.
  - Needs: Production, and a real cut.

The command list:

- [x] `uv run python -m rsc.command_reference` leaves `docs/commands.md` unchanged (`git status` prints nothing). The page lists `/dev` and none of the six unpublished commands as commands.
  - Do: In `~/dev/rsc-migrate-off-red` with a clean tree, run `uv run python -m rsc.command_reference`, `git status --short docs/commands.md`, `grep -c '^## /dev$' docs/commands.md` and `grep -E '^#+ /(clearallavailability|clearavailability|devtest|leagueinfo|mod|staff)\b' docs/commands.md`.
  - Expect: `git status` prints nothing. The first `grep` prints `1`. The second prints nothing. The page's last line names the six and links issue #30.
  - Run by Claude, 2026-12-03, on f0b2735: `git status` printed nothing, the `/dev` heading count was 1, none of the six is listed as a command, and the last line names them with issue #30.
- [x] `python -m rsc --check` refuses a command list Discord would reject. In a scratch copy of the checkout, set `MAX_COMMAND_SIZE` in `rsc/command_limits.py` to 5000 and run it. It prints `Discord would refuse the command list. /admin is <n> characters, over Discord's 5000` and exits 1.
  - Do: `git clone --quiet --branch migrate-off-red ~/dev/rsc ~/rsc-limits-check && cd ~/rsc-limits-check && sed -i 's/^MAX_COMMAND_SIZE = 8000$/MAX_COMMAND_SIZE = 5000/' rsc/command_limits.py && uv run python -m rsc --check; echo "exit $?"`. Afterwards run `\rm -rf ~/rsc-limits-check`. It logs in to nothing and uses no port.
  - Expect: `Discord would refuse the command list. /admin is <n> characters, over Discord's 5000`, possibly with other commands named the same way, then `exit 1`.
  - Run by Claude, 2026-12-03, on f0b2735: In a scratch clone with the limit lowered to 5000 it printed `Discord would refuse the command list. /admin is 7517 characters, over Discord's 5000` and exited 1. The real limit in the code is 8000, so `/admin` has 483 characters to spare.
- [ ] On a bot whose last sync was from a build before the catch-up, the `/dev update` report says "The command list differs from the last sync." and tells you to run `/dev sync`. The catch-up changed descriptions and one option type. After `/dev sync`, the next report says the list matches.
  - Do: Use the scratch repository of section 10, before you put everything back. 1. Stop the bot. 2. In `~/dev/rsc-live-test`, run `git reset --hard 4815f67` and `uv sync --locked`. That is the last migration commit before the catch-up merge. 3. Start the bot and run `/dev sync`. 4. Run `/dev update`, which moves the clone to the tip of `release-test`, and start the bot again when it stops. 5. Run `/dev sync`, push commit A, run `/dev update`, and start the bot again.
  - Expect: The report in step 4 ends "The command list differs from the last sync. Run `/dev sync`." The report in step 5 ends "The command list matches the last sync."
