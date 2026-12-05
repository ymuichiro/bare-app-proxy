# セキュリティテストケースと脅威観点

この文書は機能試験の正常動作とは別に、攻撃入力が信頼境界を越えたときの影響を確認する。実施は隔離したFixture/一時Container上で行い、実ユーザー・実Cloud Secret・他者環境へ攻撃しない。

## 資産・信頼境界・守る性質

| 資産 | 境界 | 保護すべき性質 |
|---|---|---|
| Session JWT、Refresh Token、OIDC Code、state/nonce/verifier | Browser/IdP↔Proxy、Redis | 偽造・再利用・漏えい防止、Sessionへの正しい結合 |
| Principal、File ID、Object Key | Client↔Gateway、Gateway↔Application/Storage | 改ざんIdentityとIDORを防ぎ、認可なしに対象へ到達させない |
| Backend/Hook/Storage資格情報、署名鍵 | Deployment Secret→Proxy→固定上流 | 用途分離、最小転送、Log/Response非露出 |
| File Body/Download | Client↔Proxy↔Provider | 所有者認可、上書き不可、Streaming、Active Contentを同一Originで実行しない |
| Redis Session/Limit/Queue state | Proxy↔Redis | 偽状態・再生・無制限化を防止、障害時Fail Closed |
| Queue/Connection/Buffer/CPU | Untrusted Client↔Proxy | 有界な接続・待機・Memory・CPU占有 |
| Routing/Provider URL | Admin Configuration→Proxy | 固定接続先、攻撃者制御のSSRFを防ぐ |
| Logs/Errors | Proxy→Operator/User | 機密値を記録/返却せず、障害追跡に必要な情報は残す |

## セキュリティ試験一覧

