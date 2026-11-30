"""The job queue, in Redis.

The same shape production queues like BullMQ and Sidekiq use: sorted sets
plus Lua scripts, so every step is atomic across any number of worker
processes and machines.

    q:ready     sorted set  job id -> time it may run (created, or a retry delay)
    q:leases    sorted set  job id -> lease expiry (a worker is running it)
    q:job:<id>  hash        owner, rec (1 = live recording), created, attempts
    q:running   hash        owner -> jobs running now (for fair scheduling)
    q:wake      list        pushed on enqueue; idle workers block on it

A running job's worker renews its lease with a heartbeat. If the worker dies,
the lease expires and the next claim puts the job back (the visibility-
timeout pattern SQS uses), or gives up on it after MAX_JOB_ATTEMPTS.

MongoDB stays the source of truth for job *state* (meeting.status); Redis
holds the scheduling. If Redis ever loses its data, recover() rebuilds the
queue from MongoDB.
"""

import time

from backend.app.database.redis_store import key, r

# Expired leases come back (or are abandoned); then the best ready job is
# leased: finished live recordings first, then the owner with the fewest jobs
# running, then the oldest. Returns {id or "", attempts, abandoned ids...}.
_CLAIM = """
local ready, leases, running = KEYS[1], KEYS[2], KEYS[3]
local now, lease = tonumber(ARGV[1]), tonumber(ARGV[2])
local max_attempts, jp, scan = tonumber(ARGV[3]), ARGV[4], tonumber(ARGV[5])
local abandoned = {}
for _, id in ipairs(redis.call('ZRANGEBYSCORE', leases, '-inf', now)) do
  redis.call('ZREM', leases, id)
  local owner = redis.call('HGET', jp .. id, 'owner')
  if owner and redis.call('HINCRBY', running, owner, -1) <= 0 then redis.call('HDEL', running, owner) end
  if tonumber(redis.call('HGET', jp .. id, 'attempts') or '0') >= max_attempts then
    redis.call('DEL', jp .. id)
    table.insert(abandoned, id)
  elseif owner then
    redis.call('ZADD', ready, tonumber(redis.call('HGET', jp .. id, 'created') or now), id)
  end
end
local best, brec, brun, bcreated = nil, -1, 0, 0
for _, id in ipairs(redis.call('ZRANGEBYSCORE', ready, '-inf', now, 'LIMIT', 0, scan)) do
  local h = redis.call('HMGET', jp .. id, 'owner', 'rec', 'created')
  if h[1] then
    local rec, created = tonumber(h[2] or '0'), tonumber(h[3] or '0')
    local run = tonumber(redis.call('HGET', running, h[1]) or '0')
    if best == nil or rec > brec or (rec == brec and (run < brun or (run == brun and created < bcreated))) then
      best, brec, brun, bcreated = id, rec, run, created
    end
  else
    redis.call('ZREM', ready, id)
  end
end
local out = {'', 0}
if best then
  redis.call('ZREM', ready, best)
  redis.call('ZADD', leases, now + lease, best)
  redis.call('HINCRBY', running, redis.call('HGET', jp .. best, 'owner'), 1)
  out = {best, redis.call('HINCRBY', jp .. best, 'attempts', 1)}
end
for _, id in ipairs(abandoned) do table.insert(out, id) end
return out
"""

# Stop running a job: free its lease. delay >= 0 puts it back to retry after
# `delay` seconds without counting the attempt; delay < 0 finishes it (the job
# is forgotten unless it is also waiting in q:ready).
_RELEASE = """
local ready, leases, running, job = KEYS[1], KEYS[2], KEYS[3], KEYS[4]
local id, now, delay = ARGV[1], tonumber(ARGV[2]), tonumber(ARGV[3])
if redis.call('ZREM', leases, id) == 1 then
  local owner = redis.call('HGET', job, 'owner')
  if owner and redis.call('HINCRBY', running, owner, -1) <= 0 then redis.call('HDEL', running, owner) end
end
if delay >= 0 then
  if redis.call('EXISTS', job) == 1 then
    if tonumber(redis.call('HGET', job, 'attempts') or '0') > 0 then redis.call('HINCRBY', job, 'attempts', -1) end
    redis.call('ZADD', ready, now + delay, id)
  end
elseif not redis.call('ZSCORE', ready, id) then
  redis.call('DEL', job)
end
return 1
"""

_SCAN = 200  # ready jobs compared per claim (fairness window)


def _keys() -> list[str]:
    return [key("q", "ready"), key("q", "leases"), key("q", "running")]


def _job(job_id: str) -> str:
    return key("q", "job", job_id)


def enqueue(job_id: str, *, owner: str, recording: bool, created: float, attempts: int = 0) -> None:
    pipe = r().pipeline()
    pipe.hset(_job(job_id), mapping={"owner": owner, "rec": int(recording), "created": created})
    pipe.hsetnx(_job(job_id), "attempts", attempts)
    pipe.zadd(key("q", "ready"), {job_id: created})
    pipe.lpush(key("q", "wake"), 1)
    pipe.ltrim(key("q", "wake"), 0, 99)
    pipe.execute()


def claim(*, lease_seconds: float, max_attempts: int) -> tuple[str | None, int, list[str]]:
    """Lease the next job. Returns (job id or None, its attempt number, ids abandoned)."""
    out = r().eval(_CLAIM, 3, *_keys(), time.time(), lease_seconds, max_attempts, key("q", "job", ""), _SCAN)
    job_id, attempts, abandoned = out[0], int(out[1]), list(out[2:])
    return (job_id or None), attempts, abandoned


def renew(job_id: str, lease_seconds: float) -> None:
    r().zadd(key("q", "leases"), {job_id: time.time() + lease_seconds}, xx=True)


def retry_later(job_id: str, delay_seconds: float) -> None:
    r().eval(_RELEASE, 4, *_keys(), _job(job_id), job_id, time.time(), max(delay_seconds, 0))


def finish(job_id: str) -> None:
    r().eval(_RELEASE, 4, *_keys(), _job(job_id), job_id, time.time(), -1)


def remove(job_id: str) -> None:
    r().zrem(key("q", "ready"), job_id)
    finish(job_id)


def is_queued(job_id: str) -> bool:
    return bool(r().exists(_job(job_id)))


def depth() -> int:
    return r().zcard(key("q", "ready"))


def wait_for_work(timeout: float) -> None:
    """Block until something is enqueued (any process) or `timeout` passes."""
    r().blpop([key("q", "wake")], timeout=max(timeout, 0.01))
