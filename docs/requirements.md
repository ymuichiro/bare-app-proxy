# Pingora Minimal Application Proxy
# 統合要件定義・基本設計書

**版：1.0（詳細設計引継ぎ版）**  
**作成日：2026-11-05**  
**対象：Rust / Pingoraを利用する、用途を限定した最小Proxy Server**  
**状態：議論結果を統合した設計入力。実装済み・性能検証済みを意味しない。**

> **開発する製品はProxy Serverである。転送先の業務アプリケーション、AI実行基盤、汎用認証サービス、永続ジョブキューは製品に含めない。**
>
> AIを利用して開発する個別アプリケーションの共通の入口として、必要な機能を備える小規模なプロキシを設計する。ソースの公開を想定する。

---

## 本書の読み方

本書は統合要件と基本設計を示す。実装の詳細は [詳細設計と実装境界](IMPLEMENTATION.md)、外部仕様は [Application接続契約](INTEGRATION.md) と [設定仕様](CONFIGURATION.md) を参照する。

| 表記 | 意味 |
|---|---|
| **確定要件** | 変更には設計判断の記録が必要な要件。 |
| **設計基準** | セキュリティ・HTTP等の一般的な仕様に従う実装要件。独自方式を発明しない。 |
| **推奨初期値／基本案** | 詳細設計を進めるための初期案。規格上の唯一の正解、実測済みの値、過去の明示的承認とは区別する。 |
| **詳細設計事項 `DD-xx`** | 担当エンジニアが当該章で具体化し、設計書・試験仕様へ反映する事項。 |
| **対象外** | 初期製品に実装しない。拡張可能性を理由に先回りして追加しない。 |

数値や設定キーの例は、特記がない限り提案する独自仕様であり、Pingoraの組み込み設定ではない。外部仕様の根拠は末尾の一次資料にまとめ、本文から参照する。参照確認日も2026-11-05とする。

## 目次

