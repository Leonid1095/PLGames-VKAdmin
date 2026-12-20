from datetime import datetime, timezone, timedelta
from sqlalchemy import update
from database import service as dbs
from database.models import UserStats
from core.crypto import encrypt_token


async def test_vip_and_balance(db):
    await dbs.create_group(1, "Test", encrypt_token("fake"), 1)
    await dbs.grant_vip(1, 2, 2)
    first = await dbs.get_user_stats(1, 2)
    await dbs.grant_vip(1, 2, 5)
    assert (
        await dbs.get_user_stats(1, 2)
    ).vip_expires == first.vip_expires + timedelta(days=5)
    await dbs.modify_balance(1, 2, 100)
    assert await dbs.modify_balance(1, 2, -10) == 90
    async with dbs.async_session.begin() as s:
        await s.execute(
            update(UserStats).values(
                vip_expires=datetime.now(timezone.utc) - timedelta(days=1)
            )
        )
    stats = await dbs.get_user_stats(1, 2)
    assert not stats.is_vip
    assert await dbs.check_and_increment_limit(1, 2, 1)
    assert not await dbs.check_and_increment_limit(1, 2, 1)
    await dbs.set_setting(1, "daily_msg_limit", "0")
    assert (await dbs.profile_details(stats))[1] == "Безлимит"
