# 設定仕様 v1

`config/demo.azure.toml`、`demo.s3.toml`、`production.example.toml` がParserに対応する設定例。原設計書のTOMLは案であり、本実装とキー配置が異なる。実装は`config_version=1`のみ。不明キーを無視しない。

## 設定領域

| Section | 要点 |
|---|---|
| server | Listen IP:port、HTTPSの固定公開Origin、直接TLSかtrusted_edge、入口上限、Timeout |
| redis | env参照のURL、Instance群共通key_prefix、有限command timeout |
| auth | 少数の静的Provider、CSRF設定、制御処理の同時枠、login burst |
| auth.session | JWT/idle/absolute期限、署名鍵と旧鍵、暗号化鍵 |
| backends[] | 固定URL、service Secret、connect/read/total timeout |
| pools[] | Instance内同時数、最大待機者数、最大待機時間 |
| routes[] | 最長path_prefix、Backend/Pool、認証、queue/ws、Body上限、頻度Policy |
| storage | provider、Namespace、単体上限、転送同時数、日次上限、粗い頻度制限 |
| storage.hooks | 固定内部URL、資格情報、Timeout、同時枠、完了待機件数 |
| storage.azure / s3 | 選択Providerの資格情報・Account/Bucket・Region等 |
| assets | 静的Root、index.html、Asset Prefix、SPA Prefix、配信同時数 |
| logging | 自製イベントのlevel、有限buffer |

Rootから`storage`全体を除去するとStorage機能を無効化できる。有効なStorageでHookだけを省略することはできない。Frontendはサンプルであり、Rootへ自身の静的ファイルを配置できる。Assets section自体は初版では必要。

## 環境変数

`*_env`は値の式ではなく、参照する環境変数の名前。`url_env`等の上書き項目は変数がある場合にTOMLより優先。Secret参照は必須とし、空値を拒否する。クライアント要求によってenv名や接続先を変えない。

| 例 | 内容 |
|---|---|
| PUBLIC_ORIGIN | `https://app.example.com`。末尾slashなし |
| REDIS_URL | `rediss://...`または保護されたprivate RedisのURL |
| OIDC_ISSUER / CLIENT_ID / CLIENT_SECRET | 実際のProvider登録情報。固定Redirectは、1件構成ならOrigin＋`/auth/callback`、複数構成ならOrigin＋`/auth/callback/<provider-id>` |
| SESSION_SIGNING_KEY | Base64で32 random bytes |
| REFRESH_ENCRYPTION_KEY | 別のBase64 32 bytes |
| CSRF_SECRET | 別のBase64 32 bytes |
| BACKEND_SERVICE_SECRET / HOOK_SERVICE_SECRET | Header安全な32文字以上。用途別に別値 |
| AZURE_STORAGE_ACCOUNT / KEY | AccountとBase64 Shared Key |
| S3_BUCKET / AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY | 選択したBucketと資格情報 |
| AWS_SESSION_TOKEN | 一時資格情報の場合だけ参照 |

一時AWS資格情報の自動更新を初版では実装していない。環境変数は起動時に読み込む。期限切れ前の再配置が必要。IAM Roleの自動Credential Providerを使う構成へ変更する場合は別途実装する。

## 安全な起動と本番値

`--check-config`はenv、型、ルート、鍵、ファイル等をローカルで確認する。通常起動時にはRedisとIdP discoveryを確認する。TOMLの構文や型が不正な場合は、設定内容を保護するためエラーのバイト位置だけを示す。

`development=true`はHTTP IdP/Storage fixtureを許す。実Gateway Cookieは常にSecureのまま。本番はfalse。trusted_edgeを有効にするとTLS終端はクラウド側の責務になり、ProxyのHTTP Portへの直通を必ず遮断する。

前段を利用する場合、参照設定では `server.trust_forwarded_for = true` を有効にする。前段は、観測したクライアントIPを単一の `X-Forwarded-For` の末尾に追加するか、観測したIPでヘッダーを上書きする。Gatewayはログイン開始に限り、この末尾のIPを使用し、欠損や不正な値は400で拒否する。直接接続ではこの設定を無効にし、TCP接続元のIPを使用する。IPv6は /64、IPv4はIP単位でログイン開始枠を共有する。同一NAT配下の利用者は同じ枠を使う。既存の `trusted_edge` 構成では、公開前に前段のヘッダー設定と全レプリカの `trust_forwarded_for` を揃える。この設定を省略すると、前段の接続元IPを共有する。

ログイン開始はRedisの全体枠とクライアント別枠を併用する。全体枠は毎秒1件、バーストは `auth.login_burst`（実効最小値2）。クライアント別の補充は2秒に1件、バーストは実効全体枠の半分以下かつ最大12件。コールバックには `auth.max_in_flight` 件の独立した処理枠があり、ブラウザーと取引の紐付けを確認してから使用する。

`server.http2` の既定値は `false`。ProxyがTLSを終端する構成では `true` でHTTP/2とHTTP/1.1をALPNで受け付ける。証明書と秘密鍵を設定する。TLSを前段で終端する参照構成では、前段からProxyへの接続はHTTP/1.1を使用する。WebSocketのUpgradeはHTTP/1.1を使用する。

`server.http1_header_timeout_seconds` は、HTTP/1.1で要求を待ち始めてからヘッダー解析が完了するまでの総期限。新規接続と再利用接続の両方に適用し、期限に達した接続は要求を処理せず閉じる。

