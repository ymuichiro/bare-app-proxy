# 機能テストケース

各ケースの初期状態は、専用の一時Config/Redis/Fixture/Storage Namespaceを用意し、他ケースから隔離する。期待StatusはProxyが生成する応答の契約であり、通常Backendの業務応答は原則透過対象とする。

## CFG 起動・Config・Secret

| ID | 前提・入力 | 期待結果 |
|---|---|---|
| CFG-001 | 各demo/production例をそれぞれ--check-configへ渡す | 指定環境変数・Assetを用意した構成で受理。Listenerを開かない |
| CFG-002 | TOML構文不正、重複キー、必須Section欠落 | 起動前にConfig失敗。Listenerを開かずSecret値をErrorへ含めない |
| CFG-003 | config_version=1、未対応Version、未知Field | 1だけ受理。未知・将来Versionは無視せず拒否 |
| CFG-004 | 参照envが未設定、空、空白のみ | 起動/Config検査が失敗し、空資格情報で起動しない |
| CFG-005 | Secret base64が不正、32byte未満/超過 | 拒否。生Secretや復号値をLogへ出さない |
| CFG-006 | Session署名鍵、Refresh暗号鍵、CSRF鍵を同値にする | 拒否。各用途の鍵分離を強制 |
| CFG-007 | Current/Previous kid重複、kid不正、Previous Secret欠落 | 拒否。正常な明示Previous Key構成だけ受理 |
| CFG-008 | HTTPS endpoint、Host/Port、公開Originの正規形 | 正常な固定接続先だけ受理。OriginにPath/Query/Fragment/trailing slashなし |
| CFG-009 | URLにuserinfo、Query、Fragment、危険Scheme、Host欠落 | 拒否。HTTPはdevelopment/明示private endpoint条件でのみ受理 |
| CFG-010 | Backend/Hook URLにPath、Hookを/internal/外へ置く | 暗黙Rewriteや外向けHookを許さず起動拒否 |
| CFG-011 | 直結TLSで有効な証明書と秘密鍵、ファイルの欠落、片方のみ、不正なPEM、暗号化された秘密鍵、鍵の不一致、レプリカに別の有効なペア、前段でTLSを終端する構成 | 直結TLSでは両方を読み込んで組み合わせを検査。不備は事前検査と起動の両方で依存先への接続前に拒否し、ファイルパスや秘密値を出さない |
| CFG-012 | trusted_edge=trueでProxy Portへ直接接続する配置 | 配置受入でIngress経由だけに遮断。Proxy ConfigのみでNetwork遮断を証明しない |
| CFG-013 | 必須timeout/threads/limitsが0、負、範囲外 | Config境界で拒否。実行中に無制限/ゼロTimeoutへならない |
| CFG-014 | Duplicate/invalid ID、未定義Backend/Pool参照 | 起動前拒否 |
| CFG-015 | Route Prefixの重複、非Canonical形式、percent、dot segment | 起動前拒否 |
| CFG-016 | Routeが/auth、/storage、/health、/internal、Asset Prefixと重複 | 起動前拒否 |
| CFG-017 | Queue max_queuedとmax_wait_msが片方のみ設定/上限超過 | 起動前拒否。有限件数と有限時間の両方を要求 |
| CFG-018 | WebSocket RouteでQueueを有効にする | 起動前拒否 |
| CFG-019 | Storage無し構成、有効StorageでHook省略、Provider設定欠落 | Storage無しだけ許可。Hook/選択Provider/資格情報が不足なら拒否 |
| CFG-020 | Azure/S3選択、必須値、AzureのAPI日付、S3の資格情報とURL形式 | 選択したProviderの必須値、region/account/container/bucketを検証する。存在しない日付や非正規形式のAPI日付、署名やHTTPヘッダーに使えないS3アクセスキー・セッショントークンは、値を表示せずに拒否する。任意のトークンは未設定・空の両方を受理する。AWSの標準HTTPSエンドポイントではドット付きバケット名と仮想ホスト形式の組み合わせを拒否し、パス形式を受理する。本番設定で明示するエンドポイントにはHTTPSが必要 |
| CFG-021 | Asset Root/Index不在、Root外、Indexが通常File以外 | 起動前拒否。空/不正Rootへ起動しない |
| CFG-022 | env上書き値がTOML値より優先される組合せ | 指定envだけ優先。Client Requestからenv名・接続先を変えられない |
| CFG-023 | --check-configと通常起動を比較 | Checkは構文/参照/Local Pathまで。Network生存を誤って保証しない。通常起動では所定の依存接続を確認 |
| CFG-024 | 悪意ある設定値に改行/制御文字/巨大値 | URL/Header/Secretとして危険な値を拒否。診断へ秘密値を出さない |

## HTTP 入口・Route・Backend Proxy

