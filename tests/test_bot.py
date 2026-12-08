import pytest
from telegram.error import BadRequest, TimedOut

from agentic_harness_telegram_connector import bot
from agentic_harness_telegram_connector.watchdog import Liveness


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


async def test_failed_get_updates_does_not_count_as_progress(monkeypatch):
    # A leaked connection made every getUpdates fail at once with "Pool timeout";
    # counting those failures as progress kept the watchdog from restarting the bot.
    clock = FakeClock()
    liveness = Liveness(clock)
    request = bot.TrackedRequest(liveness)

    async def pool_timeout(self, *args, **kwargs):
        raise TimedOut("Pool timeout: All connections in the connection pool are occupied.")

    monkeypatch.setattr(bot.HTTPXRequest, "do_request", pool_timeout)
    clock.now = 100
    with pytest.raises(TimedOut):
        await request.do_request("https://api.telegram.org/getUpdates", "POST")
    assert liveness.stale(90)

    async def ok(self, *args, **kwargs):
        return 200, b'{"ok": true, "result": []}'

    monkeypatch.setattr(bot.HTTPXRequest, "do_request", ok)
    await request.do_request("https://api.telegram.org/getUpdates", "POST")
    assert not liveness.stale(90)


@pytest.mark.parametrize("error", ["Message thread not found", "TOPIC_ID_INVALID"])
async def test_deleting_an_already_deleted_topic_is_not_an_error(error):
    class FakeBot:
        async def delete_forum_topic(self, chat_id, thread_id):
            raise BadRequest(error)

    await bot.TelegramAdapter(FakeBot(), -100).delete_topic(7)
