-- Admission for one request, atomic inside Redis. One round trip decides the outcome.
--
-- KEYS[1]  k:{key_id}  key record: org, state, digest, retire_at_ms, expires_at_ms
-- ARGV[1]  mode        "charge" spends quota and tokens; "verify" only authenticates
-- ARGV[2]  now         override in milliseconds, or '' (honoured only in test mode, set by the caller)
-- ARGV[3]  cost        calls to charge
-- ARGV[4]  n           number of candidate digests (one per configured pepper version)
-- ARGV[5..] digests    HMAC candidates, lowest pepper version first.
--                       A success reports the 1-based index of the candidate that matched.
--
-- Every other key (plan, bucket, counters, abuse) is derived from the org id inside the script.
-- Single-node Redis only (design 7.3): a cluster would need hash tags.
--
-- A rejection is a strike only if it arrives before the Retry-After of the previous rejection has passed.
--
-- Return codes:
--   0 ADMITTED or VERIFIED (the last value is 1 when the holder must replace its key)     1 INVALID       2 REVOKED      3 EXPIRED
--   4 RATE_LIMITED (warning; 4th value is 1 when this rejection recorded a new strike)   5 QUOTA         6 ABUSE_BLOCKED (created flag in 4th value)
--   7 NEED_KEY                 8 NEED_ORG     9 NEED_SEED (counter missing; seed it, then retry)

local function civil_from_days(z)
  z = z + 719468
  local era = math.floor(z / 146097)
  local doe = z - era * 146097
  local yoe = math.floor((doe - math.floor(doe / 1460) + math.floor(doe / 36524) - math.floor(doe / 146096)) / 365)
  local y = yoe + era * 400
  local doy = doe - (365 * yoe + math.floor(yoe / 4) - math.floor(yoe / 100))
  local mp = math.floor((5 * doy + 2) / 153)
  local d = doy - math.floor((153 * mp + 2) / 5) + 1
  local m = mp < 10 and mp + 3 or mp - 9
  if m <= 2 then y = y + 1 end
  return y, m, d
end

local function days_from_civil(y, m, d)
  if m <= 2 then y = y - 1 end
  local era = math.floor(y / 400)
  local yoe = y - era * 400
  local mp = (m > 2) and (m - 3) or (m + 9)
  local doy = math.floor((153 * mp + 2) / 5) + d - 1
  local doe = yoe * 365 + math.floor(yoe / 4) - math.floor(yoe / 100) + doy
  return era * 146097 + doe - 719468
end

local function constant_time_equal(a, b)
  if #a ~= #b then
    return false
  end
  local diff = 0
  for i = 1, #a do
    diff = bit.bor(diff, bit.bxor(string.byte(a, i), string.byte(b, i)))
  end
  return diff == 0
end

local function to_table(flat)
  local t = {}
  for i = 1, #flat, 2 do
    t[flat[i]] = flat[i + 1]
  end
  return t
end

local mode = ARGV[1]
local now
if ARGV[2] ~= '' then
  now = tonumber(ARGV[2])
else
  local t = redis.call('TIME')
  now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end

local cost = tonumber(ARGV[3])
local n = tonumber(ARGV[4])

local key = to_table(redis.call('HGETALL', KEYS[1]))
if next(key) == nil then
  return {7}
end

local stored = key['digest'] or ''
local notice = tonumber(key['notice'] or 0)
local matched_index = 0
for i = 1, n do
  if constant_time_equal(stored, ARGV[4 + i]) then
    matched_index = i
  end
end
if matched_index == 0 or stored == '' then
  return {1}
end

if key['state'] == 'revoked' then
  return {2}
end
local retire_at = tonumber(key['retire_at_ms'] or 0)
local expires_at = tonumber(key['expires_at_ms'] or 0)
if (retire_at > 0 and now >= retire_at) or (expires_at > 0 and now >= expires_at) then
  return {3}
end

local org = key['org']
local org_plan = to_table(redis.call('HGETALL', 'o:' .. org))
if next(org_plan) == nil then
  return {8}
