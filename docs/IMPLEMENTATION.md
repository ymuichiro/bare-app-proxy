# 詳細設計と実装境界

[統合要件・基本設計](requirements.md)をもとに、実装上の境界と設計判断をまとめる。ビルドと試験の結果は [要件と受入状況](REQUIREMENTS-MATRIX.md)、設計時に参照した仕様は [一次資料](SOURCES.md) を参照する。

## 1. 境界で検証し、内部では型を使う

| 境界 | 実装 | 検証後 |
|---|---|---|
| 起動Config | `config.rs` | 不明キー拒否、env解決、URL・鍵・値・ルート・Hookを検証したConfig |
| HTTP Request | `input.rs` | `Incoming`、`FileId`、`ByteRange` |
| Session | `auth.rs` | JWT検証とStore失効確認を一度実行した`VerifiedSession` |
| OIDC HTTP | `auth.rs::limited_http` | 固定Provider、HTTPS、有限Timeout、応答256 KiB上限 |
| 認可Hook応答 | `hooks.rs` | 200/204だけAllow、固定Status以外Fail Closed |
| Provider結果 | `storage.rs` / `gateway.rs` | 保存成功観測／安全な外向けStatus |
| Frontend API | `examples/frontend/src/api.ts` | 実行時確認済み型をReactへ渡す |

内部の各関数でJWTやFile IDを再パースしない。`expect`は起動検証・型・処理順で成立する内部不変条件に使用している。外部値の欠落を`expect`で扱わない。

チャンクのサイズ積算、待機後の期限、Redisの現在のSession存在、RefreshのCASは、それぞれ新しいデータ・時間・外部状態の確認であり、入力形式の重複チェックとは区別する。

## 2. 実装構成

`src/main.rs` がPingora Listenerと制御用Tokio Runtimeを作る。制御RuntimeはRedis接続管理、Completion配送、停止監視を保持する。製品は1つのRustプロセス。Python／React／IdP fixtureを製品へ埋め込まない。

`gateway.rs` の `ProxyHttp` 実装が処理順をつなぐ。Ingressで予約Headerを削除し、入力解析、認証、ルート固有認可、制限を行う。Backend／StorageのBodyはPingoraの転送経路に任せ、業務JSONやファイル本体を解析しない。Permitは`Context`が所有し、loggingまたはContext Dropで解放する。

HTTP Client・Redis ConnectionManagerは共有する。要求ごとのClient生成や汎用Plugin層、任意式Mappingはない。

Redisの接続試行にはタイムアウトを設け、再接続の基本待機時間を1秒に制限する。接続できるまではreadinessと保護された要求に503を返す。Redisへの接続復旧後はプロキシを再起動せずに要求を受け付ける。

## 3. Identity・Keyの固定表現

次のエンコードをversion 1として固定した。

```text
encode(domain, fields) = UTF8(domain) || 0x00
                      || u32_be(length(field1)) || field1
                      || u32_be(length(field2)) || field2

Principal = "p1_" + lower_hex(SHA256(encode(
    "bare-app-proxy/principal/v1", [UTF8(verified_iss), UTF8(verified_sub)])))
ObjectKey = lower_hex(SHA256(encode(
    "bare-app-proxy/object/v1", [UTF8(namespace), UTF8(fileId)])))
```

File IDはASCII英数・`_`・`-`、1〜128文字。受信URLは一度デコードし、encoded slash、backslash、二重エンコードの入口になる`%25`、dot segment、制御文字を拒否する。Object Keyは64文字、ユーザー・ファイル名・ファイル内容を含めない。

ApplicationとのPrincipal→User対応はProxyには保存しない。Namespace、入力表現、Provider issuerを変更する際の移行は運用者の責務。

## 4. OIDCとSession

