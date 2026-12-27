"""基于共享异步 Redis client 的通用原子状态适配器。"""

from __future__ import annotations

from collections.abc import Awaitable
from datetime import UTC, datetime
from typing import cast

from redis.asyncio import Redis

from src.core.distributed_state_contract.atomic_state_contract import (
    AtomicStatePort,
    AtomicStateRecord,
)

_ATOMIC_STATE_LUA = """
local clock = redis.call('TIME')
local now = tonumber(clock[1]) + tonumber(clock[2]) / 1000000
local function expired(expires)
    return expires and expires ~= '' and tonumber(expires) <= now
end
local function purge(key)
    if expired(redis.call('HGET', key, 'expires_at')) then redis.call('DEL', key) end
end
local function write(key, value, version, expires)
    redis.call('HSET', key, 'value', value, 'version', version, 'expires_at', expires)
    if expires == '' then
        redis.call('PERSIST', key)
    else
        redis.call('PEXPIREAT', key, math.ceil(tonumber(expires) * 1000))
    end
end
purge(KEYS[1])
"""
ATOMIC_STATE_READ_SCRIPT = (
    _ATOMIC_STATE_LUA
    + """
if redis.call('EXISTS', KEYS[1]) == 0 then return {} end
return redis.call('HMGET', KEYS[1], 'value', 'version', 'expires_at')
"""
)
ATOMIC_STATE_CREATE_SCRIPT = (
    _ATOMIC_STATE_LUA
    + """
if redis.call('EXISTS', KEYS[1]) == 1 or expired(ARGV[3]) then return 0 end
write(KEYS[1], ARGV[1], ARGV[2], ARGV[3])
return 1
"""
)
ATOMIC_STATE_CREATE_WITH_INDEX_SCRIPT = (
    _ATOMIC_STATE_LUA
    + """
purge(KEYS[2])
if KEYS[1] == KEYS[2] or expired(ARGV[3]) or expired(ARGV[6]) then return 0 end
if redis.call('EXISTS', KEYS[1]) == 1 or redis.call('EXISTS', KEYS[2]) == 1 then
    return 0
end
write(KEYS[1], ARGV[1], ARGV[2], ARGV[3])
write(KEYS[2], ARGV[4], ARGV[5], ARGV[6])
return 1
"""
)
ATOMIC_STATE_CAS_SCRIPT = (
    _ATOMIC_STATE_LUA
    + """
if expired(ARGV[4]) or redis.call('HGET', KEYS[1], 'version') ~= ARGV[1] then return 0 end
write(KEYS[1], ARGV[2], ARGV[3], ARGV[4])
return 1
"""
)
ATOMIC_STATE_DELETE_SCRIPT = (
    _ATOMIC_STATE_LUA
    + """
if redis.call('HGET', KEYS[1], 'version') ~= ARGV[1] then return 0 end
return redis.call('DEL', KEYS[1])
"""
)


class RedisAtomicState(AtomicStatePort):
    """使用 Lua 保证状态转换原子性，不拥有 Redis client 生命周期。"""

    def __init__(self, *, client: Redis, key_prefix: str) -> None:
        self._client = client
        self._key_prefix = key_prefix

    async def read(self, key: str) -> AtomicStateRecord | None:
        values = await cast(
            Awaitable[list[str]],
            self._client.eval(ATOMIC_STATE_READ_SCRIPT, 1, self._key(key)),
        )
        if not values:
            return None
        expires_at_epoch = float(values[2]) if values[2] else None
        expires_at = (
            datetime.fromtimestamp(expires_at_epoch, tz=UTC)
            if expires_at_epoch is not None
            else None
        )
        return AtomicStateRecord(
            key=key,
            value=values[0],
            version=int(values[1]),
            expires_at=expires_at,
        )

    async def create(self, record: AtomicStateRecord) -> bool:
        if record.expires_at is not None and record.expires_at <= datetime.now(UTC):
            return False
        result = await cast(
            Awaitable[int],
            self._client.eval(
                ATOMIC_STATE_CREATE_SCRIPT,
                1,
                self._key(record.key),
                record.value,
                record.version,
                record.expires_at.timestamp() if record.expires_at else "",
            ),
        )
        return int(result) == 1

    async def create_with_index(
        self,
        *,
        record: AtomicStateRecord,
        index_record: AtomicStateRecord,
    ) -> bool:
        """通过一段 Lua 原子创建主记录和唯一索引。"""

        now = datetime.now(UTC)
        if any(
            item.expires_at is not None and item.expires_at <= now
            for item in (record, index_record)
        ):
            return False
        result = await cast(
            Awaitable[int],
            self._client.eval(
                ATOMIC_STATE_CREATE_WITH_INDEX_SCRIPT,
                2,
                self._key(record.key),
                self._key(index_record.key),
                record.value,
                record.version,
                record.expires_at.timestamp() if record.expires_at else "",
                index_record.value,
                index_record.version,
                index_record.expires_at.timestamp() if index_record.expires_at else "",
            ),
        )
        return int(result) == 1

    async def compare_and_set(
        self,
        *,
        key: str,
        expected_version: int,
        next_value: str,
        expires_at: datetime | None,
    ) -> AtomicStateRecord | None:
        if expires_at is not None and expires_at <= datetime.now(UTC):
            return None
        next_version = expected_version + 1
        result = await cast(
            Awaitable[int],
            self._client.eval(
                ATOMIC_STATE_CAS_SCRIPT,
                1,
                self._key(key),
                expected_version,
                next_value,
                next_version,
                expires_at.timestamp() if expires_at else "",
            ),
        )
        if int(result) != 1:
            return None
        return AtomicStateRecord(
            key=key,
            value=next_value,
            version=next_version,
            expires_at=expires_at,
        )

    async def delete(self, *, key: str, expected_version: int) -> bool:
        result = await cast(
            Awaitable[int],
            self._client.eval(
                ATOMIC_STATE_DELETE_SCRIPT,
                1,
                self._key(key),
                expected_version,
            ),
        )
        return int(result) == 1

    def _key(self, key: str) -> str:
        return f"{self._key_prefix}:atomic:{key}"
