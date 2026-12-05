# 初回ローカル検証 2026-11-18〜19 JST

現行の作業ツリーを複製し、Rustの実行物、Docker上のGateway、AzuriteとMinIOを使って検証した。対象のHEADは `02f9bc63daa988919c3870c709d22099165f2bd3`。ビルド修正と作業ツリーで生成済みの `Cargo.lock` を含めた。入力74ファイルのハッシュを記録した。[スナップショット](snapshot.sha256)

スナップショットのパスとハッシュは試験時点の値を収録している。当時の要件書の複製と初回ソース作成時の結果は、最初のコミット `02f9bc6` で確認できる。 [現行の統合要件](../../../requirements.md) · [初回ソース作成時の検証](../2026-11-05-source/README.md)

対象はmacOS ARM64とDocker DesktopのLinux ARM64（2 vCPU、約3.83 GiBのVMメモリ）。Rust 1.94.1、Node 22.16.0、Python 3.13.13を使用した。ComposeのGatewayと試験用IdPはローカルループバックに限定し、Provider、Redis、Backend、IdPには合成データと試験用資格情報を使用した。各Compose環境のコンテナとボリュームは終了後に削除した。

## 実施結果

| 対象 | 結果 |
|---|---|
| Rust | `cargo test --locked` 13件通過、`cargo clippy --locked --all-targets` 通過（警告あり）、Releaseビルド通過（警告2件）。`cargo fmt --all -- --check` は差分ありで不合格 |
| Python | 17件通過。オフラインの構文・設定参照チェックも通過 |
| フロントエンド | 一時生成したlockfileで `npm ci` が成功。TypeScript型検査とViteビルド通過 |
| 設定CLI | 62件通過。両デモ例と本番設定例を試験用の値で評価し、設定不備の拒否を確認 |
| Gateway + Azurite | スモーク51/51。追加チェック17/18。末尾Rangeの失敗を個別に再確認 |
| Gateway + MinIO | スモーク51/51。追加チェック18/18。Range各形式を個別に再確認 |
| コンテナ停止 | 2構成とも、SIGTERMで処理中の通常API要求が中断。プロセスは終了コード0 |
| 配布用 `proxy` イメージ | ビルド成功。UID 10001、読み取り専用、ネットワークなしでCLIのバージョン確認に成功。統合ファイルシステムの4,896項目に試験用の鍵・`.local`・対象外のランタイムを検出せず |

両構成で、日次枠が通常GET 99件とRange GET 1件を受理し、次のGETを429で拒否した。上限到達後のHEADは200だった。2件の処理枠と4件の待機枠を使い切ると、次の要求は `queue_full`、待機期限を過ぎた4件は `queue_timeout` となった。待機中に接続を閉じた要求はBackendへ届かなかった。Redis停止中はliveness 200、readinessと認証済みAPI 503となり、再起動後に復旧した。

テスト計画の363ケースの初回記録は **PASS 42、FAIL 3、BLOCKED 11、NOT RUN 307**。PASSは記録したプロファイルと条件に適用する。条件の一部だけを実施したケースには観測結果を併記した。スモークの51項目はテスト計画のケース数に加算していない。[ケース一覧](coverage.json) · [検証値と測定結果](checks.json)

