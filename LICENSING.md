# Licensing

Logforge is **source-available** under the [Business Source License 1.1](./LICENSE)
(BSL). The code is public: you can read it, build it, change it and run it.
What you may do with it in production is below. Each version becomes
**Apache 2.0** four years after its release.

This page explains the license in plain terms. The [LICENSE](./LICENSE) file
is what applies.

## Free, with no key or registration

- **Evaluation, development, testing, CI, research and teaching**, at any
  scale.
- **Production use within the free tier**, counting all of your and your
  affiliates' production deployments together:
  - ingest of **no more than 50 GB a day on average** over any 30 consecutive
    days;
  - **one organization, one tenant**, for its own internal use;
  - **not offered to others** as a hosted, managed or embedded service
    (including a managed security service, MSSP or MDR).

A small or mid-sized security team running Logforge for itself fits in the
free tier.

## Needs a commercial license

- Production ingest above 50 GB a day on average.
- More than one tenant (several business units as separate tenants, for
  example).
- Offering Logforge to others: a managed SIEM or SOC service, an MSSP, a
  hosted Logforge, or embedding it in a product you sell.

A commercial license covers the deployment and comes with support. For one,
open an issue titled "Commercial license" at
<https://github.com/miteshpant/logforge/issues> (the details stay private
after first contact), or contact the maintainer through GitHub.

## How ingest is measured

Ingest is the size of the data Logforge accepts for storage: the bodies of
successful requests to the ingest endpoints (`/v1/ingest/...`, and the trace
and metric ingest endpoints), counted after gzip decompression so the number
doesn't depend on a shipper's compression, summed over all tenants of a
deployment. Refused and failed requests don't count. Data you drop before it
reaches Logforge (in a shipper or collector) doesn't count; data an ingest
pipeline drops after it arrives does.

Logforge meters this itself, per tenant and day (`ingest_meter_mt`), and the
admin UI's home page shows the 30-day average, the busiest day and the
number of tenants against the limits (`GET /v1/admin/license`).

The average is the total over 30 consecutive days divided by 30, so a
one-day spike above 50 GB is fine as long as the month stays under the limit.

## Questions people ask

**Is Logforge open source?** Not in the OSI sense while a version is under
the BSL: the production limits are a restriction open-source licenses don't
have. Each version becomes Apache 2.0, which is open source, four years after
its release.

**What about versions released before the change?** Everything up to and
including commit `b3d3fc0` was released under Apache 2.0 and stays under it.

**What counts as production?** Use that serves your organization's real
operations: monitoring your real systems, alerting your on-call, holding
records you rely on. A staging copy fed with real data to test an upgrade
isn't production; your SOC working its alerts in it is.

**Can I modify Logforge and use my version?** Yes, under the same terms: the
modified version is still the Licensed Work.

**Can I build a product on top of Logforge?** Using it internally within the
free tier, yes. Selling or hosting it for others needs a commercial license.

**What isn't under the BSL?** The vendored SigmaHQ rules
(`apps/api/content/rules/`, Detection Rule License 1.1), the DejaVu fonts
(`apps/api/assets/fonts/`), and third-party dependencies, each under its own
license.

**Is there a license check in the product?** It shows, it never stops. The
admin UI's home page shows your usage against the free tier (or your
commercial license), and above a limit, or with a license that is expiring,
expired or invalid, it says so there and in the API's log once a day.
Ingest, search, detection and response carry on regardless. Nothing is sent
anywhere: there is no phone-home.

**How do I install a commercial license?** It's a signed file. Point
`LOGFORGE_LICENSE_FILE` at it (or put its JSON in `LOGFORGE_LICENSE`) and
restart the API. With Helm, put it in a Secret under the key `license.json`
and set `license.existingSecret`. It's checked offline against the licensor's
public key.

## Contributing

Contributions are welcome under the [Contributor License Agreement](./CLA.md),
which lets the maintainer offer your contribution under both the BSL and
commercial licenses. You keep the copyright of what you write.
