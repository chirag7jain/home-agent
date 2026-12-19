import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

from home_agent.watches import Watch, WatchRunner, WatchStore, decide

TZ = ZoneInfo("America/Los_Angeles")


def at(h, m=0, day=19):
    return datetime(2026, 12, day, h, m, tzinfo=TZ)


def store(tmp_path):
    return WatchStore(tmp_path / "w.db", "America/Los_Angeles")


def test_interval_window_and_daily_slots(tmp_path):
    s = store(tmp_path)
    w = s.add(Watch(None, 1, "Dune IMAX", "check AMC", interval_min=30, active_from="08:00", active_to="23:00"))
    assert not s.is_due(w, at(7, 59))            # before the window
    assert s.is_due(w, at(8, 0))                 # first check of the day
    w.last_run = at(8, 0).timestamp()
    assert not s.is_due(w, at(8, 29)) and s.is_due(w, at(8, 30))
    assert not s.is_due(w, at(23, 30))           # after the window
    d = s.add(Watch(None, 1, "Price", "check", daily_at=["09:00", "18:00"]))
    assert not s.is_due(d, at(8, 59)) and s.is_due(d, at(9, 5))
    d.last_run = at(9, 5).timestamp()
    assert not s.is_due(d, at(12)) and s.is_due(d, at(18, 1))
    assert not s.is_due(Watch(1, 1, "x", "x", interval_min=5, status="paused"), at(12))
    night = Watch(None, 1, "late", "x", interval_min=10, active_from="22:00", active_to="02:00")
    assert s.is_due(night, at(23)) and s.is_due(night, at(1)) and not s.is_due(night, at(12))


def test_until_date_includes_that_day(tmp_path):
    s = store(tmp_path)
    w = Watch(1, 1, "x", "x", interval_min=10, until="2026-12-19")
    assert not s.expired(w, at(23, 59)) and s.expired(w, at(0, 0, day=20))


def test_alerts_only_when_new():
    w = Watch(7, 1, "Dune IMAX", "x", interval_min=10)
    assert decide(w, {"found": False, "summary": "Sold out", "fingerprint": "none"}) is None
    msg = decide(w, {"found": True, "summary": "7:10pm IMAX, $24", "fingerprint": "19:10 IMAX", "url": "https://amc"})
    assert msg.startswith("🎯 Watch #7") and "7:10pm" in msg and "https://amc" in msg
    assert decide(w, {"found": True, "summary": "7:10pm IMAX, $24", "fingerprint": "19:10 IMAX"}) is None
    assert decide(w, {"found": True, "summary": "+9:40pm", "fingerprint": "19:10 IMAX,21:40 IMAX"})
    w2 = Watch(8, 1, "x", "x", interval_min=10, notify="change")
    assert decide(w2, {"found": False, "summary": "a", "fingerprint": "a"})
    assert decide(w2, {"found": False, "summary": "a", "fingerprint": "a"}) is None
    w3 = Watch(9, 1, "x", "x", interval_min=10)
    for i in range(2):
        assert decide(w3, {"error": "timeout"}) is None
    assert "failed 3 checks" in decide(w3, {"error": "timeout"})
    assert w3.runs == 3


def test_runner_waits_for_your_tasks_and_ends_watches(tmp_path):
    async def go():
        s = store(tmp_path)
        w = s.add(Watch(None, 1, "Dune", "x", interval_min=10, until="2026-12-19"))
        calls, alerts = [], []

        async def run_check(watch):
            calls.append(watch.id)
            return {"found": True, "summary": "tickets!", "fingerprint": "t1"}

        async def alert(watch, text):
            alerts.append(text)

        busy = asyncio.Lock()
        r = WatchRunner(s, run_check, alert, busy)
        async with busy:                       # a task of yours is running
            await r.tick(at(12))
        assert calls == []
        await r.tick(at(12))
        assert calls == [w.id] and alerts and "tickets!" in alerts[0]
        assert s.get(w.id).runs == 1
        await r.tick(at(12, 5))                # not due yet
        assert calls == [w.id]
        await r.tick(at(12, 5), force_id=w.id)  # "Check now"
        assert len(calls) == 2 and len(alerts) == 1  # same result: no second alert
        await r.tick(at(0, 1, day=20))         # past its end date
        assert s.get(w.id).status == "done" and "ended" in alerts[-1]

    asyncio.run(go())
