# 検証の再現手順

受入状況は [要件と受入状況](REQUIREMENTS-MATRIX.md)、ケース一覧と実施記録は [テスト計画と実施記録](test-plan/README.md) を参照してください。

## 再現

Fixture tests：

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r examples/requirements.txt PyYAML
python -m unittest discover -s tests -v
python scripts/offline-check.py
```

`scripts/offline-check.py` は Git チェックアウトでは追跡済みと無視対象に含まれない新規ファイルを検査します。配布用 ZIP では `MANIFEST.sha256` に従い、通常のソース展開では生成ディレクトリを除いて検査します。

Rust / React：

```bash
bash scripts/check.sh
cargo build --release --locked
target_dir=$(cargo metadata --locked --no-deps --format-version 1 |
  python -c 'import json, sys; print(json.load(sys.stdin)["target_directory"])')
python scripts/config-acceptance.py --binary "$target_dir/release/bare-app-proxy"
python scripts/source-archive.py
python scripts/release-sbom.py --check frontend
npm --prefix examples/frontend audit --audit-level=high
git diff --check
```

`listen` は固定の非ゼロポートを指定する。Linuxの配布用バイナリでは実際に待受を開始した時点で `proxy_start` を記録する。待受の開始に失敗した場合は `listener_startup_failed` を記録し、終了コード1を返す。本番設定のローカル受入では試験用IdPが使用中のポートを指定し、成功イベントを出さずに終了することと、正しいポートで起動することを確認する。

設定CLI試験は `openssl` で一時的な証明書と秘密鍵を生成する。直結TLSでは、通常起動と同じ処理で証明書チェーンと暗号化されていないPEM秘密鍵を読み込み、組み合わせを確認する。不正なPEM、暗号化された秘密鍵、鍵の不一致は、外部サービスに接続する前に秘密値やファイルパスを出さず拒否する。前段でTLSを終端する構成では、プロキシに証明書と秘密鍵を設定せず検査できる。

ストレージ設定では、AzureのAPIバージョンが `YYYY-MM-DD` の実在する日付か確認する。S3のアクセスキーと任意のセッショントークンは、署名やHTTPヘッダーに使えない値を設定検査で拒否し、エラーに値を含めない。セッショントークンが未設定または空の場合は、トークンを送信しない。

`cargo test --locked signed_upload_matches` は、固定の日時と入力から生成したPUT署名を独立に計算した期待値と比較する。Azureは `2014-02-14` 以前のゼロバイトPUTで署名に `0` を含め、`2015-02-21` 以降は空欄とする。非ゼロのPUTも照合する。S3ではパス形式と仮想ホスト形式の両方で、条件付きPUTのホストとパス、`UNSIGNED-PAYLOAD`、セッショントークンを含む署名を照合する。 [Azure Shared Key仕様](https://learn.microsoft.com/en-us/rest/api/storageservices/authorize-with-shared-key) · [AWS SigV4仕様](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_sigv-create-signed-request.html)

セッション更新のRedis試験は、専用の試験用Redisを `BAP_TEST_REDIS_URL` に指定して実行する。

```sh
cargo test --locked store::tests::refresh_updates_are_atomic -- --ignored --exact
cargo test --locked auth::tests::refresh_loads_provider_before_claiming_the_lease -- --ignored --exact
```

1件目は二つのRedis接続から更新ロックを競合させ、期限切れになった保持者による上書きや次のロックの解除を拒否することを確認する。2件目はループバックの試験用IdPがDiscoveryに503を返す間、更新ロックを取得せず、Redisのセッションが元の値を保持することを確認する。

### Rustの依存関係監査

ローカルと手動実行の `Linux validation and source ZIP` は同じ監査コマンドを使う。glibcを使うLinuxとmacOSで、ARM64とAMD64に対応する。

```sh
bash scripts/rust-audit.sh
```

一時ディレクトリで、`cargo-audit` 0.23.0の配布アーカイブを対象環境のSHA-256と照合してから実行する。勧告DBとcrates.ioインデックスを取得し、監査したロックファイルのSHA-256と勧告DBのコミットを記録する。個人の `audit.toml` にある除外は適用されない。脆弱性が検出された場合は失敗し、保守終了などの警告も標準出力・標準エラーに記録する。検証対象には、必要に応じて引数で別の `Cargo.lock` を指定できる。 [RustSecの配布ページ](https://github.com/RustSec/rustsec/releases/tag/cargo-audit/v0.23.0)

### デモ用フロントエンドの配布物

`examples/frontend` で `npm ci` と `npm run build` を実行してから、リポジトリ直下で `python scripts/frontend-acceptance.py examples/frontend/dist` を実行する。生成したHTMLのJavaScriptとCSSの参照がViteのマニフェストと一致し、参照先に内容があることを確認する。ソースマップ、埋め込みのソースマップ指定、ローカル環境ファイル、鍵ファイルと秘密鍵ヘッダーが出力に含まれている場合は検査が失敗する。`scripts/check.sh` と手動実行の `Linux validation and source ZIP` も同じ検査を実行する。Dockerビルドでは `.dockerignore` がローカル環境ファイルや鍵ファイルをビルドコンテキストから除外する。

### Pythonデモ用イメージの依存関係監査

デモ用イメージのベースは `examples/Dockerfile` のダイジェスト、直接依存は `examples/requirements.txt`、間接依存は `examples/constraints.txt` で固定する。依存を更新した場合は、Linux ARM64・AMD64でビルドし、`pip check` とインストール済みパッケージの版を確認する。

デモ用イメージをビルドした後、`fixture_image` に対象タグを指定する。インストール済みの直接・間接依存をGitHub Advisory DatabaseのPyPI勧告と照合する。勧告の取得に成功した場合に照合結果を記録する。 [検証記録](test-plan/dependency-review.md#pythonデモ用イメージの依存関係監査)

```sh
fixture_image=bare-app-proxy-fixtures:0.1.0
fixture_packages=$(docker run --rm --network none --read-only --entrypoint python "$fixture_image" -c \
  'from importlib.metadata import distributions; print(",".join("{}@{}".format(d.metadata.get("Name"), d.version) for d in distributions()))') &&
test -n "$fixture_packages" &&
gh api --paginate --method GET /advisories -f ecosystem=pip -f "affects=$fixture_packages" \
  -f type=reviewed -F per_page=100 --jq '.[] | [.ghsa_id, .severity] | @tsv'
```

### デモ用ストレージの初期化

`python -m unittest discover -s tests -p test_storage_init.py -v` で確認する。初期化先の503、接続失敗、応答タイムアウトでは、30秒の再試行期限内で各要求に新しい署名を作る。403、リダイレクト、作成済みを示すコードがない409は再試行せずに失敗する。期限に達した場合は直近の失敗種別を表示する。応答本文や資格情報は出力しない。 [Azureのエラーコード](https://learn.microsoft.com/en-us/rest/api/storageservices/blob-service-error-codes) · [S3の作成結果](https://docs.aws.amazon.com/AmazonS3/latest/API/API_CreateBucket.html)

デモの起動後、同じComposeプロジェクトとボリュームで `docker compose run --rm --no-deps storage-init` を再実行する。最初の作成と、作成済みストレージに対する再初期化が通ることを確認する。Composeには起動時と同じ `STORAGE_PROVIDER`、プロジェクト名、環境ファイル、プロファイルを渡す。

### 実ブラウザーでのデモ受入

既存のChromeとNode.js 22を使い、使い捨てのローカルComposeプロジェクトでデモを起動する。Azuriteを終了してからMinIOも同じ手順で確認する。

```sh
bash scripts/demo.sh azure
node scripts/browser-smoke.mjs
docker compose --project-name bap-azure --env-file .local/demo.env --profile azure down
bash scripts/demo.sh s3
node scripts/browser-smoke.mjs
docker compose --project-name bap-s3 --env-file .local/demo.env --profile s3 down
```

Chromeを別の場所に置いている場合は `--chrome` で指定する。試験は `https://localhost:9443` と `.local/tls/cert.pem` を使う。試験証明書の公開鍵を指定してChromeの一時プロファイルを起動する。試験後は一時プロファイルと合成ファイルを削除する。

