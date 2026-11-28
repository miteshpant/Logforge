# Security Policy

## Reporting a vulnerability

Please **do not** report security vulnerabilities through public GitHub
issues, discussions or pull requests.

Report privately through GitHub: the repository's **Security** tab →
**Report a vulnerability**
(<https://github.com/miteshpant/logforge/security/advisories/new>). The same
address is in `/.well-known/security.txt` on the API and both UIs.

Include what you can:

- the affected component (API, UI, admin UI, ingestion, detection, Helm
  chart, ...) and version (`/health` reports it);
- steps to reproduce or a proof of concept;
- the impact as you see it, and any suggested fix.

## What happens next

| Step | Target |
|---|---|
| Acknowledgement | 3 business days |
| Triage: confirmed or not, and a severity (CVSS 3.1) | 10 business days |
| Fix released, critical | 14 days from triage |
| Fix released, high | 30 days |
| Fix released, medium | 90 days |
| Fix released, low | next minor release |

We keep you informed along the way, credit you in the advisory and the
changelog unless you prefer otherwise, and publish a GitHub security advisory
(with a CVE where it applies) when the fix is out.

**Coordinated disclosure:** please give us 90 days from your report, or until
the fix is released if that's sooner, before publishing details. If a fix
will take longer, we'll say why and agree a date with you.

## Scope

In scope: the code in this repository and the images the release workflow
publishes: API, tenant UI, admin UI, migrations image, Helm chart, scripts
and detection content.

Out of scope:

- deployments that keep the development defaults the docs say to change
  (default passwords, no TLS, `ENVIRONMENT=development`);
- vulnerabilities in third-party dependencies with no demonstrated impact on
  Logforge (report those upstream; we track them with `npm audit` and Trivy in
  CI);
- denial of service by volume, social engineering, physical attacks, and
  findings from automated scanners without a demonstrated impact.

## Safe harbor

Research done in good faith under this policy is authorized: we won't pursue
or support legal action against you for it. Good faith means testing only
your own deployment (never someone else's), not accessing or keeping other
people's data beyond what proves the issue, not degrading anyone's service,
and reporting to us privately first.

## Rewards

There is no paid bug bounty yet. Reporters are credited in the advisory and
in a hall of fame in this file. A paid program is part of the
[enterprise plan](docs/ENTERPRISE_PLAN.md#phase-0-foundations-for-a-commercial-product).

### Hall of fame

Nobody yet; be the first.

## Supported versions

Security fixes go to the latest minor release, and to the previous one for
three months after a new minor ([docs/releases.md](docs/releases.md#supported-versions)).

## Deployment notes

The Docker Compose stack in `infra/docker/` ships with **development-only
default credentials** (ClickHouse, MinIO, etc.). Before exposing Logforge
beyond localhost you must:

- Change all default passwords in `infra/docker/compose.yml` / `config/`.
- Set `JWT_SECRET`, `CLICKHOUSE_PASSWORD` and `MINIO_SECRET_KEY` to strong
  values: outside development (`ENVIRONMENT` other than `development`) the API
  refuses to start without them or with a known default.
- Set `LOGFORGE_SECRETS_KEY` (integration secrets, required outside
  development) and `LOGFORGE_SECRET_KEY` (notification-channel credentials).
- Put the API and UIs behind TLS.

The threat model and the controls CI enforces are in
[docs/security.md](docs/security.md).
