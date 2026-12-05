# 依存関係と配布イメージの監査

## 確認した成果物

- コミット `32d718ee02586dc695ff14b002965f93bbbed441` の `Cargo.lock`。SHA-256は `3c7b48c6f47349575124a4f4208afcd09afbd77eae392e9428b5d0de2da65382`。配布用イメージ内の `/app/build/Cargo.lock` と一致した。 [ロックファイル](../../Cargo.lock)
- 同コミットの配布用Linux ARM64イメージ（Debian 12.15）。DockerイメージIDは `sha256:9a70250dfe5fb41b3de0f276cce12cc4e16fbf9155293d600953d15c2d19ee05`。2026-11-19 13:02 UTC更新のTrivyデータベースでOSパッケージを監査した。監査結果 `trivy-os.json` のSHA-256は `9d95b2e03a209d667e7d9f754e812d000358504c2b3930b8816cc8051e8bcf73`。
- アップロード処理の修正後に再ビルドした配布用ARM64イメージでも、`dpkg-query -W` の一覧を照合した。ソート済みパッケージ一覧のSHA-256は両イメージで `4186bcd8be8ab9d89b65242d79a6e8c697c22690a9a497f15ff3afc2cb92fe42` と一致した。
- HTTP受信期限を追加した配布用ARM64イメージでも、同じパッケージ一覧のSHA-256を確認した。Rustの依存バージョンと関係は同じで、`pingora-core` 0.9.1を同梱したソースからビルドする。 [同梱ソースの出典](../../vendor/pingora-core/BARE-APP-PROXY.md)
- HTTP/2のヘッダー受信期限を追加した候補も、コミット `844b32f` と同じRust依存バージョンを使う。`h2` 0.4.20は同梱ソースからビルドし、配布用イメージにMITライセンスを収録する。 [同梱h2の出典](../../vendor/h2/BARE-APP-PROXY.md)
- 上流応答待ちの修正後も、配布用Linux ARM64イメージのパッケージ一覧は同じSHA-256だった。イメージに含めた `Cargo.lock` はソースと一致し、SHA-256は `e76ae5a41dca1198347c6d5f932eecd09c73b9f79963911c094605c68e36d7e5`。
- 候補 `9e56f96` のLinux AMD64配布用イメージは `sha256:172af71642322bfabbe5e43cb026e83629c81eaa51a07fc1a6a05fdeb5410c2e`。同じビルド入力で作ったLinux ARM64配布用イメージは `sha256:69e3ecdbd58fef2337834bfe2191b6a8785d1d190846af3565a42ff12d6ccead`。AMD64版も同じ `Cargo.lock` と同梱3クレートのライセンス原文を確認した。

## Rust依存関係

