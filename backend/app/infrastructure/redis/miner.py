"""Shared provider admission, request and token reconciliation, and fault isolation."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.miner.entities import Claim
from app.registry.settings import settings

# A worker obtains capacity before the database dispatch fence. Keep each
# permit for a full minute from its *latest* permissible dispatch, even if
# authorization blocks. Use the Redis clock for all shared accounting.
MAX_DISPATCH_DELAY = 2
_WINDOW = (
    f"local grace={MAX_DISPATCH_DELAY}\n"
    + """
local span=60+grace
local tm=redis.call('TIME')
local sec=tonumber(tm[1])
local now=sec*1000+math.floor(tm[2]/1000)
local function window(key)
 local data=redis.call('HMGET',key,'cursor','calls','spent')
 local prev=tonumber(data[1] or sec)
 local calls=tonumber(data[2] or 0)
 local spent=tonumber(data[3] or 0)
 if sec-prev>span then
  redis.call('DEL',key)
  return 0,0
 end
 if sec>prev then
  for t=prev-span,sec-span-1 do
   local counts=redis.call('HMGET',key,'n'..t,'u'..t)
   if counts[1] then
    calls=calls-tonumber(counts[1])
    spent=spent-tonumber(counts[2])
    redis.call('HDEL',key,'n'..t,'u'..t)
   end
  end
  redis.call('HSET',key,'cursor',sec,'calls',calls,'spent',spent)
 end
 return calls,spent
end
"""
)
_ACQUIRE = (
    _WINDOW
    + """
local factor=tonumber(redis.call('GET',KEYS[5]) or '100')/100
if ARGV[8]~='live' and factor<1 then return {4,30000} end
local probes={}
for i=7,10,3 do
 local blocked=redis.call('PTTL',KEYS[i+1])
 if blocked>0 then return {i==7 and 4 or 5,blocked} end
 if tonumber(redis.call('GET',KEYS[i]) or 0)>=5 then
  local probe=redis.call('PTTL',KEYS[i+2])
  if probe>0 then return {i==7 and 4 or 5,probe} end
  table.insert(probes,KEYS[i+2])
 end
end
local demand=tonumber(ARGV[1])
local rows={}
for i=1,3 do
 local rpm=tonumber(ARGV[2*i])
 local tpm=tonumber(ARGV[2*i+1])
 if i==1 then rpm=math.floor(rpm*factor) tpm=math.floor(tpm*factor) end
 if rpm<=0 or tpm<demand then return {i,60000} end
 local calls,spent=window(KEYS[i])
 if calls+1>rpm or spent+demand>tpm then
  for s=sec-span,sec do
   local counts=redis.call('HMGET',KEYS[i],'n'..s,'u'..s)
   calls=calls-tonumber(counts[1] or 0)
   spent=spent-tonumber(counts[2] or 0)
   if calls+1<=rpm and spent+demand<=tpm then return {i,(s+span+1)*1000-now} end
  end
  return {i,60000}
 end
 local c=redis.call('HMGET',KEYS[i],'time','req','tokens')
 local elapsed=math.max(0,now-tonumber(c[1] or now))
 local burst=math.max(1,math.floor(rpm/12))
 local token_burst=math.max(demand,math.floor(tpm/12))
 local req=math.min(burst,tonumber(c[2] or burst)+elapsed*rpm/60000)
 local tokens=math.min(token_burst,tonumber(c[3] or token_burst)+elapsed*tpm/60000)
 local remaining=math.max((1-req)*60000/rpm,(demand-tokens)*60000/tpm)
 if remaining>0 then return {i,math.ceil(remaining)} end
 rows[i]={req-1,tokens-demand,calls+1,spent+demand}
end
if not redis.call('SET',KEYS[4],sec,'NX','EX',300) then return {6,1000} end
for _,key in ipairs(probes) do redis.call('SET',key,KEYS[4],'EX',ARGV[9]) end
for i=1,3 do
 local row=rows[i]
 redis.call('HSET',KEYS[i],'time',now,'req',row[1],'tokens',row[2],'cursor',sec,'calls',row[3],'spent',row[4])
 redis.call('HINCRBY',KEYS[i],'n'..sec,1)
 redis.call('HINCRBY',KEYS[i],'u'..sec,demand)
 redis.call('EXPIRE',KEYS[i],120)
end
return {0,0}
"""
)
# Only a successful acquire can complete. The same attempt cannot be
# refunded twice, trigger multiple incidents or clear the circuit on replay.
_RECONCILE = """
local sec=redis.call('GET',KEYS[4])
if not sec or sec=='done' then return 0 end
redis.call('SET',KEYS[4],'done','EX',300)
local result=ARGV[2]
local delta=tonumber(ARGV[1])
for i=1,3 do
 local key=KEYS[i]
 if redis.call('HEXISTS',key,'n'..sec)==1 then
  if delta~=0 then
   redis.call('HINCRBYFLOAT',key,'tokens',delta)
   redis.call('HINCRBY',key,'u'..sec,-delta)
   redis.call('HINCRBY',key,'spent',-delta)
  end
  if result=='cancel' then
   redis.call('HINCRBYFLOAT',key,'req',1)
   redis.call('HINCRBY',key,'n'..sec,-1)
   redis.call('HINCRBY',key,'calls',-1)
  end
 end
end
local function failure(i)
 local count=redis.call('INCR',KEYS[i])
 redis.call('EXPIRE',KEYS[i],180)
 if count>=5 then redis.call('SET',KEYS[i+1],1,'EX',60) end
