# 性能・信頼性・運用テスト計画

性能条件はCPU/Memory/Provider/Ingress/Timeout/上限に依存する。測定前にTarget Deployment Profileを固定し、数値が未決の項目は実測しても合否を決められないものとして扱う。

## Target Profileと測定基準

各負荷/配置実行前に以下を記録する。

| 項目 | 記録する値 |
|---|---|
| Proxy | commit、Rust/Pingora version、Image digest、Debug/Release |
| 実行環境 | CPU quota/core、Memory limit、Architecture、OS、Container runtime |
| 前段 | HTTP/TLS termination、HTTP version、Ingress/Load Balancer種類・Timeout・Buffer |
| Storage/Backend/IdP/Redis | 製品/Version/Region/Network RTT、接続数、Fault injection |
| Config | Upload max、Body/Idle/Total Timeout、active C、queue Q/wait、Rate、daily、Hook slots |
| 試験データ | File size、内容の合成方法、Client/Provider速度、同時数、Duration |
| 証跡 | Peak/steady RSS、CPU、FD/connection、active/queued、latency、throughput、error、dropped events |

File sizeの例は1 MiB/50 MiBを含めるが、正式な最大Uploadは各ProfileのConfigを基準とする。単一Fileサイズ、同時転送数、待機数、Body Buffer、TLS/HTTP2/Ingressの各寄与を分離して測る。未定のRSS、RPS、p95/p99 SLAをこの計画だけで保証値にしない。

## 性能・資源ケース

| ID | 条件 | 期待結果・測定項目 |
|---|---|---|
| PERF-001 | 固定同時数でFileサイズを小→大→Config maxへ増やす | Proxy RSSはFile全文保持のようにサイズへ比例しない。平衡値/Peakを記録 |
| PERF-002 | 固定File sizeで同時転送を1→Cへ増やす | RSS増分とActive数がbase+C×bounded transfer/protocol buffer予算内 |
| PERF-003 | C+1 Storage/Backend要求 | C超過分はQueue対象だけQ以内で待つ。その他は即時503 |
| PERF-004 | C active + Q waiting + 1 request | active<=C、waiting<=Q、余分は拒否。Task/FD/Socket/RSS記録 |
| PERF-005 | Client send速度よりProvider受信を遅くする | Backpressureが働き、Bodyを無界RAM/Diskへ蓄積しない |
| PERF-006 | Provider送信よりClient Downloadを遅くする | Response Bufferは有界。Provider/Socket上限を守る |
| PERF-007 | 低速または停止したアップロード・ダウンロード、待機の中断と再開 | 本文の受信待ちと、本文送信後の上流応答待ちを分ける。HTTP/2では本文が進んだときに期限を更新し、空のDATAや待機の中断では延長しない。期限に達した要求の処理を終え、同じ接続の別ストリームは継続する。実環境で低速・停止時の双方向の転送とPermit保持時間も測る |
| PERF-008 | Queue満杯にbodyless HTTPをBurst | Qを超える待機Taskなし。Errorを記録しMemory/FD上限内 |
| PERF-009 | 大容量/Slow UploadをQueue有効Routeへ送る | Body付きRequestは待たず拒否。Queueのために全Bodyを読まない |
| PERF-010 | 多数の0-byte/1-byte要求 | Request overheadを測り、Rate/Active/Queue制御が全件へ適用 |
| PERF-011 | Static Fileサイズと並行数を増やす | Static semaphore上限を守りFile stream bufferは有限 |
| PERF-012 | OIDC/Hook/CompletionをBurst | HTTP pool、Hook in-flight、completion queue/worker上限内。IdP Response cap 256KiB |
| PERF-013 | Redis Rate keyへ多数の主体を短時間投入 | TTL付きKey cardinality/Memory観測。Client偽装Keyで爆発しない |
| PERF-014 | 最大Header/最大数Header/最大Pathを多数並行送信 | Parser/Context Memoryを測り上限到達時に早く拒否 |
| PERF-015 | warm/cold start、OIDC discovery cache cold/valid/stale | Startup/初回Login latency/cache更新を測定。閾値はProfile決定後 |
| PERF-016 | ヘッダー受信待ち、HTTP/2接続確立待ち、アイドル接続 | HTTP/1.1の新規・再利用接続を受信期限で閉じる。HTTP/2ではTLS後の接続確立と未完了ヘッダーブロックに期限を設定する。処理中のストリームがなくなってからアイドル期限を計測し、正常に再接続できる。前段の受信期限と接続数制限も配置先で確認する |
| PERF-017 | 同時SSE/WebSocketと短いAPI | Long-lived connectionが通常API Poolを占有しないProfileを確認 |
| PERF-018 | Rate near threshold / Redis latency | Redis Round-tripがTimeout内。Rate bypass/Queue buildupなし |
| PERF-019 | Queue滞留中のMemory/Socket sampling | Waiting Body bytes=0/HTTP Stack上限内。Q×per-waiter costを記録 |
| PERF-020 | Repeated request soak | RSS/FD/Task/Redis connectionが時間比例で増加し続けない |
| PERF-021 | CPU-intensive malformed Header/Path/Range flood | 高価なHook/Hash/Storage処理の前に不正値を拒否 |
| PERF-022 | Provider throttling/429と大きいError Body | Error Bodyを無限Buffer/Parseせず、Safe Status |
| PERF-023 | コンテナのメモリ上限を段階的に下げる | スワップを使わず、ローカルの上限128 MiB・96 MiBで50 MiBのPUT 2本とGET 2本を同時に実行する。転送内容、完了通知、`memory.peak`、上限到達とOOMの記録、プロセスの継続を確認する。配置先ごとの同時転送数と上限は測定結果から選ぶ |
| PERF-024 | TLS/HTTP2/Cloud IngressとProxy単体を比較 | 各層のBuffer/RSS/Timeoutを分離し、単体値をCloud保証へ転用しない |
| PERF-025 | CPU・メモリ・ネットワークの割り当て上限 | CPU試験ではcgroup v2の制限が実際に発生したことを計測し、同時転送中と終了後のreadiness、内容の一致、同じプロセスの継続を確認する。ローカルTLS前段経由では50 MiBのHTTP/2アップロードを毎秒1.5 MiBに制限し、25秒を超えても55秒の試験期限内に201・完了通知・Range・全体の内容一致を確認する。配置先ごとの帯域制限では応答、復旧、プロセス停止や機密データ露出の有無を記録する |