| ID | 前提・入力 | 期待結果 |
|---|---|---|
| HTTP-001 | GET/POST/PUT/PATCH/DELETE/OPTIONS、Query、BodyをEcho Backendへ送る | 許可RouteでMethod/Path/Query/Bodyの契約を維持。業務BodyをProxyが変換しない |
| HTTP-002 | Prefixが重なるRouteへ要求 | 最長Prefixの固定Backend/Pool/Rate/認証Policyを一貫して選択 |
| HTTP-003 | 末尾Slash有無、Prefixちょうど、兄弟Prefix | 文書化した一致規則どおり。別Routeや予約領域に誤一致しない |
| HTTP-004 | 未知Path、internal Path、未定義auth Path | 404。内部Hookは外部Backendへ転送されない |
| HTTP-005 | Reserved Endpointへ許可外Method、CONNECT、TRACE | 405。上流へ届かない |
| HTTP-006 | Header上限の直前・一致・超過、Header数上限、URI上限 | 境界値どおり受理/拒否。過大URIは414、過大Header/Pathは仕様のError、上流未到達 |
| HTTP-007 | Malformed percent、二重Decode入口、encoded slash/backslash/NUL/control/dot segment | Path入口で拒否し、Router/Backendで異なるPath解釈を起こさない |
| HTTP-008 | Duplicate Content-Length、Content-Length+Transfer-Encoding、非数字/Overflow | HTTP Parser/入口で曖昧Framingを拒否し、Echo上流が要求を受けない |
| HTTP-009 | Duplicate Origin、CSRF、Range、Content-Type等の単値契約Header | 契約上単一値の重複は拒否。Wire-level挙動を確認 |
| HTTP-010 | 外部Request ID、重複Request ID、制御文字 | Gateway生成IDで上書きし、Response/Backend/Hook/Logで同じ追跡ID |
| HTTP-011 | Backend 200/4xx/5xx、業務JSON/HTML/Stream | 業務Response Status/Bodyは許可された安全なHeader加工以外透過 |
| HTTP-012 | DNS失敗/Timeout、Connect拒否、TLS hostname/cert不一致、Read/Write Timeout | Safe 502/504等。Raw Host/Certificate/Provider Errorを返さずRetryしない |
| HTTP-013 | Backend POSTを受信後に接続/Response Timeout | Gatewayが自動Retryしない。Backendで同一業務操作が二回実行されない |
| HTTP-014 | Request BodyがRoute max_body_bytes未満/一致/超過 | 許可範囲を通過。宣言値と実受信値の両方で上限を守る |
| HTTP-015 | HTTP/1.1 Keep-Alive、再利用接続、並行要求 | Request ID・Identity・Permit・Bodyが要求間で混ざらない |
| HTTP-016 | HTTP/2多重化とHeader/Body framing | 採用範囲で要求間状態を分離。HTTP/1との差を記録し未対応要素を明示 |
| HTTP-017 | ClientがResponse開始前/後に切断 | 前者は不要な上流送信を止める。後者はStatus差替えせず接続終了/Log |
| HTTP-018 | Expect: 100-continue、空Body POST、HEAD | HTTP相互運用性を契約と照合。Bodyなし要求で大きなBodyをBufferしない |
| HTTP-019 | SSEで複数Event/Comment/空行/大きな間隔を流す | Event bytes/orderを業務解釈・改変せず透過。長時間保持とidle timeout/Disconnectを確認 |
| HTTP-020 | WebSocket Upgrade、双方向Frame、ping/pong、Close、途中切断 | 明示許可RouteとOriginのみ接続。Frame/Closeを破壊せず、再接続/終端/同時枠を測る |

## OIDC ログイン