- `openidconnect 4.1.0`を使用。HTTP transportには共通reqwestと応答サイズ上限付きadapterを渡す。
- Client Secret Basic、Code + PKCE S256。ID TokenのRS256を許可し、issuer / audience / nonce / expiration等はライブラリで検証。`at_hash`がある場合はAccess Tokenとの結合も検証する。
- Discovery / JWKSは静的Provider単位に5分キャッシュ。JWKSローテーションの反映前はログインが安全側に失敗する可能性がある。未知kidを理由に任意のURLへ取りに行かない。
- state / nonce / verifierは試行ごと。RedisにAES-GCMで暗号化した試行情報をTTL付きで置き、Browserには試行固有のSecure / HttpOnly Cookieを設定する。対応するBrowser Cookieのハッシュを照合し、CAS削除で一度だけ消費する。
- Session JWTはHS256。`typ=bap-session+jwt`、既知kid、iss、audと必須Claimを確認する。`exp` は発行時刻より後でSessionの絶対期限以下とし、`exp` に到達した時点で拒否する。Principalはsub、ランダムsidはSession用。署名鍵は現在と明示した旧鍵だけ受理。
- JWT 15分、絶対7日、idle30分を設定例として採用。各保護要求のStore確認でidleを更新する。`/auth/me`も活動に含む。
- JWT期限内のみ`/auth/refresh`を受理。期限切れ後はOIDC再ログイン。別の更新Cookieは増やしていない。
- Refresh TokenはsidをAADとしたAES-256-GCM暗号文でRedisに保存する。プロバイダーのメタデータとJWKSを用意してから、読み取ったSessionが現在の値と一致する場合に限ってRedisでsid単位の15秒ロックを取得する。ロック取得の応答が遅れ、IdPへの交換タイムアウト分を確保できない場合は、トークン交換を開始せず503 `store_timeout` を返す。
- 更新と失効にはロックの所有者と元のSessionの一致が必要。Token発行側の処理結果が不明またはTokenが不正なら、更新対象のSessionを失効させて再ログインを要求する。
- LogoutはRedis Sessionを削除してCookieを消す。新規保護要求には即時に反映。IdPのSSO logoutや既存WebSocketの即時切断は保証しない。

## 5. CSRF

`v1.expiry.random_nonce.base64url(HMAC)`。HMAC入力は用途Version、sid、nonce、expiryの曖昧性のない表現。TokenはFrontendメモリ、サーバー側リストはない。期限はJWT期限を超えない。

状態変更ではOriginの固定公開Originとの完全一致と、Fetch Metadataがある場合のsame-origin/noneを要求する。CLIもOriginとCSRF Headerを送る。通常GET/HEADにはCSRF Header不要。WebSocket handshakeはOriginを確認する。OIDC callbackは一般CSRFの例外で、OIDCトランザクションによって保護する。

## 6. 転送と内部信頼

Backendに`X-Authenticated-User`、`X-Request-Id`、設定したサービス資格情報を付与する。Session Cookie、CSRF Header、元のIdentity / Storage Header、未許可Authorizationは転送しない。別Cookieはルートごとのallowlistで送る。BackendのSet-CookieでGateway Cookieを上書きさせない。

内部通信は固定URL＋`X-Bap-Service-Token`。通常BackendとStorage Hookは別Secret。別ホストではHTTPSを使い、TLS証明書検証を有効にする。mTLS自動構成は初版には含めない。Clientが到達できないネットワーク境界と併用する。

バックエンドURLのPath rewriteは初版なし。API PathとQueryをそのまま転送する。最長Prefixを選択する。通常APIエラーは透過し、業務POSTを自動Retryしない。

## 7. Storage

StorageもPingora upstreamへ直接流す。汎用Storage SDKにBody全体を渡さず、REST API用のHeader署名を生成する。Azure Shared Key・AWS SigV4のプロトコル上のcanonicalizationは限定した操作について実装し、SHA-256 / HMAC自体は既存RustCryptoクレートを使用する。

AzureはPut Blob / Get Blob / HEAD、S3はPutObject / GetObject / HeadObject。S3はHTTPS + `UNSIGNED-PAYLOAD`。厳密なPayload署名をBucket policyが要求する構成は初版対象外。S3互換製品一般は保証しない。

PUTはContent-Length必須、raw bytes、上書き防止条件必須。事前上限確認後、実受信数が宣言値を超えないことを確認する。Content-Encodingは拒否する。受信Bodyを全文Buffer化せず、Storage PUTの自動再送もしない。

HTTP/1.1で正のContent-Lengthと `Expect: 100-continue` がある場合、プロキシは認証・認可、受付制限、上流への接続、署名が成功した後に `100 Continue` を返す。

ProviderのCommit成功StatusとBody完了を観測した場合だけCompletionを生成する。Azure201とS3 200を外向け201に統一する。Provider XML・内部Host・Object Keyを返さない。保存成功レスポンスはBodyなしでLocationに論理URLを付ける。

GET/HEADは毎回Applicationの認可を通す。返却Headerは許可リスト。Downloadはoctet-stream / attachment / nosniff / private,no-store。単一Rangeを転送し、複数Rangeは拒否する。