end
local rate = tonumber(org_plan['rate'])
local burst = tonumber(org_plan['burst'])
local burst_mt = burst * 1000
local quota = tonumber(org_plan['quota'])
local price = tonumber(org_plan['price_paise'])
local plan_version = tonumber(org_plan['plan_version_id'])

local days = math.floor(now / 86400000)
local y, m = civil_from_days(days)
local period = y * 100 + m
local ny, nm = y, m + 1
if nm == 13 then
  ny, nm = y + 1, 1
end
local resets_at = days_from_civil(ny, nm, 1) * 86400000

local abuse_key = 'ab:' .. org
local abuse = to_table(redis.call('HGETALL', abuse_key))
local blocked_until = tonumber(abuse['blocked_until'] or 0)
if blocked_until > now then
  return {6, blocked_until - now, blocked_until, 0}
end

if mode == 'verify' then
  return {0, 0, 0, 0, 0, period, plan_version, price, rate, burst, matched_index, notice}
end

local quota_key = 'q:' .. org .. ':' .. period
-- A missing counter means Redis lost it (design 10.4). Hand back to the caller to seed it from the ledger.
if redis.call('EXISTS', quota_key) == 0 then
  return {9, period}
end
local counters = to_table(redis.call('HGETALL', quota_key))
local admitted = tonumber(counters['admitted'] or 0)
local refunded = tonumber(counters['refunded'] or 0)
local used = admitted - refunded
if used + cost > quota then
  return {5, resets_at, used, quota}
end

local bucket_key = 'b:' .. org
local bucket = to_table(redis.call('HGETALL', bucket_key))
local mt = tonumber(bucket['mt'] or burst_mt)
local ts = tonumber(bucket['ts'] or now)
mt = math.min(burst_mt, mt + math.max(0, now - ts) * rate)
local need = cost * 1000

if mt < need then
  local retry_ms = math.ceil((need - mt) / rate)
  local retry_until = tonumber(abuse['retry_until_ms'] or 0)
  local early = now < retry_until
  local strikes = tonumber(abuse['strikes'] or 0)
  local last_reject = tonumber(abuse['last_reject_ms'] or 0)
  if last_reject > 0 and now - last_reject > 3600000 then
    strikes = 0
  end
  local strike_minute = tonumber(abuse['strike_minute'] or -1)
  local new_strike = 0
  -- A strike needs a retry that came before the previous Retry-After had passed (design D-28).
  -- Polite clients that wait never collect one. At most one strike per org per minute.
  if early then
    local minute = math.floor(now / 60000)
    if strike_minute ~= minute then
      strikes = strikes + 1
      strike_minute = minute
      new_strike = 1
    end
  end
  if strikes >= 4 then
    local last_end = tonumber(abuse['last_block_end'] or 0)
    local prev = tonumber(abuse['block_seconds'] or 0)
    local dur = 900
    if prev > 0 and now - last_end <= 86400000 then
      dur = math.min(prev * 2, 86400)
    end
    local until_ms = now + dur * 1000
    redis.call('HSET', abuse_key,
      'strikes', 0, 'strike_minute', strike_minute, 'last_reject_ms', now,
      'retry_until_ms', now + retry_ms,
      'blocked_until', until_ms, 'block_seconds', dur, 'last_block_end', until_ms)
    redis.call('HSET', bucket_key, 'mt', mt, 'ts', now)
    return {6, dur * 1000, until_ms, 1}
  end
  redis.call('HSET', abuse_key,
    'strikes', strikes, 'strike_minute', strike_minute, 'last_reject_ms', now,
    'retry_until_ms', now + retry_ms)
  redis.call('HSET', bucket_key, 'mt', mt, 'ts', now)
  return {4, retry_ms, strikes, new_strike}
end

mt = mt - need
redis.call('HSET', bucket_key, 'mt', mt, 'ts', now)
redis.call('EXPIRE', bucket_key, 86400 * 40)
local new_admitted = redis.call('HINCRBY', quota_key, 'admitted', cost)
redis.call('EXPIRE', quota_key, 86400 * 40)
return {0, mt, new_admitted - refunded, quota, resets_at, period, plan_version, price, rate, burst, matched_index, notice}
