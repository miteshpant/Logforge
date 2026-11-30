# Enterprise access

Single sign-on, user provisioning, custom roles that limit whose logs
someone sees, and the account emails (password reset, invitations, email
verification). Phase 14 of the [platform roadmap](PLATFORM_ROADMAP.md).

![Single sign-on and SCIM](images/sso.png)

## Single sign-on (OpenID Connect)

Settings → Authentication → SSO, or `/v1/sso/providers` (`settings:write`).
Each tenant adds its IdP (Okta, Entra ID, Google Workspace, Keycloak,
Auth0…):

- **Registering Logforge with the IdP:** use the redirect URI
  `<API URL>/v1/auth/sso/callback`. Set `LOGFORGE_API_PUBLIC_URL` when the API
  is behind a proxy, and `LOGFORGE_PUBLIC_URL` to the UI's address.
- **What a provider stores:**
  - its issuer (https only);
  - its client ID and client secret (sealed, write-only);
  - its email domains (at least one);
  - a groups claim and a mapping from groups to tenant roles;
  - a role for anyone no group matches (or none: refuse them).

On the sign-in page, "Sign in with single sign-on" finds the provider from
the address's domain.

How a sign-in works:

1. **To the IdP.** The authorization code flow with PKCE. State, nonce and
   code verifier travel in a signed, ten-minute, HttpOnly cookie.
2. **Back from the IdP.** The code is exchanged for an ID token, which must:
   - be signed by a key in the IdP's JWKS, with a public-key algorithm
     (HS256 and `none` are refused);
   - name the IdP as issuer and Logforge as audience;
   - be unexpired and carry the nonce.
3. **The address.** It must be verified by the IdP (`email_verified`) and in
   one of the provider's domains.
4. **The account.** A new address gets one, active, with a password nobody
   knows. An existing account may only sign in through a tenant's IdP if all
   its roles are in that tenant. Otherwise one tenant's IdP could sign in as
   another tenant's user by asserting their address.
5. **The role.** The highest tenant role its groups map to, else the
   default. Platform roles can't be granted this way. The IdP stays the
   source of the role, so moving someone between groups changes their role
   at their next sign-in, both up and down.
6. **To the UI.** The session reaches the UI in the URL fragment
   (`/login/sso#…`), which browsers never send to a server, so it isn't in
   any access log.

If a sign-in is refused, the sign-in page says why.

## SAML 2.0

For IdPs that only speak SAML, or where the identity team prefers it (ADFS,
Ping, OneLogin, Okta, Entra ID, Google Workspace). Same page, **Add SAML
provider**, or `/v1/sso/providers` with `"protocol": "saml"`. A tenant can have
several providers, OIDC and SAML mixed; each has its own domains.

- **What a SAML provider stores:**
  - the IdP's entity ID (`issuer`);
  - its single sign-on URL (HTTP-Redirect binding, https);
  - its signing certificate (PEM, checked when saved);
  - its email domains, a groups attribute and the group-to-role mapping, as
    for OIDC.
- **Registering Logforge with the IdP:** after saving, the provider shows its
  metadata URL, `<API URL>/v1/auth/sso/saml/<provider id>/metadata`. Give
  that to the IdP, or enter its two values by hand:
  - the entity ID, which is the metadata URL itself;
  - the ACS URL, `<API URL>/v1/auth/sso/saml/<provider id>/acs` (HTTP-POST).
  Each provider has its own entity ID, so an assertion one IdP issues for
  Logforge can't be replayed against another tenant's provider. The IdP should
  sign assertions or responses with RSA-SHA256 or stronger and send the
  address as an `email` (or `mail`, or the Microsoft claim URI) attribute, or
  as an emailAddress NameID.

How a SAML sign-in works (SP-initiated; IdP-initiated sign-ins are refused,
because nothing ties them to the browser):

1. **To the IdP.** An AuthnRequest, deflated into the redirect. Its ID travels
   in a signed, ten-minute, HttpOnly cookie. The cookie is `SameSite=None;
   Secure`, because the IdP posts back from another site.