Docker HubのCompose指定タグは取得できず、Quayの同タグも401だった。MinIOの公式Linux ARM64配布物をダウンロードし、公開SHA-256と照合して、同一リリースの試験用イメージを別途作成した。S3の結果はこのイメージを使ったもので、Composeの取得元を直す作業は残る。[公式MinIOリリース](https://github.com/minio/minio/releases/tag/RELEASE.2025-04-22T22-12-26Z)

## 不合格とサポート範囲

| ケース | 実際の応答と残る作業 |
|---|---|
| DWL-005 末尾Range | 64バイトのオブジェクトに対し、終了位置を省いた取得と開始・終了位置を指定した取得は両方206。末尾5バイト指定はAzurite 502、MinIO 206。範囲外は両方416。AzureのREST仕様が記載する形式は開始位置を要するため、DEC-04でProvider間の公開契約を確定し、差分を回帰検証する。[AzureのRange仕様](https://learn.microsoft.com/en-us/rest/api/storageservices/specifying-the-range-header-for-blob-service-operations) |
| REL-020 SIGTERM | 通常の1.2秒処理がBackendで実行中であることを確認してコンテナを停止。MinIO構成では停止開始ログがあり、約0.06秒で終了コード0、OOMなし、処理中の要求はHTTP応答を受け取れなかった。Azuriteでも要求が中断した。受付停止後の処理猶予と停止経路を確認する。 |
| OPS-012 クリーンビルド | 追跡済みソースのみに揃えたビルドで使えるlockfileが不足。Rustのlockfileは現行の作業ツリーで未追跡で、npmのlockfileは今回の隔離先でのみ生成した。fmtチェックにも既存差分がある。 |
| HTTP-016 HTTP/2 | テストクライアントはHTTP/2を提示し、TLS接続は両構成でHTTP/1.1を選択した。HTTP/2の多重化は試験未成立。SSEのイベント順序とWebSocketのエコー・ping/pongはHTTP/1.1の経路で確認した。 |

## 転送とメモリ

1 MiBを1件、50 MiBを1件、50 MiBを2件同時の条件で、PUTとGETを実施した。取得バイト数とSHA-256はすべて一致した。クライアントの読み書きを制御し、Gatewayプロセスの `/proc/1/status` のVmRSSを約200ms間隔でサンプリングした。次の値は各測定前の中央値に対するサンプル最大値の差である。

| 条件 | Azurite PUT / GET | MinIO PUT / GET |
|---|---:|---:|
| 1 MiB × 1 | 0 / 64 KiB | 0 / 156 KiB |
| 50 MiB × 1 | 0 / 228 KiB | 0 / 372 KiB |
| 50 MiB × 2 | 0 / 968 KiB | 0 / 748 KiB |

50 MiBの同時転送でも、Gatewayでファイル全体に相当するRSSの増加はこの条件では観測されなかった。測定前のVmRSSは約20.6〜21.3 MiB。正式なメモリ予算、最大同時枠、長時間負荷、低速な上流、クラウドIngressを含む計測はDEC-02とDEC-03に残る。

## 依存とイメージの監査

- `cargo audit` 0.23.0 はlockfileから3件の脆弱性情報と6件の警告を報告した。3件は `bytes`、`crypto-bigint`、`rsa`。対象機能への影響は依存経路と利用方法の確認が必要。[bytes](https://rustsec.org/advisories/RUSTSEC-2026-0007.html) · [crypto-bigint](https://rustsec.org/advisories/RUSTSEC-2026-0387.html) · [rsa](https://rustsec.org/advisories/RUSTSEC-2023-0071.html)
- `npm audit` は一時lockfileでHigh判定のパッケージ4件を報告した。対象はViteと関連するビルド依存。件数には間接依存の報告が含まれる。[picomatchのアドバイザリ](https://github.com/advisories/GHSA-fc5q-39xc-vjpf)
- Trivy 0.76.2 は配布用イメージでDebian 12のパッケージにCritical 1件、High 104件を報告し、Rust lockfileにも3件を報告した。Criticalは `zlib1g` に紐づけられたCVE-2023-45853。Debianは対象のMiniZipをBookwormのzlibからビルドしないと記載しており、生成したSBOMにもMiniZipのパッケージは見つからなかった。スキャナー結果と実イメージへの適用性は個別に確認する。[Debian Security Tracker](https://security-tracker.debian.org/tracker/CVE-2023-45853)

監査対象、DBの版、出力件数とID、SBOMハッシュを保存した。ライセンスの配布条件と修正の要否はレビュー対象として残る。[監査データ](dependency-audit.json)

## 未実施の条件

実Azure・AWS、実IdP、クラウドIngress、複数レプリカ、実ブラウザの挙動、長時間の負荷、未実施のセキュリティケースにはローカル結果を引き継がない。残る条件、環境または設計決定が必要な項目は [ケース一覧](coverage.json) に記録した。