以下は初期候補の監査記録。現行候補のRSA対応は [OIDCのRSA依存関係更新](#oidcのrsa依存関係更新) を参照。

`RUSTSEC-2023-0071` の対象として `rsa` 0.9.10が残る。`openidconnect` 4.1.0はRSA 0.9系を指定している。RustSecが示す修正版は0.10.0以降で、現行のバージョン範囲に収まらない。2026-11-20 JST確認時点で、上流の更新PRはオープン。GatewayではRS256公開鍵を使ってIDトークンを検証する。公開判定では、指摘が対象とするRSA秘密鍵処理を配布構成で使うか確認する。 [RustSec](https://rustsec.org/advisories/RUSTSEC-2023-0071.html) · [公開済みクレート](https://docs.rs/crate/openidconnect/4.1.0) · [上流の更新PR](https://github.com/ramosbugs/openidconnect-rs/pull/214)

2026-11-20 JSTに候補 `9e56f96` の `Cargo.lock` を `cargo-audit` 0.23.0とRustSecデータベース `074ea9a` で再監査した。脆弱性の指摘は上記1件。保守終了の通知は次の3件だった。

| クレート | 依存元 | 通知 |
|---|---|---|
| `chrono` 0.4.42 | Gateway、OIDC、Pingora | [RUSTSEC-2026-0543](https://rustsec.org/advisories/RUSTSEC-2026-0543.html) |
| `derivative` 2.2.0 | Pingoraのビルド時に使う手続きマクロ | [RUSTSEC-2024-0388](https://rustsec.org/advisories/RUSTSEC-2024-0388.html) |
| `unsafe-libyaml` 0.2.11 | Pingoraの `serde_yaml` 経由 | [RUSTSEC-2024-0449](https://rustsec.org/advisories/RUSTSEC-2024-0449.html) |

Gatewayの起動経路はTOMLを読み、組み立てた `ServerConf` を `Server::new_with_opt_and_conf` に渡す。 [Gatewayの起動処理](../../src/main.rs) · [Pingoraのサーバー初期化](../../vendor/pingora-core/src/server/mod.rs)

`cargo tree --locked --edges normal` の対象をLinuxに絞ると、ライセンス欄を確認できた依存クレートはバージョン別にAMD64で327件、ARM64で326件。差分の1件はAMD64向けの手続きマクロ `curve25519-dalek-derive`。

## 配布用のライセンス収録

配布ビルドは対象プラットフォームの `cargo metadata --locked` から通常・ビルド依存をたどる。クレートが配布するライセンス原文と著作権・NOTICEファイルを `/app/build/licenses/rust/` に収録する。`index.json` にはクレートのバージョン、宣言ライセンス、ファイルの相対パスとSHA-256が入る。クレートに原文がなければ、版を固定した上流原文を使う。どちらも欠ける場合は配布イメージのビルドが失敗する。 [収集スクリプト](../../scripts/collect-rust-notices.py) · [上流原文の出典](../../scripts/rust-notices/README.md)

最新版のLinux ARM64配布イメージから356クレートの635ファイル、AMD64配布イメージから357クレートの637ファイルを取り出し、全ファイルのSHA-256と対象の `Cargo.lock` を照合した。両イメージで実行ユーザーはUID 10001。収集に使うPythonはビルド段階で使用する。OSパッケージ91件の名前と版は、各アーキテクチャで下記の `9e56f96` の監査対象イメージと一致した。

## Debianパッケージ

2026-11-20 JSTに候補 `9e56f96` の配布用2イメージをTrivy 0.76.2で再監査した。データベースの更新日時は2026-11-19 13:02 UTC。パッケージ名のアーキテクチャ接尾辞を除くと、両イメージでOSパッケージ91件の名前と版が一致した。指摘のCVE、パッケージ、版、重大度も一致し、各イメージでCritical 1、High 37、Medium 104、Low 89、Unknown 14だった。

| イメージ | 監査JSONのSHA-256 |
|---|---|
| Linux ARM64 | `438be03804f91a82c8b8ef7bcb50f6457aac30fdb201e4310045477c198eca7f` |
| Linux AMD64 | `7f23243b081108477f40e017c14828302f0d707e6ad11703a3db7f2279a07dfe` |

TrivyのHigh 37件は、次の10件のCVEと複数のバイナリパッケージの組み合わせ。2026-11-20 JSTに確認したDebian Security Trackerでは、Bookwormの10件はいずれもオープンで、修正版の記載は確認できなかった。 [Debian Security Trackerのデータ](https://security-tracker.debian.org/tracker/data/json)

| ソースパッケージ | CVE | 代表パッケージの確認版 | Trivyの件数 |
|---|---|---|---:|
| pam | CVE-2025-6020 | `libpam0g` 1.5.2-6+deb12u2 | 4 |
| ncurses | CVE-2025-69720 | `libtinfo6` 6.4-4 | 3 |
| systemd | CVE-2026-16742 | `libsystemd0`・`libudev1` 252.39-1~deb12u2 | 2 |
| gzip | CVE-2026-41992 | `gzip` 1.12-1 | 1 |
| util-linux | CVE-2026-53613、CVE-2026-53615、CVE-2026-78410 | `util-linux` 2.38.1-5+deb12u3 | 24 |
| acl | CVE-2026-54369 | `libacl1` 2.3.1-3 | 1 |
| zlib | CVE-2026-85091 | `zlib1g` 1:1.2.13.dfsg-1 | 1 |
| perl | CVE-2026-9538 | `perl-base` 5.36.0-7+deb12u4 | 1 |

Critical 1件の `CVE-2023-45853` はMiniZipが対象。Debianの追跡情報によるとBookwormの `zlib1g` はそのコードをビルドしていない。両イメージの `zlib1g` のパッケージファイル一覧も照合した。 [DebianのCVE情報](https://security-tracker.debian.org/tracker/CVE-2023-45853)

Linux ARM64配布イメージを読取専用で起動した前回の試験では、プロセスに読み込まれた共有ライブラリは、動的ローダー、`libc`、`libm`、`libgcc_s`、`libssl.so.3`、`libcrypto.so.3`だった。今回のLinux AMD64配布イメージも読取専用で起動し、AzuriteとMinIOの両試験で、実プロセスがUID 10001、有効なLinuxケーパビリティ0、`NoNewPrivs=1` であることを確認した。公開時には、配布するイメージと監査対象の一致を確認し、残る指摘の適用性と対応方針を確定する。

## 候補 e5504cb の指摘と実行経路の照合

2026-11-21 JSTに、候補 `e5504cb83fe9ecb129d8312556d4ce437e28ec4a` と配布用Linux ARM64・AMD64イメージを照合した。両イメージは、依存関係のビルドキャッシュを再利用する一時Dockerfileでビルドした。配布ステージは版管理されているDockerfileと同じで、再コンパイルしたプロキシのソースと依存設定は候補のコミットと一致している。候補の `Cargo.lock` と両イメージの `/app/build/Cargo.lock` のSHA-256は `e76ae5a41dca1198347c6d5f932eecd09c73b9f79963911c094605c68e36d7e5` だった。

| 配布用イメージ | イメージID | `/app/build/licenses/rust/index.json` のSHA-256 |
|---|---|---|
| Linux ARM64 | `sha256:b5be5b0047e03d0299923792510ea3be9bbdd00dc7250f92e9195c172f6d425b` | `cbb191c0f2e71065366df8adc2edbe48372664fd423675841d2bbf3ed2909c05` |
| Linux AMD64 | `sha256:77aa2542a95f133511981ab64a3d6af3e052ee8667c1aad624c27856b4766557` | `ae5d5c4e5f0c180775b950f989f920c5dcbc65f2d8bbb306a2d6abac5f7af2e8` |

### RSAの指摘

両イメージの依存一覧に `rsa` 0.9.10があり、ロックファイル上の導入元は `openidconnect` 4.1.0。ローカルにある両クレートの配布アーカイブも `Cargo.lock` のチェックサムと一致した。RustSecが示す修正版の `rsa` 0.10.0は公開済みで、`openidconnect` の許容範囲は `^0.9.2`。親クレートの更新が必要で、上流のPRは調査時点でオープンだった。 [RustSec](https://rustsec.org/advisories/RUSTSEC-2023-0071.html) · [RSAの公開版](https://docs.rs/crate/rsa/latest) · [OpenID Connectの依存一覧](https://docs.rs/crate/openidconnect/4.1.0) · [上流の更新PR](https://github.com/ramosbugs/openidconnect-rs/pull/214)

指摘の対象はネットワークから観測できるRSA秘密鍵処理。プロキシの認可コード交換と更新トークン交換では、IdPのJWKSから取得した公開鍵でRS256のIDトークンを検証する。依存側のRS256実装も `RsaPublicKey::verify` を呼ぶ。プロキシ自身はセッションをHS256で署名し、TLSのサーバー鍵はOpenSSLで扱う。この構成のOIDC経路に、指摘が対象とするRSA秘密鍵処理の呼び出しは見つからなかった。依存バージョンの指摘は、親クレートの更新と、配布時の確認事項として記録する。 [認証実装](../../src/auth.rs) · [TLS起動処理](../../src/main.rs) · [依存側のRSA検証](https://docs.rs/crate/openidconnect/4.1.0/source/src/core/crypto.rs) · [RustSec](https://rustsec.org/advisories/RUSTSEC-2023-0071.html)

### Debianの指摘

`dpkg-query -W -f '${Package}\t${Version}\n' | LC_ALL=C sort` で取り出した91パッケージの一覧は両イメージで一致し、SHA-256は `75fb4d6fd9e7b953cdf9655adef30489a80c7255262debb4b1bc8ef64d639430` だった。前回TrivyがHighと報告した10件について、Debian Security Trackerに記載されたBookwormの版と照合した。調査時点でBookworm向けの修正版は確認できなかった。 [Debian Security Tracker](https://security-tracker.debian.org/tracker/)

| 指摘の対象 | 配布イメージとプロキシの実行経路で確認した点 |
|---|---|
| MiniZip、`CVE-2023-45853` | 両イメージの `zlib1g` はBookworm版。Debianは当該コードをビルドしておらず、配布イメージにも `libminizip` は見つからなかった。 [Debian](https://security-tracker.debian.org/tracker/CVE-2023-45853) |
| `systemd-homed`、`CVE-2026-16742` | `libsystemd0` と `libudev1` は収録されている。対象の `systemd-homed` 実行ファイルは両イメージに見つからなかった。 [Debian](https://security-tracker.debian.org/tracker/CVE-2026-16742) |
| Perlの `Archive::Tar`、`CVE-2026-9538` | `perl-base` とPerl実行ファイルは収録されている。対象の `Archive/Tar.pm` は両イメージに見つからなかった。 [Debian](https://security-tracker.debian.org/tracker/CVE-2026-9538) |
| PAM、ncurses、gzip、util-linux、acl | `pam_namespace.so`、`infocmp`、`gzip`、`mount` と関連ライブラリは収録されている。通常の起動はプロキシの直接実行で、Rustの要求処理から外部コマンドを起動する経路は確認できなかった。対象のPAM・ncurses・acl・blkidもプロキシの動的リンク一覧には現れなかった。 [PAM](https://security-tracker.debian.org/tracker/CVE-2025-6020) · [ncurses](https://security-tracker.debian.org/tracker/CVE-2025-69720) · [gzip](https://security-tracker.debian.org/tracker/CVE-2026-41992) · [util-linux 53613](https://security-tracker.debian.org/tracker/CVE-2026-53613) · [util-linux 53615](https://security-tracker.debian.org/tracker/CVE-2026-53615) · [util-linux 78410](https://security-tracker.debian.org/tracker/CVE-2026-78410) · [acl](https://security-tracker.debian.org/tracker/CVE-2026-54369) |
| Debianの `zlib1g`、`CVE-2026-85091` | 対象の `zlib1g` は収録されている。プロキシの動的リンク一覧には現れなかった。Pingoraの圧縮依存は別の `flate2` → `libz-ng-sys` であり、この確認はDebianパッケージを対象とする。 [Debian](https://security-tracker.debian.org/tracker/CVE-2026-85091) · [ロックファイル](../../Cargo.lock) |

両イメージで `ldd` が示した依存は、動的ローダーと、`libssl`、`libcrypto`、`libgcc_s`、`libm`、`libc`。読取専用、全ケーパビリティ除去、`no-new-privileges` を指定した検査では、UID 10001、有効ケーパビリティ0、`NoNewPrivs=1` だった。この照合は、対象コンポーネントの有無とプロキシの通常の実行経路を扱う。収録されたツールを実行する運用や実環境の権限設定は、公開時の構成と配布物に対して別途確認する。残る指摘の対応方針は公開判定時に記録する。

## 候補 08287c8 の配布イメージの照合

2026-11-21 JSTに、候補 `08287c8` のロックファイルと両配布イメージを照合した。作業ツリーの `Cargo.lock`、コミットの `Cargo.lock`、両イメージの `/app/build/Cargo.lock` はSHA-256 `8385b8ffb5df3cef2354a9ac1fc7f8ad50abe8cb8a63f0a638807e9f7ec089fc` で一致した。イメージのビルド元と候補との差分は検証記録のみ。 [ロックファイル](../../Cargo.lock)

| Linux | ビルド元 | 配布イメージID | `/app/build/licenses/rust/index.json` のSHA-256 |
|---|---|---|---|
| ARM64 | `c4f6e14` | `sha256:6bc92cdbdb59fd17177c949ffbb889c5a20b2fa37a47751be061aa23638e4c30` | `caabbdb0caf4c0c9fa3a4043b1076c75536216b802d5c102954bf1a5a286cb16` |
| AMD64 | `405178f` | `sha256:8fe7609209cd44cd97b2b58af6f53ab4758ddc4d6ac6f369ddfb11f620397b32` | `e866779adee1316c0e409cd99060ae7fc7fc2819674c28ff749604b0f23f2d75` |

両イメージの `/var/lib/dpkg/status` からインストール済みの91パッケージを取り出し、名前と版をソートして比較した。一覧のSHA-256は両方とも `75fb4d6fd9e7b953cdf9655adef30489a80c7255262debb4b1bc8ef64d639430`。以前の監査対象と同じ一覧で、Highに対応した10件はDebian Security Tracker上で引き続きBookworm向けにオープンだった。Criticalと報告されたMiniZipについて、DebianのBookworm向け注記は該当コードをビルドしていないとし、イメージ内にも `libminizip` は見つからなかった。Debianの参照データのSHA-256は `e6972109c33e30be779d561539f66e56b8ad6205ade328721f96217d9269ef8f`。 [Debian Security Trackerデータ](https://security-tracker.debian.org/tracker/data/json) · [MiniZipの指摘](https://security-tracker.debian.org/tracker/CVE-2023-45853)

Rustの一覧はARM64で354件、AMD64で355件。両方に `rsa` 0.9.10があり、ロックファイル上の導入元は `openidconnect` 4.1.0のみ。両クレートの配布アーカイブのチェックサムと、親クレートの `^0.9.2` 指定を照合した。公開済みの修正版 `rsa` 0.10.0はこの範囲外で、親クレートの修正PRはオープン。認可コード交換とセッション更新のIDトークンはRS256公開鍵で検証する。対象となる秘密鍵処理の呼び出しはこの経路で見つからなかった。修正版を許容する親クレートが公開されたら、更新・ログインと両イメージの収録版を再確認する。保守終了通知の `chrono`、`derivative`、`unsafe-libyaml` も両イメージの一覧に含まれる。 [RSAの指摘](https://rustsec.org/advisories/RUSTSEC-2023-0071.html) · [公開済みの親クレート](https://docs.rs/crate/openidconnect/latest) · [更新PR](https://github.com/ramosbugs/openidconnect-rs/pull/214) · [認証実装](../../src/auth.rs)

### 現在リンクしているOpenSSL

両配布イメージのOpenSSLはDebian Bookwormの `libssl3` `3.0.22-1~deb12u2`。Debian Security Tracker上でこの版も対象となる以下の4件を、公開情報、現在のバイナリの動的インポート、プロキシのTLS設定に照合した。バイナリのSHA-256はARM64で `3e6a867edec121aefd6deab541a965d8f793b59bfa14214cdf223f792bf41f73`、AMD64で `785d3249518847afe15111973cb42c822c0b05a5d3d8669999817a5026e8ef9e`。 [DebianのOpenSSL情報](https://security-tracker.debian.org/tracker/source-package/openssl)

| 指摘 | 現在のプロキシで確認した点 |
|---|---|
| CVE-2026-107496 | 対象はCMS暗号化。両配布バイナリの動的インポートとプロキシの処理に該当する直接呼び出しは見つからなかった。 [Debian](https://security-tracker.debian.org/tracker/source-package/openssl) |
| CVE-2026-107493 | 対象のPEM読込APIへの直接呼び出しは見つからなかった。OpenSSLの公開情報によると、TLSでのCA証明書読込は対象条件に該当しない。 [OpenSSLの公開情報](https://openssl-library.org/news/secadv/20261117.txt) |
| CVE-2026-95690 | 対象はDTLS。リスナーと上流接続はTCP上のTLSを使い、DTLSの設定と動的インポートは見つからなかった。 [Debian](https://security-tracker.debian.org/tracker/CVE-2026-95690) · [リスナー](../../src/main.rs) · [上流接続](../../src/transport.rs) |
| CVE-2026-84786 | 対象はDANEを有効にしたTLSクライアント。プロキシに有効化の設定は見つからず、両配布バイナリにDANEの有効化APIへの動的インポートは見つからなかった。 [Debian](https://security-tracker.debian.org/tracker/CVE-2026-84786) |

この記録は配布イメージと通常のプロキシ経路の静的な照合。4件のBookworm向け修正版は確認できず、版による指摘はこの候補の監査結果として記録した。配布候補では使用するOSとTLSの構成で指摘を再確認する。実クラウド入口や運用で追加するコンポーネントは、配置先の構成で評価する。 [公開判定](../REQUIREMENTS-MATRIX.md#公開判定)

## 候補 `efc1a07` の依存関係の再確認

作業ツリーとコミットの `Cargo.lock` は一致し、SHA-256は `8385b8ffb5df3cef2354a9ac1fc7f8ad50abe8cb8a63f0a638807e9f7ec089fc`。ロックファイル上の `rsa` 0.9.10の導入元は、実行時依存の `openidconnect` 4.1.0のみ。公開版と上流の既定ブランチは `rsa` 0.9系を指定し、更新PRは未マージのため、ロックファイルだけでは修正版の0.10.0以上を解決できない。指摘は未解決のまま記録し、修正版を許容する親クレートが公開されたらロックファイル、ログインとセッション更新、両配布イメージを再確認する。 [RustSec](https://rustsec.org/advisories/RUSTSEC-2023-0071.html) · [公開済みクレート](https://docs.rs/crate/openidconnect/4.1.0) · [上流の更新PR](https://github.com/ramosbugs/openidconnect-rs/pull/214)

直結TLSの検査変更後も、ARM64とAMD64の配布バイナリは `libssl3` `3.0.22-1~deb12u2` に動的リンクする。両バイナリの動的インポートには `PEM_read_bio_PrivateKey`、`SSL_CTX_use_certificate_chain_file`、`SSL_CTX_check_private_key` があり、CVE-2026-107493の対象である `PEM_X509_INFO_read*` の直接呼び出しは見つからなかった。AMD64のSBOMは同じコミットのロックファイルと一致し、RustとDebianの計446件を収録する。 [OpenSSLの公開情報](https://openssl-library.org/news/secadv/20261117.txt)

## 候補 `98305e6` の配布用ロックファイル

チェックアウトとコミットの `Cargo.lock`、および `9c8d510` のARM64イメージ `sha256:da085606f91972162c050ac84ce4472fcf4cd68261afda583140ea07e7b5afaf` とAMD64イメージ `sha256:073e201f919e465eeb1190c713ca4427dbb08621b1c089a23718f4909151d926` の `/app/build/Cargo.lock` は、すべてSHA-256 `8385b8ffb5df3cef2354a9ac1fc7f8ad50abe8cb8a63f0a638807e9f7ec089fc` と一致した。導入元は `openidconnect` 4.1.0のみ。最新公開版も `rsa` の許容範囲を `^0.9.2` としており、更新PRは未マージで、`RUSTSEC-2023-0071` は公開判定に残る。 [RustSec](https://rustsec.org/advisories/RUSTSEC-2023-0071.html) · [公開版の依存一覧](https://docs.rs/crate/openidconnect/latest) · [上流の更新PR](https://github.com/ramosbugs/openidconnect-rs/pull/214)

## ローカルとCIで共通のRust監査

`bash scripts/rust-audit.sh` をmacOS ARM64とLinux ARM64で実行した。候補 `1db0645` の `Cargo.lock` のSHA-256は `8385b8ffb5df3cef2354a9ac1fc7f8ad50abe8cb8a63f0a638807e9f7ec089fc`。両環境で取得したRustSec勧告DBのコミットは `55e1c3dfbd834237a05bbbf7b50ba3b5be27b662`。crates.ioインデックスを更新し、両環境でRSAの脆弱性1件、保守終了の警告3件と終了コード1を確認した。 [監査の実行手順](../TESTING.md#rustの依存関係監査)

macOSの対照試験では、指摘のない試験用ロックファイルは0、アーカイブの期待チェックサムを改変した試験は監査バイナリを実行せず2で終了した。個人の `audit.toml` にRSAの除外を置いた試験でも、公開判定用のコマンドは除外を適用せず1で終了した。GitHub Actionsでの実行は最終試験に残す。

候補 `14ab016` から取り出した監査スクリプトと `Cargo.lock` を、エミュレーション環境のDebian Bookworm Linux AMD64でも実行した。Cargo 1.94.1でcrates.ioインデックスを更新し、同じ勧告DBのコミットとロックファイルのSHA-256を記録した。候補はRSAの指摘1件と保守終了の警告3件で終了コード1、指摘のない試験用ロックファイルは0、壊れたロックファイルは解析エラーで2だった。3回とも終了後に一時ディレクトリが残らないことを確認した。

Linux ARM64・AMD64の配布用イメージに含まれる `/app/build/Cargo.lock` をネットワーク遮断下で再照合し、どちらも監査対象と同じSHA-256であることを確認した。両イメージの実行UIDは10001で、`libssl3` は `3.0.22-1~deb12u2` だった。 [配布用ロックファイルのダイジェスト](#候補-98305e6-の配布用ロックファイル)

## Pythonデモ用イメージの依存関係監査

2026-11-21 JSTに、候補 `59fc3c0` の直接依存の固定版と一致するLinux ARM64の既存デモ用イメージ `sha256:d7b82befd9ca2845bc6118e9ffb162b86838da28b3c2213c61d766c40c22ea4a` を照合した。インストール済みPythonパッケージ30件の一覧のSHA-256は `7afc9a7f9359677986fb218e19bda3f7e9245d1805331fdc2cb370a81a7338c7`。GitHub Advisory Databaseのレビュー済みPyPI勧告と照合し、4パッケージで計20件が一致した。 [GitHub Advisory Database API](https://docs.github.com/en/rest/security-advisories/global-advisories#list-global-security-advisories)

| パッケージ | 既存版 | 更新版 | 既存版と一致した勧告 |
|---|---|---|---:|
| PyJWT | 2.10.1 | 2.15.1 | 8 |
| cryptography | 46.0.3 | 50.0.2 | 7 |
| Requests | 2.32.5 | 2.34.2 | 1 |
| Starlette | 0.49.3 | 1.3.1 | 4 |

旧FastAPI 0.120.4はStarletteを0.50未満に制限するため、FastAPIを0.141.1に更新し、Starletteを修正版で固定した。更新後のLinux ARM64デモ用イメージ `sha256:6bbcba599a7a5ce0b91c2b692ebcdd0713af83ea60b7f07d3872426f70326f3f` で `pip check` が通過した。インストール済みPythonパッケージ30件を同じ方法で照合し、一致は0件だった。一覧のSHA-256は `30da26a57a9de72b91fdb2808b6436f53a9ab3fd029c2f166dc37bfba88a07b1`。Python試験ではStarletteの `TestClient` がHTTPXに関する非推奨警告を出した。 [PyJWT勧告一覧](https://github.com/jpadilla/pyjwt/security/advisories) · [cryptographyの勧告](https://github.com/advisories/GHSA-g6cj-pr64-35w5) · [Requestsの勧告](https://github.com/advisories/GHSA-gc5v-m9x4-r6x2) · [Starletteの勧告](https://github.com/advisories/GHSA-82w8-qh3p-5jfq)

Linux AMD64のデモ用イメージ `sha256:1c25c9954b5cfd4e67b75efd91ecb96feda094e619afb3f905236945b7fef7bd` は、インストール済みPythonパッケージの一覧がARM64とバイト単位で一致した。Python試験85件とオフライン検査が通過し、両アーキテクチャのイメージ内ではApplication・IdPの試験19件ずつが通過した。

ARM64とエミュレーション環境のAMD64で、更新済みのデモ用イメージを使った本番用設定テンプレートのローカル受入がAzurite・MinIOの両構成で通過した。認証、更新、ログアウト、SSE・WebSocket、途中切断後の再送および条件付きPUTを確認した。50 MiBのHTTP/2 PUT・GET各2本が同時に実行され、内容のSHA-256が一致し、各試験ファイルの完了イベントを1件ずつ記録した。

### デモ用イメージの再ビルド

監査済みの間接依存22件を `examples/constraints.txt` に固定し、デモ用Dockerfileで両アーキテクチャに対応するPythonベースイメージのダイジェストを指定した。再ビルド時の `pip check` は両アーキテクチャで通過した。Linux ARM64のイメージ `sha256:85fb8cbd6709f447ca1815be0b1a513d63e1fb1d261a7c56b7c463f7416cb9d5` とAMD64のイメージ `sha256:0bec299297256042e4c528d2b8fbdae412a041f3046289968168fd37d24dc38d` は、どちらも監査済みの30パッケージの一覧と一致した。PyPIのレビュー済み勧告との一致は0件だった。

Python試験85件、オフライン検査と、両イメージ内のApplication・IdPの試験各19件が通過した。独立した仮想環境にインストールしたブラックボックス試験用の6パッケージも同じ版となった。制約と異なるcertifiを指定したインストールのドライランは、依存関係の競合として失敗した。

両アーキテクチャでAzurite・MinIOを使った本番設定のローカル受入が通過した。4構成でそれぞれ50 MiBのHTTP/2 PUT・GETを各2本重ね、内容のSHA-256とファイルごとの完了イベント1件を照合した。

## Rust依存関係の再照合

候補 `fff1cfb` の `Cargo.lock` のSHA-256は `8385b8ffb5df3cef2354a9ac1fc7f8ad50abe8cb8a63f0a638807e9f7ec089fc`。RustSecの勧告DB `55e1c3dfbd834237a05bbbf7b50ba3b5be27b662` で再監査し、既知のRSAの指摘1件と保守終了の警告3件を確認した。公開済みの `openidconnect` 4.1.0の制約は引き続き `rsa ^0.9.2` で、RSAを更新する上流PRは未マージだった。 [RustSecの勧告](https://rustsec.org/advisories/RUSTSEC-2023-0071.html) · [公開版の依存一覧](https://docs.rs/crate/openidconnect/latest) · [上流の更新PR](https://github.com/ramosbugs/openidconnect-rs/pull/214)

## Debian 13での配布用イメージ検証

配布用ステージをDebian 13（Trixie）に更新し、ビルド時にベースから継承するパッケージも更新した。ベース変更だけの対照ビルドでは、zlibが修正前の版のままだった。更新ありのLinux ARM64・AMD64の評価イメージはインストール済みOSパッケージ80件が一致し、直前に使ったBookworm版はいずれも91件だった。旧版でHighと報告された10件のうち、下表の5件は両評価イメージでDebianの修正版に一致した。 [Debian Security Trackerデータ](https://security-tracker.debian.org/tracker/data/json)

| Debianソースパッケージ | 修正を確認したCVE | 収録版 |
|---|---|---|
| pam | CVE-2025-6020 | `1.7.0-5` |
| gzip | CVE-2026-41992 | `1.13-1+deb13u1` |
| util-linux | CVE-2026-53613、CVE-2026-53615 | `2.41.5-0+deb13u1` |
| zlib | CVE-2026-85091 | `1:1.3.dfsg+really1.3.1-1+deb13u1` |

評価イメージには `libssl3t64` `3.5.9-1~deb13u1` が入り、プロキシは `libssl.so.3` と `libcrypto.so.3` に動的リンクする。共有ライブラリの解決先にはzlibとzstdも含まれる。Debianの追跡情報ではBookwormと共通するOpenSSLの4件に加え、TrixieではQUIC・AES-GCM-SIV・Suite Bに関する6件がオープンだった。プロキシの設定・実装では当該機能の利用は確認されなかった。配布前には、最終イメージのパッケージと勧告を再照合する。 [OpenSSLのDebian追跡情報](https://security-tracker.debian.org/tracker/source-package/openssl) · [OpenSSLのリリースノート](https://www.openssl-library.org/news/openssl-3.5-notes/index.html)

評価イメージでは、対象候補とRustビルド入力が一致する `9c8d510` の検証済みバイナリと同梱ライセンスをアーキテクチャごとに再利用した。両イメージでUID 10001、全10レイヤーおよび設定CLI各139項目が通過した。ローカルの本番設定では、ARM64・AMD64とAzurite・MinIOを組み合わせた4構成でTLS依存先への接続、認証、セッション更新、切断後の再送、50 MiBのHTTP/2転送を確認した。ビルドを並行した最初の実行では設定CLIの2項目とMinIOの試験用中継の応答待ちが失敗した。ビルドを止めて試験を単独で再実行すると、全構成で通過した。

直結TLSのHTTP/2試験も、ARM64・Azuriteとエミュレーション上のAMD64・MinIOで各55項目が通過した。Dockerfileの静的検査は警告0件だった。

### コミット `1f6f74f` からの配布用ビルド

コミットのクリーンなソースから標準の `docker build --target proxy` で両プラットフォームをビルドした。Rustの通常試験はそれぞれ39件通過し、独立したRedisを必要とする2件はこのビルドでは対象外だった。各バイナリのSHA-256とOSパッケージ一覧は評価イメージと一致した。インストール済みOSパッケージ80件の一覧のSHA-256は `45852d5bd0c239948cee665012ca839749cc63ca146c0650f45fabc2e3ebf38f`。全10レイヤー、コミットラベル、同梱ロックファイル、SBOMを照合し、Rustライセンス収録ファイルのSHA-256もすべて確認した。

| 配布用イメージ | ダイジェスト | SBOM件数 | Rustライセンス収録ファイル |
|---|---|---:|---:|
| Linux ARM64 | `sha256:5c6070041f7e2693accc093407a430d9176ebd0238f756a8d3c2020db1bd9d25` | 434 | 631 |
| Linux AMD64（エミュレーション） | `sha256:ec4bdcc5a0c96e4261b80c242e68930f6a20d50a8c71e124e7abd2993974f5bf` | 435 | 633 |

96 MiB・スワップなしで、Linux ARM64はAzurite、エミュレーション上のAMD64はMinIOを使った。50 MiBのPUT・GET各2本の同時転送と、ストレージ停止からの回復を含む各88項目が通過した。cgroupのピークはARM64で24.1 MiB、AMD64で36.8 MiB。上限到達、OOM、OOM Killはいずれも0件だった。このコミットのRustSec再監査では、既知のRSA指摘1件と保守終了警告3件が残った。

## OIDCのRSA依存関係更新

候補 `ff5a780` は crates.io で公開済みの `openidconnect` 4.1.0のソースを同梱し、RustCryptoの安定版RSA 0.10.0を使う最小限の互換パッチを適用した。公開済みの親クレートはRSA 0.9系を要求する。配布アプリのOIDC設定、認可コード交換、セッション更新の検証条件は既存のものを使う。公開鍵の従来の上限4096ビットを維持し、下限はRSA 0.10の1024ビットを使う。ソースの出典と同梱版を外せる条件は配置元に記載した。 [出典と変更点](../../vendor/openidconnect/BARE-APP-PROXY.md) · [上流の依存制約](https://docs.rs/crate/openidconnect/4.1.0) · [RustSecの勧告](https://rustsec.org/advisories/RUSTSEC-2023-0071.html)

更新後の `Cargo.lock` のSHA-256は `c890206b88185b3e7b747501366e37625b721f3e1658a8b6f10b5c0dc26637cc`。`cargo tree --locked -i rsa` で導入元が同梱 `openidconnect` の1経路で、解決版は0.10.0のみと確認した。勧告DB `55e1c3dfbd834237a05bbbf7b50ba3b5be27b662` では脆弱性の一致が0件となり、監査は終了コード0。保守終了の `chrono`、`derivative`、`unsafe-libyaml` の警告は3件残る。

macOS ARM64のアプリ試験は通常39件、隔離Redisで更新競合を含む2件、Python試験は85件が通過した。同梱OIDCの標準機能で69件のライブラリ試験が通過した。RSA検証、PKCS#1 v1.5・PSS署名、先頭ゼロ付き公開鍵、従来の上限を超える鍵の拒否を含む。上流のライブラリ試験には `reqwest` を参照する箇所があり、デフォルト機能を無効にした単独試験はコンパイルできなかった。アプリはデフォルト機能を無効にした既存の依存指定でビルド・検証した。

Linux ARM64は標準の配布ビルドでRust試験39件が通過した。Azurite・MinIOの本番設定で、認証・セッション更新・50 MiBの同時転送を含む各56項目が通過した。追加のAzurite試験では、無効な発行元・対象・nonce・期限・アクセストークンハッシュ・認可先を拒否し、公開鍵切り替え、複数IdP、HTTP/2の77項目を含む計393項目が通過した。コミットラベルを持つ配布イメージ `sha256:2d5d3abfa1375643d1f3109612c76b9cb2b96bd24bfedf60fa0917a511e17408` で、試験したバイナリとハッシュが一致した。全10レイヤー、SBOMの426項目、同梱ロックファイルとOIDCのMITライセンス原文を照合した。

エミュレーション環境のLinux AMD64では通常のRust試験39件が通過した。試験環境の空き容量が不足したため、この実行では配布用ビルドを中断し、配布イメージ、SBOM、本番設定のローカル受入は確認できなかった。