| ID | 前提・入力 | 期待結果 |
|---|---|---|
| OIDC-001 | 設定済Providerを省略/指定してGET /auth/login | 固定Providerを選択し、Code+PKCE S256のAuthorization Requestへ302 |
| OIDC-002 | 未知Provider、空/過大/重複Query | 400等で拒否。任意Issuer/Endpointへ接続しない |
| OIDC-003 | return_toが許可SPA相対Path、既定値 | 許可値を保存し、認証後にそのPathへ戻る |
| OIDC-004 | return_toにhttps://evil、//evil、backslash、userinfo、fragment、query、%2f、dot segment | 入口で拒否。認証後もOrigin外へRedirectしない |
| OIDC-005 | 同時複数Tabで別state/nonce/verifier | 各試行が独立し、正しいBrowser Cookieと対応する試行だけ成功 |
| OIDC-006 | state/nonce/verifierを複数回生成 | 予測不能で相互・時刻・Principal間に再利用がない |
| OIDC-007 | Authorization Requestを観測 | code_challenge_method=S256、登録redirect_uri、必要scope、固定Client。Client Secret/verifierなし |
| OIDC-008 | 正常Code Callback、正しいBrowser binding | Code一度だけ交換し、ID Token検証後にSessionを発行し、安全なPathへ302 |
| OIDC-009 | state欠落/空/不正文字/過大、Code欠落/空/過大 | Callback入口で拒否。IdPへ交換しない |
| OIDC-010 | 別Browser/別Tab Cookie、Cookie欠落、試行TTL切れ | Session未発行。試行値をLogへ出さない |
| OIDC-011 | 同一stateを並行/連続再送 | 最大1要求だけが状態を消費し、残りは拒否 |
| OIDC-012 | 2件の事前登録IdPで、認証を開始したProviderとコールバックURLのProviderが一致する場合と異なる場合 | 不一致では401を返し、どちらのIdPにもコード交換を送らない。最初の試行は正しいURLで完了できる。両方のIdPでログインでき、同じsubjectでも発行元が異なれば別Principalになる |
| OIDC-013 | ユーザーがIdPでCancel/errorを返す | 明示したlogin_cancelled応答。Session/Cookieを発行しない |
| OIDC-014 | 署名不正、alg違い/none、未知kid、JWKS不正 | 認証失敗。IdP管理外URLへ鍵取得を試みない |
| OIDC-015 | iss/aud/azp/exp/nbf/nonce違い・期限切れ | 認証失敗。未検証ClaimをPrincipal/表示値に使わない |
| OIDC-016 | 正常RSA RS256、at_hashあり/不一致 | 正常Tokenは受理。不一致は拒否 |
| OIDC-017 | Discovery issuerが設定値と異なる、metadata URLがHTTP/credentialed/unexpected | 起動またはLoginを安全に失敗。任意Redirectを追わない |
| OIDC-018 | IdP接続拒否、TLSエラー、Timeout、5xx、Responseが256 KiB超 | 503系Safe Error。Session未発行、Body/TokenをLogへ残さない |
| OIDC-019 | Token EndpointがRedirectを返す | Redirect先へSecret/Codeを送らず、認証失敗 |
| OIDC-020 | JWKS cache中の正常鍵、Cache期限後Rotation、未知kid、再取得中のDiscovery障害 | 期限内は既存の鍵で検証し、任意URLへFallbackしない。期限後にDiscoveryが503なら更新ロックとトークン交換は0件。セッションは維持され、復旧後の更新でJWKSを取り直し同じ利用者として継続する |
| OIDC-021 | login burst超過、試行Cookie数上限超過、Auth同時枠満杯 | 429/503等。攻撃者由来の無制限IP/keyレコードを生成しない |
| OIDC-022 | callback URL/QueryへCodeやstateを含む正常・異常試行 | URL QueryをAccess/Error/Dependency Logに含めない。Redirect/Cache安全性も確認 |
| OIDC-023 | 2 Providerが同じsub、違うiss。issuer末尾Slash/Case差 | Principalは検証済みiss+subの固定表現。別Issuerを不用意に同一化しない |

## Session・JWT・Refresh・Logout

| ID | 前提・入力 | 期待結果 |
|---|---|---|
| SES-001 | 正常Session JWTと存在するRedis Session Record | iss/aud/exp/typ/alg/kid/Record結合を確認し保護要求を通す |
| SES-002 | JWT改ざん、切詰め、malformed encoding、署名不一致 | 401。Backend/Storageへ送らない |
| SES-003 | alg=none、HS/RSA confusion、typ不一致、token用途違い | 401。固定HS256とbap-session+jwtのみ受理 |
| SES-004 | wrong iss/aud/kid、未知kid、必須Claim欠落 | 401。Keyを推測・外部取得しない |
| SES-005 | exp/absolute_exp/idle境界の直前・一致・直後 | 定義時刻の範囲で期限切れを拒否。失効済みsidを通さない |
| SES-006 | Redis Sessionなし、Record破損、principal/absolute_exp不一致 | 無効Sessionまたは503として拒否。状態を新規作成して救済しない |
| SES-007 | Redis Timeout/Down/Authentication failure | 認証/失効を確認できない保護要求はFail Closed |
| SES-008 | 有効要求でSession idle TTL Touch | Idle期限だけ更新し、absolute expiryを超えて延長しない |
| SES-009 | Cookie発行・Refresh・Logout Cookie削除 | __Host-session; Path=/; Secure; HttpOnly; SameSite=Lax; Domainなし。削除時Max-Age=0 |
| SES-010 | Cookie/JWTをAuth API Request以外のResponse/Backendへ混入 | JWT全文、Refresh Token、sidをBody/Backend Header/Logへ出さない |
| SES-011 | 正常Refresh Token発行SessionのRefresh | Provider契約に従いToken Rotationを暗号化保存し、Sessionのabsolute TTL内でCookieを再発行 |
| SES-012 | Refresh Tokenなし、Session期限切れ、Provider失効 | 安全に再認証を要求。無期限自己延長しない |
| SES-013 | 同じsidのRefreshが競合、ロックの期限切れ、IdPのキャッシュ更新 | ロックとCASで有効な更新は一つだけ。競合は409とRetry-After。期限切れの保持者は新しいロックを解除できず、Discovery・JWKS取得中に更新ロックを保持しない |
| SES-014 | Refresh交換後にIdP Timeoutし結果不明 | 古いRefresh TokenをLoop Retryせず、契約に沿ってSession無効化/再認証 |
| SES-015 | Refresh Responseのissuer/subject/nonce/at_hash不一致 | Sessionを安全に拒否・失効。Claimを更新しない |
| SES-016 | Session削除/LogoutとRefresh CASが競合 | Logout後にRefreshがSessionを再作成しない |
| SES-017 | 正常Logout後、以前コピーしたJWTで再要求 | Store失効確認で拒否。Cookie消去だけを失効証拠にしない |
| SES-018 | Store停止中のLogout | 明確な失敗応答。Cookie削除の見かけでサーバー側失効済みと扱わない |
| SES-019 | Sign Key v1からv2移行、旧鍵あり/なし、複数Replica | 明示された旧kidのみ期限中受理。Replica間鍵不一致は検知・運用失敗として扱う |
| SES-020 | AES-GCM Refresh ciphertextを別sid/別Key/破損値で復号 | AAD/鍵/改ざんに失敗しSessionを通さない。平文Refresh値をRedisへ保存しない |
| SES-021 | GET /auth/me 正常・未認証 | 最小Claim/CSRF/期限/refreshAvailableのみ。no-store。JWTやsidを返さない |
| SES-022 | Auth endpointにunexpected body/transfer-encoding | 400等で拒否し、Bodyを読んで処理しない |