1. [目的・スコープ・責務](#s01)
2. [構成・デプロイ単位・信頼境界](#s02)
3. [機能要件とルーティング](#s03)
4. [共通リクエスト処理](#s04)
5. [OIDCログイン](#s05)
6. [Identityの正規化と複数ログイン方法](#s06)
7. [Session JWT・Refresh・ログアウト](#s07)
8. [CSRF・認証補助API](#s08)
9. [BackendへのIdentity伝搬・内部通信](#s09)
10. [Storageの論理ID・物理キー](#s10)
11. [Storage Authorization Hook](#s11)
12. [Storage Upload・Download・Provider](#s12)
13. [Completion Hook・未完了処理](#s13)
14. [レート制限・同時実行制限・有界キュー](#s14)
15. [HTTP互換性・タイムアウト・エラー](#s15)
16. [静的配信・Frontendサンプル](#s16)
17. [設定・Secret・初期値](#s17)
18. [アクセスログ・可観測性・ヘルスチェック](#s18)
19. [セキュリティ設計基準](#s19)
20. [コンテナ・Azure / AWSへの配置](#s20)
21. [内部モジュール・依存・OSS公開](#s21)
22. [試験・受入条件](#s22)
23. [詳細設計への引継ぎと実装順序](#s23)
24. [統合決定記録・対象外事項](#s24)
25. [接続例・設定例](#s25)
26. [一次資料](#s26)

---

<a id="s01"></a>
## 1. 目的・スコープ・責務

### 1.1 背景と目標

個別アプリケーションごとに、ログイン、Cookie、CSRF、ファイル転送、入口の流量制御、アクセスログを繰り返し実装する負担を減らす。Rust + Pingoraで共通Proxyを作り、Azure App ServiceやAWSのコンテナ実行基盤に配置する。

認証や転送制御を共通化する一方、業務データ、Application User、ファイル所有権、ファイル検証、業務処理完了の判断はApplication側に残す。Backendの言語・フレームワークは問わない。

**「小さい」とは、依存数だけでなく、責務・状態・外部契約・運用上の判断が少ないことである。** 暗号・OIDC・HTTPを自作して依存を減らすことは目的としない。

### 1.2 製品に含むもの

| 分類 | 製品に含む責務 |
|---|---|
| HTTP入口 | Listener、固定設定によるルーティング、Reverse Proxy、必要な静的配信 |
| 認証 | OIDCログイン、独自Session JWT、Refresh、Cookie、CSRF、`/auth/me` |
| 認可境界 | 認証済みIdentityの伝搬、Storageの事前認可Hook。業務判定そのものはしない |
| Storage | Azure Blob / S3認証、Object Key生成、Upload / Download、上書き防止 |
| 制限 | Uploadサイズ、Storage日次回数、Backend向けリクエスト頻度・同時実行数 |
| 短時間待機 | 選択したBackend要求を、件数・待機時間を限定して送出前に待機させる |
| 通知 | Storage保存成功をApplicationへ通知するCompletion Hook |
| 運用 | 構造化アクセスログ、Request ID、ヘルスチェック、設定検証、停止処理 |
| 配布 | Rust実行物、コンテナ、設定例、接続契約、試験、利用説明 |

### 1.3 製品に含めないもの

業務API・CRUD、業務ユーザーDB、AI推論・Agent・Tool Callの解釈、業務ジョブの実行、永続キュー、ファイル管理UI、課金、共有ACL、汎用プラグイン実行基盤、IdPそのものは実装しない。

React + ViteとFastAPIは**接続方法を示すサンプルと試験用の対象**に限る。Proxyの実行にNode.js、Python、FastAPIを必須としない。実際のApplicationの開発は本件の納品スコープ外である。

### 1.4 責務分担

| 項目 | Proxy | Application | 基盤・運用者 |
|---|---|---|---|
| ログイン・Session・CSRF | 実装 | 原則実装不要 | IdP登録、Secret配置 |
| 業務User・複数IdPアカウントの紐づけ | 自動統合しない | 管理 | — |
| 通常APIの業務認可 | Identityを渡す | 判定 | Backendへの直通を遮断 |
| File ID・所有者・状態 | DBを持たない | 発行・管理 | — |
| Storage操作の可否 | Hook結果を強制 | Hookで判定 | Hook経路を保護 |
| Storage認証・転送 | 実装 | 実装不要 | Account / Bucket等を準備 |
| 保存成功後の処理・復旧 | 結果通知まで | 検証・再処理・復旧判断 | 必要な業務Worker等を運用 |
| 入口の制限・短時間待機 | 実装 | 容量目安を提示 | Replica数と上限を調整 |
| 業務処理の取消・冪等性 | 自動保証しない | 実装 | — |

**詳細設計事項 DD-01：** 初期リリースの機能一覧、無効化可能な機能、サンプルの最小範囲を確定する。追加機能の判断基準は「このユースケースの共通入口に必要か」であり、将来の汎用性だけを根拠にしない。

<a id="s02"></a>
## 2. 構成・デプロイ単位・信頼境界

### 2.1 論理構成

```mermaid
flowchart TB
    Browser["Browser / Client"]
    Edge["Cloud HTTPS Frontend / Load Balancer"]
    subgraph Product["今回の開発対象：Proxy / 単一Rustプロセス"]
        Entry["HTTP / Route / JWT / CSRF"]
        Auth["OIDC / Session / auth endpoints"]
        Static["Static Files"]
        Admission["Rate Limit / Concurrency / Bounded Queue"]
        ApiProxy["Backend Reverse Proxy / Identity Headers"]
        Storage["Authorization Hook / Object Key / Storage Transfer"]
        Ops["Access Log / Health / Shutdown"]
    end
    App["対象外：Application Backend\n業務API・ファイルDB・認可Hook・完了Hook"]
    IdP["External OIDC Provider"]
    Redis[("外部Redis\nSession / Limit")]
    Objects[("Azure Blob または Amazon S3")]
    Browser --> Edge --> Entry
    Entry --> Auth
    Auth <--> IdP
    Auth <--> Redis
    Entry --> Static
    Entry --> Admission --> ApiProxy --> App
    Admission <--> Redis
    Entry --> Storage
    Storage -->|"認可照会 / 保存成功通知"| App
    Storage <-->|"認証付きStreaming"| Objects
    Storage <--> Redis
    Entry -.-> Ops
```

本書の図は論理構成であり、Redis等をProxyの同一プロセスに組み込む意味ではない。業務DBはApplication側にのみ属する。

### 2.2 初期の配置単位

基本は、**1つのApplicationの入口に1つのProxy設定**を配置する。Namespace、接続先、IdP設定はデプロイ時に固定する。複数ルートは扱うが、不特定の外部Applicationを動的登録するマルチテナントGatewayは作らない。

ProxyとApplicationは同一信頼単位内の別コンテナ、または保護されたネットワーク上の別サービスとする。アプリケーションを差し替えてもProxy本体のコード変更を必要としない。

### 2.3 信頼境界

| 境界 | 信頼の扱い |
|---|---|
| Browser → Proxy | 全Header・Cookie・Path・Bodyを未検証入力とする |
| IdP → Proxy | 設定済みProviderに対するOIDC検証を完了したClaimだけを採用 |
| Proxy → Application | 通信元を保証し、Proxy生成のIdentityを信頼する |
| Application Hook → Proxy | 設定済みサービスの固定契約だけを受け入れる |
| Proxy → Storage | 固定されたAccount / Bucket / NamespaceとProxyの資格情報を使用 |
| Proxy → Redis | 認証・通信保護・権限を設定し、内部状態を保管 |

Identity Headerはそれ自体が署名付き認証情報ではない。内部ネットワークに存在するだけで任意の通信元を信用してはならない。

**詳細設計事項 DD-02：** 同居／別サービスの採用、TLS終端位置、信頼する前段Proxy、Replica単位のBackend対応関係、内部通信の認証方式を配置図で確定する。

<a id="s03"></a>
## 3. 機能要件とルーティング

### 3.1 要件識別子

| ID | 要件 |
|---|---|
| FR-01 | 設定したBackendへのHTTP Reverse Proxy |
| FR-02 | OIDC Authorization Code + PKCEによる認証 |
| FR-03 | HttpOnly Session JWT・Refresh・ログアウト |
| FR-04 | `/auth/me`とSession連動HMAC CSRF |
| FR-05 | JWT非転送・検証済みIdentity Header伝搬 |
| FR-06 | 静的HTML / JS / CSS配信 |
| FR-07 | Azure Blob / S3への認可付きファイル転送 |
| FR-08 | Application発行File IDからのハッシュObject Key生成 |
| FR-09 | 固定Header・BodyなしのStorage Authorization Hook |
| FR-10 | 保存成功時のCompletion Hook |
| FR-11 | Upload単体サイズ・Storage日次回数制限 |
| FR-12 | Backend向けRate Limit・同時実行制限 |
| FR-13 | 一部ルートの短時間・有界待機キュー |
| FR-14 | アクセスログ・Health・設定検証・コンテナ運用 |

### 3.2 外向けエンドポイント

| パス・メソッド | 処理主体 | 主な保護 |
|---|---|---|
| `GET /auth/login` | Proxy | ログイン試行制限、固定Provider・安全な戻り先 |
| `GET /auth/callback` または `GET /auth/callback/<provider-id>` | Proxy | state、PKCE、nonce、Code交換、IdP検証 |
| `GET /auth/me` | Proxy | Session検証、`no-store` |
| `POST /auth/refresh` | Proxy | 更新用Session検証・CSRF。詳細は第7章 |
| `POST /auth/logout` | Proxy | Session・CSRF。失効・Cookie削除 |
| `/api/**` | Backendへ中継 | ルートポリシー、Identity、流入制御 |
| `PUT /storage/files/{fileId}` | Proxy → Storage | Session・CSRF・Hook・サイズ・回数 |
| `GET /storage/files/{fileId}` | Proxy → Storage | Session・Hook・回数 |
| `HEAD /storage/files/{fileId}` | Proxy → Storage | GETと同じ認可。回数の扱いは第14章 |
| `/static/**` | Proxy | 静的配信ルール。公開可否は設定 |
| `/app/**`, `/admin/**` | 静的ShellまたはBackendのHTML | 設定済みのSPAをGETで開いたとき、未認証なら外部IdPへ自動で移動 |
| `/health/live`, `/health/ready` | Proxy | 基盤向け最小応答、情報露出制限 |

認証が必要なAPIへの未認証要求は401を返す。設定済みのSPAを未認証で開くと、ログイン後に最初のパスとクエリへ戻る。未知のStorage操作、DELETE、LIST、COPY等は許可しない。

### 3.3 内部Hookの露出防止

`/internal/storage/authorize`、`/internal/storage/completed`は例示であり、Applicationの実パスは設定可能とする。ただし、広い`/api/**`転送やRewriteによってこれらが外部から到達可能にならないことを確認する。必要なら内部Listenerを分離する。

Storage機能を有効にした構成では認可Hookを必須とする。Hook未設定を「認可省略」として扱わず、起動時エラーにする。機能全体の無効化は可能とする。

**詳細設計事項 DD-03：** Path一致方式・優先順位・Rewrite規則、公開ルート、予約パス、HTTPメソッド、HEAD対応、SPA Fallbackの対象を一覧化する。任意式や汎用Scriptによるルーティングは不要。

<a id="s04"></a>
## 4. 共通リクエスト処理

### 4.1 処理順序の基本

```text
受信 / Header・Pathの基本検証 / Request ID
  → ルート確定 / 外部由来の予約Header除去
  → 入口の粗い保護（接続数・Headerサイズ等）
  → 必要なSession / JWT / CSRF検証
  → ルート固有の事前検証
  → StorageならAuthorization Hook
  → Rate Limit判定
  → 同時実行枠の取得、対象ルートのみ有界待機
  → 待機後の期限・取消確認
  → Identity Header生成 / Storage署名
  → ストリーミング転送
  → 終了判定 / 枠の解放 / 結果ログ
  → Storage保存成功ならCompletion Hook
```

安価な不正形式・過大Content-Lengthの拒否は、不要なHook照会より前に実行してよい。**認可前にStorageへデータを送信しないこと、待機中にBody全体を読み込まないこと、同じ要求を二重に課金・計数しないこと**を不変条件とする。

### 4.2 Request Context

Contextは当該要求の範囲に限定し、Request ID、Route ID、検証済みPrincipal、必要時のsid、操作、fileId、転送バイト数、時刻、認可結果、取得した制限枠等を保持する。JWT全文、ファイル本体、機密Headerをログ用Contextに複製しない。

Pingoraの`ProxyHttp`は要求・上流要求・Body・応答・Logging等の拡張点を提供する。認証や制限をどの拡張点に置くかは実装するが、独自HTTPサーバーを作り直さない。[S01][S02][S26]

**詳細設計事項 DD-04：** フィルター配置、早期拒否時のBody処理、キャンセル、RAII等によるPermit解放、Hookの再帰呼び出し防止をシーケンスと異常系表で具体化する。

<a id="s05"></a>
## 5. OIDCログイン

### 5.1 確定要件

Rustの`openidconnect`クレートを利用し、**Authorization Code Flow + PKCE（S256）**を採用する。ProxyはConfidential Clientとなり、初期はClient SecretでToken Endpointに認証する。OIDC Discovery、Code交換、ID Token検証を同一Rustプロセス内で行う。

Pingora自体のHTTP機能とOIDCライブラリの役割を区別する。OIDC、JWT発行、Session管理がPingoraに自動的に備わるとは扱わない。[S01][S03]

Implicit、Hybrid、Resource Owner Password Credentialsは本用途では採用しない。Client Credentialsによるユーザーログインや汎用Token Exchangeも対象外。

### 5.2 ログインシーケンス

```mermaid
sequenceDiagram
    participant B as Browser
    participant P as Proxy
    participant T as Transaction / Session Store
    participant I as OIDC Provider
    B->>P: 未認証でSPAをGET、またはGET /auth/login
    P->>P: state / nonce / PKCE verifier生成
    P->>T: 短寿命の試行情報とBrowser結合情報
    P-->>B: 302 Authorization Endpoint
    B->>I: ログイン・同意
    I-->>B: 302 callback?code=...&state=...
    B->>P: GET /auth/callback
    P->>T: 試行取得・Browser結合・state確認・消費
    P->>I: Code + verifier + Client認証
    I-->>P: ID Token / Access Token / 必要時Refresh Token
    P->>P: ID Token・nonce検証 / Principalとsid確定
    P->>T: Session / Refresh Tokenを保管
    P-->>B: Set-Cookie + 安全な戻り先へのRedirect
```

PKCE verifierの正当性はToken Endpointがchallengeと照合する。Proxyはverifierを正しい試行から取得し、交換に送信する。Callbackで受け取った任意値をverifierとして信用しない。

### 5.3 ランダム値と一時状態

| 値 | 生成タイミング | 保存・検証 |
|---|---|---|
| `state` | 認証開始ごと | Browserの試行に結合しCallbackと照合 |
| `nonce` | 認証開始ごと | 検証済みID Tokenのnonceと照合 |
| PKCE `code_verifier` | 認証開始ごと | サーバー側で保護しCode交換に使用 |
| `code_challenge` | verifierから導出 | S256を使用。独立した乱数ではない |
| Gateway `sid` | ログインSession生成時 | 外部IdPのsidと分離 |

一般のAPI要求、`/auth/me`、Refresh Grantごとにはstate・nonce・PKCEを生成しない。議論時の目安はstate / nonceが各128 bit以上、verifierが256 bit相当。実際には採用版ライブラリの安全な乱数APIとPKCE制約を確認し、生成長をテストする。固定値・時刻・User IDからの代用は禁止。

一時状態はRedis等の短寿命ストアを第一候補とし、保護Cookie案は必要時の代替とする。**stateをキーにストア検索するだけでは不十分で、ログインを開始したBrowserとの結合が必要。** 同時タブ、期限切れ、再送、Provider取り違え、消費後の交換失敗を扱う。

### 5.4 検証・リダイレクト

署名、許可アルゴリズム、`iss`、`aud`、`exp`、必要な`azp`、nonce等をOIDC仕様に沿って検証する。検証完了前のClaimをIdentityに採用しない。外部Providerは設定からのみ選択し、Token内のURLから任意Discoveryや鍵取得を行わない。[S03][S04][S05]

`redirect_uri`は登録済み固定値。1件のIdPを設定する場合は公開Originの `/auth/callback`、2件以上の場合はIdPごとに固有の `/auth/callback/<provider-id>` を使う。コード交換前にパスと認証開始時のProviderを照合し、認可応答に `iss` がある場合は発行元も照合する。ログイン後の戻り先は同一Origin内の許可された相対Path等に限定する。Code交換用HTTP ClientはRedirectを自動追跡しない。CallbackのqueryやCodeをアクセスログへ残さない。 [OAuth 2.0 Security BCP](https://www.rfc-editor.org/rfc/rfc9700.html#section-4.4.2.2)

### 5.5 詳細設計事項 DD-05

Client認証方式の具体値、Provider数、Scope、Refresh Tokenの発行条件、JWKS更新、時刻ずれ許容、一時ストアのTTL・Browser結合Cookie・一回使用、Callback障害応答を確定する。初期は少数の静的Provider設定に限定し、Provider自動登録は実装しない。

`offline_access`の要求だけで全Providerから必ずRefresh Tokenが得られるとは扱わない。Refresh Tokenが得られない場合の再認証導線を定義する。

<a id="s06"></a>
## 6. Identityの正規化と複数ログイン方法

### 6.1 3種類のIDを分離する

| ID | 管理主体 | 用途 |
|---|---|---|
| Principal ID | Proxyが決定的に生成 | 検証された認証主体の共通表現 |
| Application User ID | Application | 業務ユーザー、複数ログイン方法の紐づけ |
| Session ID `sid` | Proxyがランダム生成 | そのログインSession、CSRF、Refresh管理 |

Principal IDとsidを混同しない。同じ認証主体でもログインSessionが異なればsidは異なる。

### 6.2 Principal ID生成

基本式は次とする。

```text
principalId = SHA256(encode(verified_issuer, verified_subject))
```

`encode`は長さ付きUTF-8エンコード等、入力の境界が曖昧にならない方式とする。同じ入力に常に同じ結果を生成するため、Proxyにユーザー対応表は不要である。

OIDCの標準識別は検証済み`iss + sub`を基準とする。メールアドレス・表示名は主キーにも自動統合の根拠にもしない。`sub`はProvider・Client等のスコープに依存し得るため、全Provider横断の同一人物IDではない。[S04]

Issuerの大文字小文字・末尾スラッシュ等を独自判断で削って同一視しない。Providerに固有の互換処理が必要なら、ライブラリと仕様に基づき限定する。

### 6.3 複数SNSログイン

GoogleとMicrosoftで同一人物がログインしても、Proxyは別Principalとして扱う。Applicationが複数のPrincipalを1つのApplication Userへ安全に紐づける。

```text
Principal-Google   ─┐
                   ├─ Application User U1 ─ File所有者
Principal-Microsoft┘
```

Storage KeyにはどちらのUser IDも含めないため、この紐づけを変更しても保存場所は変わらない。認可HookはPrincipalをApplication Userへ解決し、所有者と比較する。

### 6.4 Rate Limitとの関係と初期の境界

**推奨初期契約は、`X-Authenticated-User`をPrincipal IDとする。** これはApplicationのUser IDを自動的に表すHeaderではない。

このままProxyでUser単位のカウンターを持つ場合、複数Providerのログインは別枠になる。課金・契約上の「1人」を保証するものではない。Application User単位の厳密な上限が必要ならApplication側で実施するか、Identity解決の契約を別途設計する。

過去に提示したIdentity Hookは**検討案であり、初期必須機能として確定していない**。この設計書を理由に自動追加しない。

### 6.5 詳細設計事項 DD-06

Principalエンコード・表現・バージョン、Provider設定変更時の移行、Rate Limitの単位を設計決定記録にする。最小構成ではPrincipal基準であることを文書化して進め、Application User解決Hookが本当に必要な場合だけスコープ変更として扱う。アカウント連携UI・本人確認はApplicationの責務。

<a id="s07"></a>
## 7. Session JWT・Refresh・ログアウト

### 7.1 確定要件

OIDC認証の結果からProxy専用Session JWTを発行する。IdPのID Tokenをそのままアプリケーション用Sessionとして流用しない。BrowserへIdPのAccess Token・Refresh Tokenを公開しない。この境界はBrowser向けOAuthのBFF型の考え方を参考にするが、業務BFF機能まで製品に含める意味ではない。[S14]

```text
Session JWT Claims:
  iss = Proxyの固定Issuer
  aud = Proxy Session専用Audience
  sub = Principal ID
  sid = ログインSession固有ID
  iat = 発行時刻
  exp = 有効期限
```

JWTは署名・Issuer・Audience・期限・許可アルゴリズムを検証する。`nbf`等を利用する場合も明示的に検証する。`kid`は既知鍵の選択にのみ使い、外部URLや任意ファイルの読み込みには使用しない。Tokenの用途を区別し、ID Tokenや別用途JWTをSessionとして受理しない。[S06]

### 7.2 Cookie

```http
Set-Cookie: __Host-session=<session-jwt>; Path=/; Secure; HttpOnly; SameSite=Lax
```

Domain属性は指定しない。Cookieサイズ内に収まる最小Claimだけを持たせる。Session JWT全文・sid・IdP Tokenを`/auth/me`で返さない。`Set-Cookie`はキャッシュさせない。

開発時も原則HTTPSを使用し、本番設定を安全でないCookieへ自動的に降格しない。クラウドでTLS終端する場合もBrowser側がHTTPSであることを信頼済み設定から判定する。

### 7.3 Session Store

Refresh Tokenを採用するため、Proxy全体を完全ステートレスとは呼ばない。**CSRF Token一覧が不要なことと、Session / Refresh状態を保持しないことは別である。**

推奨基本案は、既に流量制御に利用するRedisをSession Storeにも使用すること。保存対象はsid、Principal、Provider識別、生成時刻、絶対期限、必要な最終活動時刻、失効状態、暗号化Refresh Token、更新Version等とする。業務ユーザーDBにはしない。

Refresh Tokenは認証付き暗号化等で保護し、暗号鍵はストアのデータとは別に管理する。Redisの永続化・バックアップ・復旧時のデータ損失幅を確認する。Redisは設定だけで無損失の永続DBになるものではない。古いRefresh Tokenへ復元した場合などは、安全に再認証へ倒す。[S07][S16]

### 7.4 推奨初期値

| 項目 | 初期案 | 注記 |
|---|---|---|
| Session JWT寿命 | 15分 | 規格必須値ではない |
| Session絶対期限 | 7日 | IdP側の有効性を超えて延長しない |
| アイドル期限 | 30分 | 活動とみなす要求を定義する |
| Refresh | JWT期限前 | 並行更新はsid単位で単一化 |
| ログアウト | Session失効＋Cookie削除 | IdP全体のSSOログアウトとは別 |
| OIDC試行TTL | 5分 | IdPでの操作時間を考慮して設定可能 |

これらは前回提示した推奨値を詳細設計用の初期案として引き継ぐもので、標準がこの数値を要求しているわけではない。時間制限はサーバー側で強制する。[S07]

### 7.5 Refresh処理

`grant_type=refresh_token`を用い、IdPの仕様に従って更新する。同じSessionでは原則sidを維持する。新しいRefresh Tokenが返された場合は安全に差し替え、返されない場合はIdP仕様に従い現在値を保持する。追加ID Tokenが返された場合の検証、返されない場合のIdentity維持も区別する。

複数タブ・複数Proxyから同時に更新しないよう、sid単位の排他・Version比較を設計する。通信Timeoutで交換結果が不明なときに、旧Refresh Tokenを無条件再送し続けない。更新直後のクラッシュ等で整合性が確定できなければ、再ログインを許容する。[S03][S05]

JWTが期限切れのとき、**そのTokenを通常APIの認証に再利用してはならない**。更新に使うSession証明をどう提供するかは詳細設計で明示する。期限前更新＋期限切れ時OIDC再認証を最小案とし、期限切れ後も無操作更新を許す場合は、限定された更新資格・期限・CSRF・Store検証を別に設計する。

### 7.6 失効保証

Cookie削除だけではコピー済みJWTは失効しない。署名だけを検証するモードでは、JWT期限まで残存利用を許すことになる。

**即時ログアウトを採用する基本案では、保護要求ごとにStoreのsid有効性を確認する。** キャッシュするなら、そのTTLが失効遅延の上限になることを明示する。Store障害時は保護対象をFail Closedとし、SessionやCounterを新規扱いして通さない。

SSE・WebSocket等の既存接続を即時切断する保証は、要求時の失効確認とは別である。初期実装で保証する範囲を定義し、未実装の強制切断を約束しない。

### 7.7 詳細設計事項 DD-07

JWTライブラリ・署名方式・鍵Version、Storeのデータ構造・TTL、暗号化鍵、Refresh排他、失効の保証範囲、期限切れ時導線、IdP失効APIの利用可否、Redis障害応答、アイドル更新頻度を具体化する。無制限のJWT自己延長は認めない。

<a id="s08"></a>
## 8. CSRF・認証補助API

### 8.1 確定要件：Session連動HMAC

Sessionのsidに結合したHMAC CSRF TokenをProxyが発行し、Browserのメモリで保持する。サーバーにToken一覧を蓄積しない。

```text
mac = HMAC-SHA256(
  csrf_secret,
  encode(version, sid, random_nonce, expires)
)
token = encode_for_transport(version, random_nonce, expires, mac)
```

sidは検証済みSessionから取得し、CSRF Token内へ平文で持たせる必要はない。構造・署名・期限・現在Sessionとの一致を確認し、比較は暗号ライブラリの定数時間検証を使う。

単純な「CookieとHeaderが一致」だけの方式は採用しない。署名だけが正しくても、別SessionのTokenは拒否する。会話で採用した有効期限は製品上の選択であり、CSRF保護の中心はSession結合と攻撃元からの読み取り防止である。独立した短期TTLが必須という標準ではない。[S08]

### 8.2 `/auth/me`

有効Sessionを確認した後、許可した最小ClaimとCSRF Tokenを返す。ApplicationのユーザーDBや契約情報を照会しない。

```json
{
  "authenticated": true,
  "principalId": "p_example",
  "displayName": "Example",
  "csrfToken": "<opaque-csrf-token>",
  "sessionExpiresAt": "<RFC3339 timestamp>"
}
```

上記はレスポンス案。表示名等は検証済みClaimがある場合だけ返す。未認証は401を基本とする。全応答に`Cache-Control: no-store`を付ける。JWT全文やRefresh Tokenを返さない。

SPAは`X-CSRF-Token`を同一Originの状態変更要求にだけ付ける。localStorageへの保存は不要。リロード後は再取得する。

### 8.3 適用範囲

POST / PUT / PATCH / DELETE等のCookie認証を使う状態変更要求を対象とする。ログアウト・Refreshにも適用する。GET / HEADで状態変更を実装しない。

`/auth/login`と`/auth/callback`は、通常のCSRF TokenがまだないためOIDC試行のstate・nonce・PKCE・Browser結合で保護する。IdPから来る正当なCallbackを一律のcross-site拒否で壊さない。

Origin / Fetch Metadata / SameSite / 必要最小限CORSを併用する。Originの期待値は固定公開Originから導き、Clientが送ったHostやForwardedだけを根拠にしない。XSSをCSRFだけで防げるとは扱わない。

### 8.4 詳細設計事項 DD-08

Token表現、長さ上限、期限と再取得、鍵ローテーション、Refreshとの結合、Origin不在時方針、非Browser Client、WebSocket接続開始の保護を確定する。追加Cookieを採用する場合も、Session JWTのHttpOnly要件は維持する。

<a id="s09"></a>
## 9. BackendへのIdentity伝搬・内部通信

### 9.1 確定要件

通常の`/api/**`、動的HTMLの転送、Storage Authorization Hookで、共通の検証済みIdentity形式を使う。**Gateway専用JWTではなく、Proxyが生成するHeaderを渡す。**

| Header | 内容 | 初期方針 |
|---|---|---|
| `X-Authenticated-User` | Principal ID | 認証済み要求で必須 |
| `X-Request-Id` | Proxyが管理する要求追跡ID | 付与 |
| `X-Authenticated-Issuer` | 認証元 | 必要性がある場合だけ |
| `X-Authenticated-Session` | sid | 原則転送しない |
| Role等 | 業務権限 | 標準伝搬しない。Applicationで管理 |

```http
GET /api/projects HTTP/1.1
X-Authenticated-User: p_example
X-Request-Id: r_example
```

### 9.2 Header / Cookie処理

Client由来のIdentity Header、Storage操作Headerは削除し、検証結果から再生成する。大文字小文字違い・重複Headerも同じ予約名として扱う。未認証公開ルートでは、偽Identityを転送しない。

`__Host-session`およびGateway管理Cookie、Gateway用CSRF Headerは原則Backendへ渡さない。外部IdP Tokenも渡さない。その他のCookieやAuthorizationが必要な特別なルートは、転送許可を明示する。すべてのCookieを無条件削除する、または無条件転送する実装にはしない。

BackendがGateway予約Cookieを設定しようとする`Set-Cookie`の扱いも定義する。内部Hook認証用Secretは通常API要求やBrowserへ流さない。

### 9.3 内部通信

同一の信頼済みTask / Pod相当内でのLoopback通信を最小構成の候補とする。別サービスの場合はネットワーク制限とTLS、必要なサービス認証を使う。初期のサービス認証は限定された共有資格情報またはmTLS等から一方式を選び、独自署名プロトコルを増やさない。

Hook先URLは起動時の管理者設定のみから決定する。外部要求のHeader、Query、File IDから接続先Host・Portを構成しない。Redirectは追わず、固定契約以外の応答を拒否する。

**詳細設計事項 DD-09：** Headerの予約一覧・削除規則、サービス認証、TLS検証、接続プール・Timeout、Hook呼出し元とNamespaceの対応を確定する。Application担当者向けに各言語でのHeader取得例を示す。

<a id="s10"></a>
## 10. Storageの論理ID・物理キー

### 10.1 確定要件

Azure Blob StorageとAmazon S3をサポートする。初期の操作はUpload / Downloadと関連HEADに限定し、Private Container / Private Bucketを使う。

File IDはApplicationがUpload前に発行し、所有者・状態とともに自身のDBへ登録する。Proxyは業務DBを持たず、File IDを発行しない。

```text
Application: fileId / owner / state / metadata
Proxy:       objectKey = SHA256(encode(namespace, fileId))
Storage:     objectKey → bytes
```

### 10.2 Object Key生成

Namespaceはデプロイ設定で固定し、File IDとともに曖昧さのない長さ付き等の形式でエンコードしてSHA-256を計算する。**初期の保存キーは小文字16進64文字のフラットな文字列**を基本案とし、User ID・元ファイル名・Client指定Pathは使わない。

```text
Container / Bucket
  ├── 0123...（64 hex）
  ├── abcd...（64 hex）
  └── 89ef...（64 hex）
```

Object Keyはファイル内容のハッシュではない。内容の一致・安全性検証、重複排除、所有権を意味しない。ハッシュを知っていても認可Hookなしでは操作できない。

Applicationは物理キーを記録しなくてよい。NamespaceとFile IDからProxyが毎回再計算する。Namespace・エンコード・ハッシュ表現の変更は移行対象であり、黙って変更しない。

### 10.3 File ID・URLの入力制限

File IDはNamespace内で全所有者を通して一意とし、再利用しない。元ファイル名は表示用メタデータに限定する。

形式の初期候補は`[A-Za-z0-9_-]{1,128}`等の安全な単一セグメント。正確な文字集合は詳細設計で決める。長さ、UTF-8、URLデコード回数、Encoded Slash、`.` / `..`等の扱いを固定する。認可に送るIDとハッシュ入力に使うIDは完全に同一にする。

ハッシュ化はStorage側のPath生成を単純化するが、受信URLの曖昧な正規化・Header Injection等の対策を省略する理由にはならない。

### 10.4 所有者と上書き

本人のファイルだけDownloadできることをApplicationの認可Hookで判定する。他ユーザーへの共有・公開は初期対象外。User Prefixによる認可には戻さない。

Uploadごとに新しいFile IDを登録し、同名ファイルでも別Objectとする。Providerへの書き込みに`If-None-Match: *`を必ず付け、既存Objectの上書きを防ぐ。[S10][S11]

File IDの再利用禁止はApplicationの管理規則でもある。StorageからObjectを削除した場合やS3のDelete Markerがある場合まで、条件付きPUT単独で「過去に一度使ったID」を禁止できるわけではない。[S11]

### 10.5 詳細設計事項 DD-10

入力制約・Namespace識別・Version・エンコードを固定し、言語非依存のTest Vectorを作る。Principal ID生成とObject Key生成には用途を混同しない別の関数・Version定義を用いる。Provider・Bucket変更時の移行方法は運用手順にする。

<a id="s11"></a>
## 11. Storage Authorization Hook

### 11.1 確定した契約

Applicationの設定済み内部APIへ**POST、固定Header、Bodyなし**で認可を問い合わせる。ClientがFile IDを持っていることや、以前Initが成功したことだけでは転送を許可しない。

```http
POST /internal/storage/authorize HTTP/1.1
X-Authenticated-User: p_example
X-Storage-File-Id: file_example
X-Storage-Operation: upload
X-Request-Id: r_example
Content-Length: 0
```

JSON Body、File Body、JWTを送らない。Queryへの自由なMapping、任意Script、Operationごとの可変HTTPメソッドは実装しない。Hook URL・Timeout・サービス資格情報はTOML／環境変数で指定する。

`X-Storage-Operation`は`upload`または`download`。HEADはdownload認可に含めることを基本案とする。既知の追加Headerが必要な場合は固定契約としてVersion管理する。

### 11.2 応答

| Hook応答 | Proxyの動作 |
|---|---|
| 204 / 200 | 許可。Bodyは解釈しない |
| 403 | 拒否 |
| 404 | 対象なしとして拒否 |
| 401 | 内部サービス認証エラー。利用者のログイン失敗にすり替えない |
| その他の2xx、3xx、不正応答 | 初期は許可しない。契約エラーとして扱う |
| 5xx、Timeout、接続失敗 | Fail Closed。Storageへ転送しない |

クライアントへのエラーは第15章で正規化する。HookからCookie・任意Header・Storage実パスを受け取り、そのままClientやProviderに転送する拡張はしない。認可結果は初期ではキャッシュしない。

### 11.3 Application側の契約

ApplicationはPrincipalを自身のUserに解決し、File IDの存在、所有者、操作、状態を判定する。認可Hookは原則読み取り専用とし、呼出しだけでファイルをreadyへ変更しない。

Uploadの二重要求が同時に許可されることを想定し、上書き競合はStorageの条件付き書き込みで防ぐ。より厳密な業務操作の一回性はApplication側の責務とする。

### 11.4 詳細設計事項 DD-11

Timeout、接続・同時実行上限、Header長、応答サイズ上限、サービス認証、未知Statusの分類を決める。Hook呼出しを通常APIの待機列へ再投入せず、内部制御用の有限な別枠を用意してデッドロックを防止する。

<a id="s12"></a>
## 12. Storage Upload・Download・Provider

### 12.1 Uploadフロー

```mermaid
sequenceDiagram
    participant C as Client
    participant P as Proxy
    participant A as Application（対象外）
    participant S as Azure Blob / S3
    C->>P: POST /api/files/init
    P->>A: Identity付き通常Proxy
    A->>A: fileId発行・owner・pending登録
    A-->>C: fileId / upload URL（Proxy経由）
    C->>P: PUT /storage/files/{fileId} + CSRF + Raw Body
    P->>P: Session / Path / サイズ申告の検証
    P->>A: Authorization Hook（Bodyなし）
    A-->>P: 204 Allow
    P->>P: 日次回数 / 同時転送枠 / Object Key
    P->>S: 条件付き・認証付きStreaming PUT
    S-->>P: 保存成功
    P-->>C: 保存結果
    P->>A: Completion Hook（詳細は第13章）
    A->>A: 保存結果記録・必要な後続処理
```

Initの実装はApplication側であり、Proxyに`/api/files/init`専用の業務処理を持たせない。

### 12.2 Upload本体

単一Raw BinaryのPUTを初期方式とし、multipart/form-data解析、分割・再開可能Uploadは含めない。Content-Lengthを必須とする基本案を採用し、未指定は411、上限超過は413で拒否する。

Content-Lengthの事前確認に加え、Body Chunkの実受信バイト数を安全な整数で累積し、上限と整合性を確認する。全BodyのBuffer化、全文ハッシュのための再読み込み、無制限のディスクSpoolは行わない。

既知長のBlob / FileをBrowserから送るサンプルを用意する。BrowserでContent-Lengthを自由に設定できることを前提にせず、採用するHTTP Client・HTTP/2・クラウド前段を通して長さが届くことを検証する。

### 12.3 有界メモリと成功の定義

各転送は有界BufferとBackpressureを使用する。Proxy自身のコードだけでなく、SDK、HTTP Client、TLS、HTTP/2 Flow Control、クラウド入口のBuffer挙動を確認する。

```text
概念的なメモリ予算
  基本常駐量
  + 同時転送数 ×（転送Buffer + Protocol/TLS等の上限）
  + 待機件数 ×（Header / Context / Connectionの上限）
  + 有界のログ・Hook実行枠
```

「ファイルサイズに対して有界」と「同時要求数に対して無制限」は両立し得るため、転送同時数も制限する。

保存成功はStorageがコミット成功を返したことによる。ClientがBodyを送信し終えただけでは成功としない。切断後は可能な限り上流を中止するが、**送出済み要求が既にコミットされた可能性を否定しない**。成功を観測した場合と、結果不明の場合を区別する。

### 12.4 Azure Blob

初期は環境変数のAccount名・Account KeyによるShared Key認証とする。Put Blob / Get Blob / Get Blob Propertiesを利用し、Block Blobを対象とする。`x-ms-blob-type`、API Version、署名対象Headerを設定する。

Put BlobではContent-Lengthが必要であり、成功Statusは201。条件付き書き込みを適用する。[S09][S10][S12]

Managed Identity / User Delegation SASは将来の置き換え候補に留める。Shared Keyを採用することは、Microsoftの推奨するManaged Identityより優れた認証と主張するものではない。最小初期実装としての選択であり、Account Keyの広い権限とローテーションを運用上管理する。[S12]

### 12.5 Amazon S3

初期はSigV4、PutObject / GetObject / HeadObjectを利用する。環境変数のAccess Key / Secret Key、必要なSession Tokenを扱う。Bucket・Region・Endpointは固定設定とし、クライアント指定URLは使用しない。

**全ファイルの事前ハッシュ計算を、唯一のSigV4方式とは考えない。** AWSは`UNSIGNED-PAYLOAD`によるHeader署名方式も定義している。HTTPS、対象Bucketポリシー、採用SDKの制約を確認し、この方式で有界Streamingできるかを最初の検証候補にする。必要な場合のみSigV4 Streaming署名等を評価する。TLSがあってもPayload署名そのものを行ったことにはならない。[S13]

S3 PutObject成功は200で、同一Keyが既存なら条件付き書き込みは412となる。競合で409が返る場合もある。ProviderのStatusを無条件に同一扱いせず、Proxy契約へ変換する。[S11]

SDKのChecksumやRetry実装がBuffer化を要求していないか調べる。ETagを一般にファイル内容のSHA-256として扱わない。S3互換製品全般への対応は初期保証に含めない。

### 12.6 Download

Session検証、Authorization Hook、日次回数制限、転送枠を通してからObject Keyを再計算して取得する。単体容量制限は不要。Application DBに対する状態更新は必須ではない。

GET / HEAD、単一Byte Rangeを基本の検証対象とし、必要なContent-Length、ETag、Last-Modified、Content-Range等を安全に中継する。複数Rangeは実装範囲を明示し、未対応時に意味の異なる応答を返さない。[S17]

**信頼していないUpload内容を同一Originで実行可能にしない。** 初期Downloadはattachmentと`X-Content-Type-Options: nosniff`を安全な既定値とする。HTML / SVG等の任意inline表示は初期標準にしない。表示用ファイル名を使う場合はContent-Disposition向けに検証・エンコードする。ファイル内容の検査はApplication側に残す。

認証付きStorage応答は`Cache-Control: private, no-store`を安全な初期値とし、共有Cacheから認可を迂回して配信しない。Providerの任意Metadata・Location・内部URLを無条件転送せず、外向けHeaderを許可リストで定義する。StorageへのRedirectをClientへ返す方式にはしない。

### 12.7 詳細設計事項 DD-12

SDKかREST Clientかは依存と実測で選択する。Azure / S3の署名、TLS、再送可否、0 byte、途中切断、Content-Length不一致、サイズ超過、409 / 412、HEAD / Range、Provider Errorの秘匿を検証する。**HTTP層の1回のPUTを、GatewayがBodyを保持せず安全に自動Retryできると仮定しない。**

上限超過・切断時の413返却可否は、応答が送信済みか等で変わる。HTTP応答を変更できない場合はStream中断とログで示す。

<a id="s13"></a>
## 13. Completion Hook・未完了処理

### 13.1 確定要件と保証範囲

Proxyは**Storageへの保存成功を観測した後**に、ApplicationのCompletion Hookを呼び出す。Applicationのファイル検証や業務処理完了をProxyが判定することはない。

配送保証は最小構成ではBest Effortである。永続Outbox、永続Webhookキュー、無期限Retry、定期照合、Applicationの再処理判断は製品に含めない。

重複通知は起こり得るため、Applicationは冪等に処理する。Best Effortである以上「必ず1回以上届く」「Exactly Once」とは記載しない。

### 13.2 接続契約案

URL・Timeout・内部認証は設定可能とする。Authorization HookのBodyなし契約とは独立させる。完了結果は**小さな固定JSON**を基本案とし、詳細設計で確定する。

```http
POST /internal/storage/completed HTTP/1.1
Content-Type: application/json
X-Request-Id: r_example
```

```json
{
  "version": 1,
  "type": "storage.upload.completed",
  "eventId": "e_example",
  "fileId": "file_example",
  "sizeBytes": 1048576,
  "observedAt": "<RFC3339 timestamp>",
  "requestId": "r_example"
}
```

これは提出時点の契約案であり、過去に固定Header方式まで合意されたAuthorization Hookと区別する。Object Key・Provider資格情報・Session JWTは含めない。発生時刻はProxyが成功を観測した時刻であり、Provider内部の厳密なCommit時刻を保証しない。

受信側はDBへの記録等を確定してから204 / 200を返す。ファイル検証等の長い業務処理が完了するまでHook接続を保持する必要はない。必要な業務QueueはApplication側に置く。

### 13.3 Clientへの応答と通知失敗

**基本案：保存が成功したらClientへ保存成功を返し、通知失敗をStorage保存失敗に読み替えない。** 応答順序・同期性は詳細設計で確定する。

通知のために無制限の非同期Taskを生成しない。短いTimeoutと有界実行枠を使い、必要な短期Retryを設ける場合も回数・時間を固定する。Gateway再起動をまたいだ配送保証はしない。枠不足や配送失敗はログ・メトリクスに残す。

| 事象 | Proxyの責務 | Applicationの責務 |
|---|---|---|
| 保存成功・通知成功 | 成功を通知・記録 | 保存状態を更新 |
| Application更新中で通知不可 | 失敗を記録。永続再送はしない | 未完了の再処理・照合を判断 |
| 保存後にGateway停止 | 通知欠落を許容する契約 | pending等から復旧判断 |
| Hook処理成功後に応答欠落 | 重複の可能性を許容 | 冪等処理 |
| 保存結果が不明 | 勝手に成功通知しない | 必要時に存在・状態を確認 |
| Clientが成功応答を受け取れない | 既存Objectを上書きしない | 同File IDの状態を確認してRetryを判断 |

ApplicationのpendingだけではStorage保存の成功・失敗は判定できない。再処理を選ぶ場合の事実確認手段は必要である。Proxy経由の内部HEAD / Metadata APIは**任意の追加候補**として残すが、初期必須にはしない。

Providerイベントを将来利用する場合、ハッシュObject Keyから元File IDを逆算できない。対応表やMetadata等の別設計が必要になる。現段階ではProviderイベント基盤を追加しない。

### 13.4 詳細設計事項 DD-13

固定スキーマ・イベント識別子・Status、応答順、配送Timeout、短期Retryの有無、有界実行枠、停止時Drain、内部HEADを初期に含めるかを記録する。Applicationの状態例`pending → uploaded → ready / rejected`は参考であり、Proxyの必須状態モデルにはしない。

<a id="s14"></a>
## 14. レート制限・同時実行制限・有界キュー

### 14.1 追加要件の位置づけ

Storage日次制限に加え、**Backendへ過剰な要求が流れ込むことを防ぐ一般的な入口制御**を製品スコープに含める。

次の3つは別機能である。回数制限だけでは長時間要求の同時占有を抑えられず、同時実行数だけでは短時間の大量要求を抑えられない。

| 制御 | 主な単位 | 目的 | 超過時の基本動作 |
|---|---|---|---|
| Rate Limit | Principal / Route / 時間 | 短時間の要求集中・利用上限を抑制 | 429で拒否 |
| Concurrency Limit | Backend Pool / Instance | 同時にBackendへ送る要求数を制限 | Queue対象なら短時間待機、その他は503 |
| Bounded Queue | Backend Pool / Instance | 短いBurstを吸収 | 件数満杯・期限切れなら503 |

これはAgentのジョブスケジューラではなく、HTTP要求の**送出前制御**である。

### 14.2 Storage日次回数の基本案

| 項目 | 引継ぐ推奨仕様 |
|---|---|
| 方式 | RedisのFixed Window、原子的な判定・加算・TTL |
| 日付基準 | UTC 00:00 |
| キー | Namespace + Principal + upload/download + 日付 |
| カウント | 認可・形式・サイズ事前検証後、転送を受け付ける時点で1回 |
| 転送途中の失敗 | 返却しない |
| Client再試行 | 新しい要求としてカウント |
| 上限で拒否された要求 | 転送受付回数には加算しない |
| HEAD | 日次Downloadには加算しない。認証・認可・粗い頻度制限は必要 |
| Range GET | Rangeごとに1回 |
| 制限超過 | 429 + 次回受付可能時刻に応じたRetry-After |
| Redis障害 | 対象の制限付き操作を503で拒否。無制限に切り替えない |

認可前・サイズ不正・Queue満杯等で転送を受け付けない要求は、Storage転送日次枠からは引かないことを基本案とする。入口のDoS対策カウンターはこれとは別である。

Redisの`INCR`とTTL設定を別々に行うと障害間隙が生じるため、判定・加算・初回有効期限設定をLua等で原子的にする。日付境界のBurstはFixed Windowの性質として残り、瞬間負荷は短時間Rate Limitと同時数で抑える。[S15]

総保存容量・累積転送量は計測しない。Principal単位がApplication User単位と同じではないことは第6章のとおり。

### 14.3 Backend向け頻度制限

保護するRoute GroupとBackend Poolを設定で指定する。Principal単位の短時間Rate Limitと、必要なPool全体のRate Limitを設定可能とする。

実装方式の基本案はToken Bucket等の既存パターン。採用アルゴリズムは一方式に絞り、全方式を実装する必要はない。固定Windowを選ぶ場合は境界Burstを明示する。Redisを共有判定に使う場合も有限TimeoutとFail Closedを標準案とする。

Clientが指定したUser Header、自由なPath、任意のBucket名をそのままLimiterキーにしない。設定済みRoute IDと認証済みPrincipal等から生成し、キー数とTTLを管理する。未認証のログイン等には別の小さな制限を設け、信頼できないX-Forwarded-ForをIP識別に使わない。

**Rate Limitを超えた要求を長くQueueに保存して時間経過後に実行する機構は作らない。** 頻度上限は拒否、同時実行枠の短い不足だけ待機、という責務分離を基本とする。429の意味とRetry-AfterはHTTP仕様に従う。[S18]

### 14.4 同時実行枠

Backend Poolごとに有限のPermitを設け、上流への接続・送信前に取得する。応答Header受信だけで解放せず、原則としてBody転送終了・切断・エラーまで保持する。

SSE / WebSocket / 大容量Storageは長時間枠を占有する。通常APIとPoolを分け、通常APIが長時間接続で飢餓状態にならないよう設定する。Storageも独立した同時転送上限を持つ。

内部の認可Hook・Completion Hook・認証処理は、利用者APIの同じ待機列へ再投入しない。ただし内部処理にも有限の接続数・同時実行数・Timeoutを設け、制限を完全に免除しない。

### 14.5 待機キューの確定スコープ

| 項目 | 方針 |
|---|---|
| 用途 | 同時実行枠が空くまで、接続中のHTTP要求を短時間待たせる |
| 有効化 | 明示したRoute Groupのみ。その他は即時処理または過負荷拒否 |
| 件数 | 上限必須。無制限のawait TaskをQueue扱いにしない |
| 待機時間 | 上限必須。クラウド入口のTimeoutより短く設定 |
| Body | 全体を先読み・保管しない。HTTP/TLS層のBufferにも上限 |
| 順序 | 単純FIFOを基本案。業務優先度・ジョブ依存関係は扱わない |
| Client切断 | Queueから除外し、Backendへ送らない |
| 期限切れ | Backendへ送らず503。認証期限切れなら401 |
| Proxy再起動 | 待機中要求は失われ得る。永続化・再実行しない |
| HTTP応答 | 接続を保持する。202 AcceptedやジョブIDを返す非同期ジョブ化はしない |
| 送信後Timeout | 業務実行取消を保証しない。自動再実行しない |

待機中もSocket、Header、TLS状態等の資源は必要である。「Bodyを読まない」だけでメモリがゼロになるとは扱わない。HTTP/2受信Window等も含め、待機者数とメモリを同時に制約する。

初期案では大容量Upload・WebSocket・長時間StreamのQueueは無効とし、同時枠がなければ拒否する。必要になった場合だけ短いQueueを許可する。

### 14.6 待機終了時の確認

待機を抜けた時点でClient接続、Session期限、要求Deadlineを再確認する。JWT期限切れの要求を、入列時に有効だったという理由だけで送らない。Storageを待機対象にするなら認可判断の鮮度も再評価する。

Rate Limitと同時枠・日次枠の取得順序を固定し、二重計上・Permit漏れ・後続要求の追い越しによる無制限飢餓が起きないことを試験する。

### 14.7 Replicaを増やした場合

**初期の待機キューと同時実行枠はProxy Instance内に限定する基本案とする。** Redisに永続Queueや分散ジョブ実行を追加しない。

ProxyがN台あり、各台の上限がCなら、共有Backendへの同時流入は最大おおむねN×Cとなり得る。これは全体Cの保証ではない。初期は次のいずれかを配置設計で満たす。

| 配置 | 上限の考え方 |
|---|---|
| ProxyとBackendが1対1で同居 | 各Backend Instanceを対応するProxyの上限で保護 |
| 複数Proxy → 共有Backend | 最大Replica数から各台の予算を割り当て、全体予算を超えないよう設定 |

動的なReplica数でも厳密な全体同時数が必須になった場合のみ、分散PermitのLease・失効・障害設計を追加する。初期の必須機能として先に構築しない。

### 14.8 詳細設計事項 DD-14

アルゴリズム、制限キー、受付時点、複数Policyの評価順、共有／Local状態、最大接続・待機件数・Buffer・Timeout、枠解放、Replica予算を確定する。一般論の再協議ではなく、対象デプロイの負荷試験で数値を決める。Queue滞留・拒否・Redis遅延を必ず計測する。

<a id="s15"></a>
## 15. HTTP互換性・タイムアウト・エラー

### 15.1 HTTP転送の境界

任意Backendの通常HTTPを中継し、Bodyの業務内容を解析しない。SSEをAIイベントとして解析する機能は持たず、WebSocketのMessageにも介入しない。

HTTP/1.1を基本とし、HTTP/2、SSE、WebSocket、HEAD、Range、`Expect: 100-continue`、Clientキャンセルの対応範囲を採用Pingora版で検証する。HTTP/3、汎用gRPC支援、WebSocket Message単位のRate Limit等を初期必須にしない。[S02][S17]

Hop-by-Hop Header、Content-Length / Transfer-Encodingの衝突、重複Header、Cookie複数行、URL正規化はライブラリとHTTP仕様に従う。Storage署名後にHost・Path・署名対象Headerを変更しない。

### 15.2 Retry

通常APIのPOST等を、Backend接続失敗や応答Timeoutを理由に無条件Retryしない。Gatewayは業務の冪等性や実行完了を知らない。

GET / HEADの限定Retryも、回数・総Deadline・送信状態を明示する。StorageのUploadは全Bodyを保持しないため、自動Retryを基本にしない。同じfileIdが既に存在して412になった際、勝手に別fileIdで再アップロードしない。

### 15.3 Timeoutの分離

| 種別 | 目的 |
|---|---|
| 接続Timeout | Backend / Storage / IdP / Redisへの接続待ち上限 |
| Header受信Timeout | Slow Header対策 |
| Request Body idle Timeout | 入力停止・Slow Upload対策 |
| Queue待機Timeout | 上流送信前の待機上限 |
| First byte Timeout | 上流が応答を開始しない場合の上限 |
| Stream idle Timeout | 転送中の無通信時間上限 |
| Route総Deadline | 通常APIの最大占有時間 |
| Hook Timeout | 認可・完了通知の短い上限 |
| Graceful shutdown Timeout | 停止時のDrain期限 |

SSE / WebSocketに通常APIと同じ短い総Deadlineを一律適用しない。一方で無制限接続を暗黙に許可せず、専用のidle / max lifetime / 同時枠を設定する。クラウド前段のTimeoutをProxyだけで延長できるとは扱わない。

### 15.4 エラー契約の基本案

| 状況 | 外向けStatusの基本案 |
|---|---|
| Session不在・無効・期限切れ | 401 |
| CSRF不一致・明確な操作拒否 | 403 |
| 対象なし、存在秘匿ポリシーで拒否 | 404 |
| 許可していないメソッド | 405 |
| リクエスト本文の受信無通信期限 | 408（最終応答の送信前） |
| Upload長さ不明 | 411 |
| 既存Objectへの条件付きUpload | 412 |
| サイズ上限超過 | 413 |
| S3等の書込競合 | 409 |
| 頻度・日次上限超過 | 429 + Retry-After |
| Queue満杯・待機期限・依存ストア不可 | 503 |
| 認可Hook不通・内部資格情報エラー | 503（Clientの401にしない） |
| 不正な上流応答・接続失敗 | 502等、実装で分類 |
| 上流処理Timeout | 504 |
| 正常な新規Upload | Provider差を吸収して201を基本案 |

この表はProxy自身が生成する失敗とStorage契約の正規化に適用する。通常のBackend APIのStatus・Bodyは原則透過し、業務エラーをProxyが独自に読み替えない。

Statusだけでなく`error.code`とRequest IDを安定させる。Bodyを持てないHEADや既に応答開始済みのStreamではJSONを追加しない。Header送信後のエラーはStream終了とログで表現する。

```json
{
  "error": {
    "code": "queue_timeout",
    "requestId": "r_example"
  }
}
```

内部Host、Bucket Key、資格情報、ProviderのRaw Error、ユーザーの入力全文を返さない。Rate Limit由来429と基盤障害由来503を区別する。

### 15.5 詳細設計事項 DD-15

HTTP機能別対応表、Header処理、Read / Write Timeout、Cancel、Retry、Status変換、Stream開始後のエラー、WebSocket Origin検証を決める。切断してもBackendの業務処理は続く可能性があることを接続ガイドに明記する。

<a id="s16"></a>
## 16. 静的配信・Frontendサンプル

### 16.1 確定範囲

Proxyは`/static/**`等からHTML / JS / CSSを配信できる。ディレクトリ一覧公開、任意Filesystemの参照、アップロード領域の静的公開は行わない。

Pathの正規化、Root外アクセス、Symlink、Encoded Path、MIME、Content-Length、GET / HEAD、Cache-Controlを扱う。シークレット、設定ファイル、Source Mapの公開可否を明示する。

### 16.2 HTMLの配信は2種類を許す

| 方式 | HTML | JS / CSS | 初期情報 |
|---|---|---|---|
| 静的SPA | ProxyがVite成果物を配信 | Proxy | `/auth/me`やApplication APIから取得 |
| 動的Shell + CSR | ApplicationへHTML要求をProxy | Proxy | ApplicationがHTMLへBootstrap JSON埋込 |

Proxy自身が業務DBを照会してBootstrap Dataを生成したり、React SSRエンジンを内蔵したりしない。HTMLを動的生成するBackend統合はViteのManifest等を利用できる。[S21]

単一HTML + Client Routingを最小サンプルとする。Application単位／ページ群単位で複数`index.html`とEntryを設け、React Componentを共有する構成も妨げない。すべてのURLに別HTMLを必須とはしない。

### 16.3 Bootstrap Dataの扱い

```html
<div id="root"></div>
<!-- 実際にはHTML script文脈に安全なJSON Serializerで初期データを出力する -->
<script id="bootstrap" type="application/json">
  {"schemaVersion": 1}
</script>
<script type="module" src="/static/assets/app-<hash>.js"></script>
```

React起動時に`textContent`を読み、JSONを実行時検証して初期Props等へ渡す。`as Type`だけで検証済みとしない。JSONを単に文字列連結して埋め込まず、`</script>`等への安全な処理を含む既存Serializerを利用する。

秘密鍵・IdP Token・Gateway JWTは埋め込まない。ユーザー固有HTMLは`Cache-Control: no-store`。これはServer-side Data Loading + Client-side Renderingであり、React Component SSR / Hydrationとは区別する。

### 16.4 サンプルの技術選択

管理画面と通常画面はReact + TypeScript + Viteへ統一し、HTMX・Maud・Askama・Leptos・Next.jsを本件の必須依存にしない。UIのAtomやLayoutはReact内で共有する。

CSSは**CSS Modules + CSS Custom Properties + 標準CSS Nesting + Design Tokens**を暫定既定とする。Tailwindは利用者が選択でき、SCSSも必須にはしない。CSSの選択はProxyの仕様を変えない。ViteはCSS Modulesを支援するが、TypeScript型検査はビルド工程で別途実行する。[S22]

### 16.5 Cacheと開発時

ハッシュ付きAssetは長期Cache、更新可能なHTMLは再検証または抑制、認証応答・個人情報を含むHTMLはno-storeとする。SPA Fallbackを`/api/**`、`/auth/**`、`/storage/**`、存在しないAssetへ適用しない。

開発時のみVite Dev ServerとHMR WebSocketを利用する。本番にDev Serverを持ち込まない。HMR用許可を本番CORS / Origin方針へ残さない。

**詳細設計事項 DD-16：** Static Root、Symlink、Cache、CSP、SPA Fallback、ManifestとHTMLの更新整合性、開発用ルートを確定する。Frontendサンプルはログイン・Upload・Download・制限エラーを示す最小画面に限る。

<a id="s17"></a>
## 17. 設定・Secret・初期値

### 17.1 基本方針

TOMLを主設定とし、環境依存値・Secretは環境変数またはSecret管理サービスから注入する。明示した環境変数による上書きをTOMLより優先する。

URLだけでなく、Namespace、Provider、Backend、Route Group、制限・Timeoutを起動時に確定する。リクエスト内の値による任意Host変更、自由なBody Mapping、汎用テンプレート式評価は行わない。

### 17.2 設定領域

| 領域 | 主な項目 |
|---|---|
| Server | listen、公開Origin、信頼する前段、TLS終端方式 |
| Auth | Provider、Client、Callback、Session、鍵、CSRF、Redis |
| Routing | match、upstream、公開／保護、Rewrite、Pool |
| Static | Root、Entry、Fallback、Cache |
| Storage | 有効化、Provider、Namespace、サイズ、日次回数 |
| Hooks | 認可URL、完了URL、Timeout、内部資格情報 |
| Admission | 短時間Rate、同時数、待機件数・時間、上限Scope |
| Operations | Log、Health、Drain、各種Timeout |

### 17.3 起動時検証

Secret参照、鍵形式、URL / Scheme、Provider設定、Redirect URI、Route競合、Hook欠落、数値範囲、Queue上限、Timeout整合性、Static Rootを検証する。危険な組合せは起動を失敗させる。

不明な設定キーを黙って無視しない。設定Versionを持ち、変更を明示する。初期は再起動による反映を基本とし、動的Reload・Control Planeは必須にしない。

### 17.4 Secretの分離

OIDC Client Secret、Session署名鍵、CSRF HMAC鍵、Refresh暗号化鍵、Azure Account Key、AWS Credentials、Redis資格情報、内部Hook資格情報を用途別に扱う。異なる用途に同じ鍵を流用しない。

Secretをコード、Git、公開サンプル、Image Layer、ログ、エラーへ埋め込まない。暗号化ストアのデータと暗号鍵を同じ保管境界に無条件で置かない。鍵更新はVersionと旧鍵の受理期間を設計する。

### 17.5 推奨値の位置づけ

前章のJWT 15分、絶対7日、Idle 30分、UTC日次切替は引継ぎ用の初期案。Upload上限・日次件数・API RPS・Concurrency・Queue件数は製品固有の標準値ではなく、**設定例の値と本番の受入容量を区別**する。

設定例をそのまま高負荷・大容量対応の保証値として公開しない。Queue最大待機時間はHTTP Clientとクラウド前段のTimeoutに対して十分短くする。

**詳細設計事項 DD-17：** TOML Schema、環境変数名・優先順位、Secret注入、Config Version、診断時のRedaction、初期値一覧、鍵更新手順を確定する。設定例は第25章に示す。

<a id="s18"></a>
## 18. アクセスログ・可観測性・ヘルスチェック

### 18.1 アクセスログは必須機能

要求の成功だけでなく、認証拒否、認可拒否、429、Queue拒否、Timeout、Client切断、Provider障害も観測する。JSON形式で標準出力へ出し、集約・保管はクラウドのログ基盤へ委ねる。

| フィールド例 | 内容 |
|---|---|
| timestamp / level | UTC時刻、レベル |
| request_id / route_id | 相関ID、固定Route識別 |
| method / status | Method、最終Statusまたは送信不可の結果 |
| duration_ms | 全体時間 |
| queue_wait_ms / upstream_ms | 待機と上流時間の分離 |
| bytes_received / bytes_sent | 実転送量。日次転送量Quotaとは別 |
| result / error_code | 成功、拒否、切断等の分類 |
| backend_pool / storage_provider | 構成上の論理名 |
| hook_status / hook_duration_ms | 必要時の内部照会結果 |
| principal_ref | 必要な場合だけ、保護した相関識別子 |

Principalは疑似識別子であって匿名情報とは限らない。ユーザー単位の追跡が不要なら記録しない。保存期間・アクセス権・IPの扱いは運用方針で設定する。[S19]

### 18.2 記録しないもの

JWT、Cookie値、Access / Refresh Token、CSRF Token、認証Code、PKCE verifier、Secret、Authorization Header、File Body、API Body、Query全文は原則記録しない。Path中のfileIdや業務情報も必要性を評価する。

Raw URLよりRoute IDを優先し、診断用Pathは文字数を制限してエスケープする。ログInjection、長大Header、High Cardinalityでログ基盤を圧迫しない。

### 18.3 イベントとメトリクス

アクセスログに加え、設定検証失敗、鍵更新、OIDC失敗、Refresh失敗、Session失効、Completion配送失敗、Drain開始・終了を構造化イベントとして残す。

最小メトリクスは、要求数・Status、Latency、実行中数、Queue長・待機時間、429 / 503、Hook失敗、Redis遅延、Storage転送量・失敗を候補とする。Principal / fileId / Request IDをメトリクスLabelにしない。特定監視サービスのSDKを必須にせず、必要なExporterを選定する。

### 18.4 Health

`/health/live`はプロセスの生存確認とし、外部依存の一時障害だけで再起動ループを起こさない。`/health/ready`は起動・設定・Drain状態を示す。Redis等の障害をReadinessに反映する範囲は詳細設計する。

認証不要で基盤から呼ぶ必要がある場合も、Secret・内部URL・詳細スタックを返さない。Healthを利用者向けQueueへ入れない。メトリクスEndpointを公開する場合はアクセス制御する。

### 18.5 詳細設計事項 DD-18

Log Schema、Request IDの生成／外部Trace受理、Redaction、保存方針、有限Log Bufferと飽和時の挙動、基本Metric、Health契約を確定する。ログが落ちた件数も観測可能にし、ログ詰まりで全要求が無期限停止しないようにする。

<a id="s19"></a>
## 19. セキュリティ設計基準

### 19.1 脅威と防御の対応

| 脅威・誤用 | 必須の対応 | 残る責務・限界 |
|---|---|---|
| JWT改ざん・別用途Tokenの流用 | 署名・固定alg・iss・aud・期限・用途の検証 | IdP自体の安全性は外部依存 |
| Login CSRF / Code横取り | stateのBrowser結合、nonce、PKCE、Redirect制限 | OIDC Client / Callbackの配置が重要 |
| Cookie認証へのCSRF | sid連動HMAC、Origin、SameSite等 | XSS対策の代替ではない |
| Identity Header偽装 | 予約Header削除、再生成、Backend直通遮断 | Backend通信元の保証が必要 |
| 他人のfileIdを指定 | 毎回のAuthorization Hook | 所有者判定はApplication |
| 任意Path・Object Key指定 | File ID制約、固定Namespace、ハッシュKey | Hashは認可・暗号化ではない |
| Storage上書き | 条件付きPUT、ID再利用禁止 | Provider上の削除・Versioningは別条件 |
| SSRF | 固定接続先、Redirect追跡禁止、構成検証 | 内部APIへ到達する許可先を運用で限定 |
| 大容量／低速入力 | Body上限、時間上限、有界Buffer、接続制限 | 無制限の外部DDoS防御は対象外 |
| Queueによる資源枯渇 | Queue件数・待機・Header・Socket上限 | 永続化しないため再起動時に失われる |
| UploadしたHTML等によるXSS | Attachment、nosniff、静的領域と分離 | 内容検査・安全なPreviewはApplication |
| Secret・個人情報漏洩 | ログのAllowlist、Redaction、Secret分離 | 保管基盤・権限設定は運用責務 |
| 認可サービス障害時の誤許可 | Fail Closed、未知応答拒否 | 可用性は低下し得る |

### 19.2 安全な既定値

本番はHTTPS、信頼済み接続先、最小公開Port、未設定時の拒否を基本とする。TLS証明書検証を無効化しない。`Secure` Cookieを前段の未検証Headerだけで切り替えない。

CORSは同一Originを基本とし、Credential付きのワイルドカード許可を設けない。CSP等の応答HeaderはApplicationの必要なAssetと整合する形で設定し、すべてのBackendへ未知の強制Policyを上書きする設計にはしない。

Storage Uploadの`Content-Type`はClient申告値であり、内容の証明ではない。Proxyで任意圧縮を展開して検証しない。サイズ上限が「転送したObject bytes」の上限であることを明記し、展開後容量やZIP Bomb等の検査はApplication側で行う。

### 19.3 一般仕様と製品ポリシーの区別

JWT検証、TLS検証、認可のFail Closed、定数時間HMAC検証等は設計基準として実装する。一方、JWT寿命、Idle期限、Redis障害での可用性、Queue件数は製品／運用ポリシーであり、世界共通の唯一のベストプラクティスとは呼ばない。

本書は前者を再議論せず実装要件にし、後者は小さな設定可能な初期案として担当エンジニアに渡す。

**詳細設計事項 DD-19：** 脅威モデル、Header・Cookie・Pathの境界テスト、CORS / CSP、内部通信の検証、機密データの流れを短いSecurity Reviewにまとめる。新たな汎用WAFやPolicy Languageの開発は不要。

<a id="s20"></a>
## 20. コンテナ・Azure / AWSへの配置

### 20.1 共通の配布要件

Linuxコンテナで動くRust実行物を提供する。Proxy本体とApplicationは別Imageを基本とする。Frontend成果物を配信する場合は静的ファイルとして配置し、本番Node.jsランタイムを含めない。

非root実行、必要最小限のFilesystem権限、可能な範囲でRead-only Root、標準出力ログ、環境変数またはマウントSecret、固定Port設定を使用する。コンテナの一時ディスクをSessionや通知保証の唯一の永続先にしない。

前段でTLS終端するプロファイルを標準の配置候補とし、Proxyは内部HTTP Portで受ける。直接公開するプロファイルではProxy側TLSを設定する。証明書自動発行の独自ACME基盤を初期必須にしない。

### 20.2 Azure App Service

配置例は、Linux App Serviceの同一App内で**Proxyを外部入口のMain Container、Applicationを信頼済みSidecar**とする形、またはProxyとBackendを保護された別サービスに分ける形とする。

現行のSidecar構成では同一AppのコンテナがネットワークNamespaceを共有し、localhostと異なるPortで通信できる。Main ContainerとTarget Portの設定を採用デプロイ方式に合わせる。旧方式の環境変数設定とSidecarの設定を混同しない。[S23]

```text
App Service HTTPS Frontend
        ↓
Proxy :8080（公開入口）
        ↓ localhost:8000
Application（非公開の別コンテナ）
```

StoreやStorageの資格情報は必要なコンテナだけへ注入する。同一Appの共通設定が他コンテナへ見える範囲を確認する。未検証のSidecarを同じ信頼単位へ置かない。

IngressのRequest制限、Body Buffer、SSE / WebSocket、Idle Timeout、起動順、Health、Scale Out、停止猶予を実環境で確認する。App Service前段を含めた終端間Streamingを実測し、Proxy単体の試験で代用しない。

### 20.3 AWSコンテナ基盤

初期の参照配置はECS / Fargateを候補とし、ALB等からProxyだけへ到達させる。同一Task内でApplicationと別コンテナにする場合はlocalhostで通信できる。別Serviceにする場合はSecurity Group等で入口を制限する。[S24]

```text
HTTPS Load Balancer
        ↓
ECS Task
  Proxy :8080
     ↓ localhost:8000
  Application
```

Load BalancerのHealth、Idle Timeout、Deregistration、TaskのStop Timeout、Containerの依存関係を整合させる。AWS資格情報を利用する場合も、環境変数のサンプルと本番資格情報の取得方式を区別する。IAM Role連携は採用するCredentialライブラリとともに詳細設計で判断する。[S25]

あらゆるAWSコンテナサービスに同じlocalhost構成を仮定しない。初期に検証する配置をREADMEへ限定して記載する。

### 20.4 複数Instance

Session鍵、CSRF鍵、Namespace、Identity / Object Keyのアルゴリズム、Provider設定はReplica間で一致させる。共有SessionとRateカウンターは外部Redisへ置き、Sticky Sessionを安全性の前提にしない。

Local QueueはReplica間共有しない。全体同時実行上限は第14章の配置予算で管理する。ApplicationとProxyを同居させて増やす構成と、共有Backendの前にProxyだけを増やす構成を区別する。

### 20.5 停止・更新

Graceful shutdownは次を基本とする。Pingoraの既存機能を利用し、クラウドのSIGTERMと停止猶予に整合させる。[S20]

```text
停止開始
  → ready=false
  → 新規受付・入列を停止
  → 未送信の待機要求は期限内に拒否／終了
  → 実行中要求を有限時間Drain
  → 実行中Hook・ログを有限時間Flush
  → 期限到達で終了
```

無期限のSSE / WebSocketによって終了できなくならないようにする。停止時に未配送Completionや待機要求を永続Queueへ退避する機能は追加しない。

**詳細設計事項 DD-20：** 最初に検証するAzure / AWS配置、Port・Secret・TLS・Health・Drain・最大Replica、ネットワーク境界、Cloud TimeoutとProxy TimeoutをDeployment Guideに具体化する。全面的なクラウド構築自動化は初期必須としない。

<a id="s21"></a>
## 21. 内部モジュール・依存・OSS公開

### 21.1 モジュール境界案

```text
gateway-template/
├── gateway/
│   ├── Cargo.toml
│   └── src/
│       ├── main.rs
│       ├── config/
│       ├── auth/
│       │   ├── oidc.rs
│       │   ├── transaction.rs
│       │   ├── identity.rs
│       │   ├── session.rs
│       │   ├── refresh.rs
│       │   ├── csrf.rs
│       │   └── endpoints.rs
│       ├── proxy/
│       │   ├── router.rs
│       │   ├── headers.rs
│       │   └── backend.rs
│       ├── admission/
│       │   ├── rate_limit.rs
│       │   ├── concurrency.rs
│       │   └── queue.rs
│       ├── storage/
│       │   ├── object_key.rs
│       │   ├── provider.rs
│       │   ├── azure.rs
│       │   ├── s3.rs
│       │   ├── transfer.rs
│       │   └── hooks.rs
│       ├── static_files/
│       └── observability/
├── examples/
│   ├── frontend/                # React + Vite、製品外の接続例
│   └── backend-fastapi/         # 業務実装ではなく最小Hook実装・試験例
├── tests/
│   ├── contract/
│   ├── integration/
│   ├── security/
│   └── load/
├── docs/
│   ├── design.md
│   ├── integration.md
│   ├── configuration.md
│   ├── deployment.md
│   └── adr/
├── gateway.example.toml
├── Dockerfile
├── mise.toml
├── Cargo.lock
├── README.md
├── SECURITY.md
└── LICENSE                     # BareAppProxy 本体の MIT ライセンス
```

これは責務の配置案であり、全ファイルを必ずこの粒度で作る指示ではない。不要なTrait階層や動的Plugin機構を追加しない。

### 21.2 ライブラリ方針

PingoraはHTTP通信・Proxyの中核、`openidconnect`はOIDC、専用JWT・暗号ライブラリはSession署名・検証・HMAC等を担当する。HTTP Clientは非同期のものを共有し、要求ごとにClientを構築し直さない。[S03]

Storage SDKを使うか、認証だけ既存ライブラリに任せREST転送するかは、実測と依存ツリーで選ぶ。特定の大規模SDK一式を無条件採用しない一方、依存を減らすため暗号Primitiveを自作しない。

Featureで無効化できる機能は必要な範囲で整理するが、あらゆる組合せのサポートを目指さない。初期の検証対象Feature組合せを固定する。

### 21.3 再現可能なビルド

Rust Toolchainと依存を固定し、`Cargo.lock`を管理する。CIでlocked build、fmt、clippy、単体・統合試験、既知脆弱性とライセンス確認を行う。FrontendサンプルもLockfileを管理し、TypeScript型検査と本番Buildを分離して実行する。

「最新だから安全」「依存が少ないから脆弱性がない」とは判断しない。バージョン選定時に公式Release・Security Advisory・依存ツリーを確認し、採用Versionと検証条件を記録する。

### 21.4 OSSとしての範囲

公開物は、最小Proxy本体、例、設定契約、Deploy / Test手順とする。License、依存License、脆弱性報告窓口、サポートする環境・機能、既知の制約を明示する。

初期にControl Plane、Plugin Marketplace、管理GUI、Terraform全クラウドセット、複雑なPolicy Language、Cloudごとの自動権限作成を作らない。外部Contributorからの機能追加も本書のスコープを基準に評価する。

**詳細設計事項 DD-21：** クレート・Version・Feature・TLS Backend・License・CI・コンテナ基盤Imageを確定する。機能一覧だけでなく、依存追加の理由と運用コストを記録する。

<a id="s22"></a>
## 22. 試験・受入条件

### 22.1 受入の原則

仕様に沿ったコードがあるだけでなく、失敗・競合・停止・不正入力時にも安全に動くことを確認する。本書は試験項目を定義するものであり、試験済みの宣言ではない。

| Test ID | 対象 | 受入条件 |
|---|---|---|
| AT-01 | 設定 | 不正URL・Secret不足・Hook欠落・無界Queueを起動時に拒否 |
| AT-02 | OIDC | 正常Code Flowが成功し、state / nonce / PKCE取り違え・再送・Provider混同を拒否 |
| AT-03 | JWT | 改ざん、期限切れ、誤iss / aud / alg / 用途、未知kidを拒否 |
| AT-04 | Session | Refreshの並行更新、ローテーション、失効、Store障害が契約どおり |
| AT-05 | CSRF | 別sid、改ざん、期限切れ、欠落、許可外Originを拒否。正当Callbackは妨げない |
| AT-06 | Identity | 外部が偽装したHeader・重複HeaderをBackendへ渡さない。JWTとGateway Cookieを転送しない |
| AT-07 | 通常Proxy | Method / Path / Body / Queryの契約を維持し、私的APIが外部へ露出しない |
| AT-08 | File Key | 同じNamespace / fileIdは同じKey。曖昧な結合を避け、形式不正を拒否 |
| AT-09 | 認可Hook | 拒否・Timeout・401・3xx・契約外応答でStorageアクセスがゼロ |
| AT-10 | Upload | 0 byte、通常、上限一致、上限超過、長さ不明／不一致を正しく処理 |
| AT-11 | 上書き | 同時に同じfileIdへ書いても成功は1Object。既存データを変更しない |
| AT-12 | Download | 本人・別人・未完了の認可をApplication契約で検証。HEAD / Rangeの意味が正しい |
| AT-13 | Completion | 保存失敗では成功通知しない。通知欠落・重複・アプリ更新時に仕様以上を保証しない |
| AT-14 | 日次制限 | 原子的な上限判定、UTC切替、Retry / HEAD / Rangeの計上、Redis停止時の拒否 |
| AT-15 | API Rate | Principal / Poolの頻度制限、429とRetry-After、キーTTL・最大数 |
| AT-16 | Concurrency | 受信ヘッダーではなく転送終了まで上限を守り、すべての異常系でPermitを解放 |
| AT-17 | Queue | 件数・時間・メモリが有界。Client切断・期限切れ・停止で不要な上流送信をしない |
| AT-18 | Streaming | SSE・WebSocket・大容量転送を不要に一括Buffer化しない |
| AT-19 | Proxy障害 | Timeout後の業務二重実行を自動Retryで引き起こさない |
| AT-20 | 静的配信 | Root外・Symlink逸脱を拒否し、APIや未知AssetへSPA HTMLを返さない |
| AT-21 | セキュリティHeader | Upload内容を同一Originで不必要に実行可能にしない |
| AT-22 | ログ | 拒否・切断も追跡でき、Token・Secret・Body・認証Codeが含まれない |
| AT-23 | コンテナ | Azure / AWS参照配置でHealth、信頼境界、Drain、再起動、Streamingを確認 |
| AT-24 | 複数Instance | 共有カウンター、Session、鍵一致、Local同時枠の全体予算が説明どおり |

### 22.2 有界メモリの実証

単発小容量だけでなく、サイズを段階的に増やすUpload / Download、同時数を増やす試験、送信・受信を意図的に遅くする試験、Queue満杯を組み合わせる。

固定同時数でファイルサイズを増やしても、常駐メモリがファイル全体に比例して増大しないことを示す。逆に同時数を増やした場合は、その分のBuffer / Connectionを含む予算内に収まることを示す。RSS、実行中数、Queue数、転送時間、CPU、拒否数を記録する。

性能の合否数値は、対象InstanceのCPU / メモリ、構成、TLS、File上限を指定してから定める。未計測のRPSやメモリ上限を製品保証として記載しない。

### 22.3 Providerとクラウドの試験

Azure / S3のMockだけで終了せず、専用の非公開Test Container / Bucketで署名・条件付き書き込み・切断・結果不明を確認する。エミュレータは開発補助であり、本番Providerの署名・Consistency・HTTP挙動を完全に保証しない。

Cloudの前段を含む終端間試験とProxy単体試験を分ける。費用が発生する大容量試験は上限を設定する。実利用のデータ・SecretをTest Fixtureへ含めない。

### 22.4 Application契約試験

サンプルBackendは、認可Allow / Deny / Timeout、完了通知受理／停止／重複受信を切り替えられる最小Fixtureとする。実アプリの業務DBやジョブ基盤を開発する必要はない。

**詳細設計事項 DD-22：** 上記Test IDを要求と対応づけ、試験データ、合否条件、負荷条件、Cloud実証手順、証跡形式を作る。安全性・整合性に関わる試験を性能最適化より先に通す。

<a id="s23"></a>
## 23. 詳細設計への引継ぎと実装順序

### 23.1 担当エンジニアに求める成果物

| 成果物 | 最低限含める内容 |
|---|---|
| 詳細設計書 | フィルター配置、状態遷移、Store構造、API / Header、Timeout、障害処理 |
| 外部契約 | Application接続ガイド、Auth API、認可Hook、Completion Hook、Error Schema |
| 設定仕様 | TOML Schema、環境変数、既定値、Secret、危険な組合せの拒否 |
| 実装判断記録 | SDK / Client、JWT署名、Identity単位、Queue Scope等の決定理由 |
| 試験仕様・結果 | 第22章とのTraceability、Provider実証、メモリ・負荷計測 |
| 配置・運用手順 | Azure / AWS参照構成、更新・鍵変更、Drain、障害切分け |
| 公開準備 | License、README、SECURITY、サポート範囲、既知制約 |

### 23.2 推奨する進め方

| 段階 | 作業 | 完了条件 |
|---|---|---|
| 1 | 基本設計の契約固定 | スコープ、Identity Header、fileId / Object Key、Hookを固定 |
| 2 | 技術検証 | PingoraからAzure / S3へ有界転送。Queue待機時のBuffer挙動を確認 |
| 3 | 詳細設計 | 各DD項目を埋め、API / Store / Config / 異常系をレビュー |
| 4 | 最小実装 | 通常Proxy・認証・Storage・制限・ログを接続 |
| 5 | 契約・Security・負荷試験 | ATの証跡を残し、設計と実装の差分を解消 |
| 6 | Cloud参照配置・OSS準備 | 実環境で境界と停止を確認し、再現手順を公開可能にする |

技術検証は独立した小さなコードで先行してよいが、契約が未確定なまま製品コードを拡張し続けない。

### 23.3 詳細設計項目の索引

| DD | 参照章 | 判断対象 |
|---|---|---|
| DD-01〜04 | 第1〜4章 | Scope、配置、Route、処理順・Context |
| DD-05 | 第5章 | OIDC試行・Provider・Callback |
| DD-06 | 第6章 | Principal表現、Rate主体、複数ログイン境界 |
| DD-07 | 第7章 | Session Store・Refresh・期限・失効保証 |
| DD-08〜09 | 第8〜9章 | CSRF、Identity Header、内部通信 |
| DD-10〜12 | 第10〜12章 | File ID、Key、認可Hook、Provider転送 |
| DD-13 | 第13章 | Completionの固定契約・有限配送 |
| DD-14 | 第14章 | Rate / Permit / Queue・Replica予算 |
| DD-15〜16 | 第15〜16章 | HTTP / Error / Static / サンプル |
| DD-17〜18 | 第17〜18章 | Config / Secret / Logging / Health |
| DD-19〜22 | 第19〜22章 | Security / Cloud / Dependency / Test |

### 23.4 再協議の扱い

通常の実装詳細は、本書のスコープと設計基準に沿ってエンジニアが決定し、記録する。細部ごとにユーザーへ再質問する前提にはしない。

ただし、Backendの業務DBをProxyが持つ、任意Pluginを実行する、署名付きGrantを新設する、永続ジョブQueueを持つ、複数ProviderのUserをProxyが自動統合する、上書きを許可する等の変更はスコープ変更である。技術検証で必須要件が成立しない場合は、原因と最小の代替案を示して判断する。

<a id="s24"></a>
## 24. 統合決定記録・対象外事項

### 24.1 現行の決定要約

| 領域 | 現行方針 |
|---|---|
| 製品 | 特定ユースケース向けの小さなRust / Pingora Proxy |
| Backend | 対象外。FastAPIは接続・試験サンプルのみ |
| OIDC | openidconnect、Code + PKCE S256、Confidential Client |
| Session | Gateway JWT / HttpOnly Cookie / Refresh使用 |
| CSRF | sid結合HMAC、Browserメモリ、Token一覧不要 |
| Identity | 検証済みPrincipal Header。JWTはBackend非転送 |
| Identity統合 | Application側。Gateway Identity Hookは未採用の検討案 |
| Storage | Azure Blob + S3、秘密情報はProxy内 |
| File ID | ApplicationがUpload前に発行・登録 |
| Object Key | Proxyが固定NamespaceとfileIdからSHA-256生成 |
| 所有権 | Applicationの事前認可Hookで確認 |
| 認可Hook | URL設定可、POST、固定Header、Bodyなし、Fail Closed |
| 上書き | 禁止。条件付きPUT、新規File ID |
| Transfer | 有界Streaming、Upload単体上限、Download容量上限なし |
| Completion | 保存成功のBest Effort通知。Applicationの処理完了とは別 |
| 復旧 | 未完了の再処理・再確認はApplication |
| 保護 | Storage日次回数＋Backend Rate / Concurrency / 有界短時間Queue |
| 運用 | 構造化アクセスログ、Secret秘匿、Health、Drain、コンテナ |
| Frontend | React + Viteのサンプル。CSS Modules暫定 |

### 24.2 以前の案からの変更

| 以前の案 | 現在の扱い |
|---|---|
| ProxyがUpload時にFile IDを発行 | 廃止。Applicationが事前発行 |
| `users/{userId}/{fileId}`保存 | 廃止。Userと無関係のハッシュKey |
| SAS / Presigned URLをClientへ返却 | 不採用。Proxy経由転送 |
| Application / Gateway発行Grant Token | 不採用。事前認可Hook |
| Authorization HookのJSON Body | 廃止。POST・固定Header・Bodyなし |
| BackendへJWTを渡して再検証 | 標準では不採用。Identity Header |
| staging → publishedを必須化 | 不採用。必要な公開状態はApplicationがHookで判定 |
| 完了通知の永続Retry・Gateway側Reconciliation | 不採用。Applicationが復旧判断 |
| 管理画面をHTMX、複雑UIをReact | サンプルはReactに統一 |
| Next.js / Leptos / Maud等のSSRを内蔵 | 必須にしない。HTML Shell生成は必要ならApplication |
| Refresh Tokenなし | 更新。Refresh利用を前提に設計 |

### 24.3 初期スコープ外

以下を、拡張性の名目で初期実装に追加しない。

- Application固有CRUD、ユーザー登録DB、AI Agent、LLM Router、推論・Tool Call処理。
- ファイル共有・Public公開・ACL管理・File一覧／削除／コピーの業務API。
- 永続ジョブQueue、Job ID発行、Background Worker、Workflow、Exactly Once配送。
- 任意のOIDC ProviderやApplicationの動的登録、認証局・IdP実装、汎用Token Exchange。
- Plugin実行基盤、スクリプト式Header / Body Mapping、Policy言語、管理Control Plane。
- CDN、汎用応答Cache、高度な負荷分散、自動TLS証明書発行、HTTP/3。
- 全S3互換実装、全クラウドの自動構築、分割・再開可能Upload。

一方、**接続中の要求を短時間だけ待たせる有界Queueは対象内**であり、対象外の永続業務Queueとは区別する。

<a id="s25"></a>
## 25. 接続例・設定例

### 25.1 Application担当者から見た利用手順

Applicationは通常APIで`X-Authenticated-User`を読み、自分のUserテーブルへ紐づける。ファイル利用時は、Upload前にFile IDをDB登録し、Authorization HookとCompletion Hookを実装する。

```text
Applicationが実装する最小の3接点

1. POST /api/files/init
   認証済みPrincipal → Application User
   新規fileId・所有者・pendingをDB登録
   ClientへfileIdとProxyのUpload URLを返す

2. POST /internal/storage/authorize
   固定HeaderからPrincipal / fileId / operationを取得
   所有者と状態を判定
   204 / 403 / 404

3. POST /internal/storage/completed
   信頼済みProxyからの保存成功を受理
   fileIdで冪等にDB更新
   必要な検証・後続処理はApplication内で実行
```

3は初期スキーマ案の確定後に接続する。ApplicationはAzure / S3の署名、物理Object Key、Session JWT検証を実装しなくてよい。通知の欠落を受けて何をするかはApplicationが選択する。

### 25.2 Browserから見た操作

```text
/auth/loginでログイン
  → HttpOnly Session Cookieが設定される
  → /auth/meでPrincipalの表示情報とCSRF Tokenを取得
  → /api/files/initへPOST（CSRF Header）
  → /storage/files/{fileId}へPUT（CSRF Header、既知長のRaw File）
  → /storage/files/{fileId}へGET
```

Storage成功とApplicationのreadyを同一視しない。画面上でreadyを必要とする場合はApplication APIの状態を参照する。再送するかどうかはClient / Applicationが判断し、Proxyは業務要求を勝手に再実行しない。

### 25.3 TOML全体例

**以下は詳細設計用の設定案であり、現時点で実装済みのParserやPingoraの標準設定ではない。数値は動作例であり本番推奨容量の保証ではない。** 設定値の不足をリクエスト時まで放置せず、選択された機能の必須値を起動時に検証する。

```toml
config_version = 1

[server]
listen = "0.0.0.0:8080"
public_origin_env = "PUBLIC_ORIGIN"
tls_mode = "trusted_edge"
trusted_proxy_cidrs = [] # 配置先の信頼境界に合わせて必ず設定する
shutdown_grace_seconds = 30

[redis]
url_env = "REDIS_URL"
command_timeout_ms = 300
key_prefix = "minimal-proxy:example:v1"

[auth]
session_cookie = "__Host-session"

[[auth.providers]]
id = "primary"
issuer_env = "OIDC_ISSUER"
client_id_env = "OIDC_CLIENT_ID"
client_secret_env = "OIDC_CLIENT_SECRET"
callback_path = "/auth/callback"
scopes = ["openid", "profile", "offline_access"] # IdPに合わせて詳細設計
pkce_method = "S256"
transaction_ttl_seconds = 300

[auth.identity]
strategy = "issuer_subject_sha256"
header = "X-Authenticated-User"

[auth.session]
issuer_env = "SESSION_ISSUER"
audience = "minimal-proxy-session"
jwt_ttl_seconds = 900
absolute_ttl_seconds = 604800
idle_ttl_seconds = 1800
store = "redis"
check_session_on_request = true
signing_key_env = "SESSION_SIGNING_KEY"
signing_key_id = "primary"
refresh_encryption_key_env = "REFRESH_ENCRYPTION_KEY"

[auth.csrf]
mode = "session_hmac"
secret_env = "CSRF_SECRET"
header = "X-CSRF-Token"
# CSRF期限・Session更新時の扱いはDD-08で固定

[[backends]]
id = "application"
url = "http://127.0.0.1:8000"
url_env = "APPLICATION_UPSTREAM"
connect_timeout_ms = 2000

[[admission.pools]]
id = "default-api"
backend = "application"
scope = "instance"
max_in_flight = 32
max_queued = 0
max_wait_ms = 0

[[admission.pools]]
id = "limited-api"
backend = "application"
scope = "instance"
max_in_flight = 4
max_queued = 16
max_wait_ms = 1000

[[rate_limits]]
id = "api-user"
kind = "token_bucket" # 初期実装で採用する一方式の例
store = "redis"
key = "principal_and_route_group"
rate_per_second = 10
burst = 20
failure_mode = "deny"

# 具体的な一致順序はDD-03で固定。これは例示ルート。
[[routes]]
id = "limited-api-route"
path_prefix = "/api/limited/"
auth = "required"
backend = "application"
admission_pool = "limited-api"
rate_limit = "api-user"

[[routes]]
id = "api-route"
path_prefix = "/api/"
auth = "required"
backend = "application"
admission_pool = "default-api"
rate_limit = "api-user"

[storage]
enabled = true
provider = "azure" # azure または s3
namespace = "example-app-prod"
object_key_version = 1
max_upload_bytes = 52428800 # 50 MiBの設定例
require_content_length = true
max_in_flight = 8
max_queued = 0

[storage.daily_limit]
store = "redis"
subject = "principal"
reset_timezone = "UTC"
uploads = 100
downloads = 100
count_failed_transfers = true
count_head = false
failure_mode = "deny"

[storage.authorization]
url = "http://127.0.0.1:8000/internal/storage/authorize"
url_env = "STORAGE_AUTH_HOOK_URL"
timeout_ms = 500
# method / body mappingは設定不可。POST・固定Header・Bodyなし。

[storage.completion]
url = "http://127.0.0.1:8000/internal/storage/completed"
url_env = "STORAGE_COMPLETE_HOOK_URL"
timeout_ms = 1000
max_in_flight = 4
max_queued = 16
# 有界Best Effort。永続再送・業務Queueではない。

[hooks.service_auth]
mode = "shared_secret" # 同一信頼単位内の初期例。別HostではTLS等を併用
secret_env = "HOOK_SERVICE_SECRET"

[storage.azure]
account_env = "AZURE_STORAGE_ACCOUNT"
key_env = "AZURE_STORAGE_KEY"
container = "user-files"
# Storage API Versionは採用版をDD-12で固定

[storage.s3]
region = "ap-northeast-1"
bucket_env = "S3_BUCKET"
access_key_env = "AWS_ACCESS_KEY_ID"
secret_key_env = "AWS_SECRET_ACCESS_KEY"
session_token_env = "AWS_SESSION_TOKEN" # 一時資格情報の場合

[static]
enabled = true
url_prefix = "/static/"
directory = "/app/public/static"

[spa]
enabled = true
url_prefix = "/app/"
index_file = "/app/public/index.html"
auth = "required"

[logging]
format = "json"
level = "info"
log_query = false
log_request_body = false
log_response_body = false
log_principal = false

[health]
live_path = "/health/live"
ready_path = "/health/ready"
```

`provider = "azure"`の場合に未使用S3資格情報を必須検証しない等、機能の有効範囲とConfig検証を整合させる。ただし有効なStorageの認可Hookを省略する抜け道は作らない。

### 25.4 開発環境の例

`mise.toml`でRust Toolchainと開発Taskを管理する。RustにCargoが含まれるため、Cargo単体の独立ツール管理を前提にしない。再現性のため、実装開始時にRust Versionを決めてPinする。

```toml
# mise.tomlのTask例。tools.rustには採用時に確定したVersionを指定する。
[tasks.dev]
run = "cargo run --manifest-path gateway/Cargo.toml"

[tasks.build]
run = "cargo build --locked --release --manifest-path gateway/Cargo.toml"

[tasks.test]
run = "cargo test --locked --manifest-path gateway/Cargo.toml"
```

Node.jsはFrontendサンプルをBuildする場合だけ、PythonはFastAPIサンプルを動かす場合だけ必要とする。

<a id="s26"></a>
## 26. 一次資料

以下は外部仕様・フレームワーク・クラウド動作の確認資料である。**製品独自のPolicy、数値、Header名、設定Schema、責務分離は本書の設計であり、これらの資料がそのまま指定するものではない。** 実装時は採用Versionを固定し、下記latestページとの差分を確認する。

| ID | 一次資料 | 本書での用途 |
|---|---|---|
| S01 | [Cloudflare / Pingora](https://github.com/cloudflare/pingora) | HTTP Proxyフレームワークの範囲 |
| S02 | [Pingora ProxyHttp API](https://docs.rs/pingora-proxy/latest/pingora_proxy/trait.ProxyHttp.html) | フィルター、Body処理、Logging等 |
| S03 | [openidconnect Rust API](https://docs.rs/openidconnect/latest/openidconnect/) | Code Flow / PKCE / ID Token検証 / HTTP Client |
| S04 | [OpenID Connect Core 1.0](https://openid.net/specs/openid-connect-core-1_0.html) | Issuer / Subject、ID Token、Refresh関連 |
| S05 | [RFC 9700 — OAuth 2.0 Security BCP](https://www.rfc-editor.org/rfc/rfc9700.html) | OAuth防御、Redirect、Token更新等 |
| S06 | [RFC 8725 — JWT Best Current Practices](https://www.rfc-editor.org/rfc/rfc8725.html) | alg / iss / aud / 用途の検証 |
| S07 | [OWASP Session Management](https://cheatsheetseries.owasp.org/cheatsheets/Session_Management_Cheat_Sheet.html) | Session期限・失効・保護 |
| S08 | [OWASP CSRF Prevention](https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html) | Session結合HMAC・Origin等 |
| S09 | [Azure Put Blob](https://learn.microsoft.com/en-us/rest/api/storageservices/put-blob) | Content-Length、Blob種別、成功応答 |
| S10 | [Azure Blob conditional headers](https://learn.microsoft.com/en-us/rest/api/storageservices/specifying-conditional-headers-for-blob-service-operations) | 条件付き書き込み |
| S11 | [S3 conditional writes](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html) | If-None-Match、競合、Versioning上の注意 |
| S12 | [Azure Shared Key authorization](https://learn.microsoft.com/en-us/rest/api/storageservices/authorize-with-shared-key) | 初期認証方式とManaged Identityとの区別 |
| S13 | [S3 SigV4 header-based authorization](https://docs.aws.amazon.com/AmazonS3/latest/developerguide/sig-v4-header-based-auth.html) | Signed / Unsigned Payload、署名と転送 |
| S14 | [RFC 10017 — OAuth for Browser-Based Applications](https://www.rfc-editor.org/rfc/rfc10017.html) | BrowserへIdP Tokenを渡さない構成の参考 |
| S15 | [Redis INCR / Rate limiter pattern](https://redis.io/docs/latest/commands/incr/) | 原子的なカウンターと有効期限 |
| S16 | [Redis persistence](https://redis.io/docs/latest/operate/oss_and_stack/management/persistence/) | Session Storeの耐久性・復旧設計 |
| S17 | [RFC 9110 — HTTP Semantics](https://www.rfc-editor.org/rfc/rfc9110.html) | HTTP Status、HEAD、Range、条件要求等 |
| S18 | [RFC 6585 — Additional HTTP Status Codes](https://www.rfc-editor.org/rfc/rfc6585.html) | 429、Retry-After |
| S19 | [OWASP Logging](https://cheatsheetseries.owasp.org/cheatsheets/Logging_Cheat_Sheet.html) | 機密情報除外、監査・ログ設計 |
| S20 | [Pingora start / stop guide](https://github.com/cloudflare/pingora/blob/main/docs/user_guide/start_stop.md) | SIGTERM、Graceful shutdown |
| S21 | [Vite Backend Integration](https://vite.dev/guide/backend-integration) | Backend生成HTMLとManifest統合 |
| S22 | [Vite Features](https://vite.dev/guide/features) | CSS Modules、型検査とBuildの分離 |
| S23 | [Azure App Service Sidecars](https://learn.microsoft.com/en-us/azure/app-service/overview-sidecar) | Main / Sidecar、localhost、Port、Lifecycle |
| S24 | [ECS / Fargate Task networking](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/fargate-task-networking.html) | Task内ネットワークとlocalhost |
| S25 | [ECS / Fargate Task definition parameters](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/task_definition_parameters.html) | Health、停止猶予等 |
| S26 | [Pingora proxy phases](https://github.com/cloudflare/pingora/blob/main/docs/user_guide/phase.md) | 詳細設計での処理フェーズ配置 |

---

## 引継ぎ時の最終確認

この設計書で開発するのは、**認証・転送・ファイルアクセスの実行・入口制御・記録に限定したProxy Server**である。

Applicationに残すものは、**誰が何をしてよいかという業務判断、ユーザーとファイルの正本、保存後の処理、未完了の扱い**である。

担当エンジニアは各章の詳細設計事項を埋め、契約・境界・異常系・試験を具体化してから実装する。一般的な安全策の採用を理由にScopeを広げず、追加機能はこの最小用途で必要なものに限定する。