2. **Back from the IdP.** The response posted to the ACS URL is accepted only
   if all of these hold:
   - It parses with no DOCTYPE or entities.
   - Its status is Success.
   - Its signature, over the Response or the Assertion, verifies with the
     configured certificate. A certificate the document itself carries is
     ignored.
   - Everything below is read from the signed element only, and there must
     be exactly one assertion. A second, unsigned assertion slipped in next
     to the signed one (signature wrapping) is refused rather than ignored.
   - The issuer is the IdP's entity ID.
   - A bearer SubjectConfirmation names this ACS URL as its Recipient,
     answers this browser's request (InResponseTo) and has not expired.
   - The Conditions hold now (3 minutes of clock skew) and the audience is
     this provider's entity ID.
   - The assertion ID has not been used before. Used IDs are kept until they
     expire: in Redis with `LOGFORGE_SAML_REPLAY=redis`, which compose sets
     and which several API replicas need; otherwise in the API process. With
     Redis configured but down, the sign-in is refused rather than left
     unchecked.
3. **Then as OIDC.** The address must be in the provider's domains, and the
   account, role and session work as in steps 4–6 above.

Not yet: signed AuthnRequests, encrypted assertions, single logout, and
certificate rollover. For rollover, update the certificate at the moment the
IdP switches keys.

Tested with a local IdP that signs real responses (`tests/test_saml.py`),
both assertion-signed (Entra ID and Google style) and response-signed (Okta
and ADFS style). It has not yet been tried against each vendor's IdP.

## Just-in-time admin access

Nobody needs to hold `tenant_admin` all the time. Settings → Authentication →
Access, or `/v1/access/elevations`:

1. **Ask.** Any member asks for a role, for some minutes, with a reason (at
   least 10 characters, kept with the request). The tenant's policy sets which
   roles can be asked for (default `tenant_admin`) and for how long (default
   up to 60 minutes, at most 8 hours). A role you already hold can't be
   requested, and neither can a platform role.
2. **Approve.** Another person who holds `tenant_admin` approves or denies it.
   Nobody approves their own request, and a request unanswered for 24 hours
   lapses. A tenant can turn approval off, so a request is granted at once
   but still recorded, or turn just-in-time access off altogether.
3. **Use.** Approved, it is a role assignment with an expiry. Every request's
   permission check drops expired assignments, even ones read from the auth
   cache, so the grant stops exactly at its expiry. Its holder or an admin
   can end it early.

Every step (asked, approved, denied, ended) is a new row in
`access_elevations_mt`, so who asked, why, who approved and when it ended stays
on record. `GET /v1/access/elevations` shows the history: your own requests, or
every request if you are an admin.

## Session policies

`/v1/access/policy` (`settings:write`), or the same page. A tenant admin sets
what every request in the tenant is held to:

| Setting | Effect |
|---|---|
| `max_session_hours` | A session older than this is refused. It counts from the sign-in, not the last refresh: a refreshed token keeps the original sign-in time (`auth_time`). 0 keeps the platform's `SESSION_EXPIRY_HOURS`. |
| `idle_minutes` | A session unused for this long is refused. Last use is kept per process, or in Redis with `LOGFORGE_SESSION_IDLE_STORE=redis` (needed with several API replicas). 0 turns it off. |
| `allowed_networks` | CIDRs that requests, from sessions and API keys alike, must come from. The address is the connection's, or the one a trusted proxy forwards (`uvicorn --proxy-headers --forwarded-allow-ips`), never a header a client sets. Saving a list that excludes your own address is refused, so you can't lock yourself out. |
| `require_mfa` | Password sessions need two-step sign-in turned on. `/v1/auth/*` stays reachable, so people can enrol. SSO sessions (marked `amr=sso`) rely on the IdP's MFA. |
| `elevation` | Just-in-time access: `enabled`, `roles`, `max_minutes`, `require_approval`. |

