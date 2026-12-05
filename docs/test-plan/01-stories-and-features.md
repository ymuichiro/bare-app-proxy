# ユーザーストーリーと機能一覧

この文書は誰の目的をProxyがどの契約で満たすかを固定し、テストケースの対象を明確にする。業務認可・業務データはApplication側の責任として分ける。

## ユーザーストーリー

| ID | 利用者・目的 | 成功条件 | 主な失敗時の条件 |
|---|---|---|---|
| US-01 | Browser利用者として、登録済みOIDC Providerでログインし、アプリへ戻りたい | Code+PKCE/state/nonce/Browser結合を完了し、安全な相対戻り先へ戻る | 未知Provider、期限切れ・再利用Code、state/nonce違い、別Browser、IdP障害はSessionを発行しない |
| US-02 | ログイン済み利用者として、業務APIを呼びたい | Sessionを検証したPrincipalと新しいRequest IDがBackendへ渡る | 無効Session、CSRF違反、Rate/Concurrency超過はBackendへ届かない |
| US-03 | 利用者として、自分が作成したFile IDへRaw Fileを安全に保存したい | Applicationが発行したFile IDを毎回認可し、上限内のBodyをAzure/S3へ条件付きStreaming PUTし、保存成功を返す | 認可拒否、宣言/実Body不一致、サイズ超過、上書き競合は保存成功に見せない |
| US-04 | 利用者として、権限のあるFileをDownload/HEAD/Rangeで取得したい | 毎回認可され、単一Rangeと安全なAttachment応答が返る | 別人・未完了・不明File、Provider障害は本文や他者データを返さない |
| US-05 | 利用者として、Session状態を確認し、Refresh/Logoutしたい | /auth/meは最小ClaimとCSRFのみ、Refreshは回転を競合制御、Logoutはsid失効とCookie削除 | Store障害、Refresh再利用・競合、期限切れは安全に再認証へ倒す |
| US-06 | Application開発者として、認証済み要求とStorage Hookを信頼できる形で受けたい | Gateway由来Identityと専用サービス認証、固定Hook契約だけを受け取る | Client偽装Header・Cookie・JWTは除去され、Hook不通や未知StatusはStorageを許可しない |
| US-07 | Application開発者として、保存成功通知を重複・欠落を前提に処理したい | 成功Commit後だけ固定イベントがBest Effortで送られる | 通知障害を保存失敗に読み替えず、Exactly-once/永続再送を約束しない |
| US-08 | 運用者として、固定Route・Provider・Secret・制限でGatewayを起動したい | 有効構成のみ起動し、Secretは環境から取得、誤構成は外部受付前に拒否 | 不明キー、欠落Secret、予約Path衝突、無界制限、危険なURLは起動失敗 |
| US-09 | 運用者として、過負荷・依存障害・停止状態を判別したい | Liveness/Readiness、構造化ログ、429/503/502/504を区別できる | 秘密情報は露出せず、Redis等が必要な操作はFail Closed |
| US-10 | 運用者として、大きなFileやBurstでもプロセスを安定させたい | Body全体を保持せず、Backpressureと同時/待機上限を守る | 上限超過・低速・切断・Queue満杯は上流未送信または安全な中断となる |
| US-11 | OSS利用者として、清潔な環境から同じソースをBuildし、試用構成を再現したい | Lockfile、構築手順、既知制約、Fixture境界を文書とCIで再現できる | 不足依存・未対応構成・試験専用認証を本番用途と誤解しない |

## 製品機能一覧と検証境界

| ID | 機能 | 基準要件 | 検証する境界・主なケース |
|---|---|---|---|
| F-01 | 起動Config、環境変数、Secret、TLS/Trusted Edge | FR-14, DD-17 | ファイル/env入口で形式・参照・組合せを一度検証。CFG |
| F-02 | HTTP入口、Canonical Path、Header/Cookie解析、Request ID | FR-01, DD-03/04 | Browser→Gateway。HTTP |
| F-03 | 固定Route、最長Prefix、Reserved Path保護 | FR-01 | Router境界。HTTP |
| F-04 | OIDC Code+PKCE、state/nonce、Discovery/JWKS | FR-02 | Callback/IdP境界。OIDC |
| F-05 | Session JWT、Redis Session、Refresh、Logout | FR-03 | Token検証境界とRedis状態境界。SES |
| F-06 | /auth/me、CSRF HMAC、Origin/SameSite/CORS | FR-04 | Browser→Gateway。CSRF |
| F-07 | Principal IDとBackend Identity伝播 | FR-05 | 外部Header除去・検証済みIdentityの生成。ID |
| F-08 | Storage File ID/Object Key生成 | FR-08 | File ID入口、正規表現とCrypto Vector。KEY |
| F-09 | Authorization Hook | FR-09 | Gateway→固定Application Hook。HOOK |
| F-10 | Azure/S3条件付きRaw Streaming Upload | FR-07/11 | Gateway→Provider。UPL |
| F-11 | Authz付きGET/HEAD/単一Range Download | FR-07/11 | Gateway→Provider→Browser。DWL |
| F-12 | Completion Hook Best Effort通知 | FR-10 | Provider Commit後→Application。CMP |
| F-13 | API/Storage Rate Limit、Concurrency、Queue | FR-11/12/13 | RedisとInstance Pool。RATE/QUE |
| F-14 | 静的Asset・SPA Shell | FR-06 | URI→Filesystem。STA |
| F-15 | Error Contract、Upstream Timeout/Retry制御 | FR-01/07/14 | Gateway→Browser、上流接続境界。ERR |
| F-16 | Health、ログ、有限Buffer、Shutdown/Drain | FR-14 | Process/Runtime/Deployment。OPS |
| F-17 | Container、固定Port、権限、複数Replica | DD-20/21, AT-23/24 | Image/Ingress/Redis/Backend。OPS |

## Proxyが保証する範囲とテスト対象外

ProxyはRequest Bodyの業務JSONやFile Contentを解析しない。SQL Injection、Application固有のIDOR、ファイル内容のVirus/ZIP Bomb検出、業務上の所有者・公開状態・復旧判断はBackend/Applicationで実施する。Proxyのテストでは、これらを処理するBackendへ正しいIdentity/認可Hook結果だけが伝わること、Bodyを破壊・誤解釈しないことを検証する。

XSSについては、Proxyが返すStorage物を同一Originで実行可能にしないこと、sample frontendが表示名等をHTMLとして実行しないことを確認する。内容スキャンや安全なPreviewは別のApplication責務として扱う。

外部DDoS全般の防止は保証しない。Gateway自身の最大Header、最大Active、Rate、Queue、Body/Idle Timeoutと、前段Ingressで設定すべき制限の境界を検証する。