ブラウザーでログインし、セッションCookieの属性とJavaScriptからの不可視性、クエリ付きGETとCSRF付きPOST、セッション更新、ログアウトを確認する。ファイル選択で1 MiBとゼロバイトを送って完了表示を待ち、ダウンロードした全バイトを照合する。別セッションでの取得拒否、認可失敗時の403と未完了表示、SSEの完了表示、WebSocketの往復も確認する。

QueueとRateは実際の応答12件と画面表示を照合する。各操作で成功と、Queueなら503、Rateなら429が混在することを確認する。Completion Hookが503を返す場合は、PUTが201で完了し、画面が保存済み・通知未確認を知らせることを確認する。一覧更新後もファイルは未完了でダウンロードできない。各Hook試験の後はデモの設定を通常に戻す。

GitHub ActionsはAzuriteとMinIOの各ジョブで、Node.js 22.16.0とランナーに含まれるGoogle Chromeを使う。デモ起動後にブラウザー試験を実行してから、HTTP/2試験とプロキシを停止する統合試験に進む。ChromeがDevToolsの起動前に終了した場合は、ステップが失敗し、終了コードまたはシグナルを報告する。 [Ubuntuランナーの収録ブラウザー](https://github.com/actions/runner-images/blob/main/images/ubuntu/Ubuntu2404-Readme.md#browsers-and-drivers)

### 実プロキシの統合試験

```bash
bash scripts/demo.sh azure
python -m pip install -c examples/constraints.txt requests==2.34.2 websockets
python scripts/smoke.py --shutdown azure
# providerを停止・変更した後、s3でも同じsuiteを実行する
```

`scripts/smoke.py`は起動したRust Proxyに接続する。Health、OIDCログイン、CSRF、Header非転送、静的配信、File Init/PUT/GET/HEAD/Range、所有者、Hook障害、Completion欠落、条件付きPUTの競合、Rate、Queue、SSE、WebSocket、RefreshおよびLogoutを検証する。転送ケースは0バイト、1 MiB、50 MiBを扱う。

静的配信では、SPAのHTMLが参照するハッシュ付きJavaScriptとCSSを取得する。CSSのメディアタイプと `immutable` キャッシュ指定を照合し、Viteのビルド用マニフェストに対する要求が404になることも確認する。

HTTP/1.1では、完結した要求を同じTLS接続で続けて処理し、新規・再利用接続の双方で要求が届かない場合はデモ設定の受信期限で閉じることを確認する。

総期限1秒の試験ルートでは、正常POSTの完了、応答開始が遅いPOSTの504、504直後の要求、100 Continue後の最終504、上流到達回数、期限が切れた待機要求の未送信、待機枠の再利用を確認する。断続的にデータを返すストリームでは、1秒の予算で転送を中断し、その後の通常要求が完了することを確認する。

アップロードでは、上限超過に対して本文の受付前に413を返すこと、許可された `Expect` 要求に `100 Continue` を返すこと、部分送信後に接続を閉じてもファイルが未完了のままであることを確認する。同じファイルIDへの再送では `100 Continue` 後に4.5秒待つ。デモのヘッダー受信期限4秒とストレージの上流応答待ち3秒を超えた時点で本文を送り、完了通知とダウンロードした全バイトを確認する。

上流応答待ちが2秒の試験ルートでは、`100 Continue` 後に2.5秒待ってから送った本文を受理できることと、本文の送信前に上流が返した最終応答を転送できることを確認する。上流の `100 Continue` を待つ間に期限を超えた場合も504 `upstream_timeout` を返す。本文送信後に上流の応答が遅れた場合は、HTTP/1.1とHTTP/2の両方で504 `upstream_timeout` を確認する。

`--shutdown` は試験終盤に選択したComposeのProxyを停止し、処理中の要求が成功し、新規要求とreadinessが503を返すことを確認する。GitHub Actionsの `Linux validation and source ZIP` を手動で実行し、`run_demo` を有効にすると両ストレージ構成で統合試験を実行する。試験結果は標準出力に表示する。ローカルでJSONが必要な場合は `--report` を指定できる。

### 専用クラウド環境でのストレージ受入

実クラウド・実IdPの受入と、費用が発生する試験は公開ベータ直前の最終工程でまとめて実施する。 [最終テストのチェックリスト](../TODO_LIVE_TEST.md)

Azure BlobとAWS S3それぞれで、候補イメージ、実IdP、専用の非公開コンテナまたはバケット、ファイル登録・状態参照・内部Hookを実装したApplicationを用意する。費用枠と削除手順を先に決める。この試験は `/api/files/init` と `/api/files/<file-id>` を使い、実行ごとに `bap-acceptance-` で始まる合成データを1件、1 MiB保存する。 [Application接続契約](INTEGRATION.md) · [配置条件](DEPLOYMENT.md)

`config/production.example.toml` を試験用に複製し、公開Origin、Redis、IdP、Application、Hookと資格情報を専用環境に合わせる。通常APIとSSE・WebSocketのApplicationは `APPLICATION_UPSTREAM` で指定する。S3の場合は `[storage].provider` を `"s3"` に変更する。`[storage.s3].region` をバケットのリージョンに合わせ、`S3_BUCKET` とAWSのアクセスキーを渡す。一時資格情報にはセッショントークンも必要になる。テンプレートは標準のリージョン別HTTPSエンドポイントを組み立てる。AWSの仮想ホスト形式の証明書が照合できるのは、ドットを含まないバケット名。ドットを含むバケット名を使う場合は `path_style = true` を選ぶ。配布用バイナリの `--check-config` を実行してから起動する。 [AWSのS3 URLとTLS証明書](https://docs.aws.amazon.com/AmazonS3/latest/userguide/VirtualHosting.html)

対象のOriginで、別々のブラウザーセッションから異なる2つの試験用アカウントでログインする。以下を実行し、所有者、別ユーザーの順に、それぞれの `__Host-session` Cookieの値を非表示入力する。

```sh
python3 scripts/provider-acceptance.py --origin https://bap-acceptance.example.test
```

`--origin` にはプロキシの公開Originと一致するURLを指定する。試験用のローカル証明書は `--ca-bundle .local/tls/cert.pem` で検証できる。クライアントはPython標準ライブラリのHTTPS通信を使う。

HTTP/1.1の要求期限は通常10秒。接続にかかった時間を差し引き、残り時間を本文の送信、`100 Continue`、応答ヘッダーと本文の受信に適用する。応答が途中で止まっても、期限に達した接続を打ち切って受入を失敗にする。完了通知の確認では、20秒の残り時間を次の要求と待機の上限にする。

試験はreadinessと匿名アクセスの拒否を確認し、2つのセッションが別のPrincipalであることを確認してから書き込む。未完了ファイルへのアクセスとCSRFなしのPUTを拒否し、正しいPUTでは201と完了通知を確認する。別ユーザーのHEADは404、所有者のHEADは元の長さ、末尾Rangeは206、範囲外は416を返す。全体取得で公開ヘッダーとSHA-256を照合する。標準出力の合成ファイルIDとPUTの要求IDを、候補コミット、イメージダイジェスト、実際に使用したProviderの記録と対応付ける。記録後、専用環境の手順で試験用のObjectとApplicationの登録を消去する。

登録要求の前に合成ファイル名を出力する。登録応答を失った場合は、その名前でApplicationの記録を探し、試験データの有無を確認する。予期しないHTTPステータスやcurlの失敗を報告する際は、応答から取得できた有効な `X-Request-Id` も表示する。エラー応答本文やcurlの診断原文は出力しない。

`--zero-byte-upload` を追加すると、別の合成ファイルをゼロバイトで登録する。PUTの201、完了記録のサイズ `0`、所有者のHEADと空のGET、別ユーザーのHEADの404、末尾と範囲外のRangeに対する空本文の416を確認する。書込枠を1件分追加で確保し、標準出力のファイルID・PUTの要求IDでProviderのオブジェクトサイズとApplicationの完了イベント1件を照合する。試験後はこのファイルとApplicationの登録も削除する。

ファイル登録前に、公開入口を通ったHTTP/1.1の `/auth/me` が成功時・匿名時ともに `Cache-Control: no-store` を保持することを確認する。成功時のJSONは認証済みを示し、公開フィールドだけを含む。スクリプトが確認するプロキシのJSONエラーには `error.code` と `error.requestId` のみがあり、本文の要求IDは `X-Request-Id` と一致する。

クラウド入口でHTTP/2を提供する構成では `--http2` を追加する。HTTP/2対応のcurl 8.4.0以降を使い、ログイン用Cookieを受け取る前に `/health/live` で実際のプロトコルを確認する。HTTPS接続がHTTP/1.1になった場合はファイル登録前に終了する。書き込んだ同じファイルに対し、HTTP/2で所有者の全体取得とSHA-256、末尾Rangeと `Content-Range`、別ユーザーの404を追加で確認する。 [curlのHTTP/2と取得上限](https://curl.se/docs/manpage.html#--http2)

`--bulk-http2` を追加すると、基本試験の1 MiBに加えて50 MiBの合成ファイルを1件登録し、同じ入口でHTTP/2のPUTとGETを実行する。入口とプロキシのアップロード上限を50 MiB以上にし、試験クライアントの一時領域に100 MiBの空きを確保する。各大容量転送の期限は90秒。201と空の応答本文、Applicationの完了記録、全体の長さとSHA-256、末尾Range、別ユーザーの404を確認する。標準出力にファイルID・PUTの要求ID・転送量・所要時間を記録する。試験後は1 MiBと50 MiBの両方を専用環境の手順で削除する。

`--concurrent-http2` は `--bulk-http2` の内容に加え、別々の50 MiBファイルのPUT 2本と、保存済みの50 MiBファイルのGET 2本を同時に開始する。各転送を毎秒4 MiBに制限し、クライアント側で4本の実行時間が1秒以上重なることを確認する。各PUTの完了後に個別に取得し、長さとSHA-256を照合する。開始時刻と各転送の要求ID・所要時間を出力する。試験全体が不合格になった場合も、成功した転送の記録を残す。 [curlの転送速度制限](https://curl.se/docs/manpage.html#--limit-rate)

試験先の `[storage].max_in_flight` と `[storage.hooks].max_in_flight` は4以上とし、専用アカウントの日次枠を確保する。このモードで保存する合成ファイルは1 MiBが1件と50 MiBが3件で、送受信のデータ量は合計約400 MiB。試験クライアントには300 MiBの一時領域を用意する。配置先のメモリ、同時処理数、再起動の有無は、要求IDと時刻を使って入口・プロキシ・Provider側の記録と照合する。試験後に合成ファイル4件とApplicationの登録を削除する。

実IdPのセッションを確認する場合は `--session-lifecycle refresh` または `--session-lifecycle reauthenticate` を追加する。前者は更新トークンが発行される試験用の設定で使う。更新が204を返し、新しい有効な `__Host-session` で同じPrincipalを取得できることを確認する。後者は更新トークンが発行されない設定で使い、更新の要求が401 `reauthentication_required` を返すことを確認する。指定したモードとセッションの実際の更新可否が異なると、ファイル登録前に終了する。

両モードで、CSRFなしの更新とログアウトがそれぞれ403となり、正しいCSRFトークンで所有者用セッションをログアウトできることを確認する。更新、ログアウト、失効済みCookieによる401にも `Cache-Control: no-store` が付く。ログアウトはCookieの失効を指示し、別ユーザーのセッションでは引き続き同じPrincipalを取得できる。標準出力の更新とログアウトの要求IDを運用ログと照合する。

条件付き書込を確認する場合は `--conditional-write` を追加する。同じ未完了の合成ファイルに対し別々のHTTP/1.1接続を開き、2件とも `100 Continue` を受け取った後で内容の異なる各1 MiBを送信する。専用の試験構成で `[storage].max_in_flight` と `[storage.hooks].max_in_flight` をそれぞれ2以上にし、試験アカウントの日次書込枠を2件分確保する。201が1件、空本文の409または412が1件になること、成功した書込の完了通知、末尾Range、全体のSHA-256を確認する。2件の要求IDで、Providerでの書込結果とApplicationでの完了イベント1件を照合する。前段が自ら `100 Continue` を返す構成では、最終応答と上流側の記録で判定する。 [HTTPの100 Continue](https://www.rfc-editor.org/rfc/rfc9110.html#section-10.1.1) · [Amazon S3の条件付き書込](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html) · [Azure Blobの条件ヘッダー](https://learn.microsoft.com/en-us/rest/api/storageservices/specifying-conditional-headers-for-blob-service-operations)

503が出た場合は要求時刻と要求IDをプロキシのアクセスログに照合する。`storage_busy` なら同時転送枠の不足を解消し、新しい合成ファイルで試験を実行する。ローカルTLS前段の通常統合試験は過負荷を検証するため同時転送枠を1件に制限しており、条件付き書込試験には別の構成を用いる。

`--interrupted-upload` を追加すると、基本試験のファイルに対して1 MiBのPUTを宣言し、`100 Continue` を受け取ってから64 KiBだけ送って接続を閉じる。送信中と切断後の状態が `pending` で、切断後のGETが403となることを確認する。その後は同じIDへ異なる内容で1 MiBを送り直し、201、完了通知、末尾Range、全体のSHA-256を照合する。同じIDに対する書込枠は2件分。`--conditional-write` も指定する場合は、切断後に2件の条件付きPUTを行うため3件分を確保する。実クラウドでの受入では、標準出力のファイルIDと開始時刻を入口・プロキシ・Provider側の記録と照合し、途中まで本文が届いたことと、完了イベントが再送でのみ発生したことを確認する。

`--streams` を追加すると、クラウド入口経由でSSEとWebSocketを確認する。専用の試験環境で `/api/stream/events` と `/api/ws/echo` を既存の試験用Applicationに接続し、試験クライアントにはHTTP/2対応のcurlと統合試験で使う `websockets==17.4` を用意する。SSEはHTTP/2で匿名アクセスの401、認証済み接続の `text/event-stream`、2秒未満かつ完了前の先頭イベント、20件の順序と完了イベントを確認する。WebSocketはHTTP/1.1で認証済みの往復2回、匿名の401と許可外Originの403を確認する。これらはファイル登録の前に実行し、先頭イベントまでの秒数を出力する。 [SSEで使うcurlの出力設定](https://curl.se/docs/manpage.html#--no-buffer) · [WebSocket試験クライアント](https://websockets.readthedocs.io/en/stable/reference/sync/client.html)

ストレージの保存結果がプロキシに届かないケース（`REL-010`）は、専用環境のストレージ経路で合成ファイル1件だけを対象にする。Providerが保存成功を記録した後、その応答がプロキシに届く前に試験用中継で接続を閉じる。クライアントは502 `upstream_failed`、Provider側の初回PUTは1回、完了通知の送信は0回を期待する。ファイルは `pending` のままで取得は403。同じファイルIDへの別内容の再送は409または412で拒否し、Provider側で先に保存したオブジェクトの内容が保たれていることを照合する。別IDへの通常のPUTは201となり、完了通知が1件届くことを確認する。初回PUT、再送、通常PUTを時刻・ファイルID・要求IDで対応付けてから試験データを削除する。 [受入プロファイルと証跡項目](test-plan/05-traceability-and-acceptance.md)

複数レプリカの停止・復旧は同じ候補を使い、配置先の機能と合否基準に沿って記録する。

### 本番用設定テンプレートでのローカル受入

配布用イメージで `config/production.example.toml` を使い、`development = false` のまま、ローカルTLS前段からプロキシの8080番ポートへ転送する。試験用Originとセッション発行元を `https://localhost:9443` に設定し、通常APIとストリーミングに `APPLICATION_UPSTREAM` で同じ試験用Applicationを指定する。Redisはパスワード認証付きの `rediss://`、OIDC発行元とストレージ中継はHTTPSを使う。試験用設定の `endpoint_env` で中継のURLを指定する。MinIO構成ではプロキシのリージョンを試験用バケットに合わせ、`path_style` を有効にする。ホストのループバックに公開するのは、TLS前段の9443番とブラウザー用IdPの9000番。 [本番用設定テンプレート](../config/production.example.toml) · [ローカルTLS前段](#前段でtlsを終端する構成) · [TLS Redisの試験](#共有redisを使うプロキシ2台構成)

CIではAzuriteとMinIOに対して `scripts/ingress-smoke.py --production-profile` を実行する。ローカルでは[前段でTLSを終端する構成](#前段でtlsを終端する構成)と同じ手順で試験用イメージと設定を用意し、デモを終了する。HTTP/2対応のcurl 8.4.0以降を用意してから、配布用イメージをビルドし、次を実行する。MinIOの場合は `azure` を `s3` に変え、別のプロジェクト名を指定する。

```sh
docker build --target proxy --tag bare-app-proxy:ci-runtime .
python3 -u scripts/ingress-smoke.py azure --project-name bap-prod-azure \
  --proxy-image bare-app-proxy:ci-runtime --production-profile
```

このモードは `--check-config` で設定を確認し、信頼されていないRedis証明書で起動を拒否することを確認する。RedisとIdPのCAを信頼してストレージ中継のCAを外した段階では、ログインは成功し、PUTは502を返してファイルは未完了のままになる。すべてのCAを信頼してから `primary` を指定して2つの試験アカウントでログインし、`provider-acceptance.py` のHTTP/2、SSE・WebSocket、途中切断、条件付き書込、ゼロバイトの転送、50 MiBの同時転送、セッション更新・ログアウトを実行する。Applicationで保存した合成ファイル5件のサイズと、各ファイルに完了イベントが1件ずつあることを照合する。クラウド入口と実Providerでの受入は、専用環境で同じ候補と試験条件を使って行う。

保存成功の応答を失う試験も本番用設定で行う。中継がPUTと完了通知の到達回数を数え、初回と上書きできなかった再送の完了通知は0回、別IDへの正常な書込の完了通知は1回であることを確認する。

試験用ApplicationのSQLiteが書込競合などで `SQLITE_BUSY` または `SQLITE_LOCKED` を返した場合は503、その他のDBエラーには500を返す。試験用ApplicationのログはSQLiteの結果コード、HTTPステータス、検証できた要求IDを記録する。受入クライアントが失敗した場合は、一致するDBイベントだけをComposeの終了前に標準出力へ表示する。DBパスや例外の原文は出力しない。テストでは実際に書込ロックを保持した状態で完了通知を送り、ファイルが未完了のままで、ロック解除後に同じ通知を送ると完了記録が1件入ることを確認する。 [SQLiteのWALとロック](https://sqlite.org/wal.html#sometimes_queries_return_sqlite_busy_in_wal_mode)

### 直結TLSのHTTP/2

デモ起動中に、HTTP/2対応の `curl` 7.84.0以降がある環境で `python scripts/http2-smoke.py` を実行する。CIでは、両ストレージ構成でデモ用イメージを試験し、SIGTERMの後に同じ構成のプロキシを配布用イメージに切り替えて再試験する。配布用イメージの起動確認はホストから行う。

HTTP/1.1での接続、HTTP/2での401と403、保護されたPOSTの本文とQuery、同じTLS接続上での2要求の並行処理、SSE、50 MiBのPUTとGET、Rangeを確認する。SSEは先頭のイベントがストリーム完了前に2秒以内で届き、残りも順番に届くことを確認する。総期限の試験では、応答前の504と送信後のストリーム中断を確認し、同じTLS接続を使う別の要求が完了することも確認する。クラウド入口でのHTTP/2の動作は配置先で確認する。

試験クライアントは通常要求に25秒、50 MiBのPUTとGETに55秒の総期限を設定する。大容量転送では接続を5秒まで待ち、転送速度が5秒間32 KiB/s未満なら中断する。失敗時にはHTTP状態、送受信バイト数、TCP接続・TLS接続・最初の応答バイトまでの時間を表示する。 [curlの転送オプション](https://curl.se/docs/manpage.html#--speed-time)

HTTP/2では、TLSだけ成立してHTTP/2の接続確立が完了しない場合に期限で切断されることを確認する。処理中の要求はアイドル期限より長くても完了し、直後の要求で接続を再利用できる。アイドル期限に達した後の要求は新しい接続で成功する。

受信期限のRustテストでは、仮想時計でヘッダーの受信が途中まで進んでも期限が延びず、受信完了後は次のヘッダーに新しい期限が設定されることを確認する。メモリ内のHTTP/2通信では、通常の要求を再利用接続で処理し、受信が途中で止まった場合はデコーダーが期限で接続を閉じることを確認する。統合テストでは、複数フレームに分かれた正常なヘッダーブロックを受理することも確認する。

Rustテストでは、ローカルのソケットペアと仮想時計でHTTP/2本文の読み取りを検証する。読み取り待ちの中断と空の書き込みで期限が延びず、本文データが届くと期限が更新される。期限切れの408と、同じ接続上の別ストリームの完了も確認する。

### 前段でTLSを終端する構成

先に対象のストレージ構成で `bash scripts/demo.sh azure` または `bash scripts/demo.sh s3` を実行し、試験用IdP・バックエンドのイメージと、S3構成ではMinIOのイメージもビルドする。デモを終了し、ホストの `openssl` と配布用イメージを用意したうえで、たとえば `python scripts/ingress-smoke.py azure --project-name bap-azure --proxy-image bare-app-proxy:ci-runtime` を実行する。手動実行で `run_demo` を有効にすると、AzuriteとMinIOの両構成で実行する。指定したプロジェクトのコンテナ、ネットワーク、ボリュームが残っている場合は開始時に拒否する。

Node.js 22のローカル前段は9443番ポートでTLSを終端し、観測した接続元IPを `X-Forwarded-For` に設定して、同じ試験ネットワークのHTTP/1.1でプロキシへ転送する。外から公開されるポート、HTTP/2での認証・CSRF、Secure Cookieとセッション更新、SSEの先頭イベントと順序、50 MiBのPUTとGET、Rangeを確認する。HTTP/1.1のWebSocket Upgradeでは、セッション更新後の双方向通信と、許可外のOriginへの403も確認する。 [Node.jsのHTTP/2 API](https://nodejs.org/api/http2.html)

前段経由では、通常の50 MiBの往復に加え、毎秒1.5 MiBに制限した50 MiBのHTTP/2アップロードを別ファイルIDで実行する。25秒を超えてから55秒以内に201と完了通知を受け、範囲取得と全体のSHA-256が一致することを確認する。この条件だけを追加するには `http2-smoke.py` に `--paced-upload` を指定する。

長時間接続の試験では、SSEとWebSocketが共有する処理枠を2つに設定する。HTTP/2のSSEとHTTP/1.1のWebSocketで両方を使い、追加のSSEとWebSocket Upgradeには503 `concurrency_limit` と `Retry-After: 1` を確認する。同じセッションの通常APIは別の処理枠で応答し、SSEとWebSocketは接続を維持する。SSEのイベントが順番どおり完了すると、新しいWebSocketが空いた枠を使って通信できることを確認する。

静的配信では、読み取り専用に配置した通常ファイルを配信し、ディレクトリと、ファイル・途中のディレクトリへのシンボリックリンクを404 `asset_not_found` で拒否することを確認する。Rustテストでは、名前付きパイプを開く前に拒否することも確認する。

静的配信の試験では、生成した1 MiBと50 MiBのファイルを読み取り専用で配置し、配信枠を2つに設定する。TCPの受信バッファを8 KiBに設定した2接続で、50 MiBのGETを先頭1 KiBで止める。追加のGETは503 `static_busy` と `Retry-After: 1` を返す。一方を切断するとHEADと新しいGETを受け付け、そのGETの受信も止めると再び上限に達する。小さいファイルの配信後を基準に、同時配信と切断後の再取得を含めたプロキシのピークRSS増加が32 MiB以下であることを確認する。試験用のTLS前段は、小さいファイルの配信後、同時配信を止めている間、再取得後のピークRSSを記録する。両サイズの正常GETでは長さとSHA-256、存在しないファイルでは404も照合する。

ローカルIdP用に、前段とは別の一時証明書を生成する。IdPがHTTPSでDiscoveryを返すことを確認したうえで、証明書を信頼しない配布イメージが起動を拒否することを検証する。試験用プロキシに証明書を読み取り専用でマウントし、`SSL_CERT_FILE` で指定すると、起動、認可コード交換、ログイン後のセッション更新が成功する。PKCE S256とNonceを送ること、別のブラウザセッションでのCallbackと同じCallbackの再送が拒否されることも確認する。

`--check-multiple-idps` は、通常の単一IdP試験の後、別々の発行元を持つローカルIdPを2件登録する。各IdPの固定コールバックでログインでき、同じ利用者名でも発行元が異なれば別のPrincipalになることを確認する。片方のIdPは認可応答に `iss` を付けない。コールバックのパスと認証開始時のIdPが一致しない場合、401を返し、試験用IdPのコード交換件数が増えないことを照合する。

トークン交換の障害試験では、試験用IdPが認可コード交換に一度だけ503、または256 KiB超の応答を返す。コールバックは503 `oidc_transport_failed` を返す。試験用IdPがRS256で署名したIDトークンについて、発行元・対象・nonce・アクセストークンのハッシュの不一致と、期限切れを個別に確認する。各ケースで401 `id_token_invalid` を返す。どの失敗でも応答には公開エラーコードと要求IDのみが含まれ、セッションは発行されない。同じコールバックを再送すると401となり、IdPへの交換要求が増えない。続いてIdPが更新トークンをローテーションしてから応答を7秒遅らせる。プロキシの5秒の期限で401 `reauthentication_required` を返し、旧セッションによる認証と再更新を拒否する。IdPの交換回数を照合し、同じプロキシに新規ログインして再び更新できることを確認する。

`azp` を含むIDトークンは、ログインとセッション更新の両方で設定済みクライアントIDと照合する。一致する場合は同じ利用者として処理を継続する。不一致のログインは401 `id_token_invalid` を返す。不一致の更新は401 `reauthentication_required` を返し、旧セッションでの認証と再更新も拒否する。通常の試験用IdPは `azp` を省略し、その状態でも正常にログイン・更新できることを確認する。

この障害試験では、応答の要求IDごとにアクセスログと認証失敗イベントが1件ずつあり、ステータスとエラーコードが一致することを確認する。更新失敗による失効と、更新後の明示的なログアウトは、要求IDと理由で照合する。試験で使った認証コード、state、Cookie、CSRFトークン、利用者識別子、Authorizationヘッダーの値、APIのクエリと本文がプロキシのログに現れないことも確認する。起動時に署名鍵IDと検証鍵数を照合し、IdPの鍵を最初に取得した場合とキャッシュ期限後に再取得した場合をイベントで区別する。

IdPの取消とトークン交換のリダイレクトは、転送試験の後に確認する。取消は401 `login_cancelled` となり、コード交換は行われない。トークン交換先が307を返した場合は401 `oidc_exchange_failed` となり、試験用の転送先への到達回数が増えないことを確認する。どちらの応答もセッションを発行せず、同じブラウザーで新しいログインを始めると成功する。要求IDでエラーログを照合し、IdPの取消理由と認証コードがログに現れないことを確認する。

署名鍵の切り替え試験では、プロキシが公開鍵を取得した後に、試験用IdPのRS256鍵を別の鍵と `kid` に切り替える。キャッシュの期限前は、新しい鍵で署名したトークンを401 `id_token_invalid` で拒否し、セッション発行とJWKSの再取得が発生しないこと、既存セッションは引き続き使えることを確認する。通常の試験では元の鍵に戻してログインする。`--wait-jwks-expiry` を指定すると新しい鍵を維持し、起動したプロキシの5分のキャッシュ期限まで実時間で待つ。更新要求のDiscoveryを試験用IdPで保留し、その間にRedisに更新ロックがなく、IdPでトークン交換が始まらないことを確認する。Discoveryの503後も同じセッションは使え、IdP復旧後の更新でJWKSの再取得とトークン交換が1回ずつ発生する。新しい鍵でのログインも同じプロキシで成功することを確認する。

ストレージ中継には別の一時証明書を使い、プロキシから中継までをHTTPSにする。ストレージ証明書を未信頼の状態と、証明書を信頼して接続先名だけを変えた状態でPUTを試す。どちらもJSONの502 `upstream_failed` を返し、ファイルは `pending` のまま残る。正しい接続先名と信頼設定に戻して同じIDへPUTし、保存、完了通知、HEADのサイズ、末尾Rangeの内容を確認する。Azurite構成の末尾Rangeでは、長さを取得する事前HEADと本体のGETの両方がHTTPSを通る。

同じ中継はIPv6ループバックでも待ち受け、証明書には `::1` に対応するIPアドレスのSANを含める。配布用プロキシの接続先を `https://[::1]:9003` に切り替え、別IDへのPUT、完了通知、HEADのサイズ、末尾Rangeの内容を確認する。DNS名の `localhost` でも引き続き同じ転送が成功することを確認する。

`--check-ca-rotation` を指定すると、ストレージへの接続で証明書の期限と信頼アンカーの更新も検証する。新しい試験用CAで、接続先名が同じ有効な証明書と期限切れの証明書を発行する。新旧両方を信頼したプロキシが旧証明書を受理すること、期限切れの証明書を502で拒否し未完了のファイルが `pending` に留まること、有効な新証明書への切り替え後に同じIDの明示的な再試行が成功することを確認する。信頼設定から旧証明書を外した後も新しいCAで既存ファイルを取得でき、旧証明書に戻すと接続が拒否される。旧信頼設定に戻すと同じIDで保存でき、Redisとブラウザセッションが切り替え前から継続することを照合する。手動実行の統合試験でも両ストレージ構成で実行する。 [OpenSSLの証明書検証](https://docs.openssl.org/3.0/man1/openssl-verification-options/)

`--check-dns-rotation` を指定すると、試験用プロキシのシステムリゾルバが読むホスト表を使って、接続先の名前解決とアドレス変更を再現する。未登録の名前は認証済みAPIで502 `dns_failed` になるが、readinessは200を返す。次に接続できないアドレスを登録し、502 `upstream_failed` への変化を確認する。到達可能なアドレスに更新しても、58秒時点では以前のアドレスを使用し、60秒のキャッシュ期限後に同じセッションのAPIが復旧する。プロキシの起動時刻と再起動回数を照合する。Rustの停止時計を使う試験では、待機中の要求がすべて504になった場合も同じ名前解決を共有できることと、失敗直後に再試行できることを確認する。

Azurite構成の `DWL-016` では、末尾7バイトを取得する前に、試験用中継がHEAD応答のETagだけを差し替える。古い強いETagでは、プロキシが計算したバイト範囲と `If-Match` を持つGETを1回だけ送り、Azuriteの412を空本文で返す。弱いETagでは502 `storage_metadata_invalid` を返し、GETは送らない。中継の差し替えを解除し、利用者が同じ要求を送ると206となり、範囲・長さ・末尾7バイトが一致する。

待機列の試験では、バックエンドの実行枠2つを埋め、唯一の待機枠をHTTP/1.1の要求で使う。この間の追加要求が503 `queue_full` と `Retry-After: 1` を返した後、待機しているクライアントを接続ごと切断する。実行枠が埋まったまま、続けて送るHTTP/2要求2件のうち1件が待機して成功し、もう1件が `queue_full` で拒否されることを確認する。バックエンドの実行件数を使い、切断・拒否された要求が実行されていないことも確認する。

バックエンドの停止試験では、HTTP/1.1のクライアントがSSEの先頭イベントを受け取ってから、使い捨ての試験用バックエンドだけを強制停止する。クライアントが完了イベントを受け取る前に転送の中断を検知し、停止中の認証済みPOSTにはプロキシがJSONの502 `upstream_failed` を返す。バックエンドを起動し直すと、同じプロキシとセッションでPOSTに渡した本文が一致し、新しいSSEが最後まで届くことを確認する。

保存成功応答の喪失試験では、試験ネットワーク内の中継がエミュレーターまでPUTを送り、成功を受け取ってからプロキシ側の接続を閉じる。クライアントの応答がJSONの502 `upstream_failed` になり、ストレージへのPUTが1回だけだったことを中継の件数で照合する。同じIDへの明示的な再送では条件付きPUTが上書きを拒否し、ファイルの状態は `pending` のまま残る。別IDへの正常なPUTと完了通知で、同じプロキシが処理を継続できることを確認する。

完了通知の試験では、試験用の通知実行枠と待機枠を1つずつ、応答期限を6秒とする。最初の通知に中継が応答せず、その間に続けて2件のPUTを行う。保存応答は3件とも201で、後続の通知のうち1件は待機し、もう1件は満杯で破棄される。期限後に待機中の通知と新規の通知が届き、期限切れと破棄で通知されなかったファイルは `pending` に留まることを確認する。保存応答のリクエストIDで、通知成功・期限切れ・満杯のログを照合する。

ダウンロード中断の試験では、50 MiBの保存済みファイルを取得したとき、中継が応答ヘッダーと本文の冒頭だけを返し、その後の送信を止める。転送枠を1つにしておき、この間のRange GETに503 `storage_busy` と `Retry-After: 1` が返ることを確認する。上流の読取期限で応答が途中で終了し、中継への要求が1回のままであることを照合する。終了後には同じプロキシでHEADとRange GETが通り、ファイルサイズと取得したバイト列が一致することを確認する。上流期限の設定値は3秒で、GETから切断の観測までが2秒以上7秒未満であることを試験で判定する。

クライアント受信停止の試験では、同じ50 MiBファイルに対し、TCPの受信バッファを8 KiBに指定し、先頭1 KiBを読んでから受信を止める。転送枠が保持されている間にストレージ中継の送出量が50 MiB未満であること、プロキシとTLS前段のピークRSS `VmHWM` の増加がそれぞれ32 MiB以下であることを確認する。クライアントを閉じた後にHEADとRange GETが成功し、ファイルサイズと取得したバイト列が一致することも照合する。

アップロードの受信停止試験では、中継が50 MiBのPUT本文の先頭をエミュレーターへ流したところで、後続の読み取りを止める。クライアントはTCPの送信バッファを64 KiBに指定し、本文を64 KiBずつ送る。転送枠が保持されている間は別ファイルのHEADが503を返す。バッファが埋まるまで最大5秒観測し、250 ms間隔で送信済みバイト数を照合する。全量に達する前に送信の進まない区間を検出したら、すぐに中継を再開する。中継が受信を再開すると、同じPUTが201で完了し、中継へのPUT件数は1回のまま。アップロード前から完了までのプロキシとTLS前段のピークRSSの増加が各32 MiB以下で、完了通知と、その後に取得したファイルの長さ・SHA-256が一致することも確認する。

ストレージ側の429の試験では、中継が次のPUTまたはGETに一度だけ、50 MiBのエラー本文と内部ヘッダーを付けて返信する。プロキシは空本文の502と `Cache-Control: private, no-store` を返す。ストレージが指定した `Retry-After` と診断ヘッダーは遮断され、中継への自動再送がなく、プロキシのピークRSS増加が32 MiB以下であることを確認する。続くHEADで転送枠の回復を確かめる。失敗したPUTは未完了のままで、明示的な再試行で保存と完了通知が成功する。GETの再試行で元のファイルを取得できることも照合する。

停止試験では、試験用プロキシの猶予を6秒に設定する。TLS前段を経由するHTTP/1.1のSSEとWebSocketを開き、試験用プロキシにSIGTERMを送る。readinessと新規要求が503になった後、最初のシグナルから約2秒でSIGTERMを再送する。再送後もreadinessと新規要求は503のままで、開始済みのSSEは完了イベントまで届く。WebSocketは再送後も送受信でき、開いたままにしても期限に達すると閉じる。停止の開始と期限到達をログで各1回確認し、期限が最初の停止開始から6秒であることと、試験の上限12秒以内に終了コード0で停止することを確認する。

同じ停止試験では、試験用プロキシを通知応答期限20秒の設定で起動する。保存済みファイルの完了通知を中継で6秒以上保留し、まだ応答待ちであることを確認してからSSEとWebSocketを開く。別のPUTは本文の途中で止め、SIGTERM後に送信を再開する。PUTが201で完了し、アクセスログへ記録された後、中継は先行通知の保留状態と到達件数を記録して同じ操作で503を返す。後続通知の成功時刻が停止期限より前であることをログで照合する。再起動後は、通知に失敗したファイルが `pending` のままで1 MiBの再送による上書きを409または412で拒否し、停止中に保存した別のファイルは `ready` となって同じ内容を取得できることを確認する。これより前に実施する完了通知のタイムアウト試験では、6秒の通知応答期限を使う。試験用の中継では、要求本文の転送を終える前に最終応答を受けたHTTP/1接続を閉じ、後続の要求は別の接続で受け付ける。

ログ出力停止の試験では、配布用プロキシの標準出力を読み取りが停止したFIFOにつなぎ、ログキューを8行に設定する。TLS前段を経由した512件のliveness要求がすべて200になり、標準エラーの `log_buffer_dropped` に破棄件数が出ることを確認する。キュー満杯後もreadinessと認証付きAPIは200を返す。出力の読み取りを再開せずにSIGTERMを送り、12秒以内に終了コード0で停止することを確認する。

### 共有Redisを使うプロキシ2台構成

通常のデモを終了してから `python scripts/replica-smoke.py` を実行する。既定はAzuriteで、`--provider s3` ではMinIOを使う。CIでは各デモの試験用イメージを `--reuse-images` で再利用し、`--proxy-image bare-app-proxy:ci-runtime` で2台とも配布用イメージを指定する。試験専用のComposeプロジェクトがローカルの9000、9443、9444、9445番ポートを使い、終了時に専用コンテナとボリュームを削除する。

`--redis-tls` を付けると、試験用のRedisをTLS専用で起動する。ホストの `openssl` で生成した一時証明書を使い、Redisでパスワード認証が必要なこと、プロキシが未信頼の証明書や接続先名の不一致で起動を拒否することを確認する。正しい証明書を `SSL_CERT_FILE` で試験用プロキシに渡すと、2台の起動、入れ替え、Redis停止後のセッション復旧まで検証できる。手動実行の統合試験でも両ストレージ構成でこのモードを使う。設定CLIは、通常起動と同じRedisクライアントを通信せずに生成する。`redis` と `rediss` の正常なURLを受理し、フラグメント、ホスト名の欠落、数値でないDB番号、不正なRESP指定とパスワードのエンコードを拒否する。診断には資格情報を含めない。

2台をまたぐSession・CSRF・ファイルの利用、共有の頻度上限・日次枠、インスタンスごとの同時実行枠、Refreshの競合とLogout、Redis停止中の503と復旧後のSession継続を確認する。日次枠の切替は試験専用Redisのカウンターを前日分に設定して確認する。新しい枠での競合と、次のUTC日付境界までのRetry-Afterを試験する。試験結果は標準出力に表示する。

Redis停止中は、両プロキシがログアウトとセッション更新に503を返し、セッションCookieを変更しないことを確認する。更新要求がIdPに到達せず、停止前に割り当てたファイルIDのPUTも両側で503になる。Redisの復旧後、同じセッションでそのIDにPUTし、一方のプロキシで保存した内容をもう一方から取得する。最後にログアウトを再試行し、204でCookieが消去され、以前のCookieでは両側で401となることを確認する。

プロキシの入れ替えでは、ダウンロードの日次枠を使い切った後、2台を1台ずつ停止して新しいコンテナに置き換える。稼働中のもう1台とRedisが同じコンテナであることを照合する。入れ替え中の稼働側と入れ替え後の新しい側で、既存セッションを受理し、日次枠の超過には429を維持することを確認する。新しい側では、既存セッションのCSRFトークンを受理し、失効済みセッションを401で拒否する。

強制停止の試験では、ローカルの試験用プロキシにPUTの本文を一部送ってから、そのコンテナだけをSIGKILLで停止する。転送の最終応答とreadinessが得られなくなることを確認する。残ったプロキシは既存セッションと使い切った日次枠を引き継ぎ、中断したファイルは `pending` のまま残る。同じファイルIDに明示的に再試行して保存し、新しいプロキシコンテナから既存セッションで内容を取得する。両プロキシで扱ったバイト列が一致し、残ったコンテナとRedisが入れ替わっていないことも照合する。

ローカルのTLS前段は両プロキシのreadinessを定期的に確認し、準備ができている側へ転送する。クライアントからは同じ9445番のURLを使い、強制停止前は主系、停止後は待機側、交換後は主系が応答することを試験用ヘッダーで照合する。停止中のPUTの再試行と、交換後のGETも同じ前段URLを通す。Redis停止で両側のreadinessが503になった場合は、前段自身が503を返すことを確認する。

セッション署名鍵の切り替えでは、まず全レプリカに新鍵を検証用として配り、旧鍵での発行を続ける。その後、新鍵での発行へ1台ずつ切り替え、旧鍵を検証用に残す。試験では1台だけ発行鍵を切り替えた時点でセッションを更新し、新旧のCookieが両側で使えることを確認する。最後に旧検証鍵を外し、有効期限内の旧Cookieには401、新Cookieには200が返ることを確認する。実運用で旧鍵を計画的に外すのは、最後に発行された旧JWTの有効期限が過ぎてからとする。

配布前に、検証鍵を揃えた段階のレプリカ設定を `bare-app-proxy --config primary.toml --check-session-peer peer.toml` で照合できる。3台以上では各構成に対して `--check-session-peer` を繰り返す。各設定に通常の起動前検査を行い、セッションJWTの発行元、対象、検証鍵のIDと値の組み合わせ、共有Redisの `key_prefix`、CSRF鍵、更新トークンの暗号鍵を照合する。 設定CLIは、現行鍵と `previous_signing_keys` の各検証鍵をCSRF鍵・更新トークン暗号鍵と照合し、同じ値を別用途に使う設定を拒否する。すべての共有設定が一致していれば、移行中に発行鍵が異なる組み合わせも通過する。実行先ごとに同名の環境変数が別の値を持つ場合は、比較用の設定コピーでそれぞれ異なる環境変数名を参照し、対応する値を比較プロセスに渡す。検査はオフラインで行い、鍵の値は診断に出力しない。

古いセッションデータを含むRedisからの復旧を想定し、同じ試験用Redisを使いながら両プロキシを停止し、未使用の `key_prefix` に揃えて再起動する。切り替え中の前段は503を返す。切り替え後は、以前のCookieによるセッション確認・更新を401で拒否し、同じ利用者が再ログインすると切り替え前に保存したファイルを同じ内容で取得できることを確認する。新しい接頭辞には流量制限と日次枠のキーも新規に作られるので、公開環境では再開前にその扱いを決める。

実際のUTC日付切り替えを検証するには、イメージを用意し、UTC午前0時の約2〜3分前に `python scripts/replica-smoke.py --provider azure --reuse-images --proxy-image bare-app-proxy:release-candidate --redis-tls --utc-rollover` を実行する。準備後の試験は、Redis `TIME` が境界の12〜180秒前かを確認してから進む。直前は両プロキシで枠の超過と `Retry-After` を照合し、直後は同じセッションで両方のHEADが成功して枠が変わらないことを確認する。続く同時GET 3件では成功2件・429 1件となり、Redisの新しい日付のカウンターが2になる。両プロキシとRedisの起動時刻を照合する。手動実行の統合試験では、前日と今日のデータを用意する時刻非依存の試験を実行する。

### 同時転送時のメモリと実行枠

起動直後のローカルComposeプロキシに対して、例えば `python scripts/streaming-smoke.py azure --project-name bap-azure` を実行する。CIでは両ストレージ構成の配布用イメージを起動し、ほかの転送試験の前に実行する。

HTTP/1.1で1 MiBと50 MiBのファイルを2本ずつ転送する。2本とも本文の転送が始まってから処理を進める。テストクライアントは64 KiB単位で送受信し、各接続の流量を約8 MiB/sに抑える。各ファイルの完了通知、長さ、SHA-256を確認する。LinuxプロキシのピークRSS `VmHWM` を採取し、小容量試験の終了時から大容量試験のアップロード後とダウンロード後までの増加量をそれぞれ32 MiB以下とする。この閾値はローカルでファイル全体の保持を検出するために使う。 [Linuxのプロセスメモリ統計](https://docs.kernel.org/filesystems/proc.html)

CIの配布用イメージには `mem_limit: 96m` と `memswap_limit: 96m` を指定し、`--memory-limit-mib 96` を追加して実行する。ローカルで同じモードを使う場合は、試験用プロキシにComposeの上書き設定で同じ制限を指定する。試験はLinuxのcgroup v2から実際の上限とスワップ無効を確認してから、50 MiBのPUT 2本とGET 2本を同時に開始する。4本の転送内容、PUTの完了通知、ピークRSSに加え、cgroupのピークが上限を下回り、`max`・`oom`・`oom_kill` がすべて0で、同じプロキシプロセスが完走したことを確認する。メモリ上限の数値はこの試験構成に適用する。 [Linuxのcgroup v2メモリ統計](https://www.kernel.org/doc/html/latest/admin-guide/cgroup-v2.html#memory)

CPU制限のローカル試験では、同じ上書き設定に `cpus: 0.10` を加え、`--cpu-limit-millicores 100 --memory-limit-mib 96 --storage-outage` を指定する。`cpu.max` を照合してから試験を開始し、`cpu.stat` で `nr_throttled` と `throttled_usec` が増えたことを確認する。4本が転送を開始した時点と処理完了後のreadinessが200で、同じプロキシが動き続けることも確認する。 [Linuxのcgroup v2 CPU統計](https://docs.kernel.org/admin-guide/cgroup-v2.html#cpu)

メモリ測定後、デモ設定の全ストレージ枠を本文の送信途中のPUTで保持する。追加のPUTが2秒以内に503 `storage_busy` と `Retry-After: 1` を返すことを確認する。1本を切断し、ほかのPUTを維持したまま `Retry-After` の指定を待って、拒否されたPUTを1回再送する。切断から2秒以内に再送が成功し、切断したファイルは未完了、残りのPUTは成功することを確認する。再送したファイルの完了通知と内容も確認する。 [HTTPの再試行間隔](https://www.rfc-editor.org/rfc/rfc9110.html#section-10.2.3)

### ストレージ停止からの回復

試験専用のCompose構成で、同じコマンドに `--storage-outage` を指定すると、対象のAzuriteまたはMinIOを一時停止して起動し直す。CIでは両構成で実行する。

ストレージが停止している間に、有効な認可を持つPUTを実行枠の数だけ送る。各要求が502 `upstream_failed` を返し、日次枠を1回だけ消費し、ファイルが未完了のままであることを確認する。ストレージ起動後は以前のファイルをHEADで確認し、未完了のファイルを再送する。完了通知と全バイトの一致を確認し、プロキシの起動時刻が変わっていないことも照合する。

### 繰り返し処理後のリソース

ローカルComposeプロキシを起動して `python scripts/soak-smoke.py azure --project-name bap-azure` を実行する。CIではAzuriteとMinIOの両構成で、TLS直結の配布用イメージに対して実行する。2クライアントで認証付きAPI、静的HEAD、ストレージのHEADとRange GETを繰り返す。各区間に未認証のAPI、存在しない静的ファイル、部分送信後に切断するPUTも含める。切断したファイルは `pending` のままであり、後続の要求が成功することを確認する。

ウォームアップ1区間と評価4区間で、合計500サイクル実行する。各区間の接続終了後に1秒待ち、プロキシの現在RSS、ファイル記述子とOSスレッドの数、計測接続を除くRedisのクライアント接続数を記録する。ウォームアップ後を基準に、各区間後の増加がそれぞれ8 MiB、4個、2スレッド、1接続以下で、プロキシが再起動していないことを確認する。非同期タスク数とクラウド環境での長時間運転は別途確認する。

## 実機・負荷の受入条件

1 MiB / 50 MiBと遅いUpload/DownloadでRSSを測定し、Bodyサイズに比例する全体Bufferがないことを確認する。単一要求だけでなく同時数上限でも測る。Proxy・クラウドIngress・Provider SDKではなくREST転送経路の各Bufferを切り分ける。

同時数C、待機Qに対し、Backend実測active<=C、待機者<=Q、上限超過の速やかな503、切断した待機要求がBackendに流れないことを確認する。状態変更APIのTimeout後に自動再送されないことを確認する。

クラウド試験は専用Private Container/Bucketと明示承認された費用枠で行う。このZIPの手順はクラウド契約や有料リソースを勝手に作成しない。

## ソースZIPの作成と検査

GitとPythonがあるチェックアウトで、配布するコミットを指定して実行する。実行結果にはコミットIDとZIP全体のSHA-256が表示される。手動ワークフローは `--output` なしで検査し、リリースタグのワークフローはZIPを成果物として保存する。

```sh
python scripts/source-archive.py HEAD --output /tmp/bare-app-proxy.zip
```

ZIPは指定したコミットに含まれるファイルから作る。必要なビルドファイル、ロックファイル、本体と同梱依存のライセンス原文を確認する。作業用の `.local`、環境ファイル、ビルド出力、鍵ファイル名や秘密鍵ヘッダーがコミットに含まれる場合は、ZIPの出力前に検査が失敗する。

`.aws` と `.azure` はGitの通常の追加対象とDockerのビルド対象から除外する。明示的にGitへ登録された場合も、ソースZIPの検査が失敗する。秘密鍵ヘッダーの検査にはPGPの秘密鍵ブロックも含む。

展開した `bare-app-proxy` ディレクトリで `shasum -a 256 -c MANIFEST.sha256` を実行すると、同梱ファイルを1件ずつ照合できる。配布候補ごとに実際のアーカイブ内容からマニフェストを生成する。

## 配布用イメージのレイヤー検査

ローカルでビルドした単一プラットフォームの配布用イメージを指定する。CIでも配布用イメージのビルド直後に同じ検査を実行し、結果を標準出力に記録する。

```sh
docker build --target proxy --tag bare-app-proxy:release-candidate .
python scripts/image-acceptance.py bare-app-proxy:release-candidate
```

イメージのメタデータと、マニフェストが参照する全ファイルシステムレイヤーを調べる。既知のデプロイ用資格情報の名前に対して、環境変数、同名のイメージラベル、ビルド履歴の代入に値が記録されていれば拒否する。レイヤーでは秘密鍵ヘッダー、`.local`、dotenv、クラウドCLIの資格情報ディレクトリ、ローカルTLS、`/app` 配下の開発・ビルド出力を検査する。後続レイヤーで削除されたファイルも、元のレイヤーに残っていれば検出する。資格情報の検出時は、メタデータの種類と対象名だけを出力する。イメージの保存に使う一時ファイルは終了時に削除する。

## 配布候補のSBOM

候補コミットのクリーンなチェックアウトで、配布するプラットフォームごとに実行する。`linux/arm64` 版の例を示す。デモ用フロントエンドのSBOMを生成する場合は Node 22.16.0 の npm を使う。

```sh
revision=$(git rev-parse HEAD)
docker buildx build --platform linux/arm64 --target proxy --load \
  --label "org.opencontainers.image.revision=$revision" --tag bare-app-proxy:release-arm64 .
python scripts/release-sbom.py --revision "$revision" image bare-app-proxy:release-arm64 > bare-app-proxy-arm64.cdx.json
python scripts/release-sbom.py --revision "$revision" frontend > bare-app-proxy-demo-npm.cdx.json
```

配布用イメージのCycloneDX JSONには、ビルド時のRustライセンス索引に載るクレートと、インストール済みのdebパッケージを収録する。コミット、DockerイメージID、プラットフォーム、`Cargo.lock` とライセンス索引のSHA-256を記録する。コミットラベルや同梱ロックファイルが異なる場合、生成は失敗する。デモ用JSONは指定コミットのManifestとnpmロックファイルから取得する開発・オプション依存を含む一覧で、同じコミットとロックファイルのSHA-256を記録する。CIの `--check` は件数を標準出力に記録する。脆弱性監査とライセンス判断は [依存関係と配布イメージの監査](test-plan/dependency-review.md) を参照する。 [CycloneDXの仕様](https://github.com/CycloneDX/specification) · [npm sbom](https://docs.npmjs.com/cli/v10/commands/npm-sbom)

## 実行アーカイブの包装

両プラットフォームのOCI、対応するSBOM、ソースZIP、`release.json`、内部6点の `SHA256SUMS` を専用のディレクトリへ揃える。以下はステージングディレクトリの外に新規アーカイブを作る例。

```sh
python scripts/release-archive.py /tmp/bap-staging \
  --version 0.1.3 --revision "$(git rev-parse HEAD)" \
  --output /tmp/bare-app-proxy-0.1.3-release.tar.gz
```

内包ファイルはバイト単位で照合し、すべて同じ内容で収録する。tarの所有者と時刻は固定値とし、包装元の拡張属性は収録しない。新規出力のSHA-256を取得してから、既存の共通リリースCLIで候補を照合する。