A refused request gets a 403 that says which rule refused it. The policy is
re-read every 30 seconds. If it can't be read, the last one read stays in
force; a tenant whose policy has never been read gets the defaults (nothing
extra enforced), and the failure is logged.

## Purge on request

For an erasure request (GDPR article 17 and the like): `/v1/privacy/purges`
(`settings:write`). A purge deletes everything a tenant holds about one data
subject.

1. **Plan.** Name the subject with up to 20 identifiers (e-mail addresses,
   user names, user ids, IP addresses) and a reason, such as the request's
   reference. Each identifier needs at least 6 characters: shorter ones would
   match other people's data. The plan counts the matching rows in each table
   and in each archived Parquet day, and lists the cases that mention the
   subject. Nothing is changed.
2. **Approve.** A second person approves; deletion can't be undone, and
   nobody approves their own plan. A plan can also be cancelled.
3. **Run.** In each table with matches, an `ALTER TABLE ... DELETE` runs on
   only the partitions that hold the matches, always bound to the tenant. It
   is a mutation, so the parts are rewritten and the rows are physically gone,
   not just hidden. Each archived day with matches is rewritten without them:
   the day is written to a temporary object, that object is copied back over
   the original, and the temporary object is deleted.
4. **Verify.** `GET /v1/privacy/purges/{id}` counts again. The purge is
   `completed` only when every count is zero and ClickHouse reports the
   mutations done. On a large table that can take minutes, because mutations
   run in ClickHouse's background pool. The record keeps the counts before
   and after.

What matches:
- **Logs:** a line's user, address, message or attributes. In messages the
  identifier must be a whole word, so `dana@acme.test` doesn't match
  `dana@acme.testx`. In attributes it must be an exact JSON string value.
- **Traces:** attributes and status messages.
- **Entities:** the entity, its edges, hourly activity and risk scores.
- **Alerts and security events.**

Reported, not deleted:
- **Cases and their history.** An investigation's record may have its own
  legal basis to be kept; review the listed cases.
- **The audit log.** It records who did what, including the purge.
- **Backups.** They age out with their retention.

The identifiers are personal data too. While a purge is open, its record
holds them sealed with `LOGFORGE_SECRETS_KEY`; once it is completed or
cancelled, only their SHA-256 hashes remain.

## Immutable audit log

The audit log lives in ClickHouse, where someone with database access could
change or delete rows. So every five minutes (`LOGFORGE_AUDIT_SEAL_INTERVAL`)
the API seals each tenant's new audit rows into a **segment**: a JSON Lines
object in the `logforge-audit` bucket (`LOGFORGE_AUDIT_BUCKET`). The bucket is
created with **S3 Object Lock**, and each segment is written in **compliance
mode** for `LOGFORGE_AUDIT_RETENTION_DAYS` (400 by default). Until that date
nobody can delete or overwrite it: not an administrator, not the bucket
owner, not root. This works with AWS S3, MinIO (as in compose) and other
stores that implement Object Lock. If the bucket has no Object Lock, sealing
stops with an error rather than writing segments that only look immutable.

Each segment's first line names the SHA-256 of the segment before it, so the
segments form a chain. `POST /v1/audit/immutable/verify` (`audit:read`, which
the compliance officer role has) walks the chain and reports, per segment:

| Problem | Meaning |
|---|---|
| `altered` | the object doesn't hash to what was recorded when it was sealed |
| `chain_broken` | it doesn't name the segment before it: one was removed, reordered or forged |
| `not_locked` | it isn't under compliance-mode retention |
| `missing` | the object can't be read |
| `database_changed` | sealed rows were changed or deleted in ClickHouse afterwards |
| `unsealed` | ClickHouse has rows in the segment's window that the segment lacks, for example a row written late with an older timestamp |

`GET /v1/audit/immutable` lists the segments and the job's last run, and
`POST /v1/audit/immutable/seal` (`settings:write`) seals immediately. Rows are
sealed once they are two minutes old. Turn the job off with
`LOGFORGE_AUDIT_SEAL_JOB=off`.

