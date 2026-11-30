# MSSPs and multi-tenant operations

For managed security providers and MDR teams: one Logforge for many
customers. Each customer stays a separate tenant, with its data, roles and
settings apart, and the provider's analysts work across them without an
account in each.

## The hierarchy

```
provider            Guardian MSSP
├── customer        Acme              (delegates security_analyst, viewer)
│   └── business unit  Acme EU        (delegates security_analyst)
├── customer        Globex            (delegates viewer)
└── customer        Initech           (delegates nothing)
```

A platform admin places tenants with
`PUT /v1/admin/msp/tenants/{id}` `{"level": "customer", "parent_id": "mssp", "name": "Acme"}`.
A business unit's parent is a customer, and a customer's is a provider.
Loops, wrong levels and removing a tenant that still has children are
refused.

## Delegation: the customer's consent

A link carries `delegated_roles`: the tenant roles the parent's staff may use
in the child. The child's own admins set it with `PUT /v1/msp/consent`
`{"delegated_roles": ["security_analyst"]}`.

Someone with a role in the provider's tenant can then work in a customer's
tenant: select it, which sends its `X-Customer-ID`, with no account there.
They act with only those of their roles that every link on the way down
allows. For example:

- A provider security analyst works in Acme and Acme EU as a security
  analyst.
- In Globex the same analyst has no usable role, because Globex delegates
  only `viewer`.
- In Initech the analyst has nothing at all.
- A provider admin is never an admin in a customer that didn't delegate
  `tenant_admin`.
- Platform roles are never delegated.
- Nothing flows up or sideways: a customer sees nothing of its provider or of
  other customers.

Every request made through delegation is written to the tenant's audit log
with `delegated_from`.

## Inherited settings

Settings flow down the hierarchy. A tenant without its own session policy
uses the nearest ancestor's, so a provider sets one policy (idle timeout,
allowed networks, MFA) for all its customers, and a customer or business unit
that sets its own overrides it.

## Across customers

From the provider's own tenant:

- `GET /v1/msp/tree`: the tenants below, with the roles you may use in each.
- `GET /v1/msp/cases?status=new&status=investigating`: one queue of cases
  from every tenant where you may read security data, most severe first,
  each tagged with its tenant.
- `POST /v1/msp/hunt` `{"query": "mimikatz", "since": "24h"}`: runs a
  LogforgeQL query in every tenant where you may read logs, or in the
  `tenants` you list, up to 200. Results are tagged by tenant. Each tenant's
  query takes one of that tenant's own query slots, so a hunt across
  customers never runs ahead of a customer's own analysts.

These views refuse to run from a delegated tenant, so you can't chain from a
customer into its business units' neighbours.

## Shared content

A provider writes its detections, parsers, searches and dashboards once, as
a **provider pack**. It uses the [pack format](packs.md) and is validated the
same way: every rule needs its fixtures, every sample must parse. The pack is
then rolled out to customers in stages.

1. **Publish** a version. `POST /v1/msp/content` takes
   `{"pack_id": "guardian-linux", "files": {"pack.yml": "...", "rules/linux.yml": "..."}}`.
   Ids must not clash with Logforge's own packs, and a published version can't
   be changed; raise the version instead.
2. **Roll it out.** `POST /v1/msp/rollouts` takes
   `{"pack_id": "guardian-linux", "version": "1.2.0", "stages": [{"tenants": ["acme"]}, {"percent": 25}, {"all": true}]}`.
   The first stage runs at once, and `POST /v1/msp/rollouts/{id}/advance`
   runs the next. There are also `/pause` and `/resume`. Stages:
   - `{"tenants": [...]}`: these tenants;
   - `{"percent": N}`: that share of the rest, in a stable order;
   - `{"all": true}`: everyone left.

   A rollout reaches only the tenants below the provider whose delegated roles
   allow writing security content. For each tenant it records `installed`,
   `conflict`, `failed` or `pinned`. One customer's failure doesn't stop the
   others.