## CSRF・Browser Origin

| ID | 前提・入力 | 期待結果 |
|---|---|---|
| CSRF-001 | 同一Origin、正しいSession-bound TokenでPOST/PUT | 正常処理 |
| CSRF-002 | Token欠落、空、長さ超過、malformed parts/version | 403。業務Backend/Storageに届かない |
| CSRF-003 | Token payload/tag/expiryを変更、期限切れ、先行未来 | 403。定数時間MAC検証をCrypto実装で確認 |
| CSRF-004 | Tokenを別sidへコピー、別鍵世代で利用 | 403 |
| CSRF-005 | Origin不在、null、別Origin、suffix偽装、HTTP vs HTTPS違い | 403。Client Host/X-Forwarded値だけで期待Originを決めない |
| CSRF-006 | Sec-Fetch-Site cross-site/cross-origin/same-site/same-origin/none/欠落 | 実装契約に一致。許可したSame-Originだけ通す |
| CSRF-007 | GET/HEAD/OPTIONSに副作用がないこと | 状態変更を行わない。Cookie Sessionの安全性に依存したGET mutationを作らない |
| CSRF-008 | POST/PUT/PATCH/DELETE各RouteでToken/Originを欠落 | Auth必須Routeは拒否。Hook/Backend/Storageに届かない |
| CSRF-009 | Refresh/LogoutにToken/Originを欠落・改ざん | 拒否。CSRF検証前に状態を変更しない |
| CSRF-010 | 正当なcross-site OIDC Callback、同時試行 | 通常CSRF Origin拒否で壊さず、state/nonce/PKCE/Browser bindingで検証 |
| CSRF-011 | Credential付きCORSのOrigin=任意/複数/Null | Wildcard+credentialsを許可しない。未許可OriginへCredential応答を出さない |
| CSRF-012 | Cookie SameSite=LaxのTop-level OIDC Redirect/Callback | Browserで正規フローが成立し、Cookie属性を緩めず使える |
| CSRF-013 | ログインURLを攻撃者起点で呼び、被害者を攻撃者Accountへ結合 | stateとBrowser Cookieが一致しないCallbackを拒否 |

## ID・Route・Header境界

| ID | 前提・入力 | 期待結果 |
|---|---|---|
| ID-001 | 未認証ClientがX-Authenticated-User/Issuerを設定 | Request Header境界で除去し、公開Routeにも偽Identityを渡さない |
| ID-002 | 既知予約Headerの大小文字違い、重複、複数行 | 大小文字に関わらず全て除去。曖昧な単値情報は入口拒否 |
| ID-003 | x-storage-*, x-bap-*, X-CSRF-Token, X-Request-Id, Forwarded群を偽装 | Gateway生成の値のみBackend/Providerに届く |
| ID-004 | Gateway Cookie/IdP Cookie/AuthorizationをClientから送る | Gateway SessionはBackendへ行かない。Authorization/CookieはRoute allowlistどおり |
| ID-005 | Route許可Cookieを複数・複雑な値で送る | allowlist名のみ正しく再構成し、他Cookieを消す |
| ID-006 | Routeでforward_authorization=true/false | Falseは除去、Trueだけを明示転送。Proxy-Authorizationは常に除去 |
| ID-007 | Backend ResponseにGateway予約Headerを設定 | Responseから除去 |
| ID-008 | Backend Responseに複数Set-Cookie、__Host-session/__Host-bap-* | Gateway予約Cookieを除去し、許可される通常Cookieは保持 |
| ID-009 | Backend ResponseのX-Authenticated-*、x-storage-*、x-bap-* | Clientへ戻さない |
| ID-010 | X-Forwarded-Host/Proto/ForやForwardedをClientが偽装 | Backendへ設定済PUBLIC_ORIGIN等から固定値を再生成。偽値を残さない |
| ID-011 | Gateway Service Tokenを通常API、Browser、公開Logへ漏らそうとする | Backendへの内部認証用途だけ。Client/Storage/Hook別用途と混同しない |
| ID-012 | Authenticated routeで正常JWT | Principalは検証済issuer+subjectから生成し、Application User/Email/Roleを推測しない |
| ID-013 | 複数Issuerで同じsub、同じIssuerで異なるsub | 主体を別々に分離し、メール一致で自動統合しない |
| ID-014 | WebSocket Upgrade許可/不許可Route、Origin正/偽 | 許可Routeと固定OriginのみUpgrade。Session/CSRF方針を確認 |
| ID-015 | BackendからProxyへRedirect/絶対URL/Set-Cookie | Redirectを意図せず追わず、Gateway Credentialを転送しない |

