import asyncio
import logging
import os
import tempfile
from pathlib import Path

log = logging.getLogger(__name__)

RENDER_TIMEOUT = 60
WINDOW_SIZE = "1280,1600"


async def render_html(path, chrome):
    """PNG of a local HTML page taken by headless Chrome, or None when it cannot be made."""
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "page.png")
        try:
            process = await asyncio.create_subprocess_exec(
                chrome, "--headless=new", "--disable-gpu", "--hide-scrollbars", f"--window-size={WINDOW_SIZE}",
                f"--user-data-dir={tmp}", f"--screenshot={out}", Path(path).as_uri(),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(process.wait(), RENDER_TIMEOUT)
        except (OSError, TimeoutError):
            log.warning("Could not render %s with %s", path, chrome, exc_info=True)
            return None
        return Path(out).read_bytes() if os.path.exists(out) else None
