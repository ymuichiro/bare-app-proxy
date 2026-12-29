# BareAppProxy — v0.1.3

Rust / Pingoraで作る、用途を限定したApplication Proxyです。認証・HTTP転送・ファイル転送・入口制御を担当し、業務アプリケーション、ユーザーDB、永続ジョブキューは内蔵しません。

この配布はソースプレビューです。ローカルでの検証結果と実環境で残る受入条件は [テスト計画と実施記録](docs/test-plan/README.md) を参照してください。

## 含まれる実装

| 機能 | 実装方針 |
|---|---|
| HTTP Reverse Proxy | Pingora。最長Path Prefixで固定Backendへ転送。業務Bodyは解釈しない |
| OIDC | `openidconnect`、Authorization Code + PKCE S256、Confidential Client |
| Session | HS256 JWT、`__Host-session` HttpOnly / Secure / SameSite=Lax、Redisによる失効確認 |
| Refresh / CSRF | サーバー側AES-GCM保管、sid単位の更新排他、sid連動HMAC CSRF |
| Identity | 検証済み `iss + sub` からPrincipal ID。JWTをBackendへ渡さずHeaderに変換 |
| Storage | Azure Shared Key / S3 SigV4、固定Namespace＋File IDのSHA-256キー |
| 認可・完了 | POST＋固定Header＋Bodyなしの認可Hook、保存成功後のBest Effort JSON通知 |
| 制限 | Upload容量・Principal別日次回数、API Token Bucket、Instance内同時数・短時間待機 |
| 配信・運用 | 静的配信、Reactサンプル、JSONアクセスログ、Health、有限の停止猶予 |

## 1. ローカルで一式を試す

デモには **Bash、Docker Engine または Docker Desktop、Compose v2、Python 3、OpenSSL** が必要です。初回はコンテナイメージと依存パッケージを取得し、コンテナ内で Rust と React をビルドします。クラウド契約・実アカウント・有料サービスは不要です。

Git でソースを取得します。

```bash
git clone https://github.com/ymuichiro/bare-app-proxy.git
cd bare-app-proxy
```

