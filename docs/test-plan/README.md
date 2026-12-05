# BareAppProxy 包括テスト計画

このディレクトリのケース一覧はテスト計画です。実施結果は日付ごとの記録を参照してください。

ロックファイルと配布用イメージを照合した結果は [依存関係と配布イメージの監査](dependency-review.md) にまとめています。

## 目的

既存の統合要件・基本設計に対し、機能、境界防御、異常系、競合、性能、運用の確認条件を対応付ける。機能が動くことだけでなく、不正入力や依存障害時に誤認証・誤認可・情報漏えい・資源枯渇を起こさないことを検証する。

これは実装変更、実テスト実施、セキュリティ認定の記録ではない。実施時には各ケースの証拠、環境、構成、結果を別途記録する。

## 基準文書と対象

要件の基準は[統合要件・基本設計](../requirements.md)、実装境界は[実装詳細](../IMPLEMENTATION.md)、外部契約は[Application接続契約](../INTEGRATION.md)、設定条件は[設定仕様](../CONFIGURATION.md)、配置条件は[配置ガイド](../DEPLOYMENT.md)とする。元要件のAT-01〜AT-24は受入条件の索引として維持し、この計画のケースIDから参照する。

製品対象はRust/Pingora Proxyと、境界を再現するための最小Fixture・配置構成である。サンプルBackend、IdP、Frontendは契約・統合確認用であり、業務ApplicationやIdPそのものの安全性を保証しない。

## 防御的実装とテスト境界

1. **外部入力は対応する入口で一度検証する。** HTTP Header/Path/Cookie/Method/Body宣言はGateway入口、TOMLと環境変数は起動設定入口、IdP/Redis/Hook/Storageの応答は各外部接続境界、ファイルパスはFilesystem境界で検証する。
2. **検証済みの値は型・構造で内部へ渡す。** 例としてFileId、ByteRange、Incoming、VerifiedSessionを使う内部関数に、同じ不変値の文字種・署名・Path検証を重複させることを受入条件にしない。
3. **時間・状態・データが変わる箇所は再評価する。** Queueから出た後のSession期限、転送中の実Body長、Redis上の現在のSession/Refresh状態、外部応答のStatus、StorageのCommit結果、Shutdown状態は、別の境界または変化後の事実として確認する。
4. **テストは境界での拒否と不変条件を確認する。** 内部全関数で同じ入力を再拒否することをもって安全性としない。内部で新たに外部値を組み立てる場合は、その組立て境界の検証を確認する。
5. **Fail Closedの対象を特定する。** 認証、CSRF、Storage認可、Storeが必要な制限などで依存状態を確認できない場合は許可・無制限化しない。通常Backendの業務Status/Bodyは契約どおり透過し、Proxyが独自判断で業務エラーを変えない。

## テストレベルと証拠

| レベル | 主な対象 | ここで証明できること | ここでは証明できないこと |
|---|---|---|---|
| L1 単体・Property | Rust純粋関数、状態機械、正規化 | 境界関数、Crypto Vector、条件分岐 | Pingora上の実HTTP挙動 |
| L2 契約Fixture | IdP/Backend/Hook Fixture | 送受信契約、Fixtureの拒否条件 | 製品Proxyが実際にその契約を守ること |
| L3 実ProxyローカルE2E | Rust Proxy、Redis、Fixture | Gateway経由のHTTP、認証、認可、状態 | 実クラウド・本番Ingressの挙動 |
| L4 Provider Emulator | Azure/AWS互換のローカルEmulator | 開発時の署名・転送・条件付きPUTの一部 | 実Providerの署名、Consistency、Ingress |
| L5 実Provider/IdP | 非公開の専用Cloud資源 | 実Providerの契約・TLS・結果 | 本番規模の負荷・全構成 |
| L6 配置・Ingress | 選定Azure/AWS配置 | Health、Secret境界、Drain、前段経由の転送 | 他の未検証クラウド構成 |
| L7 性能・耐障害 | 指定Instance/負荷条件 | 指定条件でのメモリ・上限・回復挙動 | 未指定ハードウェアや将来負荷 |
| L8 Security Review | Static/Dependency/Container/動的試験 | 範囲を明記した既知リスク調査 | 完全な無脆弱性や監査認定 |

