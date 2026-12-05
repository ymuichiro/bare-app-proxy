use crate::{
    config,
    error::{ApiError, ApiResult},
};
use redis::{
    aio::{ConnectionManager, ConnectionManagerConfig},
    AsyncCommands, Script,
};
use std::time::Duration;

#[derive(Clone)]
pub struct Store {
    pub connection: ConnectionManager,
    prefix: String,
    timeout: Duration,
}

pub enum RefreshClaim {
    Acquired,
    Busy,
    StaleSession,
}

pub(crate) const REFRESH_LEASE_MS: u64 = 15_000;

impl Store {
    pub async fn new(cfg: &config::Redis, client: redis::Client) -> anyhow::Result<Self> {
        let connect_timeout = Duration::from_secs(5);
        let options = ConnectionManagerConfig::new()
            .set_connection_timeout(connect_timeout)
            .set_max_delay(1_000);
        let connection = tokio::time::timeout(
            connect_timeout,
            ConnectionManager::new_with_config(client, options),
        )
        .await??;
        Ok(Self {
            connection,
            prefix: cfg.key_prefix.clone(),
            timeout: Duration::from_millis(cfg.command_timeout_ms),
        })
    }
    pub fn key(&self, kind: &str, id: &str) -> String {
        format!("{}:{}:{}", self.prefix, kind, id)
    }
    pub async fn command<T, F>(&self, f: F) -> ApiResult<T>
    where
        F: std::future::Future<Output = redis::RedisResult<T>> + Send,
    {
        tokio::time::timeout(self.timeout, f)
            .await
            .map_err(|_| ApiError::new(503, "store_timeout"))?
            .map_err(|_| ApiError::new(503, "store_unavailable"))
    }
    pub async fn ping(&self) -> ApiResult<()> {
        let mut c = self.connection.clone();
        let _: String = self.command(redis::cmd("PING").query_async(&mut c)).await?;
        Ok(())
    }
    pub async fn put(&self, key: &str, value: &str, ttl: u64) -> ApiResult<()> {
        let mut c = self.connection.clone();
        self.command(c.set_ex(key, value, ttl)).await
    }
    pub async fn get(&self, key: &str) -> ApiResult<Option<String>> {
        let mut c = self.connection.clone();
        self.command(c.get(key)).await
    }
    pub async fn delete(&self, key: &str) -> ApiResult<bool> {
        let mut c = self.connection.clone();
        let deleted: i64 = self.command(c.del(key)).await?;
        Ok(deleted == 1)
    }
    pub async fn take_if_equal(&self, key: &str, expected: &str) -> ApiResult<bool> {
        let mut c = self.connection.clone();
        let n: i64 = self.command(Script::new("if redis.call('GET',KEYS[1]) == ARGV[1] then return redis.call('DEL',KEYS[1]) end return 0")
            .key(key).arg(expected).invoke_async(&mut c)).await?;
        Ok(n == 1)
    }
    pub async fn session_save(&self, sid: &str, data: &str, ttl: i64) -> ApiResult<()> {
        let mut c = self.connection.clone();
        let _: i64 = self.command(Script::new("redis.call('HSET',KEYS[1],'data',ARGV[1]); return redis.call('EXPIRE',KEYS[1],ARGV[2])")
            .key(self.key("session", sid)).arg(data).arg(ttl).invoke_async(&mut c)).await?;
        Ok(())
    }
    pub async fn session_load_touch(&self, sid: &str, ttl: i64) -> ApiResult<Option<String>> {
        let mut c = self.connection.clone();
        self.command(Script::new("local v=redis.call('HGET',KEYS[1],'data'); if v then redis.call('EXPIRE',KEYS[1],ARGV[1]) end; return v")
            .key(self.key("session", sid)).arg(ttl.max(1)).invoke_async(&mut c)).await
    }
    pub async fn claim_refresh(
        &self,
        sid: &str,
        expected: &str,
        owner: &str,
    ) -> ApiResult<RefreshClaim> {
        const LUA: &str = r#"
if redis.call('HGET',KEYS[1],'data') ~= ARGV[1] then return 2 end
if redis.call('SET',KEYS[2],ARGV[2],'NX','PX',ARGV[3]) then return 1 end
return 0
"#;
        let mut c = self.connection.clone();
        let answer: u8 = self
            .command(
                Script::new(LUA)
                    .key(self.key("session", sid))
                    .key(self.key("refresh-lock", sid))
                    .arg(expected)
                    .arg(owner)
                    .arg(REFRESH_LEASE_MS)
                    .invoke_async(&mut c),
            )
            .await?;
        match answer {
            0 => Ok(RefreshClaim::Busy),
            1 => Ok(RefreshClaim::Acquired),
            2 => Ok(RefreshClaim::StaleSession),
            _ => Err(ApiError::new(503, "store_unavailable")),
        }
    }
    /// Only the current lease holder can write or revoke the session it read.
    pub async fn finish_refresh(
        &self,
        sid: &str,
        expected: &str,
        owner: &str,
        replacement: Option<&str>,
    ) -> ApiResult<bool> {
        const LUA: &str = r#"
if redis.call('GET',KEYS[2]) ~= ARGV[2] or redis.call('HGET',KEYS[1],'data') ~= ARGV[1] then
  return 0
end
if ARGV[3] then
  redis.call('HSET',KEYS[1],'data',ARGV[3])
else
  redis.call('DEL',KEYS[1])
end
return 1
"#;
        let mut c = self.connection.clone();
        let script = Script::new(LUA);
        let mut invocation = script.prepare_invoke();
        invocation
            .key(self.key("session", sid))
            .key(self.key("refresh-lock", sid))
            .arg(expected)
            .arg(owner);
        if let Some(data) = replacement {
            invocation.arg(data);
        }
        let n: i64 = self.command(invocation.invoke_async(&mut c)).await?;
        Ok(n == 1)
    }
    pub async fn unlock(&self, sid: &str, owner: &str) -> ApiResult<()> {
        self.take_if_equal(&self.key("refresh-lock", sid), owner)
            .await?;
        Ok(())
    }
    /// Reserve both login budgets atomically. Only admitted requests create client keys.
    pub async fn login_admission(&self, client: &str, burst: u32) -> ApiResult<()> {
        const LUA: &str = r#"
local time = redis.call('TIME')
local now = tonumber(time[1]) + tonumber(time[2])/1000000
local function available(key, rate, burst)
    local v = redis.call('HMGET', key, 'tokens', 'at')
    return math.min(burst, (tonumber(v[1]) or burst) + math.max(0, now-(tonumber(v[2]) or now))*rate)
end
local global_burst, client_burst = tonumber(ARGV[1]), tonumber(ARGV[2])
local client = available(KEYS[2], 0.5, client_burst)
local shared = available(KEYS[1], 1, global_burst)
local retry = math.ceil(math.max(0, (1-client)*2, 1-shared))
if retry > 0 then return retry end
redis.call('HSET', KEYS[1], 'tokens', shared-1, 'at', now)
redis.call('EXPIRE', KEYS[1], global_burst)
redis.call('HSET', KEYS[2], 'tokens', client-1, 'at', now)
redis.call('EXPIRE', KEYS[2], client_burst*2)
return 0
"#;
        let burst = burst.max(2);
        let mut c = self.connection.clone();
        let retry: u64 = self
            .command(
                Script::new(LUA)
                    .key(self.key("rate", "auth-login"))
                    .key(self.key("auth-login-client", client))
                    .arg(burst)
                    .arg((burst / 2).min(12))
                    .invoke_async(&mut c),
            )
            .await?;
        if retry > 0 {
            return Err(ApiError::retry(429, "rate_limited", retry));
        }
        Ok(())
    }