## 競合・障害・回復ケース

| ID | 条件 | 期待結果 |
|---|---|---|
| REL-001 | same File IDへN並行PUT | 最大1つだけObject作成。既存内容不変、残り競合、Completion対象はCommit分だけ |
| REL-002 | Refresh同一sidを複数Replicaから並行 | Redis lock/CASで単一更新。Session消失/Logout後の再作成なし |
| REL-003 | logoutと既存/待機中要求を競合 | 新規保護Requestは失効後拒否。既存Stream即時終了は現行保証と分離 |
| REL-004 | Rate/Daily上限近辺の同時競合 | Atomic Luaで成功上限を超えず、Retry-After境界を記録 |
| REL-005 | UTC午前0時の直前・直後に両レプリカへ要求 | Redis `TIME` で実際の境界を測る。前日枠を使い切った両レプリカが直前に429と正しい `Retry-After` を返す。境界後、両レプリカのHEADは枠を消費せず、同時に送った3件のうち2件だけが新しい日次枠で成功する |
| REL-006 | Redisを要求中に停止・再起動 | 認証/制限対象はFail Closed。回復後古いLock/Counterが無期限残留しない |
| REL-007 | 名前解決の失敗・遅延と接続先アドレスの変更 | 設定された接続先ごとに実行中の名前解決を共有する。各要求で期限切れを判定し、全要求が期限切れになっても同じ名前解決が完了するまで新規に始めない。未解決の502、readinessの継続、失敗後の再試行、60秒のキャッシュ期限後に新しいアドレスを使って復旧することを確認する |
| REL-008 | TLS証明書の期限・接続先の不一致とCAの更新 | 未信頼、接続先の不一致、信頼済みCAが発行した期限切れ証明書を拒否する。DNS名とIPアドレスを証明書と照合する。IPv6のHTTPS転送、新旧の信頼が重なる期間、旧証明書の拒否、同じセッションでの復旧を確認する |
| REL-009 | バックエンドの応答期限切れ、応答本文の中断、接続切断 | 応答開始前は502または504を返す。応答開始後は転送を中断し、クライアントが正常完了と区別できることを確認する。POSTの応答期限切れで上流への転送は1回。SSEの先頭イベント受信後に試験用バックエンドを強制停止し、復旧後に同じプロキシとセッションでPOSTとSSEが成功することを確認する |
| REL-010 | StorageがBody全受信後にResponseを失う | 結果不明。勝手に再送/別File作成/成功Completionしない |
| REL-011 | Authorization Hook 200後、Storage Connect失敗 | Authz成功だけでUpload成功にしない。Permit解放とCount規則を確認 |
| REL-012 | Completion Hook失敗/Response喪失/成功後reset | Client Storage successとBest Effort通知を分離。Application重複前提 |
| REL-013 | Completion queue満杯/worker停止/Hook無通信 | queue+worker上限、drop log、Client latency、Memoryを測定 |
| REL-014 | Client disconnect/Deadline/Shutdown時にQueue待機 | Waiting count/permitを即時解放し、不要なBackend Requestなし |
| REL-015 | Network partition回復後にRequest Timeout超過 | 終了した業務操作をGatewayが再送しない |
| REL-016 | Process restart中にRedis Session/Rateを維持 | Session/CounterはLocal memoryのみ依存しない。待機Queueは仕様どおり失われる |
| REL-017 | レプリカ間で検証用の署名鍵、Redis接頭辞、CSRF鍵、更新トークンの暗号鍵が異なる | `--check-session-peer` が配布前に不一致を検出し、秘密値を表示せず拒否。共有設定が一致する発行鍵の移行構成は通過 |
| REL-018 | Scale 1→N→1の間にRate/Daily/Queue | Shared Redis Session/Counterを維持。Instance-local上限はN×C説明どおり |
| REL-019 | Redisのセッションキー消失・古いバックアップ復元。配置前の試験では、旧データを残して全レプリカを未使用の接頭辞へ切り替える | 消失・失効したセッションと古い更新トークンが復活せず、再認証に進む。接頭辞切り替え中は前段503、切り替え後は旧Cookieのセッション確認と更新を401で拒否する。再ログイン後は同じ利用者が保存済みファイルを取得できる。バックアップ復元の配置別手順は実環境で確認 |
| REL-020 | 転送中の強制停止、SIGTERM、SIGTERMの再送 | 強制停止時は応答が途絶え、残るレプリカで既存セッションと共有日次枠を維持する。本文の送信途中で中断したPUTは同じIDに明示的に再試行できる。SIGTERMではreadinessを落とし、新規受付を止め、猶予内で処理を排出する。再送後も最初の停止期限を適用する |
| REL-021 | Shutdown中に新Request/queue waiter/long SSE/WS | 新規/waitingを有限拒否/終了。永久Drainなし |
| REL-022 | 停止前に完了通知を6秒以上保留し、停止開始後に別のPUTを完了させる | 通知応答期限20秒の試験用設定で、先行通知を中継が503で解放する時点まで後続通知が中継に届いていないことを確認する。後続通知は最初のSIGTERMから6秒の停止期限までに配信し、保存したデータを再起動後に照合する |
| REL-023 | Log destinationが遅い/停止、buffer満杯 | Log Buffer上限。要求処理を無期限blockしない。dropを観測 |
| REL-024 | Static Rootへの同時変更 | Deploymentでread-only/信頼境界を確認。Symlink/path checkの残余race記録 |

