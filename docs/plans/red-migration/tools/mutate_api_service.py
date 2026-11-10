"""Phase 3b mutation check: break one behaviour of the API service at a time and show which tests notice.

    python3 -I docs/plans/red-migration/tools/mutate_api_service.py

Each mutation edits one source file, runs the tests that cover the service, and puts the file
back. It prints the tests that failed. A mutation no test notices is printed as SURVIVED, and the
exit code is then 1. Run it on a clean tree, because it rewrites files under rsc/ while it runs.
"""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
TESTS = ["tests/test_api_service.py", "tests/test_bot.py", "tests/test_startup.py", "tests/test_seasons.py", "tests/test_api_errors.py"]

MUTATIONS = [
    ("the client is closed when the block exits", "rsc/api.py",
     "        except ApiException as exc:\n            raise ApiError.from_exception(exc) from exc\n",
     "        except ApiException as exc:\n            raise ApiError.from_exception(exc) from exc\n        finally:\n            await client.close()\n"),
    ("every call builds a new client", "rsc/api.py",
     "        if current is not None and current.credentials == credentials:\n            return current.client\n",
     "        if False:\n            return current.client\n"),
    ("a changed url or key keeps the old client", "rsc/api.py",
     "        if current is not None and current.credentials == credentials:\n",
     "        if current is not None and credentials is not None:\n"),
    ("a rotated key alone keeps the old client", "rsc/api.py",
     "        if current is not None and current.credentials == credentials:\n",
     "        if current is not None and credentials is not None and current.credentials.url == credentials.url:\n"),
    ("the stale client is replaced but never closed", "rsc/api.py",
     "        if current is not None:\n            await _close(guild_id, current.client)\n",
     ""),
    ("an ApiException leaves the block untranslated", "rsc/api.py",
     "            raise ApiError.from_exception(exc) from exc\n",
     "            raise\n"),
    ("close() forgets the clients without closing them", "rsc/api.py",
     "        while self._open:\n            guild_id, (_, client) = self._open.popitem()\n            await _close(guild_id, client)\n",
     "        self._open.clear()\n"),
    ("a failed close stops the shutdown", "rsc/api.py",
     "    try:\n        await client.close()\n    except Exception as exc:\n        log.warning(f\"Error closing API client for guild {guild_id}: {exc}\")\n",
     "    await client.close()\n"),
    ("an unconfigured guild raises an RscException, not a KeyError", "rsc/api.py",
     "class NotConfiguredError(KeyError):", "class NotConfiguredError(ApiError.__mro__[1]):"),
    ("a url with no key counts as configured", "rsc/api.py",
     "        if settings.api_url and settings.api_key:\n", "        if settings.api_url:\n"),
    ("league_id returns None for a guild with no league", "rsc/api.py",
     "        if league is None:\n            raise NotConfiguredError(guild_id)\n        return league\n",
     "        return league\n"),
    ("the retry options drop the stale-socket exceptions", "rsc/api.py",
     "        retries=ExponentialRetry(attempts=API_RETRIES, exceptions=set(API_RETRY_EXCEPTIONS)),\n",
     "        retries=API_RETRIES,\n"),
    ("the key is sent without its prefix", "rsc/api.py",
     "        api_key_prefix={\"Api-Key\": \"Api-Key\"},\n", ""),
    ("the bot never closes the API service", "rsc/bot.py",
     "        await self.api.close()\n", ""),
    ("the bot closes the API service after the database pool", "rsc/bot.py",
     "        await self.api.close()\n        await self.store.close()\n",
     "        await self.store.close()\n        await self.api.close()\n"),
    ("the bot closes the API service before the cog unloads", "rsc/bot.py",
     "        await super().close()\n        await self.api.close()\n",
     "        await self.api.close()\n        await super().close()\n"),
    ("guild setup loads league caches for a guild with no league", "rsc/core.py",
     "        has_league = has_api and self.bot.api.has_league(guild.id)\n",
     "        has_league = has_api\n"),
    ("guild setup loads API caches for a guild with no API", "rsc/core.py",
     "        has_api = self.bot.api.has_api(guild.id)\n",
     "        has_api = True\n"),
]

survived = 0
for name, rel, old, new in MUTATIONS:
    path = ROOT / rel
    original = path.read_text()
    assert original.count(old) == 1, (name, original.count(old))
    path.write_text(original.replace(old, new))
    try:
        run = subprocess.run(
            ["uv", "run", "pytest", "-q", "-p", "no:xdist", "-p", "no:cacheprovider", *TESTS],
            cwd=ROOT,
            capture_output=True,
            text=True,
            # The shell may export another checkout's venv, which uv would then complain about.
            env={k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"},
        )
    finally:
        path.write_text(original)
    failed = [line.split(" - ")[0].removeprefix("FAILED ").removeprefix("ERROR ") for line in run.stdout.splitlines() if line.startswith(("FAILED", "ERROR"))]
    verdict = "CAUGHT" if failed else "SURVIVED"
    survived += not failed
    print(f"{verdict}: {name} ({len(failed)} failing)")
    for test in failed[:4]:
        print(f"    {test}")
    if not failed:
        print(run.stdout[-400:])
print(f"{len(MUTATIONS) - survived}/{len(MUTATIONS)} caught")
sys.exit(1 if survived else 0)
