# Application接続契約 v1

## 入口とユーザー情報

通常APIは設定したBackendへそのまま転送する。業務JSONやDB SchemaをProxyは知らない。

```http
GET /api/example HTTP/1.1
X-Authenticated-User: p1_<64 hex>
X-Request-Id: r_<random>
X-Bap-Service-Token: <BACKEND_SERVICE_SECRET>
X-Forwarded-Proto: https
X-Forwarded-Host: app.example.com
```

Applicationはまずサービス資格情報と内部ネットワーク境界で呼出し元を確認する。Headerの存在だけで信頼しない。PrincipalをApplication Userへ対応付け、リソースの業務認可を行う。複数IdPのメールアドレス一致による自動統合をProxyは実施しない。

元のGateway JWT、Gateway Cookie、CSRF Headerは転送しない。`Authorization`は既定で除去し、必要なルートだけ明示許可。Application自身のCookieもallowlistに指定したものだけ通す。BackendからのGateway予約Cookieの設定は除去する。

### Auth API

未認証のブラウザーが設定済みのSPAをGETで開くと、プロキシは既定のIdPへリダイレクトする。ログインを完了すると最初のパスとクエリへ戻る。認証が必要なAPIは未認証時に401を返す。

| API | 応答 |
|---|---|
| GET /auth/login?provider=demo&return_to=/app/ | OIDCへの302、試行Cookie |
| GET /auth/callback または GET /auth/callback/<provider-id> | 検証・Session発行後、安全な戻り先へ302 |
| GET /auth/me | 200: authenticated, principalId, displayName, csrfToken, sessionExpiresAt, refreshAvailable |
| POST /auth/refresh | SessionとCSRFを確認。204と新Cookie。並行更新中は409＋Retry-After |
| POST /auth/logout | SessionとCSRFを確認。204とCookie削除 |

`/auth/me`等の応答はno-store。IdP Tokenやsidは含めない。状態変更には同一Originの`Origin`と`X-CSRF-Token`が必要。JWTが既に期限切れなら再ログインする。Refresh後に`/auth/me`を再取得してCSRFと有効期限を更新する。

