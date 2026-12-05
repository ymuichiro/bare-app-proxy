# Security status

BareAppProxy has passed local build and emulator regression checks. The release assessment tracks remaining dependency and deployment checks in the [requirements matrix](docs/REQUIREMENTS-MATRIX.md). Keep the demo identity provider, fixture backend and storage emulators on the local test network.

## Boundaries

Authentication ends at the proxy; application authorization remains in the backend. The backend must authenticate `X-Bap-Service-Token` and accept requests only through the designated private network. Merely having an identity header is not authentication.

Session JWTs, refresh tokens, authorization codes, cookies, file bodies and raw query strings are excluded from the proxy's own logs. Do not enable verbose dependency/ingress logs that contain them. The deployment's log collector is still an independent trust boundary.

Server-side credentials are referenced through environment variables. `.local/` is local demo state and must not be committed or distributed. No real cloud credential is included. Local generated certificates are not production certificates.

The storage key hash is neither authorization nor encryption. Every access must pass the application hook. Downloads are attachment-only. Application content validation, antivirus, archive expansion and safe previews are outside this product.

## Before a public release

- Verify the release commit in CI and review current dependency, image and license inventories.
- Test with actual OIDC providers, Azure Blob and AWS S3 in dedicated nonpublic test resources.
- Verify header injection, session revocation, OIDC/CSRF failures, queue cancellation and memory budgets.
- Review HTTP/2/WebSocket behavior, slow clients, ingress buffering, TLS/Secret isolation and shutdown.
- Enable and verify GitHub private vulnerability reporting for the public repository.

## Reporting a vulnerability

The planned reporting channel is GitHub private vulnerability reporting. Once enabled, use **Report a vulnerability** on the repository's [Security Advisories page](https://github.com/ymuichiro/bare-app-proxy/security/advisories). Keep secrets and sensitive vulnerability details out of public issues.

The repository owner is responsible for enabling and verifying this channel for the public repository. [GitHub's setup instructions](https://docs.github.com/en/code-security/how-tos/report-and-fix-vulnerabilities/configure-vulnerability-reporting/configure-for-a-repository)