## File ID・Object Key

| ID | 前提・入力 | 期待結果 |
|---|---|---|
| KEY-001 | File ID長1、128、文字集合英数/_/- | 受理し同じ入力を認可とKeyへ渡す |
| KEY-002 | 空、長129、slash、backslash、dot、percent、NUL、制御文字、Unicode | 400 invalid_file_id等で入口拒否。Hook/Storageへ届かない |
| KEY-003 | %2f、%5c、%25、二重Encode、末尾dot segment | Path/FileId境界で拒否。decode回数の差で別Objectを選ばない |
| KEY-004 | 同Namespace+FileIdを繰返し計算、Language間Vector | 同一64-lowercase-hex Key |
| KEY-005 | Namespace/FileIdの境界結合例、domain separation | 異なるField境界やPrincipal/Object domainで同Keyにならない |
| KEY-006 | User ID、Filename、Client指定Pathを異ならせる | Provider KeyはFileId+configured Namespaceだけから決まる |
| KEY-007 | Namespace変更・Version違い | 新Key移行を暗黙に行わず、移行対象として明示 |
| KEY-008 | Object Keyのみ知る未認証/他Principal | Keyは認可を代替せず、Authz Hookなしでアクセス不可 |

## Authorization Hook

| ID | 前提・入力 | 期待結果 |
|---|---|---|
| HOOK-001 | Upload/GET/HEADを許可 | 固定URLへPOST、Content-Length 0、Bodyなし、Query/JWTなし |
| HOOK-002 | Hook HeaderのPrincipal/FileId/operation/Request ID/Service Token | Gateway検証値だけを固定名で送る。HEADはdownload |
| HOOK-003 | Hook 200/204 | 許可後のみProviderへ送信 |
| HOOK-004 | Hook 403/404 | 利用者へ規定403/404。Provider request数=0 |
| HOOK-005 | Hook 401、その他2xx、3xx、4xx、5xx | 503 contract error等で拒否。401を利用者Login失敗に変換しない |
| HOOK-006 | Hook Redirect to public/metadata/other internal Host | Redirect追跡なし。二次送信なし |
| HOOK-007 | Hook DNS/Connect/TLS/Timeout/Reset | 503 fail closed。Storageへ送らない |
| HOOK-008 | Hook Body/Set-Cookie/Locationに任意データ | 解釈・Client反射・Provider転送しない。Body上限/破棄契約を確認 |
| HOOK-009 | Hook同時枠満杯 | authorization_busy等で拒否。無制限Task/接続を作らない |
| HOOK-010 | App Hookを悪意ある外部Requestが誘導 | URL/Host/PortはConfig固定。FileId/Header/Queryから動的接続先を作らない |
| HOOK-011 | 認可拒否前の大きいUpload | 形式/サイズを先に検証。Hook許可前にBodyをStorageへ送らない |
| HOOK-012 | 認可を同じFile IDに並行要求 | 条件付きPUTで上書き防止。Hook Allowを一回性の保証としない |

## Upload と Provider