`server.body_idle_seconds` は、HTTP/1.1とHTTP/2のリクエスト本文を読み取る際の無通信期限。HTTP/2ではストリームごとに管理し、本文のバイトを受信すると次の待機に新しい期限を適用する。本文の期限で中断した場合は、最終応答を送る前なら408 `request_body_timeout` を返す。上流のタイムアウトとルートの総期限は504を返す。最終応答を始めている場合は該当する転送を終了する。

`server.http2_handshake_timeout_seconds` は、TLS確立後のHTTP/2ハンドシェイク全体の期限。`server.http2_idle_seconds` は、確立済みのHTTP/2接続で処理中のストリームがない状態を許す時間。アイドル期限ではGOAWAYを送信して接続を閉じる。

`server.http2_header_timeout_seconds` は、デコーダーが未完了のヘッダーブロックを検出してから受信し終えるまでの期限。フレームヘッダーの種類が判明する前の受信待ちも対象にする。分割されたヘッダーが途中まで届いても期限は延びない。期限に達するまでに受信を終えられない場合は、圧縮状態を共有しているHTTP/2接続を閉じる。その接続上の他のストリームも終了する。4つのリスナー期限の既定値は60秒。デモでは試験用に4秒を指定する。 [RFC 9113 §4.3](https://www.rfc-editor.org/rfc/rfc9113.html#section-4.3)

JWT15分、absolute7日、idle30分、Upload50MiB、100回/日は例示。固定の世界標準・実測容量ではない。timeout値はCloud側のidle/request期限より短くする。

Queueを有効にするにはPoolのmax_queuedとmax_wait_msを両方正にする。最大待機時間は30秒。ルートqueue=trueでもBody付き／Upgradeは待機しない。

Pool全体の頻度上限は、所属するルートの `[routes.rate]` に `pool_requests_per_second` と `pool_burst` を指定する。いずれかのルートで指定すると、同じPoolへの要求はすべて同じ上限を共有する。複数ルートで指定する場合は同じ値を使う。

タイムアウトとSession TTLの数値上限は4,294,967,295。単位は各キー名の秒・ミリ秒に従う。ログの `buffer_lines` は1〜100,000を指定する。

Backendの `total_timeout_seconds` はHeader解析後から認証、制限確認、待機、上流接続と転送に適用する。接続時点の残り時間で `connect_timeout_ms` と上流I/Oの `read_timeout_seconds` を短縮する。Storageの総期限は認可・枠取得後のProviderリクエストに適用し、末尾Rangeを解決するHEADも対象に含める。

BackendとStorageのHTTP/1.1上流では、本文を送り切ってから `read_timeout_seconds` で応答を待つ。本文の受信待ちにはクライアント側の無通信期限、上流への書き込み待ちには上流I/Oの期限を適用する。転送中に上流から応答が届けば処理を進め、最終応答を読み始めた後の無通信時間にも上流I/Oの期限を適用する。上流に `100 Continue` を求めている間は、その応答待ちにも上流I/Oの期限を適用する。 [RFC 9110 §10.1.1](https://www.rfc-editor.org/rfc/rfc9110.html#section-10.1.1)

## 鍵の更新

署名鍵は次のように旧kidの受理を明示できる。

```toml
[auth.session.previous_signing_keys]
v1 = "PREVIOUS_SESSION_SIGNING_KEY"
```

現在のsigning_key_idをv2等へ変更し、全Replicaに同じ現在・旧鍵を配布する。旧JWTの有効期限経過後に旧鍵を外す。

Refresh暗号鍵・CSRF鍵は初版では複数世代同時受理を実装していない。暗号鍵を更新する際はSession Storeを安全に失効し、再ログインを計画する。Redisだけ古い状態へ戻して古いRefresh Tokenを継続利用しない。Secret変更でSession維持が保証されると扱わない。

## 予約と制約

HookのURLは`/internal/`配下固定とし、そのパスを外向け転送しない。Backend URLにPath Rewriteはない。Gateway用Cookie・予約Headerの名前は固定。ルート優先順位は最長Prefixで、曖昧な同一Prefixは起動時拒否。

Static Rootはread-onlyとして配置する。公開Rootに設定、鍵、source map、Upload保存物を混在させない。
SPAとAssetのPrefixは、互いのPrefixや `/api/`、`/auth/`、`/storage/`、`/health/`、`/internal/` と重複できない。`/api/` はBackendルートに設定できる。静的Rootの `index.html` は通常のファイルを置く。

`assets.spa_prefixes` のPrefixを認証必須のBackendルートの `path_prefix` と完全に一致させると、ログイン後のGETとHEADをそのBackendへ転送する。このルートではWebSocketを無効にする。BackendのHTML応答には `Cache-Control: no-store` を付ける。Backendルートに一致しないSPA Prefixは静的Rootの `index.html` を配信する。

`/` と、`return_to` を省略した `/auth/login` の戻り先は、`/app/` が設定済みなら `/app/`、それ以外は最初のSPA Prefixになる。

`PUBLIC_ORIGIN`の上書きは`server.public_origin`にだけ適用する。`auth.session.issuer`は別の固定値なので、実ドメインへ変更する場合は明示的に設定する。初版のURI（Path＋Query）上限は8 KiB、デコード後Pathは4 KiB。
