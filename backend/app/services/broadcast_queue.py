"""Persist broadcasts and distinguish a lost delivery acknowledgement from unsent work."""
import asyncio
import datetime as dt
import uuid

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.telegram import build_bot
from app.models import OwnerBroadcastRecipient, OwnerBroadcastRun
from app.services import broadcast, owner_notify
from app.services.job_lock import session_lock

_LOCK = 3_720_001


async def enqueue(session: AsyncSession, messages: list[tuple[int, str]], unregistered: int, mode: str | None = None) -> str:
    job = OwnerBroadcastRun(id=uuid.uuid4().hex, parse_mode=mode, unregistered=unregistered,
                            started_at=dt.datetime.now(dt.timezone.utc))
    if not messages:
        job.finished_at = job.started_at
    session.add(job)
    await session.flush()
    session.add_all(OwnerBroadcastRecipient(run_id=job.id, sequence=sequence, chat_id=chat, body=message, status="pending")
                    for sequence, (chat, message) in enumerate(messages))
    await session.commit()
    return job.id


async def status(session: AsyncSession, job_id: str | None = None) -> dict | None:
    query = select(OwnerBroadcastRun)
    query = query.where(OwnerBroadcastRun.id == job_id) if job_id else query.order_by(OwnerBroadcastRun.started_at.desc()).limit(1)
    job = await session.scalar(query)
    if job is None:
        return None
    recipient = OwnerBroadcastRecipient
    counts = dict((await session.execute(select(recipient.status, func.count()).where(
        recipient.run_id == job.id).group_by(recipient.status))).tuples().all())
    started, finished = job.started_at, job.finished_at
    if started.tzinfo is None:
        started = started.replace(tzinfo=dt.timezone.utc)
    if finished is not None and finished.tzinfo is None:
        finished = finished.replace(tzinfo=dt.timezone.utc)
    return {"job_id": job.id, "running": finished is None, "total": sum(counts.values()),
            "started_at": started.isoformat(), "finished_at": finished.isoformat() if finished else None,
            "duration_s": (finished - started).total_seconds() if finished else None,
            "unregistered": job.unregistered, **{key: counts.get(key, 0)
                for key in ("sent", "blocked", "failed", "unknown", "pending", "sending")}}


async def recent(session: AsyncSession) -> list[dict]:
    runs = (await session.scalars(select(OwnerBroadcastRun)
        .order_by(OwnerBroadcastRun.started_at.desc(), OwnerBroadcastRun.id).limit(20))).all()
    return [{"job_id": item.id, "started_at": item.started_at.isoformat(),
             "running": item.finished_at is None} for item in runs]


async def process(session: AsyncSession, limit: int = 250) -> None:
    recipient = OwnerBroadcastRecipient
    run = OwnerBroadcastRun
    async with session_lock(session, _LOCK) as acquired:
        if not acquired:
            return
        # A previous worker may have died after Telegram took the message.
        await session.execute(update(recipient).where(recipient.status == "sending").values(status="unknown", body=""))
        rows = (await session.execute(select(recipient, run.parse_mode).join(run).where(
            recipient.status == "pending").order_by(run.started_at, run.id, recipient.sequence).limit(limit))).all()
        bot = await build_bot(session) if rows else None
        await session.commit()
        if bot is not None:
            limiter = broadcast.rate_limiter()
            write_lock = asyncio.Lock()
            slots = asyncio.Semaphore(broadcast.BROADCAST_CONCURRENCY)

            async def send_one(item: OwnerBroadcastRecipient, mode: str | None) -> None:
                async with slots:
                    async with write_lock:
                        item.status = "sending"
                        await session.commit()
                    result = await broadcast.send_with_flood_control(
                        bot, item.chat_id, item.body, limiter, parse_mode=mode, distinguish_unknown=True,
                    )
                    async with write_lock:
                        item.status = result
                        item.body = ""
                        await session.commit()

            try:
                async with asyncio.TaskGroup() as group:
                    for item, mode in rows:
                        group.create_task(send_one(item, mode))
            finally:
                await bot.session.close()
        outstanding = select(recipient.chat_id).where(
            recipient.run_id == run.id, recipient.status.in_(("pending", "sending"))).correlate(run)
        completed = (await session.scalars(
            update(run).where(run.finished_at.is_(None), ~outstanding.exists())
            .values(finished_at=dt.datetime.now(dt.timezone.utc)).returning(run.id)
        )).all()
        await session.commit()
    for job_id in completed:
        result = await status(session, job_id)
        await session.rollback()
        if result is not None:
            await owner_notify.notify_owner(
                session,
                f"📣 پیام همگانی تمام شد. ✅ {result['sent']} موفق، 🚫 {result['blocked']} مسدود، "
                f"❌ {result['failed']} ناموفق، ❔ {result['unknown']} نامعلوم، "
                f"📵 {result['unregistered']} بدون ربات",
            )
            await session.rollback()