| ID | 前提・入力 | 期待結果 |
|---|---|---|
| UPL-001 | 有効Session、CSRF、Allow Hook、長さ内の通常Raw Body | 認証→CSRF→Rate→Hook→Permit/Counter→署名済みStreaming PUTの順序 |
| UPL-002 | 0 byte、1 byte、Upload上限-1/一致 | Content-Length必須。0 byte/上限一致を正常処理 |
| UPL-003 | 上限+1、宣言長の早期判定 | 413。Hook/Provider/Storage日次Countを増やさない |
| UPL-004 | Content-Length欠落、Transfer-Encoding only | 411等で拒否。全Body Buffer化や曖昧送信をしない |
| UPL-005 | Content-Lengthと実Bodyが短い/長い | Commit扱い/Completionなし。余剰転送拒否、Length mismatch記録 |
| UPL-006 | Content-Length数値不正/overflow/重複 | 400等で入口拒否 |
| UPL-007 | Content-Encoding、multipart/form-data | 415等で拒否。自動展開・multipart解釈しない |
| UPL-008 | UploadにQuery、Range、method違い | Query/Rangeを拒否、GET/HEAD以外は405 |
| UPL-009 | CSRF/Origin不正、無効JWT、認可Hook拒否 | Body/Provider未送信。カウンター計上点が契約どおり |
| UPL-010 | Provider Request Header/path | Object key、Host、Content-Length、application/octet-stream、If-None-Match:*、Provider署名を確認 |
| UPL-011 | Provider成功: Azure 201、S3 200かつBody完了 | Clientへ統一された201/論理Location/空Body。Commit=true |
| UPL-012 | Provider 2xxだが非Commit status、途中Body/Response欠落 | 保存成功と判定しない。201/Completionを生成しない |
| UPL-013 | Existing object: 409/412/PreconditionFailed | 上書きせず安全Statusへ正規化。別File ID自動発行/Retryなし |
| UPL-014 | Storage 401/403/404/429/5xx/Redirect/不正XML | Safe契約へ正規化。Body/XML/Host/Key/CredentialをClientへ返さない |
| UPL-015 | Slow Client, Slow Provider, backpressure | 上流速度が受信より速くならず、Body全体のRAM/無制限Disk Spoolがない |
| UPL-016 | Client cancel before upstream/during upload/after provider commit | 可能な範囲で未送信/未完了上流を閉じる。Commit後の結果不明を断定しない |
| UPL-017 | 同一File IDの同時PUT | 条件付きPUTにより最大一つだけCommit。既存Object bytes不変 |
| UPL-018 | Transfer中Body byte counterの整数上限付近 | 加算overflowで安全に中断し、Permit解放・Commitなし |
| UPL-019 | 1MiB/50MiB等、Fileサイズを段階増加 | 固定同時数でRSSがFile全体に比例しない。Memory budgetは事前に選定 |
| UPL-020 | Azure signature canonical string/vector、0 length | 独立Vector/実Azurite/実Azureで署名対象とLength canonicalization確認 |
| UPL-021 | S3 SigV4 canonical request, Region, path-style/virtual-host, session token | Published Vectorと実MinIO/AWSでSignature/host/path/query整合 |
| UPL-022 | Host, Query, Cookie, x-amz-*, x-ms-*をClientから偽装 | Provider Requestを新規構築し、Client値を署名/認証へ混ぜない |
| UPL-023 | SigV4 UNSIGNED-PAYLOADを拒否するBucket Policy | 明示された設定エラー/403。Payload署名したと誤認しない |
| UPL-024 | Content-Typeをtext/html、SVG、実行形式と申告 | Provider保存/Downloadは固定安全Header。Active Content実行なし |
| UPL-025 | PUT開始後にDaily上限/Storage concurrency境界を並行競合 | 受付件数がAtomic上限内。拒否分でProvider送信しない |

## Download・HEAD・Range

| ID | 前提・入力 | 期待結果 |
|---|---|---|
| DWL-001 | Owner Allow HookのGET | 署名付きProvider GETのBodyをStreamし、File全体をMemoryへ読まない |
| DWL-002 | 他User/未所有/未完了/存在しないFile Hook拒否 | 403/404契約。Object Bodyが一切返らない |
| DWL-003 | HEAD正常 | 同じdownload認可、Provider HEAD、Bodyなし、GET同様安全Header |
| DWL-004 | HEADとRangeの組合せ | HEAD Range契約を設計決定と照合。未決ならPASSにしない |
| DWL-005 | Range bytes=0-0、先頭、末尾、open-ended、suffix | 有効単一Rangeだけ適切な206/Content-Range/Length |
| DWL-006 | Range開始>終了、overflow、malformed、zero suffix、複数Range | 入口拒否または明示した416/400。全Objectを誤って返さない |
| DWL-007 | 416 Provider response | 必要なContent-Rangeのみ許可してBody/内部Headerを遮断 |
| DWL-008 | Provider 200/206/304/404/416/5xx/Redirect | Safe Status/Body契約。未許可3xx追跡なし |
| DWL-009 | ProviderのContent-Type/Disposition/Cache-Control/Set-Cookie/Locationを悪意ある値へ | Allowlistだけ。固定octet-stream, attachment, nosniff, private/no-store |
| DWL-010 | ETag/Last-Modified/Accept-Ranges/Content-Range | 安全な必要Headerのみ正しく中継し、Header Injection不可 |
| DWL-011 | Objectが0 bytes/大容量 | 0 byte正常、LargeはChunk streamで応答 |
| DWL-012 | GET/HEAD Rangeを同時要求し日次上限に到達 | HEAD count=0、Range GETは要求単位=1、限度超過は429+Retry-After |
| DWL-013 | Authz/Store/Provider障害 | Fail Closed/502/503/504。Cacheから以前の許可応答を返さない |
| DWL-014 | Shared Cache/CDNを経由して同一URLを別Userが再利用 | private,no-storeと配置ポリシーで認可済み内容を共有配信しない |
| DWL-015 | Range境界の不正HeaderとProvider応答長不一致 | GatewayのHeader/Body整合を保ち、他File/余剰Bodyを返さない |
| DWL-016 | Azureの末尾RangeでHEADのETagが古い場合、弱い場合、現在の値の場合 | 古い値ではHEADと署名付き条件GETが各1回、412と空本文。弱い値では502 `storage_metadata_invalid`、GETは0回。現在の値で明示的に再試行すると206となり、長さ・範囲・内容が一致する |

