"""Reserve a command before I/O, store a receipt after confirmation by VK."""

import hashlib
import json
from datetime import datetime, timezone

from sqlalchemy import update
from database.engine import async_session
from database.models import Operation
from database.service import _upsert


def parse_future(value: str) -> datetime:
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            raise ValueError
        dt = dt.astimezone(timezone.utc)
        if dt <= datetime.now(timezone.utc):
            raise ValueError
        return dt
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Укажите будущую дату и время ISO 8601 с часовым поясом.")


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


async def reserve(key: str, gid: int, payload: dict):
    fp = digest(payload)
    async with async_session.begin() as s:
        created = await s.execute(
            _upsert(Operation)
            .values(
                key=key,
                group_id=gid,
                fingerprint=fp,
            )
            .on_conflict_do_nothing()
        )
        if created.rowcount:
            return None
        row = await s.get(Operation, key)
        if row.group_id != gid or row.fingerprint != fp:
            raise ValueError("Этот ID уже занят другой командой.")
        if row.result is None:
            raise ValueError(
                "Операция в работе или результат неизвестен. Сверьте с VK до повтора."
            )
        return json.loads(row.result)


async def finish(key: str, result: dict, session=None):
    stmt = (
        update(Operation).where(Operation.key == key).values(result=json.dumps(result))
    )
    if session is not None:
        await session.execute(stmt)
    else:
        async with async_session.begin() as s:
            await s.execute(stmt)
    return result