## Customer-managed keys

By default a tenant's stored secrets are sealed under the platform key,
`LOGFORGE_SECRETS_KEY`. Those secrets are integration and connector
credentials and SSO client secrets. A tenant can use a key in its own KMS
instead: `PUT /v1/keys` (`settings:write`).

| Provider | `config` | `credentials` |
|---|---|---|
| `aws_kms` | `key_id` (ARN or alias), `region` | `access_key_id`, `secret_access_key` (or leave empty to use the API's own role) |
| `azure_key_vault` | `vault_url`, `key_name`, optional `key_version`, `tenant_id`, `client_id` | `client_secret` (the service principal needs wrapKey/unwrapKey) |
| `gcp_kms` | `key_name` (`projects/…/cryptoKeys/…`) | `service_account_json` |
| `vault_transit` | `address`, `key_name`, optional `mount`, `namespace` | `token` |

It uses envelope encryption. The tenant gets a random data key, and only the
data key wrapped by the tenant's KMS key is stored (`tenant_keys_mt`). The KMS
credentials are sealed under the platform key. Saving tests the key, by
wrapping and then unwrapping, so a key that doesn't work is refused before
anything depends on it. To read a secret, Logforge asks the tenant's KMS to
unwrap the data key, and keeps it in memory for five minutes. So:

- **Visibility.** Every use of the key shows in the tenant's KMS audit log.
- **Crypto-shredding.** Disabling or deleting the key in the KMS makes the
  tenant's secrets unreadable within five minutes. Its connectors then fail
  with "customer key unavailable", and listings show the secrets as
  unavailable. Other tenants are unaffected.
- **Rotation.** Point `PUT /v1/keys` at the new key or version. The same data
  key is re-wrapped, so nothing needs re-encrypting.

Values sealed before the key was turned on still open with the platform key.
They move to the tenant key when next saved, or at once with
`POST /v1/keys/reseal`. `DELETE /v1/keys` stops sealing new values with the
tenant key; values already sealed with it still need it.

Not per tenant: ClickHouse's files (the log data itself) are encrypted at
rest by the deployment, using an encrypted ClickHouse disk or encrypted
volumes, under the operator's key. Archives use the bucket's server-side
encryption.

## Data residency

Each Logforge deployment serves one region and keeps its data there, in its
own ClickHouse, Redpanda and buckets. A multi-region platform runs one
deployment per region and sets on each:

- `LOGFORGE_REGION`: this deployment's region, e.g. `eu-west`;
- `LOGFORGE_REGIONS`: every region's API, e.g.
  `eu-west=https://eu.logforge.example,us-east=https://us.logforge.example`.

A platform admin pins a tenant to a region with
`PUT /v1/admin/residency/{tenant}` `{"region": "eu-west"}`. Every other
region's deployment then refuses any request for that tenant, ingest
included, with `421 Misdirected Request`. The response says where the
tenant's data is and gives that region's API URL, and the UI and agents use
it to switch. So the tenant's events are never accepted, stored or queried
outside its region. The syslog and Windows Event Forwarding receivers forward
through the same API, so the rule covers them too. Members can see their
tenant's region at `GET /v1/residency`.

Moving a tenant to another region is a migration, not a setting. Re-pinning a
tenant away from the deployment that holds its data is refused unless
`force` is set, which you do after the data has been moved. A deployment
without `LOGFORGE_REGION` (a single region) checks nothing.

## Compliance evidence

`GET /v1/reports/compliance?days=90&format=pdf` (Security → Reports →
Compliance evidence) builds evidence from the tenant's own records:

- the access review: users, roles, MFA and last sign-in;
- API keys;
- the audit trail;
- retention and legal holds;
- incident response.

Each section names the SOC 2 and ISO 27001 controls it supports.

With `framework=pci_dss` (PCI DSS v4.0) or `framework=hipaa` (HIPAA Security
Rule), a **controls** section comes first. It checks each control against the
same records and against the tenant's settings: session policy, immutable
audit log, customer-managed key and retention. Each check is marked `met`,
`attention` or `review` (a person has to judge it), with the evidence. For
example:

| Framework | Control | Checked against |
|---|---|---|
| PCI DSS | 8.2.6 inactive accounts within 90 days | users' last sign-in |
| PCI DSS | 8.2.8 re-authenticate after 15 idle minutes | the session policy's idle timeout |
| PCI DSS | 8.4.2 MFA for all access | MFA per user, or MFA required by policy |
| PCI DSS | 10.3.2 audit logs protected from modification | sealed segments under Object Lock |
| PCI DSS | 10.5.1 a year of audit history, three months at hand | searchable and archive retention |
| HIPAA | 164.312(a)(2)(iii) automatic logoff | the idle timeout |
| HIPAA | 164.312(c)(1) integrity | the immutable audit log |
| HIPAA | 164.316(b)(2)(i) retain six years | total retention |

It is evidence for an assessor, not a certification. A `met` means the
records show what the control asks for, not that an assessor has accepted it.

## User provisioning (SCIM 2.0)

Settings → Authentication → User provisioning, or `/v1/scim/tokens`
(`settings:write`). Create a token for the IdP's SCIM app and point it at
`<API URL>/scim/v2`. The token is shown once and stored as a SHA-256 hash.

- **Endpoints:**
  - `/Users`: list (filters `userName`, `emails.value` or `externalId eq
    "…"`; `startIndex`, `count`), get, create, replace (`PUT`), `PATCH`,
    delete;
  - `/ServiceProviderConfig`, `/ResourceTypes` and `/Schemas`.
- **Tenant boundary:** a token sees and changes only users with a role in its
  tenant, and only their roles there. Creating an address that already exists
  is a `uniqueness` error, so a tenant can't take over another tenant's user.
- **Roles:** the SCIM `roles` attribute, tenant roles only; `viewer` when none
  is given.
- **`active: false`:** deactivates the account if this is its only tenant,
  else removes its roles here. Its sessions end either way.
- **Delete:** removes the roles here, deactivating the account if none are
  left anywhere, and ends its sessions.
- **`externalId`:** kept per tenant.

## Custom roles and data scopes

Settings → Roles & Access, or `/v1/roles/custom` (`roles:write`).

![Roles and access](images/roles.png)

Everyone keeps a built-in role (`tenant_admin`, `security_analyst`,
`devops_engineer`, `compliance_officer`, `viewer`); sign-in needs one. A
custom role adds to it:

- **Permissions:** in the built-in roles' vocabulary, `resource:actions:tenant`
  (for example `dashboards:read,write:tenant`). A request is allowed if the
  built-in role or any custom role grants it.
- **A data scope:** the services whose logs its holders read, by name or by
  a prefix ending in `*` (`payments-*`).
  - A user with scoped roles reads only the union of those roles' services.
  - Roles without a scope don't widen it.
  - An empty scope reads no logs.

`/v1/auth/access` shows a user their custom roles, permissions and scope,
and their built-in role's grants (`role_permissions`). The UI uses it to
leave out what a role can't read: Centrum, the landing page, shows a viewer
the logs summary but not usage, alerts or security, instead of failing
requests.

How the scope is enforced:

- **In ClickHouse.** The middleware puts the scope on the request. Every
  ClickHouse query the request makes carries the `additional_table_filters`
  setting, so ClickHouse adds the filter to every read of these tables, in
  subqueries and joins too:
  - logs (`logs_raw_mt`, `logs_normalized_mt`, the hourly rollup), so search,
    LogforgeQL, dashboards, the field catalogue, entities and the AI tools;
  - traces and metrics (`traces_mt`, `metrics_mt`, the service topology), on
    their service name;
  - security events, on the service of the log that matched;
  - alert instances: none are shown, because an alert can summarise several
    services and doesn't record which.
  - per-service summaries: the persistent field catalogue (`field_index_mt`)
    and metric anomalies (`multi_metric_anomalies_mt` and its baselines and
    configurations).
- **Every table with a service column is covered.** A test reads the schema
  and the migrations, and fails when such a table is neither scoped nor
  listed as exempt with a reason (`tests/test_data_scope_tables.py`). The
  field catalogue's table and the anomaly tables were missing until it was
  added.
- **Archive search** reads Parquet with the `s3()` table function, which
  table filters don't reach, so the read is wrapped in a subquery with the
  same service filter.
- **Escaping.** Service names are escaped literals; this is tested against
  ClickHouse with injection attempts.
- **Caches.** Cached query results are keyed by scope.
- **Failing closed.** If custom roles can't be read, the request fails (503)
  rather than run unscoped.

### Masked fields

A custom role can also mask fields (`email`, `password`, `attrs.card_number`).
For its holders:

- **Values read `[masked]`** in every JSON answer, at any depth: a log's
  `attrs` (also when stored as a JSON string), tabular query results (by column
  name), entities, cases, the field catalogue's examples.
- **AI answers** can't repeat them: the AI tools redact the masked fields
  before the model sees any data.
- **Requests that name a masked field are refused (403)**: a query could
  otherwise copy the value to another name (`| eval e = attrs.email`).
- **Streams and file downloads are refused (403)** (live tail, CSV and PDF
  exports, archive downloads): they can't be masked.

Names match on their last segment, case-insensitively: `attrs.email` masks
every `email` key. Values inside free text, such as a message that contains an
address, aren't masked; mask at ingest with a pipeline's `mask` processor for
that. `/v1/auth/access` lists the caller's masked fields.

What a scope doesn't cover yet:

- **Alerts** are hidden rather than filtered: alert rules would need to
  record the services behind each alert.
- **Security events** whose matched log has no service are hidden too.
- **Plain-English answers without AI** are refused under a scope (the
  rule-based fallback reads tables a scope can't fully cover).

## Two-step sign-in (TOTP)

![Your account](images/account.png)

Any user can turn it on from **Your account** (the profile menu → Profile
Settings, `/account`): scan or type the key into an authenticator app, confirm
with a code, and keep the eight one-time backup codes shown once. From then on
`POST /v1/auth/login` with the right password returns
`{"mfa_required": true, "mfa_token": "..."}` instead of a session, and
`POST /v1/auth/login/mfa` with that token (valid 5 minutes) and a code or a
backup code finishes the sign-in.

- Codes follow RFC 6238 (SHA-1, 6 digits, 30 s), accepted one step either side.
  A step can't be used twice, and each backup code works once.
- Wrong codes count toward the same sign-in throttle as wrong passwords.
- The secret is sealed with `LOGFORGE_SECRETS_KEY` like other stored secrets;
  backup codes are stored as SHA-256 hashes.
- Turning it off (`DELETE /v1/auth/mfa`) needs a current code or a backup code.
- `GET /v1/auth/mfa` reports whether it's on and how many backup codes remain.

Not yet: a tenant setting that requires it for everyone. OIDC sign-ins rely on
the identity provider's MFA.

## Account emails

Links point at `LOGFORGE_PUBLIC_URL` and are sent through the same SMTP
settings as the email integration (`LOGFORGE_SMTP_HOST`, `_PORT`, `_FROM`).
Without SMTP configured, the email isn't sent and a warning is logged. The API
answers the same either way, so a failure doesn't reveal whether an account
exists.

- **Password reset** (`/forgot-password`, then `/reset-password`):
  - the link works for an hour;
  - setting a new password ends every session of the account.
- **Invitations** (`/accept-invite`):
  - the link works for seven days;
  - accepting creates the account and grants the invited role, recorded as
    granted by the inviter.
- **Email verification** (`/verify-email`):
  - the token is signed and bound to the user, the address and an expiry of
    24 hours;
  - changing the address invalidates it;
  - the page needs the account's session, and the link survives signing in.