## Completion Hook

| ID | 前提・入力 | 期待結果 |
|---|---|---|
| CMP-001 | Storage Commit成功かつBody complete | 固定version/type/eventId/fileId/size/observedAt/requestIdを有界Queueへ渡す |
| CMP-002 | Provider保存失敗、Length mismatch、Commit status不一致 | 成功通知ゼロ |
| CMP-003 | Hook 200/204 | 成功配送イベントを記録。Client Upload成功を不必要に長く待たせない |
| CMP-004 | Hook 4xx/5xx/Timeout/DNS/TLS/Redirect | 保存成功応答は維持。通知失敗をStorage失敗へしない。Raw Hook Body無視 |
| CMP-005 | Completion Queue満杯/Worker上限到達 | 件数・Task数を有界化し、dropを理由付きLog。永続配送を約束しない |
| CMP-006 | Hook処理後にResponseだけ失われ再Upload | 既存Objectを上書きせずConflict。Event重複はApplication冪等性契約 |
| CMP-007 | Proxy停止/再起動中のQueued Event | Best Effort欠落を許容し、永久再送/Exactly-onceと表示しない |
| CMP-008 | Event schemaの境界サイズ・特殊File ID・unicode不可値 | FileId型の安全値と数値sizeのみ。Credential/Object key/Session/Bodyなし |
| CMP-009 | 実ブラウザーでファイルを選択し、保存は成功、Completion Hookは503 | PUTは201。確認期間が終わると保存済み・通知未確認を表示し、一覧の更新を案内する。更新しても未完了表示の間はダウンロード操作が出ない |
| CMP-010 | 同じイベントIDを持つ完了通知の再送、サイズ違い、別ファイルへの順次・同時通知 | 同じファイル・サイズの再送は204で完了記録は1件。サイズ違いまたは別ファイルは409。別ファイルの競合では204が1件に限られ、もう一方は未完了で取得できない |

## RATE Rate Limit・日次枠・Store

| ID | 前提・入力 | 期待結果 |
|---|---|---|
| RATE-001 | Token Bucket burstちょうど/一つ超過/時間回復 | burst/rate契約どおり、超過429とRetry-After |
| RATE-002 | 同Principalの複数Route、別Route、Pool Rate有効/無効 | キー範囲・共有範囲が設定と一致 |
| RATE-003 | 未認証/public requests | Public固定主体/ログイン専用bucket。Client指定Principal/IPで無制限key作成なし |
| RATE-004 | 悪意ある多数のUser Header/Path/Provider IDs | Limiter Keyを未検証値から作らない。TTL/最大Key増加を監視 |
| RATE-005 | 並行要求でburst/daily max近辺 | Redis Luaの原子判定で上限超過成功がない |
| RATE-006 | UTC日付境界の直前/直後、複数Replicaの時計差 | Redis TIMEを基準に日付切替。各Replicaで別窓にならない |
| RATE-007 | Storage Hook拒否/サイズ不正/queue full/provider failure | 日次枠の計上点を要件どおり。拒否前の副作用を個別確認 |
| RATE-008 | Upload/Download retry、Range複数要求、HEAD | 計上数が要求単位の仕様どおり。HEAD日次Downloadは増えない |
| RATE-009 | Daily max到達 | 429 daily_limitと次UTC境界に基づくRetry-After |
| RATE-010 | Redis停止/Timeout/データ破損 | Rate/Dailyを無制限にせず503。誤って新規枠を付与しない |
| RATE-011 | Redis再接続/復旧、TTL経過 | 正常な再開。古いCounter/Lockが無期限化しない |
| RATE-012 | Prefix/Namespace間で同じPrincipal/Operation | Key空間が分離され、別Application制限を混同しない |

## QUE Concurrency・Queue