## 配置・運用受入ケース

| ID | 条件 | 期待結果 |
|---|---|---|
| OPS-001 | Clean Container Image起動 | Rust Proxyのみ製品Runtime。Demo Python/IdP/Nodeを本番Imageに含めない |
| OPS-002 | Process user/filesystem | non-root、最小書込領域、不要capabilityなし。Static Root read-only |
| OPS-003 | Secret injection | Secretは必要なProxy/Sidecarだけへ渡し、Image Layer/argument/env dump/artifact/logへ漏れない |
| OPS-004 | Port/Ingress | 外向き入口はTLS前段/指定Listenerだけ。Redis/App/Hook/Emulatorは非公開 |
| OPS-005 | Health/start ordering、ポート0、使用中の待受ポート | ポート0は設定検査で拒否。実際に待受できたときに起動成功を記録し、使用中のポートでは成功イベントを出さず終了コード1。LivenessとReadinessを区別し、Redis・停止時の動作とクラウドのヘルスチェックを照合 |
| OPS-006 | Azure App Service選定構成 | Main Container/Target Port/Sidecar Network/Shared settings/Ingress Bufferを実測 |
| OPS-007 | AWS ECS/Fargate選定構成 | ALB、Task network、Security Group、Deregistration/Stop Timeout/Healthが一致 |
| OPS-008 | TLS termination前段とDirect TLS Profile | Cookie Secure、Forwarded Header、内部Port遮断、TLS責任を確認 |
| OPS-009 | Rolling deployment複数Replica | Config/Key/Namespace一致、Shared Redis、Instance queue budget、Drain |
| OPS-010 | Container restart/scale down | In-flight TimeoutとClient retry契約。自動再実行なし |
| OPS-011 | Frontend Static deployment | デモのReact/ViteビルドでHTMLとマニフェストのJavaScript・CSS参照が一致する。ソースマップ、ローカル環境ファイル、鍵を含む成果物はビルド後の検査で拒否する。プロキシはハッシュ付きCSSを `text/css` と `immutable` で配信し、ビルド用マニフェストへの要求に404を返す |
| OPS-012 | Locked clean checkoutからRelease build | 固定依存で再現可能。Cargo/npm lock検出、CIと同じコマンド |
| OPS-013 | Source/archive/image release inspection | .local、秘密鍵、Cloud credential、Private fixture data、未追跡Build outputなし。配布用イメージのメタデータと全レイヤーを検査し、後続レイヤーで削除した作業ファイルと、埋め込んだ資格情報の試験用イメージを拒否する |
| OPS-014 | Vulnerability/license/SBOM audit | Rust/npm/コンテナの依存一覧とライセンスを候補コミットに紐付ける。配布用イメージからRustクレートとインストール済みDebianパッケージを記録し、コミットラベルまたは `Cargo.lock` が一致しないイメージを拒否する。デモのnpm依存は同じコミットのロックファイルから記録し、Python依存はLinux ARM64・AMD64のデモ用イメージに固定版が入ることを確認し、インストール版を取得して勧告と照合する |
| OPS-015 | Operator failure procedure exercise | Redis/IdP/Hook/Provider/DNS/TLS/Quotaの症状・応答・復旧を手順書と照合 |
| OPS-016 | デモ用ストレージの初回起動、同じボリュームでの再初期化、起動直後の503・接続失敗・応答タイムアウト | 一時失敗は30秒の再試行期限内で回復する。実際に作成済みの409だけを成功とし、403・リダイレクト・その他の409は即時に失敗する。出力に資格情報や応答本文を含めない |
| OPS-017 | AzuriteとMinIOの各CIジョブで、起動したデモにブラウザー試験を実行する。別の試行でChromeが起動前に終了する | 先にブラウザーで `CMP-009` を含む各項目が通り、続くHTTP/2試験と停止試験も完了する。Chromeの早期終了は終了コードを出して失敗し、一時プロファイルを削除する |
| OPS-018 | 受入試験でファイルの登録応答を失う、または同時転送の一部が拒否される | 合成ファイル名が登録要求の前に記録される。試験は不合格となり、予期しないHTTP応答の有効な要求IDと、成功した転送の要求ID・所要時間を照合できる。ログにCookieや診断の原文を含めない |
| OPS-019 | 試験用ApplicationでSQLiteがロックされる、または状態参照時にDBを開けない | ロック中の完了通知は503で未完了のまま。解除後に同じ通知で完了記録が1件入る。DBを開けない場合は500とし、有効な要求IDとSQLiteの結果コードで受入失敗を照合できる。パスや例外原文は出力しない |

## 数値を決める条件

要件/Configに明示されたものは固定値を合否基準にする: File/Route Body上限、Header/URI長、Active C、Queue Q、Queue timeout、HTTP dependency timeout、Hook slots/timeout、OIDC response上限。既定値は例示であり、すべての配置の容量保証ではない。

次の数値は測定前にOwner/Target Profileで決める: 最大RSS、CPU上限、持続RPS、p95/p99 latency、許容Error率、同時WebSocket/SSE、Cloud Ingress buffering、最大Drain時間、最小Provider throughput。未合意の値は「観測済み」とだけ報告し、性能PASS/保証としない。
