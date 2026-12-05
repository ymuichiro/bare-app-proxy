# 実装時に参照した一次資料

確認日：2026-11-05。原設計に含まれる外部参考資料をそのまま「実装検証済み」とはしない。以下はAPI／プロトコルの参照資料であり、コンパイルや動作試験の代替ではない。

- Pingora 0.9.1 ProxyHttp: https://raw.githubusercontent.com/cloudflare/pingora/0.9.1/pingora-proxy/src/proxy_trait.rs
- Pingora 0.9.1 Server: https://raw.githubusercontent.com/cloudflare/pingora/0.9.1/pingora-core/src/server/mod.rs
- Pingora HTTP Session: https://raw.githubusercontent.com/cloudflare/pingora/0.9.1/pingora-core/src/protocols/http/server.rs
- Pingora proxy lifecycle: https://raw.githubusercontent.com/cloudflare/pingora/0.9.1/pingora-proxy/src/lib.rs
- openidconnect 4.1.0: https://docs.rs/openidconnect/4.1.0/openidconnect/
- OIDC Core: https://openid.net/specs/openid-connect-core-1_0.html
- OAuth Security BCP: https://www.rfc-editor.org/rfc/rfc9700.html
- JWT BCP: https://www.rfc-editor.org/rfc/rfc8725.html
- OWASP CSRF: https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html
- Azure Shared Key: https://learn.microsoft.com/en-us/rest/api/storageservices/authorize-with-shared-key
- Azure Put Blob: https://learn.microsoft.com/en-us/rest/api/storageservices/put-blob
- S3 SigV4: https://docs.aws.amazon.com/AmazonS3/latest/API/sig-v4-header-based-auth.html
- S3 conditional writes: https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html
- Redis 0.32.7: https://docs.rs/redis/0.32.7/redis/
- Vite backend integration: https://vite.dev/guide/backend-integration

実装は固定した小さな契約向け。規格の全機能・全Provider・全S3互換製品への対応を意味しない。
