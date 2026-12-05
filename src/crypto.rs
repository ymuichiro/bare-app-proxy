use crate::error::{ApiError, ApiResult};
use aes_gcm::{
    aead::{Aead, Payload},
    Aes256Gcm, KeyInit, Nonce,
};
use base64::{
    engine::general_purpose::{STANDARD, URL_SAFE_NO_PAD},
    Engine,
};
use hmac::{Hmac, Mac};
use rand::{rngs::OsRng, RngCore};
use sha2::{Digest, Sha256};

type Hmac256 = Hmac<Sha256>;

pub fn random_id() -> String {
    let mut bytes = [0u8; 32];
    OsRng.fill_bytes(&mut bytes);
    URL_SAFE_NO_PAD.encode(bytes)
}
pub fn secret_from_env(name: &str) -> anyhow::Result<[u8; 32]> {
    let value = std::env::var(name)
        .map_err(|_| anyhow::anyhow!("missing secret environment variable {name}"))?;
    STANDARD
        .decode(value.trim())
        .ok()
        .and_then(|v| v.try_into().ok())
        .ok_or_else(|| anyhow::anyhow!("{name} must be base64 of exactly 32 random bytes"))
}
/// One versioned, unambiguous representation. IDs are independent of user paths.
pub fn encode_fields(domain: &str, fields: &[&[u8]]) -> Vec<u8> {
    let mut result = domain.as_bytes().to_vec();
    result.push(0);
    for field in fields {
        result.extend_from_slice(&(field.len() as u32).to_be_bytes());
        result.extend_from_slice(field);
    }
    result
}
pub fn principal_id(issuer: &str, subject: &str) -> String {
    format!(
        "p1_{}",
        hex::encode(Sha256::digest(encode_fields(
            "bare-app-proxy/principal/v1",
            &[issuer.as_bytes(), subject.as_bytes()]
        )))
    )
}
pub fn object_key(namespace: &str, file_id: &str) -> String {
    hex::encode(Sha256::digest(encode_fields(
        "bare-app-proxy/object/v1",
        &[namespace.as_bytes(), file_id.as_bytes()],
    )))
}
pub fn digest(value: &[u8]) -> String {
    hex::encode(Sha256::digest(value))
}
pub fn hmac(key: &[u8], message: &[u8]) -> Vec<u8> {
    let mut mac = <Hmac256 as Mac>::new_from_slice(key).expect("HMAC accepts any key length");
    mac.update(message);
    mac.finalize().into_bytes().to_vec()
}
pub fn verify_mac(key: &[u8], message: &[u8], tag: &[u8]) -> bool {
    let mut mac = <Hmac256 as Mac>::new_from_slice(key).expect("HMAC accepts any key length");
    mac.update(message);
    mac.verify_slice(tag).is_ok()
}

/// Redis holds ciphertext; keys remain in the deployment's secret store.
pub struct Vault {
    cipher: Aes256Gcm,
}
impl Vault {
    pub fn new(key: &[u8; 32]) -> Self {
        Self {
            cipher: Aes256Gcm::new_from_slice(key).expect("32 byte key"),
        }
    }
    pub fn seal(&self, context: &str, plaintext: &str) -> ApiResult<String> {
        let mut iv = [0u8; 12];
        OsRng.fill_bytes(&mut iv);
        let encrypted = self
            .cipher
            .encrypt(
                Nonce::from_slice(&iv),
                Payload {
                    msg: plaintext.as_bytes(),
                    aad: context.as_bytes(),
                },
            )
            .map_err(|_| ApiError::new(500, "encryption_failed"))?;
        let mut combined = iv.to_vec();
        combined.extend(encrypted);
        Ok(URL_SAFE_NO_PAD.encode(combined))
    }
    pub fn open(&self, context: &str, ciphertext: &str) -> ApiResult<String> {
        let bytes = URL_SAFE_NO_PAD
            .decode(ciphertext)
            .map_err(|_| ApiError::new(401, "session_unavailable"))?;
        if bytes.len() < 28 {
            return Err(ApiError::new(401, "session_unavailable"));
        }
        let plain = self
            .cipher
            .decrypt(
                Nonce::from_slice(&bytes[..12]),
                Payload {
                    msg: &bytes[12..],
                    aad: context.as_bytes(),
                },
            )
            .map_err(|_| ApiError::new(401, "session_unavailable"))?;
        String::from_utf8(plain).map_err(|_| ApiError::new(401, "session_unavailable"))
    }
}

