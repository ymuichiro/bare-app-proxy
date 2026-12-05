# 初回ソース作成時の検証 2026-11-05

## 実行結果

| 検証 | 結果 | 範囲 |
|---|---|---|
| Application / IdP fixtureの単体・契約テスト | 14件通過 | Python fixture内。Rust Proxyは未起動 |
| IDエンコード・AWS署名の参照Vector試験 | 3件通過 | Pythonによる独立参照計算。Rust signer実行ではない |
| TOML構文 | 7ファイル通過 | Cargo/mise/config等の構文。RustのConfig検証器は未実行 |
| Python構文 | 8ファイル通過 | AST解析 |
| JSON構文 | 3ファイル通過 | Frontend package/tsconfig、vectors |
| Shell構文 | 3ファイル通過 | `bash -n` |
| YAML構文 | 2ファイル通過 | ComposeとGitHub ActionsのYAML構文。Docker起動ではない |
| 設定参照整合性 | 3構成通過 | Route→Backend/Pool等 |
| TypeScript/TSX構文 | 3ファイル、構文エラー0 | `transpileModule`。型検査・React buildではない |

実施結果は [Fixtureと参照ベクトル](fixture-tests.txt)、[構文と設定参照](offline-checks.json)、[TypeScript構文](typescript-syntax.json) に記録した。使用したツールとパッケージの版は [環境記録](environment.json) を参照。配布用の依存パッケージすべてを固定版でインストールする試験は未実施。

Application側では認可と所有権、認証Headerの信頼境界、空Body契約、完了の冪等性・競合、通知欠落、WebSocketのサービス認証を確認した。IdP側ではDiscovery/JWKS、RS256 Token、PKCE、nonce、at_hash、Codeの単回利用、Refreshの回転、client_secret、Redirect制約を確認した。

## 初回ソース作成時の未実施項目

この作成環境に`cargo`・`rustc`・`docker`が存在せず、依存パッケージ取得のネットワーク接続にも失敗した。

そのため以下は **NOT RUN**。

- Rust依存解決、Cargo.lock生成、`cargo fmt/test/clippy/build`。
- React依存取得、package-lock生成、`tsc`型検査、Vite build。
- Dockerfile build、Compose startup、実ProxyのHTTP/API/OIDC/CSRF試験。
- RedisのLua、Session・Refresh並列性、日次Counter・Queueの実動作。
- Azurite/MinIOとのProxy転送、Azure/AWS実機。
- SSE/WebSocket/HTTP/2の終端間挙動、Rate Limit/Concurrency/Queueの実測。
- ファイルサイズ別RSS、Slow Client、途中切断、既存Uploadへの競合。
- コンテナ停止／更新、複数Replica、Cloud Ingress。
- `cargo audit`、npm audit、コンテナ脆弱性監査・ライセンス監査。

この記録は2026-11-05の作成時点の結果。以後の実行結果は [要件と受入状況](../../../REQUIREMENTS-MATRIX.md) に記録する。
