# トレーサビリティ・環境マトリクス・未決事項

この文書は要件、ユーザーストーリー、実装境界、試験ケースのつながりを明確にし、テスト漏れをレビューする索引である。

## FR→Feature/ケース対応

| 要件 | ストーリー | Feature | 主ケース群 | 主な実装境界 |
|---|---|---|---|---|
| FR-01 Reverse Proxy | US-02 | F-02/F-03/F-15 | HTTP, ID, RATE, QUE, ERR, SEC | input/gateway/headers/transport |
| FR-02 OIDC | US-01 | F-04 | OIDC, CFG, SEC | auth/store/crypto |
| FR-03 Session | US-05 | F-05 | SES, CSRF, REL, SEC | auth/store/crypto |
| FR-04 /auth/me/CSRF | US-02/05 | F-06 | CSRF, SES, SEC | input/auth/crypto/gateway |
| FR-05 Identity Header | US-02/06 | F-07 | ID, HTTP, SEC | headers/gateway |
| FR-06 Static/Frontend | US-09 | F-14 | STA, SEC, OPS | static_files/gateway |
| FR-07 Azure/S3 Transfer | US-03/04 | F-10/F-11 | UPL, DWL, PERF, SEC | storage/gateway/transport |
| FR-08 Object Key | US-03/04 | F-08 | KEY, SEC | crypto/input |
| FR-09 Authorization Hook | US-03/04/06 | F-09 | HOOK, SEC, REL | hooks/gateway |
| FR-10 Completion Hook | US-07 | F-12 | CMP, REL, PERF | hooks/gateway |
| FR-11 Upload/Daily limits | US-03/04/10 | F-10/F-11/F-13 | UPL, DWL, RATE | gateway/store/admission |
| FR-12 Backend Rate/Concurrency | US-02/10 | F-13 | RATE, QUE, PERF | store/admission/gateway |
| FR-13 Bounded Queue | US-02/10 | F-13 | QUE, PERF, REL | admission/gateway |
| FR-14 Operations | US-08/09/11 | F-01/F-15/F-16/F-17 | CFG, STA, ERR, OPS, REL | config/main/gateway/container |

## AT-01〜AT-24→テストケース対応