end
local function recover(i)
 local sampling=redis.call('GET',KEYS[i+2])
 if sampling==KEYS[4] or tonumber(redis.call('GET',KEYS[i]) or 0)<5 then
  redis.call('DEL',KEYS[i])
 end
end
if result=='ok' then
 recover(7)
 recover(10)
 local f=tonumber(redis.call('GET',KEYS[5]) or '100')
 if f<100 and redis.call('SET',KEYS[6],1,'NX','EX',5) then
  redis.call('SET',KEYS[5],math.min(100,f+5),'EX',120)
 end
elseif result=='invalid_response' or result=='provider_contract' then
 failure(10)
elseif result=='rate_limit' or result=='timeout' or result=='provider_unavailable' then
 failure(7)
 if result=='rate_limit' then
  local f=math.max(10,math.floor(tonumber(redis.call('GET',KEYS[5]) or '100')*.65))
  redis.call('SET',KEYS[5],f,'EX',120)
 end
end
for i=9,12,3 do
 if redis.call('GET',KEYS[i])==KEYS[4] then redis.call('DEL',KEYS[i]) end
end
return 1
"""
_CAPACITY = (
    _WINDOW
    + """
local calls,spent=window(KEYS[1])
-- Report a minute of traffic separately from the extra guarded headroom.
local minute_calls,minute_spent=calls,spent
for s=sec-span,sec-61 do
 local bucket=redis.call('HMGET',KEYS[1],'n'..s,'u'..s)
 minute_calls=minute_calls-tonumber(bucket[1] or 0)
 minute_spent=minute_spent-tonumber(bucket[2] or 0)
end
return {minute_calls,minute_spent,calls,spent,tonumber(redis.call('GET',KEYS[2]) or '100'),math.max(0,redis.call('PTTL',KEYS[3]))}
"""
)

PREFIX = "pp:{miner}:"
CIRCUIT = PREFIX + "blocked"
FACTOR = PREFIX + "rate"
FAULTS = PREFIX + "faults"
REASONS = (
    None,
    "provider_rate",
    "organization_rate",
    "project_rate",
    "provider_circuit",
    "bundle_circuit",
    "permit_in_use",
)


@dataclass(frozen=True)
class Permit:
    """A successful atomic permit or a safe, customer-visible reason to wait."""

    reason: str | None = None
    delay: float = 0


class RateLimiter:
    """Budget physical attempts across all workers sharing a Google project."""

    def __init__(self, client: Redis):
        self.client = client

    @staticmethod
    def _keys(claim: Claim, bundle: str = ""):
        scoped = PREFIX + "bundle:" + sha256(bundle.encode("utf-8")).hexdigest() + ":"
        return (
            PREFIX + "global",
            PREFIX + "org:" + str(claim.org_id),
            PREFIX + "project:" + str(claim.project_id),
            PREFIX + "permit:" + str(claim.lease),
            FACTOR,
            PREFIX + "ramp",
            FAULTS,
            CIRCUIT,
            PREFIX + "probe",
            scoped + "faults",
            scoped + "blocked",
            scoped + "probe",
        )

    async def acquire(self, claim: Claim, tokens: int, bundle: str = "") -> Permit:
        """Defer on Redis outage. Google spending estimates never gate healthy activity."""
        if tokens <= 0:
            raise ValueError("A positive token reservation is required.")
        org = settings.miner_throughput(claim.org_id)
        keys = self._keys(claim, bundle)
        try:
            reason, ms = await self.client.eval(
                _ACQUIRE,
                len(keys),
                *keys,
                tokens,
                settings.MINER_PROVIDER_RPM,
                settings.MINER_PROVIDER_TPM,
                org.requests_per_minute,
                org.input_tokens_per_minute,
                claim.policy.requests_per_minute,
                org.input_tokens_per_minute,
                claim.origin,
                int(settings.MINER_TIMEOUT_SECONDS) + 5,
            )
        except (RedisError, TimeoutError, OSError):
            return Permit("rate_control_unavailable", 15)
        return Permit(REASONS[reason], ms / 1000)

    async def cancel(self, claim: Claim, estimate: int, bundle: str = "") -> None:
        """Refund a permit only when the SQL dispatch fence rejects an unsent request."""
        keys = self._keys(claim, bundle)
        await self.client.eval(_RECONCILE, len(keys), *keys, estimate, "cancel")

    async def complete(
        self, claim: Claim, estimate: int, actual: int | None, error: str | None = None, bundle: str = ""
    ) -> None:
        """Return unused permits once or debit underestimates. Keep uncertain spend reserved."""
        keys = self._keys(claim, bundle)
        await self.client.eval(
            _RECONCILE, len(keys), *keys, estimate - actual if actual is not None else 0, error or "ok"
        )

    async def capacity(self) -> dict[str, int]:
        """Observe the live global rolling window and effective headroom without taking a permit."""
        observed, tokens, calls, spent, percent, delay = await self.client.eval(
            _CAPACITY, 3, PREFIX + "global", FACTOR, CIRCUIT
        )
        return dict(
            requests_last_minute=observed,
            tokens_last_minute=tokens,
            rate_percent=percent,
            requests_remaining=max(0, settings.MINER_PROVIDER_RPM * percent // 100 - calls),
            tokens_remaining=max(0, settings.MINER_PROVIDER_TPM * percent // 100 - spent),
            circuit_ms=delay,
        )
