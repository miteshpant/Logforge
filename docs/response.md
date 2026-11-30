# Response actions

Containment acts on systems outside Logforge: suspending a user, isolating a
host, blocking an address. Every such action, whether a playbook step or a
request through the API, goes through the same path
(`apps/api/integrations/response.py`):

| Guardrail | What it does |
|---|---|
| **Kill switch** | `PUT /v1/response/settings {"enabled": false}` stops every response action of the tenant at once. |
| **Protected targets** | Hosts, users, addresses, URLs and domains matching the tenant's patterns are never acted on. The defaults are domain controllers (`dc*`, `*-dc-*`, `*domaincontroller*`) and `administrator`, `krbtgt` and break-glass accounts; addresses can be CIDRs. A host is compared without its domain, and a user without its `DOMAIN\` or `@domain`. |
| **Rate limits** | At most N actions of an operation per hour per tenant: 10 for host isolation, 5 for message purges and instance quarantine, 20 otherwise. Configurable per operation. A looping playbook cannot isolate the fleet. |
| **Dry run** | `dry_run: true` reads the target through read-only calls, which checks that it exists and that the credentials work, and changes nothing. On AWS it also asks EC2 whether the change would be permitted. |
| **Approval** | A playbook runs a containment step only after an approved approval step. An action requested through the API runs only when someone other than the requester approves it, with an approver role. A dry run needs no approval. |
| **Audit** | Every request is recorded in `response_actions_mt` (migration 054): who asked, who approved, the target, the outcome, the provider's answer and, for reversible operations, what undo needs. Every state change is its own row, kept for 7 years. |
| **Undo** | A done, reversible action can be undone from its audit entry, and the undo is recorded as its own action. Irreversible operations say so before they run, in the provider catalogue, and in the audit. |

## Providers

Each provider is an integration kind, configured under Settings →
Integrations with its credentials, and usable in playbooks and through the
API. `GET /v1/response/providers` lists every operation, whether it can be
undone, and what it does.

### Identity

| Provider | Operation | Undo |
|---|---|---|
| Okta (`okta`: org URL, API token) | `suspend_user` | `unsuspend_user` |
| | `revoke_sessions`, `reset_mfa`, `expire_password` | irreversible |
| Microsoft Entra ID (`entra_id`: app with User.ReadWrite.All and User.RevokeSessions.All) | `disable_user` | `enable_user` |
| | `revoke_sessions`, `force_password_reset` | irreversible |
| Google Workspace (`google_workspace`: service account with domain-wide delegation, admin email) | `suspend_user` | `unsuspend_user` |
| | `sign_out` | irreversible |

### Cloud

| Provider | Operation | Undo |
|---|---|---|
| AWS (`aws`: access key, optional role to assume) | `disable_access_key` (an IAM access key id) | `enable_access_key` |
| | `quarantine_instance`: every interface of an EC2 instance into your quarantine security group | `restore_instance` (the groups it had) |
| | `snapshot_instance`: EBS snapshots of its volumes, tagged as evidence | irreversible (changes nothing on the instance) |
| Azure (`azure`: app with Network Contributor) | `isolate_vm`: each NIC behind your quarantine NSG | `restore_vm` |
| Google Cloud (`gcp`: service account) | `isolate_instance`: its network tags replaced by your quarantine tag | `restore_instance` |
| | `disable_service_account_key` | `enable_service_account_key` |

You create the quarantine group, NSG or tag, and its deny-all rules, once;
Logforge only moves resources into it and back. Isolation saves what it
replaced, so undo puts back exactly that. On AWS, a dry run also asks EC2
itself, with `DryRun=True`, whether the change is permitted, so a missing IAM
permission shows up before you need it.

### Endpoint

| Provider | Operation | Undo |
|---|---|---|
| CrowdStrike Falcon (`crowdstrike`: API client with Hosts and Real Time Response (admin) write) | `contain_host` | `lift_containment` |
| | `kill_process` (`params.pid`, through Real Time Response) | irreversible |
| Microsoft Defender for Endpoint (`defender_endpoint`) | `isolate_host` (`params.isolation`: `Full` or `Selective`) | `release_host` |
| | `stop_and_quarantine_file` (`params.sha1`) | irreversible (restore from the Defender portal) |
| | `collect_investigation_package` | irreversible (changes nothing) |
| | `kill_process` (`params.pid`, through Live Response) | irreversible |
| SentinelOne (`sentinelone`: console URL, API token) | `disconnect_host` | `reconnect_host` |
| | `kill_process` (target: a threat id) | irreversible |
| | `quarantine_threat` (target: a threat id) | `unquarantine_threat` |
| Velociraptor (`velociraptor`, [endpoint visibility](endpoint.md)) | `quarantine_host`, `collect_triage` | `release_host` |

