import pytest

from agentic_harness_telegram_connector.watchdog import Liveness, watch


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def test_liveness_goes_stale_without_marks():
    clock = FakeClock()
    liveness = Liveness(clock)

    clock.now = 60
    assert not liveness.stale(90)
    clock.now = 91
    assert liveness.stale(90)

    liveness.mark()
    assert not liveness.stale(90)


async def test_watch_exits_when_polling_is_stuck():
    clock = FakeClock()
    liveness = Liveness(clock)
    exits = []

    async def fake_sleep(seconds):
        clock.now += seconds

    def fake_exit(code):
        exits.append(code)
        raise SystemExit(code)

    with pytest.raises(SystemExit):
        await watch(liveness, limit=90, interval=15, sleep=fake_sleep, exit=fake_exit)

    assert exits == [1]
    assert clock.now == 105
