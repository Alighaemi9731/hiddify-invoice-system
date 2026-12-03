"""Scheduler timing is owner-configurable and preserves true interval spacing."""
import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from app.api.settings import _schedule_keys
from app.scheduler.jobs import SCHEDULE_SETTING_KEYS, ScheduleConfig, _clamp, register


def test_clamp_ranges_and_bad_values():
    assert _clamp(3, 1, 24, 2) == 3
    assert _clamp(999, 1, 24, 2) == 24      # above max -> max
    assert _clamp(0, 1, 24, 2) == 1         # below min -> min
    assert _clamp("7", 0, 23, 9) == 7       # numeric string ok
    assert _clamp(None, 1, 24, 2) == 2      # missing -> default
    assert _clamp("oops", 1, 60, 10) == 10  # unparseable -> default


def test_live_reschedule_covers_every_setting_the_scheduler_reads():
    """The API's live-apply set is derived from `load_config`'s key list, not hand-copied.

    The copy drifted once: `storefront_delivery_worker_interval_minutes` and
    `storefront_autorenew_interval_minutes` were readable by the scheduler but absent from the API
    set, so editing either in the panel appeared to save and then silently needed a restart."""
    keys = _schedule_keys()
    assert keys == set(SCHEDULE_SETTING_KEYS)
    assert {
        "rate_refresh_hours", "enforcement_worker_interval_minutes",
        "storefront_delivery_worker_interval_minutes", "storefront_autorenew_interval_minutes",
        "storefront_trial_reset_day", "storefront_trial_reset_hour",
    } <= keys


def _jobs(cfg):
    s = AsyncIOScheduler(timezone="Asia/Tehran")
    register(s, cfg)
    return {j.id: j for j in s.get_jobs()}


def _triggers(cfg):
    return {job_id: str(job.trigger) for job_id, job in _jobs(cfg).items()}


def test_register_uses_configured_timings():
    t = _triggers(ScheduleConfig(
        invoice_day=2, invoice_hour=7, dunning_hour=8,
        sync_hours=4, guard_minutes=15, backup_hours=3,
        enforcement_minutes=11,
    ))
    assert "day='2'" in t["monthly_invoicing"] and "hour='7'" in t["monthly_invoicing"]
    assert "hour='8'" in t["daily_dunning"]
    assert t["channel_guard"] == "interval[0:15:00]"
    assert t["enforcement_queue"] == "interval[0:11:00]"
    assert t["periodic_sync"] == "interval[4:00:00]"
    assert t["backup"] == "interval[3:00:00]"


def test_register_defaults_when_no_config():
    t = _triggers(None)
    assert t["backup"] == "interval[2:00:00]"
    assert t["periodic_sync"] == "interval[6:00:00]"
    assert t["channel_guard"] == "interval[0:10:00]"
    assert t["enforcement_queue"] == "interval[0:05:00]"
    assert t["rate_refresh"] == "interval[1:00:00]"
    assert t["storefront_reaper"] == "interval[0:15:00]"
    assert t["storefront_delivery"] == "interval[0:01:00]"
    assert t["storefront_autorenew"] == "interval[0:15:00]"
    assert "hour='4'" in t["daily_maintenance"] and "minute='30'" in t["daily_maintenance"]
    assert "hour='9'" in t["daily_digest"]
    assert t["scheduler_heartbeat"] == "interval[0:02:00]"
    assert "hour='11'" in t["storefront_expiry"] and "minute='15'" in t["storefront_expiry"]
    # Fleet-wide free-trial re-arm: the configured day plus two RETRY days, not three resets —
    # the `trial_reset_period` stamp makes an already-done shop a no-op.
    assert "day='1-3'" in t["storefront_trial_reset"]
    assert "hour='8'" in t["storefront_trial_reset"]
    assert "minute='25'" in t["storefront_trial_reset"]
    # Daily traffic audit: the configured hour plus two as a RETRY hour, not two scans — a
    # reseller already stored for the day is skipped before any panel call. Minute :45 is unused
    # by every other cron job at any owner-settable hour.
    assert "hour='5,7'" in t["traffic_audit"]
    assert "minute='45'" in t["traffic_audit"]
    assert t["owner_broadcast"] == "interval[0:00:10]"
    assert len(t) == 17


def test_non_divisor_interval_keeps_true_spacing_across_boundaries():
    jobs = _jobs(ScheduleConfig(sync_hours=7, backup_hours=23, guard_minutes=17))
    now = datetime(2026, 6, 10, 23, 58, tzinfo=ZoneInfo("Asia/Tehran"))
    for job_id, seconds in {
        "periodic_sync": 7 * 3600,
        "backup": 23 * 3600,
        "channel_guard": 17 * 60,
        "enforcement_queue": 5 * 60,
    }.items():
        trigger = jobs[job_id].trigger
        assert isinstance(trigger, IntervalTrigger)
        first = trigger.get_next_fire_time(None, now)
        second = trigger.get_next_fire_time(first, first)
        assert first is not None and second is not None
        assert (second - first).total_seconds() == seconds


def test_full_day_and_hour_boundaries_are_valid():
    t = _triggers(ScheduleConfig(
        sync_hours=24, backup_hours=24, guard_minutes=60,
        rate_hours=24, enforcement_minutes=60,
    ))
    assert t["periodic_sync"] == "interval[1 day, 0:00:00]"
    assert t["backup"] == "interval[1 day, 0:00:00]"
    assert t["channel_guard"] == "interval[1:00:00]"
    assert t["enforcement_queue"] == "interval[1:00:00]"
    assert t["rate_refresh"] == "interval[1 day, 0:00:00]"


def test_daily_maintenance_schedules_storefront_command_retention(monkeypatch):
    from app.scheduler import jobs

    calls: list[str] = []

    class FakeSession:
        async def commit(self):
            calls.append("commit")

    class SessionContext:
        async def __aenter__(self):
            return FakeSession()

        async def __aexit__(self, *_args):
            return None

    async def mark(name):  # noqa: ANN001
        calls.append(name)
        return {}

    monkeypatch.setattr(jobs, "SessionLocal", SessionContext)
    monkeypatch.setattr(jobs.maintenance, "prune_old_logs", lambda _s: mark("logs"))
    monkeypatch.setattr(jobs.maintenance, "prune_stale_snapshots", lambda _s: mark("snapshots"))
    monkeypatch.setattr(jobs.maintenance, "prune_stale_storefront", lambda _s: mark("storefront"))
    monkeypatch.setattr(jobs.maintenance, "prune_owner_data", lambda _s: mark("owner"))
    monkeypatch.setattr(jobs.storefront_audit, "prune_commands", lambda _s: mark("commands"))

    from app.services import traffic_audit

    async def traffic_prune(_s):  # noqa: ANN001
        calls.append("traffic")
        return 0

    monkeypatch.setattr(traffic_audit, "prune", traffic_prune)

    asyncio.run(jobs.daily_maintenance_job())
    assert calls == ["logs", "snapshots", "storefront", "owner", "traffic", "commands", "commit"]