上位レベルの結果を下位レベルの結果から推定しない。例えば、Azurite/MinIOの成功はAzure/AWS実機のPASSにしない。すべての証跡にレベル、commit、設定、OS/Architecture、Provider/Version、時刻、試験データ、結果を記録する。

## ケースの読み方

- 各ケースはID、前提・入力、期待結果を持つ。条件を変える組合せは各ケース内のパラメータ表で直交させる。
- 正常系は成功結果に加え、他者境界・秘匿Header・ログ・カウンターなどの副作用も確認する。
- 異常系はStatusとerror codeだけでなく、上流/Storage未到達、Permit解放、Counter計上、Body遮断、ログ秘匿まで確認する。
- HEAD、応答Header送信後、Client切断後などBody/Statusを返せない条件では、HTTP仕様上の可能な結果と接続終了・ログを確認する。
- 仕様に合否数値がない性能項目は、勝手に閾値を定めず、未決条件の決定後に試験する。

## 安全性の受入ゲート案

1. 各FR-01〜FR-14とAT-01〜AT-24が少なくとも一つ以上のケースと証跡へ追跡できる。
2. 認証・認可・CSRF・秘密情報・Storage上書き・境界入力・資源上限に関するHigh/Critical影響の未解決Failがない。残余リスクは所有者が明示的に受容し、公開文書に反映する。
3. 正常系で意図した上流だけに要求が送られ、異常系で未認可Storage送信・偽Identity伝播・業務POSTの自動再送がない。
4. Body sizeを増やしても単一転送のRSSが全ファイルサイズに比例せず、同時数・待機数・Bufferが設定上限内であることを測定する。
5. Proxyエラーが秘密情報や上流Raw Errorを返さず、ログも定義した許可項目以外を記録しない。
6. 合否を判定できないケースはPASSにせず、Open/Blockedとして不足する設計決定・環境・証拠を記録する。

## 文書構成

| 文書 | 内容 |
|---|---|
| [01 ユーザーストーリーと機能一覧](01-stories-and-features.md) | 利用者・運用者の目的、FR対応、境界、期待結果 |
| [02 機能テストケース](02-functional-cases.md) | 正常系・異常系、Error Contract、状態と副作用 |
| [03 セキュリティテストケース](03-security-cases.md) | 脅威、攻撃入力、制御点、期待結果、残余責務 |
| [04 性能・信頼性・運用テスト](04-performance-reliability-operations.md) | 有界メモリ、流量、競合、障害、停止、Replica、配置 |
| [05 トレーサビリティと受入基準](05-traceability-and-acceptance.md) | FR/AT/DD対応表、環境マトリクス、証跡様式、未決事項 |

## 実施記録

最新の検証結果は [要件と受入状況](../REQUIREMENTS-MATRIX.md) に記録する。実クラウド・実IdPの受入と課金が発生する試験は、公開ベータ直前の最終工程でまとめて実施する。 [最終テストのチェックリスト](../../TODO_LIVE_TEST.md)

- 2026-11-20 JSTに両エミュレータの回帰試験、設定CLI、Redisの並行更新を検証した。
- 2026-11-18〜19 JSTに初回ローカル検証を実施。AzuriteとMinIOの実Gateway、設定CLI、転送時のRSS、停止、依存関係を確認した。[初回ローカル検証](runs/2026-11-19-local/README.md)
- 2026-11-19 JSTに前回不合格だった末尾Range、SIGTERM時の処理中断、ビルド再現性の回帰検証を実施した。[修正後の検証](runs/2026-11-19-regression/README.md)
- 2026-11-05のソース作成時にFixture、参照ベクトル、構文などを確認した。 [初回ソース作成時の検証](runs/2026-11-05-source/README.md)