| 受入Test | ケース群 | 完了証拠 |
|---|---|---|
| AT-01 Config | CFG-001〜024 | Config単体+起動否定ケース。Listener前に拒否する証拠 |
| AT-02 OIDC | OIDC-001〜023 | L3 Fixture。実Providerを採用する場合L5 |
| AT-03 JWT | SES-001〜007, SES-019, SEC-018〜021 | Crypto/Auth単体とRedis実Proxy |
| AT-04 Session | SES-008〜020, REL-002/003/006/016/017/019 | Redis同時・複数Replica・障害証拠 |
| AT-05 CSRF | CSRF-001〜013, SEC-013〜016 | Gateway E2EのBrowser Header/Session組合せ |
| AT-06 Identity | ID-001〜015, SEC-011/024/044 | Echo Backend request/response capture |
| AT-07 Proxy | HTTP-001〜018 | HTTP/1、対象HTTP/2、FixtureでMethod/Path/Body/Query/Status |
| AT-08 File Key | KEY-001〜008 | Rust/Python Cross-language VectorとProvider URL capture |
| AT-09 Authz Hook | HOOK-001〜012, SEC-025〜027 | Hook/Storage request captureで拒否時Provider送信=0 |
| AT-10 Upload | UPL-001〜016/018, PERF-001〜009 | 実Rust Proxy + Provider Emulatorと計測 |
| AT-11 Overwrite | UPL-013/017, REL-001, SEC-030 | 競合後Object byte比較とCommit/Completion件数 |
| AT-12 Download | DWL-001〜016 | Owner/Foreign/HEAD/Range/Provider Errorの実Proxy結果 |
| AT-13 Completion | CMP-001〜010, REL-010/012/013/022 | Provider Commit、通知の失敗・破棄、通知未確認時のブラウザー表示、重複通知とイベントIDの競合 |
| AT-14 Daily limit | RATE-005〜012, REL-004/005/006/018 | Redis atomicity/UTC boundary/multi-Replica proof |
| AT-15 API rate | RATE-001〜004/010/011, SEC-051 | Token bucket/Retry-After/TTL/Key cardinality proof |
| AT-16 Concurrency | QUE-001/009/010/013/014, PERF-002〜004 | Upstream active counters and Permit-release proof |
| AT-17 Queue | QUE-002〜009/015/016, REL-014/020/021 | Q boundary, cancel, timeout, shutdown and memory proof |
| AT-18 Streaming | HTTP-016〜020, ID-014, UPL-015/016, DWL-001/011, PERF-005〜007/017/024 | SSE/WebSocket/HTTP2/slow clientを層別に実証 |
| AT-19 Retry | HTTP-012/013, UPL-013/016, REL-009/010/015 | Timeout/ambiguous commit時のBackend/Provider request count |
| AT-20 Static | STA-001〜009, SEC-057/058 | Filesystem Fixture incl traversal/symlink/HEAD/cache |
| AT-21 Security Header | DWL-009/010/014, SEC-037〜044 | Browser-visible Response/Header/cross-origin execution |
| AT-22 Logs | STA-012, ERR-007/008, SEC-045〜047/062 | Captured actual logs plus sentinel secret scan |
| AT-23 Container/Cloud | OPS-001〜019, SEC-059〜064 | イメージ検査、デモの初期化・ブラウザー・停止試験、受入と試験用Applicationの失敗時の記録 |
| AT-24 Replica | SES-019, RATE-005/006/012, REL-002/004/005/017/018/019 | 1→N→1 shared Redis and local Pool budget |

## テスト環境の組合せ

| Profile | 必須構成 | 目的・範囲 |
|---|---|---|
| P0 Pure | Rust test runner、synthetic time/input | Crypto/Parser/Config/condition boundary |
| P1 Contract | OIDC Fixture、Application Fixture、request capture | Hook/IdP契約。Proxy PASSとは分ける |
| P2 Local Azure | Rust Proxy、Redis、IdP/Backend Fixture、Azurite | Azure local end-to-end contract |
| P3 Local S3 | Rust Proxy、Redis、IdP/Backend Fixture、MinIO | Azureとは独立したProvider request/signing |
| P4 Cloud Provider | Azure Blob private test container、AWS S3 private test bucket | Real signature/IAM or Shared Key/commit/status/TLS/write condition |
| P5 Real IdP | 専用Client/App registration、合意済redirect | Issuer/JWKS/rotation/PKCE/refresh |
| P6 Deployment | 初期サポートとして明示したAzureまたはAWS構成 | Ingress/sidecar/network/Health/Secret/TLS/Drain/streaming |
| P7 Load/Fault | 固定Instance/limits、fault proxy/slow client | RSS/backpressure/concurrency/cancellation/recovery |
| P8 Release supply chain | locked clean checkout、CI、Image/source archive | Reproducibility/vulnerability/license/SBOM/artifact |

最低限のLocal Testで通った項目をP4〜P8のPASSへ繰り上げない。AzureとS3は別々の結果行を持つ。

