# 配置ガイド（参照構成・未実環境検証）

Azure App Service と AWS ECS / Fargate での参照構成と配置条件を示す。使用するクラウド構成の受入項目は [最終テストのチェックリスト](../TODO_LIVE_TEST.md) を参照する。

## 共通

`docker build --target proxy`で配布用Imageを作る。Health probeはクラウド入口やコンテナ基盤からHTTPで行う。Compose内でprobeに使う`curl`は`demo`に含める。Applicationは別Image。RedisとPrivate Storageを用意し、ProxyにだけOIDC・Session・Storage資格情報を注入する。ApplicationにはBackend/Hook用サービス資格情報だけを渡す。

配布用ImageはUbuntu 26.04 LTSを使い、プロキシは `libssl3t64` に動的リンクする。イメージのビルド中にベース由来のOSパッケージも更新する。最新のセキュリティ更新を取り込む配布ビルドでは `docker build --pull --no-cache --target proxy` を使う。CIは実行ファイルのリンク先とインストールされた `libssl3t64` の版を記録する。

```text
HTTPS Ingress / Load Balancer
  → Proxy :8080（private HTTP / trusted_edge）
    → Application :8000（private）
    → Redis（private、認証＋必要なTLS）
    → Azure BlobまたはS3（HTTPS、Private Container/Bucket）
```

外部公開はIngressとProxyのみ。Application、Redis、Hookへ直通できないネットワークを用意する。公開Originは固定設定で、外部のHost/X-Forwarded-*を信用してCookieやCSRFの期待Originを変えない。

コンテナはUID10001。Read-only Rootを基本とし、必要な一時領域だけtmpfsを用いる。静的Rootと設定を読取専用で配置する。開発用IdP/Storage/障害切替画面は本番に含めない。

配布用Imageでは `MALLOC_ARENA_MAX=2` を既定とする。96 MiB・スワップなしで同時転送を扱うLinuxの配置では、プロキシが属する専用ネットワーク名前空間を作成するコンテナに以下のTCP自動調整上限を指定する。Composeで名前空間を共有する場合は `network_mode: service:network` の使用先である `network` サービスに適用する。単独のDockerコンテナでは `--sysctl` で同じ値を指定できる。

```yaml
sysctls:
  net.ipv4.tcp_rmem: "4096 131072 4194304"
  net.ipv4.tcp_wmem: "4096 16384 4194304"
```

ホストのグローバル設定は変更しない。使う配置先でこの設定が許容されることを確認してから、実際のcgroup上限、TCP設定、同時転送、帯域と往復遅延、障害復旧を計測する。

`/health/live`は外部依存に触れない。`/health/ready`はDrain状態とRedisの直近の確認結果を返す。RedisへのPINGは各プロキシが約1秒間隔で行い、外部リクエストで増えない。readiness は前段のヘルスプローブ専用経路に制限する。Healthに詳細URLやSecretを返さない。SIGTERM後はreadinessと新規要求に503を返し、待機列を取り消す。処理中の要求には `shutdown_grace_seconds` まで完了を待つ。コンテナの停止猶予は、この値にランタイムの終了時間を加えた時間より長く設定する。

## Azure App Service

原設計の参照案は、Proxyを公開Main Container、Applicationを同じ信頼単位のSidecarに置き、localhost:8000へ接続する構成。実際に選ぶApp Serviceのコンテナ方式、Main/SidecarのPort・環境変数共有・起動順・Health・停止猶予は現行の公式資料と実環境で確認する。

Backendを別App/サービスにする場合はprivate接続とサービス認証を設定する。shared Secretを付けたHTTPを信頼できないネットワークに流さない。

Cloud IngressがBodyをBufferする可能性をProxyコードだけで排除しない。既知長Upload、SSE、WebSocket、長いDownload、Client取消を前段込みで試験する。

## AWS ECS / Fargate

参照案はALB → Task内Proxy:8080 → 同一TaskのApplication:8000。ALBのTargetにApplication Portを登録しない。別Serviceに接続する場合はSecurity Groupとサービス認証を適用する。

ALB Idle Timeout、Deregistration、Task stopTimeout、Proxy側read/total timeoutを揃える。初版のS3認証は起動時の環境資格情報であり、ECS Task Role自動取得を実装済みとは扱わない。

## Redis

単一Redis endpoint。SessionとRate Limitに同じRedisを使うが、名前空間を分ける。AOF等の耐久性、Redis認証、暗号化・バックアップを設定する。Redis再起動・復元時に古いRefresh Tokenへ巻き戻った場合は再ログインへ倒す。Redis障害は保護要求に503を返す。

自動Fail Openはない。失効やRate Countが消えた状態を「新規Session／0件」として許可しない。Redis ClusterはCASスクリプトの複数Keyを含むため初版対象外。

## Replica

JWT鍵、CSRF鍵、Refresh暗号鍵、Redis prefix、Namespace、IDアルゴリズムをReplica間で一致させる。CounterとSessionは共有されるが、Concurrency/Queueは各Instance内である。

N台のProxyが各C枠なら共有Backendへの最大同時流入はN×Cになり得る。1対1同居か、最大Replica数に応じた予算分割を採用する。厳密な分散Semaphoreを実装していない。

## 公開前チェック

配布候補のビルドと依存監査、実IdP・ストレージ・クラウド入口を使う受入を確認する。費用が発生する試験は承認と予算上限を得てから実施する。アカウントとクラウドリソースは配置先で用意する。 [要件と受入状況](REQUIREMENTS-MATRIX.md#公開判定)