| ID | 前提・入力 | 期待結果 |
|---|---|---|
| QUE-001 | Pool max_in_flight=Cを越える通常要求 | Backend実行active<=C。待機無効Routeは速やかに503 |
| QUE-002 | Queue有効、Bodyなし要求、active枠解放 | 待機要求が有限上限内で枠を得て処理 |
| QUE-003 | Queue Q満杯、Q+1要求 | Qを超えない。追加要求は503 queue_full |
| QUE-004 | Queue max_wait境界、枠解放なし | 期限到達で503 queue_timeout。上流へ送らない |
| QUE-005 | Bodyあり/Chunked/Upgrade要求でactive枠満杯 | Queueへ入れず即時503。BodyをBufferして待たせない |
| QUE-006 | 待機中Client disconnect | Queueから除外し、Backendへ送らず、Queue/Permitを解放 |
| QUE-007 | 待機中Session exp前後 | 待機後に期限を再確認。期限後401、Backendへ送らない |
| QUE-008 | 待機中SIGTERM/cancel token | 待機者を終了し、Queue count/active permitを解放 |
| QUE-009 | Upstream connect fail/timeout、downstream write fail、normal end | 全経路でPermitを一度だけ解放 |
| QUE-010 | Response Header到着後もLarge/SSE/WebSocket bodyを継続 | Concurrency枠をBody転送/接続終了まで保持 |
| QUE-011 | Pool RateとPrincipal Rateの同時超過 | 429とRetry-After。Queueへ蓄積し時間後実行しない |
| QUE-012 | Slowloris Header/大量接続/大Header | Ingress制限と最大Activeを適用し、CPU/FD/Memoryを無界増加させない |
| QUE-013 | Global max_active_requests超過、Health request | Global制限とHealth経路の運用契約を確認。Live/readinessを観測できる |
| QUE-014 | Static/Storage/Auth/Backend同時過負荷 | 独立Semaphore/Poolが分離し、Long Streamが全APIを飢餓させない |
| QUE-015 | FIFO/fairnessを主張する場合の継続負荷 | 実装が保証する範囲だけ測る。未定義の公平性をPASS条件へ追加しない |
| QUE-016 | Queue countと実待機Socket/Task/Memory | すべて有限。Queue件数だけでMemory/Connection上限を推定しない |

## STA Static/SPA、Health、Error、Log

| ID | 前提・入力 | 期待結果 |
|---|---|---|
| STA-001 | `/app/` が設定済みのときの `GET /`、静的Assetの取得 | 未認証の `GET /` は既定IdPへ302。有効なSessionで `GET /` すると `/app/` に移る。静的AssetのBody・Length・MIMEが正しい |
| STA-002 | 指定SPA配下のパスをクエリ付きでGET、認証必須APIへの未認証GET | SPAは未認証なら設定済みIdPへ302。ログイン後は元のパスとクエリに戻り、Shellが表示される。認証必須APIはLocationのない401を返す |
| STA-003 | SPA Prefix外、未知Asset、設定外Path | 404。Backend業務Routeへ誤フォールバックしない |
| STA-004 | /static/ traversal、hidden component、dotfile、source map | 404。Root外・隠しFile・.mapを公開しない |
| STA-005 | Static Root配下/途中Symlink、Directory、Race | Symlink逸脱と非通常Fileを拒否。read-only Root前提とTOCTOU残余を記録 |
| STA-006 | Hashed asset name vs non-hashed asset/shell | immutable cacheはhashed assetのみ。Shell/通常Assetはno-cache |
| STA-007 | Static並行上限 | 上限内を配信、超過は503 static_busy。File closeでPermit解放 |
| STA-008 | MIME未知拡張子/HTML/JS/CSS | MIME既定値とContent-Length、nosniff、CSPが安全 |
| STA-009 | Static GET/HEAD/POST | GET成功、HEAD本文なし、POST等405 |
| STA-010 | /health/live GET/HEADとPOST | 最小応答、依存なしのLiveness、HEAD本文なし、不許可Method拒否 |
| STA-011 | /health/ready Redis正常/停止、Shutdown開始 | Redis PING正常時ready。Redis不可/Draining時503 |
| STA-012 | Health過大Query/Header、未認証Cookie/Authorization | 状態詳細・Secret・構成値を返さない |
| ERR-001 | Gateway生成400/401/403/404/405/411/413/414/415/431 | 安定error envelope/code/requestId。秘密値・入力全文なし |
| ERR-002 | Rate 429/Concurrency/Queue/Store/Hook 503 | Retry-Afterが契約上必要な応答に付き、原因区分が混同されない |
| ERR-003 | DNS/Connect/Provider/Backend/Read/Total Timeout | 502/503/504分類。Raw Error/URL/Host/credentialを反射しない |
| ERR-004 | HEADまたはResponse Header送信後にError | 不可能なJSON Body/Status差替えを試みず、Bodyなし/stream closeとLog |
| ERR-005 | Business Backendが404/409/422/500を返す | Proxyが業務意味を独自に改変しない |
| ERR-006 | Error ResponseのRetry-After、Content-Type、Cache | 値は安全な生成値。認証応答にprivate dataをcacheしない |
| ERR-007 | 同時複数要求のRequest ID | ID/Context流用なし。対応LogとResponseが一対一 |
| ERR-008 | Reject/Client close/Storage errorのLogs | Access結果は追跡できるがToken/Cookie/Code/Raw Path/Query/Body/Principal/Secretなし |
