# Evidence for the issue #10 validation

`A-code-inventory.md` checks the code-inventory claims, `B-deps-deploy-audit.md` the dependency, deployment, CI and AUDIT claims, `C-red-behaviour.md` the Red behaviour claims against the Red 3.5.24 and discord.py 2.7.1 source, and `E-self-update.md` how `[p]cog update` and `reload_extension` work. Each is a verbatim, read-only report from 2026-11-04 at commit `967c01b`.
`inspect_config.py` is the read-only script that inventories a Red instance's RSC `Config` data against the registered schema. Run it with `--schema-only` to print the schema and command list without reading any data.
The stored-data report (D) is deliberately not committed, because it holds guild, channel and role IDs and staff-written text. To regenerate it, run `python3 -I inspect_config.py --repo <checkout> --data ~/.local/share/Red-DiscordBot/data/<instance>` locally and keep the output out of the repo.
[validation.md](../validation.md) summarises all five reports.
