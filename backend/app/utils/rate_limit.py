"""Rate limits and provider budgets, shared by every process through Redis.

- check_rate_limit: "at most N calls per window" for API clients.
- acquire_budget / settle_budget: "at most N units (tokens, requests) per
  window" for the AI provider. A caller that would exceed the budget waits
  for room instead of failing, so many workers together stay under the
  provider's limit.

Each check-and-record is a single Lua script, so it's atomic across processes
and machines: two workers can never both take the last slot.
"""

import time
import uuid

from backend.app.database.redis_store import key, r
from backend.app.utils.errors import ProviderBusyError

# Sliding window: drop entries older than the window, count, add if room.
_HIT = """
local now, window, limit = tonumber(ARGV[1]), tonumber(ARGV[2]), tonumber(ARGV[3])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - window)
if redis.call('ZCARD', KEYS[1]) >= limit then return 0 end
redis.call('ZADD', KEYS[1], now, ARGV[4])
redis.call('EXPIRE', KEYS[1], math.ceil(window) + 1)
return 1
"""

# Budget: reservations (id -> time) and their amounts (id -> units). Reserve
# if the window's total leaves room; otherwise say how long until the oldest
# reservation leaves the window. Floats go back as strings (Lua truncates numbers).
_RESERVE = """
local times, amounts = KEYS[1], KEYS[2]
local now, window, limit, amount = tonumber(ARGV[1]), tonumber(ARGV[2]), tonumber(ARGV[3]), tonumber(ARGV[4])
local old = redis.call('ZRANGEBYSCORE', times, '-inf', now - window)
if #old > 0 then
  redis.call('ZREMRANGEBYSCORE', times, '-inf', now - window)
  redis.call('HDEL', amounts, unpack(old))
end
local used = 0
for _, v in ipairs(redis.call('HVALS', amounts)) do used = used + tonumber(v) end
if used + amount <= limit then
  redis.call('ZADD', times, now, ARGV[5])
  redis.call('HSET', amounts, ARGV[5], ARGV[4])
  redis.call('EXPIRE', times, math.ceil(window) + 60)
  redis.call('EXPIRE', amounts, math.ceil(window) + 60)
  return {1, '0'}
end
local oldest = redis.call('ZRANGE', times, 0, 0, 'WITHSCORES')
if #oldest == 0 then return {0, '1'} end
return {0, tostring(tonumber(oldest[2]) + window - now)}
"""

_SETTLE = """
if redis.call('HEXISTS', KEYS[1], ARGV[1]) == 1 then redis.call('HSET', KEYS[1], ARGV[1], ARGV[2]) end
return 1
"""


class RateLimitExceeded(Exception):
    """Raised when a client has exceeded the allowed request rate."""


def check_rate_limit(client_id: str, *, max_requests: int, window_seconds: float) -> None:
    """Raise RateLimitExceeded if client_id has made too many calls recently;
    otherwise record this call. Sliding window."""
    ok = r().eval(_HIT, 1, key("rl", client_id), time.time(), window_seconds, max_requests, uuid.uuid4().hex)
    if not ok:
        raise RateLimitExceeded(
            f"Too many uploads from this address — limit is {max_requests} "
            f"per {int(window_seconds // 60) or 1} minute(s). Try again shortly."
        )


def _budget_keys(name: str) -> list[str]:
    return [key("budget", name, "t"), key("budget", name, "amt")]


def acquire_budget(
    name: str,
    amount: float,
    *,
    limit: float,
    window_seconds: float = 60.0,
    max_wait_seconds: float = 240.0,
) -> str:
    """Reserve `amount` units of `name`'s budget, waiting until it fits.

    Returns a reservation id to pass to settle_budget once the real usage is
    known. Raises ProviderBusyError if no room opens up within max_wait_seconds.
    """
    amount = min(amount, limit)  # one oversized request still gets to try alone
    deadline = time.time() + max_wait_seconds
    reservation = uuid.uuid4().hex
    while True:
        now = time.time()
        ok, wait = r().eval(_RESERVE, 2, *_budget_keys(name), now, window_seconds, limit, amount, reservation)
        if int(ok):
            return f"{name}|{reservation}"
        wait = float(wait)
        if now + wait > deadline:
            raise ProviderBusyError(f"AI provider budget for {name} is exhausted right now.", retry_after=wait)
        time.sleep(min(max(wait, 0.2), 5.0))


def acquire_first_available(
    keys: list[str],
    amount: float,
    *,
    limit: float,
    first_wait_seconds: float,
    max_wait_seconds: float,
) -> tuple[int, str]:
    """Reserve on the first key with room soon enough: each key but the last
    gets first_wait_seconds, the last gets max_wait_seconds. Used to spill
    over to a second model (its own budget at the provider) instead of
    waiting for the first. Returns (index of the key used, reservation id)."""
    for i, name in enumerate(keys):
        last = i == len(keys) - 1
        try:
            wait = max_wait_seconds if last else min(first_wait_seconds, max_wait_seconds)
            return i, acquire_budget(name, amount, limit=limit, max_wait_seconds=wait)
        except ProviderBusyError:
            if last:
                raise
    raise ValueError("no budget keys given")


def settle_budget(reservation_id: str, actual: float) -> None:
    """Replace a reservation's estimate with what the call really used."""
    name, _, reservation = str(reservation_id).rpartition("|")
    if name:
        r().eval(_SETTLE, 1, _budget_keys(name)[1], reservation, actual)


def budget_used(name: str, window_seconds: float = 60.0) -> float:
    times, amounts = _budget_keys(name)
    live = r().zrangebyscore(times, time.time() - window_seconds, "+inf")
    if not live:
        return 0.0
    return sum(float(v) for v in r().hmget(amounts, live) if v is not None)