IdPが1件の場合、公開Originに `/auth/callback` を加えたURLを登録する。2件以上の場合は、各IdPのクライアントに `/auth/callback/<provider-id>` を加えた固有のURLを完全一致で登録する。`provider-id` は対応する `auth.providers` の `id` と同じ値にする。Gatewayはコールバックのパスと認証開始時のプロバイダーを照合してからコードを交換する。IdPが認可応答に `iss` を付ける場合は設定された発行元と照合する。既存環境を複数IdPへ切り替えるときは、各IdPのURL登録を先に済ませ、全プロキシで設定を揃える。切り替え中に開始済みのログインが戻った場合は、ログインをやり直す。 [OAuth 2.0 Security BCP](https://www.rfc-editor.org/rfc/rfc9700.html#section-4.4.2.2)

## ファイルInit

任意の業務APIとしてApplicationが実装する。Proxy側に専用のInit処理はない。例：

```http
POST /api/files/init
Content-Type: application/json
X-CSRF-Token: <token>
Origin: https://app.example.com

{"filename":"sample.txt","sizeBytes":100}
```

ApplicationはNamespace内で一意かつ再利用しないFile ID、所有者、pending状態を登録する。

```json
{"fileId":"file_abc","uploadUrl":"/storage/files/file_abc"}
```

File IDは`[A-Za-z0-9_-]{1,128}`。元のファイル名は物理パスではない。

## Storage Authorization Hook

設定した`/internal/`配下のURLへ固定POST。通常APIと別のHook資格情報を使う。

```http
POST /internal/storage/authorize HTTP/1.1
X-Bap-Service-Token: <HOOK_SERVICE_SECRET>
X-Authenticated-User: p1_<64 hex>
X-Storage-File-Id: file_abc
X-Storage-Operation: upload
X-Request-Id: r_<random>
Content-Length: 0
```

Body、JWT、Queryは送らない。`operation`はupload / download。HEADもdownloadとして認可する。Applicationは存在、所有者、操作、状態を確認するだけでよい。

| Hook Status | Proxy |
|---|---|
| 200 / 204 | 許可 |
| 403 | 403 storage_denied |
| 404 | 404 file_not_found |
| 401、その他、3xx、5xx | 503 authorization_contract_error |
| 接続失敗／Timeout | 503 authorization_unavailable |

Redirectを追跡せず、任意BodyやStorage Pathを返しても解釈しない。認可結果のCacheはない。認可HookはApplicationの状態を変更せず、転送同時数・サイズ・日次枠はProxyが強制する。

## Upload / Download

```http
PUT /storage/files/file_abc
Content-Type: application/octet-stream
Content-Length: 100
Origin: https://app.example.com
X-CSRF-Token: <token>

<100 bytes>
```

BrowserではFile/Blobをraw Bodyに渡し、Content-Lengthをブラウザに設定させる。multipart/form-data、圧縮Body、長さ不明Streamは初版非対応。保存成功は201＋論理Location、空Body。File IDは既にInitで取得済み。上書きは412、競合は409の可能性がある。自動で新File IDを作って再送しない。

GET / HEADはSessionとHook認可を通す。GETは開始・終了位置、開始位置のみ、末尾バイト数を指定する単一Rangeに対応する。末尾を指定した場合はオブジェクトの長さで切り詰める。空のオブジェクトに対する末尾指定は416。Azureで末尾を取得するときはHEADのサイズを用いて範囲を計算し、同じETagを条件にGETする。途中でオブジェクトが変わった場合は412を返す。返却Content-Typeはoctet-stream、attachment、nosniff、no-storeが既定。Providerの内部エラー・資格情報・物理パスは返さない。

## Completion Hook

ProxyがStorageの保存成功を観測した後、設定した内部URLへ送る。

```http
POST /internal/storage/completed
X-Bap-Service-Token: <HOOK_SERVICE_SECRET>
X-Request-Id: r_example
Content-Type: application/json
```

```json
{
  "version": 1,
  "type": "storage.upload.completed",
  "eventId": "e_example",
  "fileId": "file_abc",
  "sizeBytes": 100,
  "observedAt": "2026-11-05T00:00:00+00:00",
  "requestId": "r_example"
}
```

Applicationは冪等に記録して200 / 204を返す。業務の後処理が終わるまで待たせない。eventIdまたはfileId＋保存状態を用いて重複を吸収する。fileIdの状態と通知サイズが矛盾する場合は勝手に状態を上書きしない。

試験用Applicationでは、同じ `eventId`・ファイル・保存サイズの再送は204を返し、既存の完了記録を使う。登録済みの `eventId` を別のファイルに使うか、完了済みファイルに異なる保存サイズを通知すると409になり、各ファイルの状態はそのまま保持される。

通知はBest Effort・単発・有界メモリ。通知失敗がStorage保存失敗へ変わることはない。Applicationが停止中だった場合はpendingが残り得る。再処理・照合・失敗扱いはApplicationの責務。初版には内部HEAD専用APIやProviderイベント連携を追加していない。

## エラー

Proxy自身がJSONを返す場合：

```json
{"error":{"code":"queue_full","requestId":"r_example"}}
```

通常Backendの業務エラーは透過する。Storage Providerのエラーはsafe Statusに正規化し、空Bodyの場合がある。HEADはBodyなし。応答開始後のStream失敗はStatus差替えではなく切断とログで表現する。

主なStatus：401認証、403CSRF/認可、404不明、405Method、408リクエスト本文の受信無通信期限、411長さ必須、412上書き、413容量、429回数、503依存障害/過負荷、502上流障害、504Timeout。429にはRetry-Afterを付ける。内部Hookの401を利用者の401へ誤変換しない。
