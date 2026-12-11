import asyncio
import json
import logging
import os
from pathlib import Path

log = logging.getLogger(__name__)

SCRIPT = Path(__file__).with_name("subscription_limits.mjs")
TIMEOUT = 30


async def load_limits(node="node"):
    """Subscription limits of every agent's sign-in on this machine; [] when they cannot be read."""
    try:
        process = await asyncio.create_subprocess_exec(
            node, "--no-warnings", str(SCRIPT),
            env={**os.environ, "NODE_USE_ENV_PROXY": "1"},
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(process.communicate(), TIMEOUT)
        return json.loads(stdout)["providers"]
    except (OSError, TimeoutError, ValueError, KeyError, TypeError):
        log.warning("Could not read subscription limits")
        return []