P4の基本転送と所有者分離には `scripts/provider-acceptance.py` を使う。実IdPでログイン済みの別々の試験アカウント2件を用い、1 MiBの書込・完了通知・HEAD・Range・全体取得を検証する。`--conditional-write` では同じIDに異なる2つの本文を送信し、保存成功が1件だけであることと、成功した本文がそのまま取得できることを確認する。実Providerであることは、配置設定とProvider側の記録から確認する。 [専用クラウド環境での試験手順](../TESTING.md#専用クラウド環境でのストレージ受入)

P4の `UPL-002`・`UPL-020` では `--zero-byte-upload` を使う。ゼロバイトのPUT、サイズ0の保存と完了通知、HEADと空のGET、別ユーザーの拒否、末尾と範囲外のRangeが416になることを確認する。

P4とP6でクライアント側の書込中断を確認する場合は、`--interrupted-upload` で本文の途中で切断し、未完了・取得拒否と同一IDの再送による正常完了を記録する。開始時刻と合成ファイルIDで、入口を通って部分データが届いたことと、保存・完了通知の発生回数を照合する。

P5の更新と失効には `--session-lifecycle refresh` を使う。更新トークンを発行しない登録では `--session-lifecycle reauthenticate` を用い、401とエラーコードを記録する。どちらも所有者用セッションをログアウトし、他の試験用セッションの継続を確認する。

P6でクラウド入口にHTTP/2を設定した場合は、同じスクリプトの `--http2` で1 MiBのダウンロードを、`--bulk-http2` で50 MiBのPUTとGETを確認する。どちらもHTTP/1.1へ切り替わった場合は不合格とし、取得内容のSHA-256、末尾Range、別ユーザーの拒否を確認する。大容量試験ではApplicationの完了記録も照合する。PERF-002・PERF-024の同時転送では `--concurrent-http2` で50 MiBのPUTとGETを各2本ずつ実行し、すべての応答、完了とSHA-256を確認する。要求IDと試験時刻を使い、配置先で使用メモリ、実際の同時処理数と負荷時の応答を計測する。

P6の `--streams` では、同じ入口でHTTP/2のSSEとHTTP/1.1のWebSocketを確認する。試験用Applicationの先頭イベントまでの時間、完了までの順序、WebSocketの往復、匿名と許可外Originの拒否を記録する。

## 合否と証跡の様式

| フィールド | 記録内容 |
|---|---|
| Case ID / Requirement | 本書ID、FR/AT/DD、commit SHA |
| Result | PASS / FAIL / BLOCKED / NOT RUN / NOT APPLICABLE |
| Level/Profile | L1〜L8、P0〜P8 |
| Build | OS/Arch、Toolchain、Dependency lock、Image digest |
| Config | Secret値を伏せたLimit/Timeout/Provider形態 |
| Input | Synthetic request/size/concurrency/fault。実Secretや実User Dataなし |
| Expected / Actual | Status/code、Hook/Backend/Provider request count、副作用 |
| Resource | RSS/CPU/FD/connection/active/queue/latency/throughput |
| Evidence | Test log、request capture、Object metadata/bytes、dashboard/export |
| Limitation | Emulator/Mock/Cloud/Ingress/Architectureなど適用範囲 |
| Follow-up | 不具合/決定待ち/再現手順/Owner/再試験Case |

FAILをPASS相当へ言い換えない。BLOCKEDには必要な外部環境・決定・費用枠を指定する。NOT RUNは未着手と未確認を表す。

## 設計決定後に合否基準を確定する項目

次は要件文書に十分な数値または正確な契約がないため、テスト前にProduct/Operations決定またはADRが必要。未決中はPASS判定を出さない。

| ID | 未確定内容 | 決定が必要な理由 |
|---|---|---|
| DEC-01 | 1st supported Deployment Profile、対象OS/Architecture、HTTP/2/WebSocket保証範囲 | 実測範囲・Releaseサポート表示の確定 |
| DEC-02 | 目標Memory/RSS/CPU/RPS/Latency/最大Concurrent SSE/WS | 数値がないとPerformance合否が作れない |
| DEC-03 | 各ProfileのUpload最大値・Pool C/Q・Timeout・Rate・Replica最大数 | Example値と実Capacity Guaranteeの分離 |
| DEC-04 | HEAD+Range、複数Range、If-Range/Conditional GET、206/304の仕様 | 実装とApplication/Clientの意味を合わせる |
| DEC-05 | Hook unknown 2xx/3xx/401/404、Response/Body sizeの最終Error Contract | Fail Closedと公開Status/error codeを一意化 |
| DEC-06 | Queue公平性、Bodyless判定、Retry-After値、Deadline境界 | Latency/orderingを暗黙仕様にしない |
| DEC-07 | Storage日次Counter計上点、failed commit/accepted transferの扱い | Rate/Daily副作用を一意にテストする |
| DEC-08 | Completionが同期応答前後どちらか、Worker/Queue/Drop Metric/短期Retry | Client成功・通知成功の因果関係と可観測性 |
| DEC-09 | Logout後の既存SSE/WS/長時間Request失効保証 | 短命JWTと既存Streamの保証を公開文書に合わせる |
| DEC-10 | Dynamic Replicaの全体Backend同時上限かInstance上限か | 現行Local Semaphoreは概ねN×Cになる |
| DEC-11 | Rate limit key主体(Principal/Pool)と信頼するClient IP前段 | spoofable IP/User Headerを使わない運用契約 |
| DEC-12 | CSRF Token TTL/再取得/Key Rotation、Fetch Metadata absent policy | Browser/非Browser Clientを誤拒否しない |
| DEC-13 | Backend/Storage/IdP/Redis TimeoutとResponse開始後のError表現 | 504/503/stream-close条件を確定 |
| DEC-14 | Azure Shared KeyとS3 UNSIGNED-PAYLOADを許すProvider Policy | Account制約と実装の互換範囲を限定 |
| DEC-15 | Redis TLS/ACL/Cluster unsupported behavior/Backup restore safety | Session/Counter state securityと運用受入 |
| DEC-16 | Forwarded Headerの信頼/TLS termination/CORS/CSP policy | Host spoof、Secure Cookie、Browser安全性を配置ごと判定 |
| DEC-17 | Error hidingで403/404をどの資源に適用するか | Enumeration対策とClient contractの両立 |
| DEC-18 | Dependency/Container scan許容基準・SBOM/License notices | Supply-chain Gateを一貫して判定 |
| DEC-19 | Credential rotation手順、Refresh/AES/CSRF鍵更新時のSession扱い | Rotation後の安全性と可用性を確認 |
| DEC-20 | Test fixture/Admin endpointの本番Image除外条件 | Demo IdP/Emulatorを誤ってInternet公開しない |

## 既知の非目標・明示する残余制約

- 永続Completion Queue、Exactly-once配送、Storage復旧/Reconciliation、業務Job実行は初期Scope外。
- 分散Global Concurrency Permit、複数Region Redis、Redis Cluster対応は初期保証外。
- 既存WebSocket/SSEをLogout直後に切断する保証、全環境HTTP/3/gRPC、無制限大容量/Resumable Uploadは初期保証外。
- ProxyでのSQL/Business JSON/File malware/Archive bomb/業務所有権検査、外部DDoS全面防御は保証しない。
- 未実装・未サポートケースは「安全な全般対応」と主張せず、Config拒否、明示的非対応、運用境界のいずれかを明記する。

## 進行順

1. この計画のID・期待結果・未決事項をレビューし、決定が必要な項目を解消または初版制約として固定する。
2. L1/L2でParser/Crypto/Config/Contractを検証する。
3. P2/P3でRust Proxyの各Local Provider E2Eと正常/異常系を通す。
4. Security境界とStorage/Session競合・Fail Closedを先に受入する。
5. P7でMemory/Backpressure/Concurrency/Slow client/Shutdownを測る。
6. 署名・条件付きPUT・TLSなどProvider差分はP4/P5で確認する。
7. 選択したP6配置でCloud Ingress/Secret/Health/Drainを確認する。
8. P8でLock/Release artifact/License/Security/Dependency auditと文書を揃え、証跡から公開判断する。

この順序はテスト計画であり、テストを実行したという意味ではない。
