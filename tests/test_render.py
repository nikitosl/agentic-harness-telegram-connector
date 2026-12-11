import os
import stat

from agentic_harness_telegram_connector.render import render_html


async def test_render_takes_a_headless_chrome_screenshot(tmp_path):
    chrome = tmp_path / "chrome"
    # Writes the file named by --screenshot=..., as Chrome does.
    chrome.write_text(
        '#!/bin/sh\nfor arg; do case "$arg" in --screenshot=*) printf png > "${arg#--screenshot=}";; esac; done\n'
    )
    chrome.chmod(chrome.stat().st_mode | stat.S_IEXEC)
    page = tmp_path / "screen.html"
    page.write_text("<html></html>")

    assert await render_html(str(page), str(chrome)) == b"png"


async def test_render_without_chrome_gives_nothing(tmp_path):
    page = tmp_path / "screen.html"
    page.write_text("<html></html>")

    assert await render_html(str(page), str(tmp_path / "missing")) is None
    assert not os.path.exists(tmp_path / "screenshot.png")