The target is a host name or the vendor's device id. The host is looked up
first, so a dry run checks that the EDR knows it. A name that matches
several devices is refused rather than guessed: give the device id instead.

Neither Defender's nor SentinelOne's API kills a process by its id:

- **Defender:** its Live Response API runs scripts from the tenant's library.
  Upload `apps/api/integrations/scripts/logforge-kill-process.ps1` there once,
  signed unless unsigned Live Response scripts are allowed. The app needs
  `Machine.LiveResponse`. `kill_process` then runs the script with the pid;
  another script name can be set as `config.kill_script`.
- **SentinelOne:** it kills the processes of a threat it detected, so the
  target is the threat id that a SentinelOne alert carries.

### Network

| Provider | Operation | Undo |
|---|---|---|
| Palo Alto Networks PAN-OS (`panos`: firewall URL, API key) | `block_ip`: tags the address (`block_tag`, default `logforge-block`) through the User-ID API; your deny rule uses a Dynamic Address Group matching the tag, and no commit is needed | `unblock_ip` |
| Fortinet FortiGate (`fortinet`: URL, REST API token, optional VDOM) | `block_ip`: bans the address (`params.seconds` for a timed ban) | `unblock_ip` |
| Zscaler Internet Access (`zscaler`: cloud URL, admin, API key, password) | `block_url`: adds a URL or domain to the advanced blocklist and activates the change | `unblock_url` |
| Cloudflare (`cloudflare`: API token, zone or account id) | `block_ip`: an IP access rule in block mode (an address or a network) | `unblock_ip` deletes exactly that rule |

Targets are checked before any call. A `block_ip` target must be an IP
address, or a network for Cloudflare; a `block_url` target must be a host
name or URL. Nothing else reaches the device's API: on PAN-OS the address
goes into XML.

### Email

| Provider | Operation | Undo |
|---|---|---|
| Microsoft 365 (`m365_mail`: app with Mail.ReadWrite) | `purge_message`: every copy moves to Recoverable Items (deletions) | `restore_message`, back to the folder each copy was in |
| Google Workspace (`gmail`: service account with domain-wide delegation, gmail.modify) | `purge_message`: every copy moves to the trash | `restore_message` (untrash) |

The target is the message's Internet Message-ID (`<local@domain>`, from the
email event). `params.mailboxes` lists the mailboxes to search, usually
the recipients, up to 500 per purge. A purge is soft, and undo puts back
exactly the copies it moved. Purges are limited to 5 an hour by default.

Your own automation (`containment_webhook`) goes through the same
guardrails and audit. What it does is up to you, so Logforge treats it as
irreversible.

## Playbook library

