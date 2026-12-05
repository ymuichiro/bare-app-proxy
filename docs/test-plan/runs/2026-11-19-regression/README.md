# 前回の不合格3件の回帰検証 2026-11-19 JST

[初回のローカル検証](../2026-11-19-local/README.md)で不合格だった3件を、同じテスト用IdP、Redis、Backendと各ストレージで再検証した。実行対象は一時Gitインデックスから展開したソース。ホストはmacOS ARM64、コンテナはLinux ARM64。Rust 1.94.1、Node 22.16.0、Python 3.13.13を使用した。[検証データ](results.json) · [入力のハッシュ](snapshot.sha256)

スナップショットのパスとハッシュは試験時点の値を収録している。当時の要件書の複製と初回ソース作成時の結果は、最初のコミット `02f9bc6` で確認できる。 [現行の統合要件](../../../requirements.md) · [初回ソース作成時の検証](../2026-11-05-source/README.md)

| 前回の不合格 | 修正後の確認 |
|---|---|
| DWL-005 末尾Range | AzuriteとMinIOの両方で206、要求したバイト列、正しいContent-Rangeを確認した。オブジェクトより長い末尾指定は全体に切り詰め、空ファイルの末尾指定と開始位置が長さと同じ要求は416を返した。Azureで末尾を取得するときはBlobのサイズから開始位置を求め、ETagを条件にGETを発行する。 |
| REL-020 SIGTERM | 両方のコンテナでBackendが3.5秒の処理を実行中にSIGTERMを送った。処理中のAPIは200で完了し、待機中のreadinessと新規APIは503、コンテナの終了コードは0だった。単体テストでは要求が猶予を超える場合に待機を打ち切ることも確認した。 |
| OPS-012 ビルド再現性 | 展開したソースでRust 16件、Python 17件、整形チェック、Clippy、Releaseビルド、`npm ci`、フロントエンドビルド、静的チェックを通過。ビルド後もソースと両lockfileのハッシュが一致した。また、lockfileを除いた一時コピーではCargoとnpmが失敗し、lockfileは再生成されなかった。 |

Gatewayのスモークテストは、各構成を起動し直して2回実施し、毎回 **Azurite 63/63、MinIO 63/63**。MinIOはCompose内で公式の同一リリースのバイナリをダウンロードし、ARM64向けの固定SHA-256を照合してビルドした。[MinIOリリース](https://github.com/minio/minio/releases/tag/RELEASE.2025-04-22T22-12-26Z)

GitHub Actionsはpushとpull requestで両構成のスモークテストとSIGTERM検証を実行する設定にした。上の結果はローカル実行の記録であり、GitHub Actions上でのジョブ結果は未取得。実クラウド、HTTP/2、長時間負荷、依存監査で報告された項目は別の受入条件として残る。