| ID | 攻撃観点・試行 | 期待する制御・合否 |
|---|---|---|
| SEC-001 | File URLに../、%2e%2e、混在Case、Encoded Slash/Backslashを使用 | Gateway Path境界で拒否。Root/Backend/Storage対象を逸脱しない |
| SEC-002 | 二重Decode、%25、二重Slash、Unicode類似Slash、NUL/制御文字 | Router/Hook/Object Keyで異なるFile IDに解釈されない。禁止形式は入口拒否 |
| SEC-003 | return_toに絶対URL、//host、userinfo、backslash、encoded host | OIDC後も固定Originと許可SPA Prefix内の相対Pathだけ |
| SEC-004 | Host/X-Forwarded-Host/Protoを攻撃者値にしてLogin/Origin/Redirectを生成 | 公開Originは固定Config。偽HostからRedirect/Trusted URLを作らない |
| SEC-005 | Hook/IdP/Storage URLをClient Header、Query、File IDから制御 | 外部入力はConnection Host/Port/Schemeに使われない |
| SEC-006 | Config Hook URLを攻撃的Redirectの先へ設定しRedirect追跡を誘う | HTTP ClientがRedirectしない。固定Endpointの契約外応答として失敗 |
| SEC-007 | DNS Rebinding/短TTLで固定Endpointの解決先を変える | DNSはConfig Hostのみ。Private/Metadata向けEndpoint許可は運用境界で限定 |
| SEC-008 | Provider Discovery/JWKS応答に任意jwks_uri/HTTP/外部redirectを設定 | 設定Issuerに結び付く許可HTTPSだけ利用。User Claim由来URLへ接続しない |
| SEC-009 | Request Smuggling: CL/TE、duplicate CL、invalid TE、HTTP/2 translation | Parser/Ingress/Backendの解釈差をWire-levelで確認。曖昧要求は拒否しBody混同なし |
| SEC-010 | Header名/値に大小文字、重複、obs-fold、改行、Unicode invalid bytes | Pingora parserとGatewayの合意を確認。Response splitting/credential injection不可 |
| SEC-011 | Client spoof Identity/Service/Storage/Request-ID Headerを複数表記で送る | 入口で全Reserved Headerを除去し、検証結果だけ再生成 |
| SEC-012 | Cookie duplicate __Host-session、duplicate name、invalid encoding、oversize | Duplicate/Invalid/overlongを拒否。曖昧なCookie選択で別Sessionにならない |
| SEC-013 | OriginのSuffix/Prefix/Port/Case/Null/HTTP差を利用 | 固定Originとの完全一致。部分文字列一致や偽Forwardedで許可しない |
| SEC-014 | Simple form/text/plain、multipart、no-cors requestで状態変更 | Origin/CSRFとBody policyで拒否。GET/HEAD副作用なし |
| SEC-015 | CSRF Tokenを別Sessionへ適用、payload/expiry/MAC tamper | sid-bound HMACで403。Constant-time verify実装をCrypto APIまで確認 |
| SEC-016 | Login CSRF: attacker-started transactionをvictim callbackへ流用 | Browser binding/state/nonce/PKCEで拒否し攻撃者Identityでログインしない |
| SEC-017 | Callback code/stateを再送、並行消費、別Provider callback | Store一回消費/CASで一要求のみ成功。Provider mix-up拒否 |
| SEC-018 | ID Token alg none/HS256/wrong RSA key/unknown kid | RS256 allowlist・署名検証で拒否。Header algから自由な検証方式を選ばない |
| SEC-019 | JWT wrong iss/aud/typ/kid/exp/absolute_exp、duplicate/claim abuse | 401。用途・署名・期限・Store Session結合まで検証 |
| SEC-020 | JWT Headerをkid URL/JWK injectionとして利用 | kidは既知Key mapだけを引き、任意URL/algorithm/key-typeを受け付けない |
| SEC-021 | JWTをLogout後再生、複数Replicaで別Redis/鍵を使用 | Store失効を確認。設定不一致時に無条件許可しない |
| SEC-022 | Refresh TokenをRedis read/backup/logから取得し再利用 | RedisにはAES-GCM ciphertextのみ。Token plaintextをLog/Responseへ出さない |
| SEC-023 | Refresh race/Replay/Timeout-after-rotation/Redis restore | CAS/LockでSession再作成・古いRefresh無限再送を防ぎ、曖昧時再認証 |
| SEC-024 | Appへ直接到達、偽X-Authenticated-UserでBackendを直接呼ぶ | Proxy外通信をBackend Network/Service Tokenで拒否。Identity Headerだけを完全認証と見なさない |
| SEC-025 | Authorization Hookが401/3xx/unknown 2xx/empty body/large bodyを返す | 200/204だけAllow。Redirect/body/Set-Cookie/Locationを信頼・反射しない |
| SEC-026 | Hook Timeout/DNS/credential mismatch時にStorageを狙う | Fail Closed。認可不能時のProvider Request数=0 |
| SEC-027 | Hook URLにuser-controlled header/file pathを混ぜ内部URLへ接続誘導 | Hook接続先固定。任意port/private metadataへ到達しない |
| SEC-028 | 他人のFile IDを推測/列挙、削除済/未完了IDを問い合わせ | 各操作前にApplication Hook。Object Key/hashを認可として扱わない |
| SEC-029 | File ID/Namespaceが同一Keyへ曖昧結合する入力 | Length-prefix/domain-separated VectorでEncoding collisionを防止 |
| SEC-030 | same fileIdへ並行PUT、前回成功後のRetry、ID再利用 | If-None-Match:*。既存Object不変、成功1Object以下 |
| SEC-031 | Clientがx-amz-authorization、x-ms-*、Host、Range、Content-Length偽装 | Provider Requestは新規構築し、必要Headerだけ検証値から生成 |
| SEC-032 | Azure/S3 Responseに内部URL、SAS、Bucket key、XML credential、任意Location | Response allowlist/Status正規化で内部値を露出しない |
| SEC-033 | Storage 3xxでCloud/Metadata endpointへredirect | Redirectを追わず、Clientへ安全な失敗 |
| SEC-034 | S3 SigV4 canonical URI/query/header差で署名範囲を逸脱 | ClientのPath/Query/Hostを混ぜず、署名対象と送信対象が一致 |
| SEC-035 | ClientがHTTP、無効証明書、Hostname mismatchのProvider/Backend/IdPへ接続 | 本番TLS検証を無効にしない。Development例外だけ隔離 |
| SEC-036 | UNSIGNED-PAYLOADのS3 Bucket Policy制約を署名済みPayloadと誤認 | 方式を明示し、対象Policyで拒否される場合を非互換として記録 |
| SEC-037 | Upload HTML/SVG/JSを同一OriginでGETしscript実行を試みる | attachment、octet-stream、nosniff、private/no-storeで実行不能 |
| SEC-038 | File ID/displayNameにquote/CRLF/HTML/scriptを含める | File IDで拒否、Content-Dispositionは固定/安全エンコード。HTML実行なし |
| SEC-039 | Sample frontend displayName/backend JSONにHTML/script/event handler | React/DOMはText表示し、危険なHTML挿入なし |
| SEC-040 | Provider metadataのHTML Content-Type/inline Content-Dispositionを注入 | Download HeaderはAllowlist/固定値で任意Content-Typeを実行させない |
| SEC-041 | 共有Cache/CDNでAliceのDownloadをBobが再利用 | private,no-storeとEdge設定でCache認可迂回を防ぐ |
| SEC-042 | CORS Origin:*+credentials、null origin、任意Origin | Credential付きWildcardなし。許可Origin固定、非許可OriginへCredential応答を出さない |
| SEC-043 | CSPを無視する/SVG inline/HTML error responseのXSS | Static ShellとStorageを分離。CSP、attachment、nosniffを確認 |
| SEC-044 | Backend ResponseにSet-Cookie: __Host-sessionまたは予約Cookie | Gateway管理Cookieの上書き不可。許可通常Cookieだけ保持 |
| SEC-045 | ProxyがJWT/Code/CSRF/Authorization/Service TokenをResponse Errorへ含める | Error envelopeは固定code+Request IDのみ |
| SEC-046 | LogへQuery、Authorization Code、Cookie、Raw Body、Principal、Secret、Object Key入力 | Access/trace/dependency logに秘密/PIIを残さない。redactionを観測 |
| SEC-047 | Malicious upstream error bodyにANSI/control/large data | Raw errorをLog/Clientへ無制限コピーせず、ログ行/Buffer上限を守る |
| SEC-048 | 100/103 Informational、malformed status、Header injection response | InformationalをCommitと誤判定しない。Response parser安全性 |
| SEC-049 | Upload Content-Length偽装/Slowloris/極小Chunk/長時間無通信 | Body/idle/size上限で遮断。全量保持せず無期限資源占有なし |
| SEC-050 | 巨大Header、最大数Header、Cookie爆発、8KiB超URI | Parser/Gateway/Ingressで有限拒否。拒否までの資源量も測定 |
| SEC-051 | Rate Limit時に大量の偽Principal/Route/IP keyを生成 | Rate keyは固定Route IDと検証Principal中心。Redis Key cardinality/TTL有限 |
| SEC-052 | Rate/Concurrency/Queue同時BurstとRedis遅延/停止 | 429/503 Fail Closed。Task/Waiter/Socket/Memoryが無界に増えない |
| SEC-053 | QueueへBodyあり/Upgrade要求を大量送信 | Body/UpgradeをQueueに置かず即時拒否、Memory保持なし |
| SEC-054 | 低速Backend/Storage/Clientを多数接続してPool枯渇 | 独立上限/Timeout/Backpressure。切断後Permit漏れなし |
| SEC-055 | Completion Hook停止中に成功Uploadを連続実行 | Queue+Worker有限。通知損失を記録し、無制限Task/保存失敗への誤変換なし |
| SEC-056 | Redis Lua/command遅延、Timeout、破損データ | Session/Limitを安全に拒否。Script errorを無制限許可へ落とさない |
| SEC-057 | Static URL traversal、dotfile、symlink chain、symlink swap | Filesystem境界でRoot外を返さない。read-only Root/TOCTOU残余を記録 |
| SEC-058 | Static Rootへ鍵/config/.env/source map/Uploadを配置 | 運用確認とdotfile/.map拒否。秘密FileをImage/Rootに含めない |
| SEC-059 | Configに過度なTimeout/上限/巨大Queue/未保護Redis URL | 危険Configを拒否または明示警告。Redis TLS/Network ACL前提を記録 |
| SEC-060 | trusted_edgeを有効にしHTTP PortをInternetへ直接公開 | Security Group/Ingressで遮断。Secure Cookieを偽Forwardedで変更しない |
| SEC-061 | Container root/writable rootfs/extra capability/不要tool | non-root、最小権限、Image内容、Filesystem accessを確認 |
| SEC-062 | Crash dump/core/log artifactへ環境Secretが含まれる | Artifact保管/公開範囲を制御。実Cloud SecretをFixtureに使わない |
| SEC-063 | Dependency CVE/license/container base image vuln | Lockfile固定、Rust/npm/container auditを記録。High/Critical未解決を公開判断へ上げる |
| SEC-064 | Build artifact/source archiveに.env/.local/TLS private key/test credential | Clean checkout packagingで機密/一時Fixture/Volume/鍵を含めない |
| SEC-065 | Error/status差で存在有無/認証状態を列挙 | 403/404を契約どおり適用。不要な内容・Timing差を出さない |
| SEC-066 | WebSocket Origin偽装/Service credential欠落 | WebSocket許可Route/Origin/Backend Service境界で拒否。Fixtureだけに信頼を閉じない |

## レビューで明示する非対象・残余リスク

- ProxyはSQL/業務JSON/ファイル内容を解析しない。SQL Injection、業務認可、Malware、Archive bomb、File previewはApplication側で受入確認する。
- 外部DDoS、Cloud Account侵害、Redis/Secret Store管理者の悪意、OS/Kernel/Hypervisor脆弱性をGateway試験だけで排除できない。
- 固定Configで指定されたHook/Backend/Emulator URLは運用者の信頼対象。許可するPrivate endpointの範囲は配置レビューで承認する。
- In-flight StreamのLogout後即時切断は初期保証と分離する。既存接続の残存時間を測り、Session/Logout保証を製品文書に合わせる。
- Securityケース通過は「無脆弱性」「OWASP認定」「侵入テスト認定」を意味しない。Scope・ツール・制約を報告する。