`packages/playbooks/` holds one playbook per use case in the
[enterprise plan](ENTERPRISE_PLAN.md#the-use-cases-it-has-to-solve). Each is
written against roles, not products, and installs onto your integrations:

| Playbook | Triggered by (rule ids) | Containment, each after its own approval | Roles |
|---|---|---|---|
| UC1 Account takeover | Okta MFA reset and threat detection, Google suspicious login, Entra risky and legacy-auth sign-ins | revoke the user's sessions, then reset MFA | identity, chat, ticket |
| UC2 Ransomware precursors | CrowdStrike shadow-copy deletion and LSASS minidump, Defender procdump of LSASS and high-severity alerts, Windows LSASS access | isolate the host | edr, chat, ticket |
| UC3 Cloud control-plane abuse | CloudTrail stopped, S3 bucket made public, access key created | disable the access key; restart the trail's logging or block the bucket's public access again | cloud, chat, ticket |
| UC4 Data exfiltration | Zscaler large upload to file sharing and DLP violation, PAN-OS outbound SMB | block the destination address at the egress | egress, chat, ticket |
| UC5 Privileged misuse | Windows admin group add, Entra, Okta and Google admin grants, M365 audit disabled | suspend the account | identity, chat, ticket |

`GET /v1/playbooks/library` lists them with the roles each needs and the
integration kinds that can fill each role. To install one:

```bash
curl -X POST https://<logforge>/v1/playbooks/library/uc2-ransomware-precursors/install \
  -H "Authorization: Bearer $TOKEN" -H "X-Customer-ID: $TENANT" \
  -d '{"integrations": {"edr": "falcon-prod", "chat": "soc-slack", "ticket": "jira"}}'
```

- **Role mapping.** Each role is mapped to one of your integrations, and
  each operation to that product's own name: `$edr.isolate_host` is
  CrowdStrike's `contain_host`, Defender's `isolate_host` or SentinelOne's
  `disconnect_host`. An identity reset is Okta's `reset_mfa`, Entra's
  `force_password_reset` or Google's `sign_out`.
- **Required and optional roles.** The containment roles are required. If
  you have no chat or ticket integration, those roles are left out.
- **Saved disabled.** The playbook is saved disabled, so you can review it
  before enabling it.

`tests/test_playbook_library.py` runs every scenario end to end, against
mocked services:

1. A pack's sample event goes through the pack's pipeline and the detection
   engine.
2. The resulting alert triggers the installed playbook.
3. The approvals are given.
4. The containment goes through the guardrails to the fake vendor.
5. The vendor must be called with the alert's user, host, key or address,
   and the audit must record it.

In process, each scenario takes well under a second. In a deployment, the
dispatcher's tick (15 s by default) and the person approving come on top.

## Approving from chat

An approval step can post its request to Slack or Teams:

```yaml
- id: ok
  approval: {prompt: "Isolate {{ alert.entities.host.0 }}?", notify: [soc-slack, soc-teams], timeout: 30m}
```

- **Slack** gets the prompt with **Approve**, **Reject** and **Open in
  Logforge** buttons. In your Slack app, set the Interactivity Request URL
  to `https://<logforge>/v1/hooks/<tenant>/<integration id>/slack`. Give the
  integration the app's `signing_secret` and a `bot_token` with
  `users:read.email`. When someone clicks:
  - The request's Slack signature is checked (it must be less than 5
    minutes old).
  - The clicking user's e-mail is fetched from Slack. It must belong to a
    Logforge user of the tenant who holds one of the step's approver roles,
    the same check as in Logforge.
  - The decision is recorded under that e-mail, with "via Slack".
  - Anyone else is told they cannot decide, and nothing changes.
- **Teams** gets an Adaptive Card whose button opens the run in Logforge
  (`/security/playbooks?run=<id>`). The person signs in and decides there.
  Teams incoming webhooks cannot send back an identity Logforge could
  check, so Teams decisions are always made in Logforge.

The request is posted once. If posting fails, the step stays waiting and can
still be approved in Logforge.

## Tickets

A playbook step can open a ticket and link it to the case (`link_case:
true`). The case and the ticket then follow each other: resolving the case
closes the ticket, and closing the ticket resolves the case. Changes come in
by webhook (`POST /v1/hooks/{tenant}/{integration}`, signed with the
integration's `webhook_secret`) or by polling.

| Kind | Creates | Counts as closed | Webhook |
|---|---|---|---|
| `jira_issue` | an issue | status category done | Jira issue events |
| `github_issue` | an issue | state closed | GitHub issue events |
| `servicenow_incident` (instance URL; username and password, or an OAuth token) | an incident (`INC...`), category security, urgency and impact 2 unless set | state Resolved (6), Closed (7) or Canceled (8); closing from Logforge sets Resolved with a close note, reopening sets In Progress, and the case's comment becomes a work note | `{"number", "state"}` from a business rule |
| `linear_issue` (team id, API key) | an issue in the team (`SEC-12`) | state type completed or canceled; closing moves it to the team's first completed state, reopening to its first unstarted one, with a comment | Linear's Issue webhook |
| `jsm_request` (Jira Service Management: service desk and request type) | a customer request | as Jira (a request is a Jira issue) | Jira issue events |

## API

| | |
|---|---|
| `GET /v1/response/actions` | The audit, newest first |
| `POST /v1/response/actions` | `{integration, operation, target, reason, params, dry_run}`. A dry run runs now; anything else waits for approval. |
| `POST /v1/response/actions/{id}/approve` · `/reject` | By someone else, with an approver role |
| `POST /v1/response/actions/{id}/undo` | A done, reversible action |
| `GET` · `PUT /v1/response/settings` | Kill switch, protected targets, rate limits (`PUT` needs `settings:write`) |

In a playbook, a containment step names the integration, the operation and
the target:

```yaml
- id: ok
  approval: {prompt: "Suspend {{ alert.entities.user.0 }}?", timeout: 1h}
- id: suspend
  action:
    integration: okta-prod
    inputs: {operation: suspend_user, target: "{{ alert.entities.user.0 }}"}
```

The audit entry records the playbook, the run and who approved the step.

## Limits

Every provider is tested against fake services written from the vendor's API
documentation (`tests/test_response_actions.py`). None has been run against
a real tenant yet; doing so weekly against test tenants is part of the plan.