pub struct Csrf {
    key: [u8; 32],
    ttl: i64,
}
impl Csrf {
    pub fn new(key: [u8; 32], ttl: i64) -> Self {
        Self { key, ttl }
    }
    pub fn issue(&self, sid: &str, now: i64, session_exp: i64) -> String {
        let expires = (now + self.ttl).min(session_exp);
        let nonce = random_id();
        let message = encode_fields(
            "bare-app-proxy/csrf/v1",
            &[sid.as_bytes(), nonce.as_bytes(), &expires.to_be_bytes()],
        );
        format!(
            "v1.{expires}.{nonce}.{}",
            URL_SAFE_NO_PAD.encode(hmac(&self.key, &message))
        )
    }
    pub fn verify(&self, token: &str, sid: &str, now: i64) -> ApiResult<()> {
        let denied = || ApiError::new(403, "csrf_invalid");
        if token.len() > 256 {
            return Err(denied());
        }
        let parts: Vec<_> = token.split('.').collect();
        if parts.len() != 4 || parts[0] != "v1" || parts[2].len() != 43 {
            return Err(denied());
        }
        let expires: i64 = parts[1].parse().map_err(|_| denied())?;
        if expires <= now || expires > now + self.ttl + 30 {
            return Err(denied());
        }
        let tag = URL_SAFE_NO_PAD.decode(parts[3]).map_err(|_| denied())?;
        let message = encode_fields(
            "bare-app-proxy/csrf/v1",
            &[sid.as_bytes(), parts[2].as_bytes(), &expires.to_be_bytes()],
        );
        if !verify_mac(&self.key, &message, &tag) {
            return Err(denied());
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn stable_cross_language_vectors() {
        assert_eq!(
            object_key("demo-files-v1", "file_abc"),
            "221ba4945a8e608f228241b595491e070146790b78b7cd9681f993fe8e12a226"
        );
        assert_eq!(
            principal_id("https://accounts.google.com", "123456"),
            "p1_84c18171f8cd93a2da90ef3ca4a2ee5fcc51bf38f95f61120e406e24b2c5129f"
        );
    }
    #[test]
    fn encodings_are_unambiguous_and_domain_separated() {
        assert_ne!(object_key("ab", "c"), object_key("a", "bc"));
        assert_ne!(principal_id("a", "b"), object_key("a", "b"));
        assert_eq!(object_key("a", "b"), object_key("a", "b"));
        assert_eq!(object_key("a", "b").len(), 64);
    }
    #[test]
    fn csrf_session_expiry_and_tampering() {
        let csrf = Csrf::new([42; 32], 900);
        let token = csrf.issue("a", 1000, 1900);
        assert!(csrf.verify(&token, "a", 1001).is_ok());
        assert!(csrf.verify(&token, "b", 1001).is_err());
        assert!(csrf.verify(&token, "a", 1900).is_err());
        assert!(csrf.verify(&(token + "x"), "a", 1001).is_err());
    }
    #[test]
    fn vault_aad_and_key_binding() {
        let vault = Vault::new(&[1; 32]);
        let encrypted = vault.seal("sid-a", "secret").unwrap();
        assert_eq!(vault.open("sid-a", &encrypted).unwrap(), "secret");
        assert!(vault.open("sid-b", &encrypted).is_err());
        assert!(Vault::new(&[2; 32]).open("sid-a", &encrypted).is_err());
    }
}