## 8. 制限・Queue

Redis LuaのToken BucketでAPI頻度を制限し、日次枠はRedis TIMEによるUTC Fixed Window。認可・サイズ確認後、転送枠を得てから日次枠を計上する。失敗後の返却なし、HEADは日次Downloadを計上しない。Redis障害は503、上限超過は429＋Retry-After。

ConcurrencyはInstance内Semaphore。待機者も別Semaphoreで有限にし、FIFO・Timeout・停止取消を使う。**Bodyなし要求のみ入列できる**。Body付きPOSTやUploadを待機させることは初版ではしない。受信Bodyを溜めないことと、切断検知を単純にするための明示的な初版制約である。

待機中はPingoraのidle readで切断を監視する。入列後のJWT期限を確認し、Backendへ未送信のまま終了する。PoolのPermitは応答Headerだけでは解放しない。Storage・Streaming・通常APIは別Poolに分離する。

QueueとConcurrencyは複数Replica共通ではない。N台×C枠が全体上限になり得る。厳密な分散Permitや永続Queueは追加していない。

## 9. Completion・ログ・停止

Completionは小さいJSONを容量16、実行4など設定値付きmpscへ渡し、一度だけPOSTする。キュー満杯・通信障害はログへ残す。再起動で失われ得る。Applicationの再処理やStorage照合は製品に追加していない。

アクセスログはRoute ID、Request ID、Status、時間、バイト数、Hook時間、結果コードのみ。Raw Path・Query・JWT・Cookie・Body・Principalは記録しない。依存クレートのverboseログは既定で無効化する。アクセスログは設定した行数のキューに入れ、満杯や書き込みエラーで破棄した件数を標準エラーへ通知する。標準出力と件数通知には別々の書き込みスレッドを使う。停止時は新しいログの受け付けを止め、各出力を最大1秒ずつ待つ。出力先の読み取りが止まった場合も、プロセスは停止を続ける。

認証では `oidc_failed` と `refresh_failed` を要求ID・ルート・HTTPステータス・固定のエラーコードで記録する。Redisでセッションが削除された場合は、要求IDと理由（明示的なログアウトまたは更新失敗）だけを `session_revoked` に記録する。起動時の `session_keys_loaded` は発行鍵IDと検証鍵の数、`oidc_keys_loaded` は構成上のプロバイダーIDと初回読み込み・再取得の区別を記録する。設定を拒否した場合は、ロガーの初期化前に固定値の `configuration_rejected` を標準エラーへ出す。

Pingoraの停止処理に合わせ、SIGTERM時にready=false、待機者取消、有限Drain。停止の途中でCompletionを確実に配送する保証はない。

## 10. HTTPの期限と静的配信の前提

- 通常APIはHeader解析後から総期限を計測し、認証・制限確認・Queueを同じ予算で処理する。上流への接続と双方向の転送はこの絶対期限で囲む。期限を超えると転送を破棄し、最終応答前は504、送信後は該当ストリームの中断になる。配布ビルドは期限を受け取る小さな変更を加えたPingora Proxy 0.9.1を使う。[変更と参照元](../vendor/pingora-proxy/BARE-APP-PROXY.md)
- HTTP/1.1ではヘッダー読み取りと解析全体を同じ期限で囲む。HTTP/2ではTLS後のプロトコル確立、ヘッダーブロックの受信、接続のアイドル待ちにそれぞれ期限を設定する。ヘッダー受信の期限では接続を閉じ、アイドル期限ではGOAWAYを送信して接続を閉じる。アプリケーションの同時処理枠はヘッダー解析後に取得する。公開時は前段のTLS、ヘッダー受信期限、接続数上限も確認する。 [Pingora Coreの変更](../vendor/pingora-core/BARE-APP-PROXY.md) · [h2の変更](../vendor/h2/BARE-APP-PROXY.md)
- HTTP/2の本文読み取りは、ストリームの読み取り待ちに期限を設定する。上流を処理するために読み取りを中断しても期限を維持し、本文のバイトを読み取ったときに次の待機を始める。同じ接続の別ストリームは処理を続ける。
- 静的Rootはread-only前提。Symlinkを拒否するが、同じ信頼境界の別プロセスがRootを同時書換えする攻撃まで保証しない。

公開前に実行する試験は [最終テストのチェックリスト](../TODO_LIVE_TEST.md) を参照する。