配布用の `bare-app-proxy-source.zip` を受け取った場合は、展開して `bare-app-proxy/` に移動します。ファイルの照合手順は [ソースZIPの作成と検査](docs/TESTING.md#ソースzipの作成と検査) を参照してください。

```bash
unzip bare-app-proxy-source.zip
cd bare-app-proxy
```

どちらの方法でも、ソースのディレクトリからデモを起動します。

```bash
bash scripts/demo.sh azure
```

起動構成：

```text
Browser → https://localhost:9443 → BareAppProxy（Rust）
                                       ├─ Demo OIDC :9000
                                       ├─ Redis :6379
                                       ├─ Application fixture :8000
                                       └─ Azurite :10000 または MinIO :9001
```

ブラウザで `https://localhost:9443/app/` を開きます。`.local/tls/cert.pem` は生成されたローカル試験用証明書です。OS／ブラウザの手順でこの証明書を信頼させてください。本番証明書の検証を無効化する設定はありません。

`.local/tls/cert.pem` の期限が切れた場合は、デモを停止し、`.local/tls` ディレクトリだけを別の場所に退避してから再起動します。新しい証明書を信頼し直してください。`.local/demo.env` とデータ Volume は保持します。

画面から以下を操作できます。

- 未ログインでアプリの画面を開くとIdPへ自動で移動し、ログイン後に元のパスとクエリに戻ります。認証が必要なAPIは未ログイン時にHTTP 401を返します。
- Alice / Bobでログイン、ユーザー情報、Refresh、ログアウト。
- 通常APIの転送と、Identity Header・Session Cookie非転送の確認。
- ファイルInit、Upload、完了状態、Download。所有者はサンプルApplicationが管理します。
- 一斉要求で同時数・待機上限・429 / 503を確認。
- SSE / WebSocketの接続例。
- 認可拒否・Timeout・Redirect・完了通知失敗をサンプルBackendで切り替え。

Demo IdPは本人確認をしない**試験専用fixture**です。Alice / Bobを選ぶだけでログインします。インターネットへ公開しないでください。認証を飛ばす特例はRust本体に入れていません。fixtureとの間でもCode交換・PKCE・nonce・署名検証を通します。

S3側の試用構成に切り替える場合：

```bash
STORAGE_PROVIDER=azure docker compose --project-name bap-azure \
  --env-file .local/demo.env --profile azure down
bash scripts/demo.sh s3
```

Azure版とS3版は同じ公開Portを使うため、同時には起動しません。S3版のMinIOは、LinuxのAMD64またはARM64向け公式リリースをSHA-256で照合してビルドします。MinIOはローカル試験用です。

### 終端間テスト／ログ

```bash
# Python の検証環境を用意してから、起動した Rust Proxy を試験する。
python3 scripts/smoke.py

# 実行しているproviderに合わせる
STORAGE_PROVIDER=azure docker compose --project-name bap-azure \
  --env-file .local/demo.env --profile azure logs -f proxy

# 停止（データVolumeは保持）
STORAGE_PROVIDER=azure docker compose --project-name bap-azure \
  --env-file .local/demo.env --profile azure down
```

データを消す場合のみ最後のコマンドへ `--volumes` を付けます。`.local/demo.env` は削除・再作成すると既存RedisやStorageの資格情報と不一致になります。試験状態を初期化する場合は、対応するVolumeも意図的に初期化してください。

## 2. Proxy単体のビルド

Proxy本体にPythonやNode.jsランタイムは不要です。入口とデモで使う [Notelligent UI 1.1.0 の固定版CSS・部品API](vendor/notelligent-ui/README.md) はソースに同梱します。

Rust は `rust-toolchain.toml` に固定しています。Rustup で Rust を管理している環境では、リポジトリ内で `cargo` を実行すると指定のバージョンが選ばれます。Debian / Ubuntu では、更新済みの環境でビルド用パッケージをインストールします。

```bash
sudo apt-get update
sudo apt-get install build-essential cmake clang pkg-config libssl-dev
```

配布用コンテナには Ubuntu 26.04 LTS の `libssl3t64` が入ります。

```bash
cargo fmt --all -- --check
cargo test --locked
cargo build --release --locked

# 環境変数を設定し、configの配置先を変更した後
./target/release/bare-app-proxy --config config/production.example.toml --check-config
./target/release/bare-app-proxy --config config/production.example.toml
```

リポジトリに含める `Cargo.lock` と `examples/frontend/package-lock.json` を使用します。ローカル検証とDockerビルドに `cargo --locked` および `npm ci` を使い、依存を解決し直しません。依存を変更する場合は `bash scripts/lock.sh` で更新し、差分と監査結果を確認してください。

コンテナは2つのtargetを用意しています。

```bash
# Proxyだけ。Python fixture、React確認画面、テストIdPは入らない
 docker build --target proxy -t bare-app-proxy:0.1.3 .

# React確認画面を含む試用Image
 docker build --target demo -t bare-app-proxy:demo .
```

### PR 前のローカル検証

[再現手順](docs/TESTING.md#再現)に従って、Rust・React・Python の検証をローカルで実行します。検証スクリプトには Python 3.11 以降を使います。PR には `git rev-parse HEAD` の値、実行したコマンドと結果、未実施の項目を記録してください。配布用 Linux の確認が必要な場合は `Linux validation and source ZIP` を手動で実行し、ストレージエミュレーターも検証する場合は `run_demo` を有効にします。

検証済みコミットに `v1.2.3` 形式のタグを付けて push すると、そのコミットの `bare-app-proxy-source.zip` を `bare-app-proxy-source` というワークフロー成果物に7日間保存します。継続してダウンロードできる形で提供するには、GitHub Release などの配布先に掲載します。

## 3. Applicationを接続する

`config/production.example.toml` のBackend URL、公開Origin、OIDC、Storage、Redis、静的Root、各Secret参照を配置先へ変更します。設定値は初版の動作例であり、測定済みの容量保証ではありません。

Azure Blobは既定の `provider = "azure"`、Amazon S3は `provider = "s3"` を選びます。S3では `[storage.s3].region` を専用バケットのリージョンに合わせ、`S3_BUCKET`、`AWS_ACCESS_KEY_ID`、`AWS_SECRET_ACCESS_KEY` を注入します。一時資格情報の場合は `AWS_SESSION_TOKEN` も渡します。具体的な設定とオフライン起動前検証は試験手順を参照してください。 [専用クラウド環境での試験手順](docs/TESTING.md#専用クラウド環境でのストレージ受入)

Applicationは通常APIで `X-Authenticated-User` を受け取り、必要に応じて業務Userへ紐づけます。内部通信は `X-Bap-Service-Token` とネットワーク制限で認証します。Storageを使う場合にApplicationが用意する接点は3つです。

1. Init APIでFile ID・所有者・pendingを登録する。
2. 認可HookでPrincipal・File ID・操作から204 / 403 / 404を返す。
3. 完了Hookで保存成功を冪等に記録する。内容検証・未完了の復旧はApplicationで行う。

リクエストとレスポンスの詳細は [Application接続契約](docs/INTEGRATION.md) を参照してください。

## 4. 初版で明示する制約

- 待機キューは**BodyなしHTTP要求だけ**。Body付き要求・Upload・WebSocketは同時枠がなければ503にします。無制限のTaskやBody保存はしません。
- OIDC ID Tokenは初版では **RS256** に限定。静的に設定したProviderを使用します。
- Session Storeは単一Redis endpoint。Redis Clusterのcross-slot対応、Redisなしのモードはありません。
- API Rate LimitはPrincipal別です。複数SNSをApplicationで統合してもProxyの回数枠は統合されません。
- Completionは有界メモリ内のBest Effort通知で、一度だけ送信します。永続再送・復旧ジョブはありません。
- Downloadはattachment固定、単一Range。LIST / DELETE / multipart Upload / 再開Uploadは対象外です。
- TLS検証は有効です。開発モードはローカルIdP／StorageのHTTPを許すだけで、Session Cookieを非Secureへ変更しません。
- 総期限は上流への接続と転送全体に適用します。最終応答を送信する前は504、送信後は該当ストリームの中断で扱います。無通信には別途idle Timeoutを適用します。WebSocketの既存接続をlogout直後・JWT期限ちょうどに強制終了する保証はありません。
- 直結TLSでは `server.http2 = true` でHTTP/2を有効にできます。WebSocketのUpgradeはHTTP/1.1を使います。
- 実Azure・AWS、実IdP、クラウド入口、長時間負荷の受入確認は残っています。

## 文書

| 文書 | 内容 |
|---|---|
| [IMPLEMENTATION](docs/IMPLEMENTATION.md) | 設計判断、検証境界、モジュール |
| [INTEGRATION](docs/INTEGRATION.md) | Auth API、Identity、Storage Hook、Completion、エラー |
| [CONFIGURATION](docs/CONFIGURATION.md) | 設定・環境変数・鍵更新 |
| [DEPLOYMENT](docs/DEPLOYMENT.md) | Azure / AWSの配置上の前提と確認項目 |
| [TESTING](docs/TESTING.md) | 検証の再現手順 |
| [REQUIREMENTS MATRIX](docs/REQUIREMENTS-MATRIX.md) | 要件と実装・未検証事項の対応 |
| [SECURITY](SECURITY.md) | 信頼境界・公開前の確認 |
| [統合要件・基本設計](docs/requirements.md) | 製品要件、設計判断、受入条件 |

BareAppProxy 本体は MIT ライセンスで公開します。第三者コンポーネントにはそれぞれのライセンスが適用されます。 [MIT ライセンス](LICENSE) · [第三者ライセンスと通知](LICENSE-NOTICE.md)

配布用のソースZIPは候補コミットから生成し、同梱マニフェストで各ファイルのSHA-256を照合できます。 [ソースZIPの作成と検査](docs/TESTING.md#ソースzipの作成と検査)