3. **Per-tenant tuning survives.** Each tenant gets the pack through the same
   pack manager as the Packs page. An object the customer changed is kept, not
   overwritten, unless the rollout is `force`d. Objects dropped in a new
   version are removed only where nobody changed them. An object the tenant
   already had under the same id is reported as a conflict, not taken over.
4. **Version pinning.** A tenant pins a pack with `PUT /v1/msp/pins`
   `{"pack_id": "guardian-linux", "version": "1.1.0"}`, and an empty version
   follows rollouts again. Rollouts of any other version skip a pinned tenant
   and say so.

Playbooks aren't pack objects yet. Share them through the playbook library.

## White-labelling

A provider sets its branding with `PUT /v1/msp/branding`:

```json
{"branding": {"product_name": "Guardian SOC", "logo_url": "https://cdn.guardian.example/logo.svg",
              "primary_color": "#0f766e", "domains": ["soc.guardian.example"],
              "email_from_name": "Guardian SOC", "email_from_address": "noreply@guardian.example",
              "support_url": "https://guardian.example/support"}}
```

Its customers and their business units inherit it unless they set their own.
`GET /v1/msp/branding` shows the effective branding and where it was set.

- **The sign-in page** asks `GET /v1/branding?host=<its host>`, which is
  public. It gets the branding that lists that host among its `domains`, so a
  customer who opens `soc.guardian.example` sees Guardian's name, logo and
  colour. A domain can belong to only one tenant's branding. The sender
  address isn't returned there.
- **Invitations** to a tenant use its branding: the product name in the
  subject and text, the link on its first domain, and its sender. Point that
  domain at the UI, and give the provider's mail domain SPF and DKIM for the
  SMTP relay.

The logo is an `https://` URL or a small `data:image/...` URI. Names can't
carry markup or line breaks.

## Usage for invoicing

`GET /v1/msp/usage?start=2026-11-01&end=2026-11-30&format=csv`
(`usage:read`) returns ingest per tenant and day for the provider and every
tenant below it, with tenant names, ready for the provider's own billing.
JSON gives totals per tenant.

## Scale

`scripts/msp_scale_test.py` runs the Phase 7 exit test. It seeds 1,000 tenants
in one ClickHouse, all under one provider, each with its own content
(hierarchy entry and session policy) and rows of logs, plus one big tenant.
It then measures, for a sample of tenants, the p95 latency of dashboard
queries (a count by service, an error search, a top 10):

1. alone, twice (an A/A run, for the machine's own noise);
2. while the big tenant runs a heavy hunt (a regex over every message and
   `uniqExact`, looped).

Every query carries the settings the API gives it.

Results on the development machine (4 vCPU, 16 GB; 999 tenants × 2,000 rows
plus one with 5,000,000; 50 tenants sampled, 90 queries each):

| Isolation | Median slowdown | Worst tenant | Worst A/A noise |
|---|---|---|---|
| Concurrency and memory limits only (as before Phase 7) | 8.0× | 15.6× | — |
| + heavy queries at lower priority | 2.7× | 8.0× | — |
| + heavy: 2 threads, 1 at a time per tenant (**the default now**) | 1.3× | 2.3× | 3.3× |

The defaults live in `config/query_limits.yml`: `heavy_priority: 10`,
`heavy_max_threads: 2`, `heavy_max_concurrent: 1`. With them, the median
tenant's dashboards are about as fast during another tenant's hunt as without
it. Heavy queries are MSSP hunts, archive searches, exports, retro-hunts and
backtests. Interactive queries run at priority 1, so ClickHouse pauses a hunt
in their favour, and a tenant's heavy queries hold their own slot, so a hunt
never blocks that tenant's dashboards either.

The exit criterion is that no tenant's p95 exceeds 2× its isolated p95. On
this machine it is **inconclusive**, not passed: the worst tenant's ratio,
2.3×, is within the machine's own A/A noise. Two identical isolated runs
already differed by up to 3.3× for some tenant, since a 15 ms query's p95
moves with every background merge. Settling it needs a dedicated server, run
with the same script. The script reports `passed`, `failed` or
`inconclusive`, and exits 0, 1 or 2.
