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