    /// Lua owns the timestamp, avoiding Replica clock disagreement.
    pub async fn token_bucket(&self, id: &str, rate: u32, burst: u32) -> ApiResult<()> {
        const LUA: &str = r#"
local time = redis.call('TIME')
local now = tonumber(time[1]) + tonumber(time[2])/1000000
local rate, burst = tonumber(ARGV[1]), tonumber(ARGV[2])
local v = redis.call('HMGET',KEYS[1],'tokens','at')
local tokens, at = tonumber(v[1]) or burst, tonumber(v[2]) or now
tokens = math.min(burst, tokens + math.max(0, now-at)*rate)
local retry = 0
if tokens >= 1 then tokens=tokens-1 else retry=math.ceil((1-tokens)/rate) end
redis.call('HSET',KEYS[1],'tokens',tokens,'at',now)
redis.call('EXPIRE',KEYS[1],math.max(2,math.ceil(burst/rate)*2))
return retry
"#;
        let mut c = self.connection.clone();
        let retry: u64 = self
            .command(
                Script::new(LUA)
                    .key(self.key("rate", id))
                    .arg(rate)
                    .arg(burst)
                    .invoke_async(&mut c),
            )
            .await?;
        if retry > 0 {
            Err(ApiError::retry(429, "rate_limited", retry))
        } else {
            Ok(())
        }
    }
    pub async fn daily(&self, id: &str, maximum: u64) -> ApiResult<()> {
        const LUA: &str = r#"
local now = tonumber(redis.call('TIME')[1])
local day = math.floor(now/86400)
local stored_day = tonumber(redis.call('HGET',KEYS[1],'day'))
local count = tonumber(redis.call('HGET',KEYS[1],'count')) or 0
if stored_day ~= day then count = 0 end
if count >= tonumber(ARGV[1]) then return 86400-now%86400 end
redis.call('HSET',KEYS[1],'day',day,'count',count+1)
redis.call('EXPIRE',KEYS[1],86400-now%86400+60)
return 0
"#;
        let mut c = self.connection.clone();
        let retry: u64 = self
            .command(
                Script::new(LUA)
                    .key(self.key("daily", id))
                    .arg(maximum)
                    .invoke_async(&mut c),
            )
            .await?;
        if retry > 0 {
            Err(ApiError::retry(429, "daily_limit", retry))
        } else {
            Ok(())
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    #[ignore = "requires an isolated Redis fixture in BAP_TEST_REDIS_URL"]
    async fn refresh_updates_are_atomic() {
        let config = config::Redis {
            url_env: "BAP_TEST_REDIS_URL".into(),
            key_prefix: format!("bap:test:{}", crate::crypto::random_id()),
            command_timeout_ms: 2_000,
        };
        let client = redis::Client::open(config::env(&config.url_env).unwrap()).unwrap();
        let first = Store::new(&config, client.clone()).await.unwrap();
        let second = Store::new(&config, client).await.unwrap();
        let (sid, old, new) = (
            "test-session",
            "session-before-refresh",
            "refreshed-session",
        );

        first.session_save(sid, old, 60).await.unwrap();
        assert!(matches!(
            first.claim_refresh(sid, old, "first").await.unwrap(),
            RefreshClaim::Acquired
        ));
        assert!(matches!(
            second.claim_refresh(sid, old, "second").await.unwrap(),
            RefreshClaim::Busy
        ));
        assert!(first
            .finish_refresh(sid, old, "first", Some(new))
            .await
            .unwrap());
        first.unlock(sid, "first").await.unwrap();

        assert!(matches!(
            second.claim_refresh(sid, old, "second").await.unwrap(),
            RefreshClaim::StaleSession
        ));
        assert!(matches!(
            second.claim_refresh(sid, new, "second").await.unwrap(),
            RefreshClaim::Acquired
        ));
        assert!(!first.finish_refresh(sid, new, "first", None).await.unwrap());
        assert!(!second
            .finish_refresh(sid, old, "second", None)
            .await
            .unwrap());
        assert_eq!(
            second.session_load_touch(sid, 60).await.unwrap().as_deref(),
            Some(new)
        );

        first.delete(&first.key("session", sid)).await.unwrap();
        assert!(!second
            .finish_refresh(sid, new, "second", Some(old))
            .await
            .unwrap());
        assert!(first.session_load_touch(sid, 60).await.unwrap().is_none());
        second.unlock(sid, "second").await.unwrap();

        first.session_save(sid, old, 60).await.unwrap();
        assert!(matches!(
            first.claim_refresh(sid, old, "first").await.unwrap(),
            RefreshClaim::Acquired
        ));
        assert!(first.finish_refresh(sid, old, "first", None).await.unwrap());
        assert!(second.session_load_touch(sid, 60).await.unwrap().is_none());
        first.unlock(sid, "first").await.unwrap();

        first.session_save(sid, old, 60).await.unwrap();
        let (first_claim, second_claim) = tokio::join!(
            first.claim_refresh(sid, old, "first"),
            second.claim_refresh(sid, old, "second"),
        );
        let (expired, expired_owner, successor, successor_owner) =
            match (first_claim.unwrap(), second_claim.unwrap()) {
                (RefreshClaim::Acquired, RefreshClaim::Busy) => {
                    (&first, "first", &second, "second")
                }
                (RefreshClaim::Busy, RefreshClaim::Acquired) => {
                    (&second, "second", &first, "first")
                }
                _ => panic!("exactly one concurrent refresh should acquire the lease"),
            };

        // Expire the first lease on the Redis server without a wall-clock sleep.
        let lease_key = first.key("refresh-lock", sid);
        let mut connection = first.connection.clone();
        let expired_in_redis: bool = first
            .command(connection.pexpire(&lease_key, 0))
            .await
            .unwrap();
        assert!(expired_in_redis);
        assert!(matches!(
            successor
                .claim_refresh(sid, old, successor_owner)
                .await
                .unwrap(),
            RefreshClaim::Acquired
        ));
        assert!(!expired
            .finish_refresh(sid, old, expired_owner, Some("expired-update"))
            .await
            .unwrap());
        expired.unlock(sid, expired_owner).await.unwrap();
        assert!(successor
            .finish_refresh(sid, old, successor_owner, Some(new))
            .await
            .unwrap());
        assert_eq!(
            first.session_load_touch(sid, 60).await.unwrap().as_deref(),
            Some(new)
        );
        successor.unlock(sid, successor_owner).await.unwrap();
    }
}
