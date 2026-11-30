# SigmaHQ rules in the packs

The source packs carry **1,708 SigmaHQ rules** (enterprise plan 3.1), each
imported only if it is proven to fire on the pack's own parsed data and stays
quiet in a backtest over every pack's samples. They cover 146 ATT&CK
techniques (parent IDs) across Windows (Sysmon, Security, System, PowerShell
script-block logging), AWS CloudTrail, Azure Activity, Okta, GitHub, Google
Cloud audit, Kubernetes audit, Linux auditd, proxy logs (Zscaler) and web
server access logs. Coverage per source against ATT&CK is measured in
[ATT&CK coverage](detection-coverage.md). Numbers per source and every reason a rule was left out are
in the [import report](sigmahq-report.md).

| Pack | SigmaHQ rules |
|---|---:|
| windows | 1,604 |
| aws | 22 |
| azure | 20 |
| linux (auditd) | 18 |
| github | 9 |
| identity (Okta) | 7 |
| gcp | 6 |
| kubernetes | 4 |
| zscaler (proxy) | 15 |
| web (web server) | 3 |

They are installed with their pack (`packages/packs/<pack>/rules/sigmahq.yml`)
and evaluated by the same engine as every other rule. The rules come from
[SigmaHQ](https://github.com/SigmaHQ/sigma) under the Detection Rule License
1.1 (`packages/packs/SIGMAHQ-LICENSE`); each keeps its authors and links to
the upstream file at the imported commit.

## Why not just vendor the YAML

A Sigma rule names the source's fields (`Image`, `eventName`) and leaves the
field mapping to the platform. Logforge's older default library
(`apps/api/content/rules/`, 243 rules) translated those names to a generic
vocabulary (`Image` → `process_name`), and its fixtures were built in that
vocabulary. So they passed their gate, yet the Windows pack never emitted
`process_name`, and a Sysmon event could not fire them. The import closes
that gap by proving each rule on the pack's real output.

## The gate

`apps/api/sigmahq_import.py` vets each SigmaHQ rule whose logsource a pack
parses:

1. **Vetted upstream**: status `stable` or `test`, level medium or higher,
   and an ATT&CK technique tag.
2. **Translatable faithfully**:
   - Fields map to the source's own names, which the packs keep under
     `attrs`: `attrs.win.<EventData name>` for Windows, `attrs.ct.*` for
     CloudTrail, `attrs.az.*` for Azure, `attrs.okta.*`, `attrs.gh.*`,
     `attrs.audit.*`. Kubernetes and Google Cloud use an explicit map.
   - Values and modifiers follow pySigma's semantics:
     - `*` and `?` are wildcards; `\*`, `\?` and `\\` are escapes.
     - `windash` expands to the five dash forms, and `base64offset` to the
       three offsets.
     - `re`, `cidr`, `all`, `gt`, `gte`, `lt` and `lte` are supported.
   - A selection that is a list of maps is an OR.
   - Quantifiers (`1 of selection_*`, `all of them`) are expanded over the
     rule's own selections.
   - Refused, and counted in the report:
     - a `null` value (field absent)
     - keyword lists, `fieldref`, `cased`, `re|i` and other modifiers
     - aggregations
     - regexes with upper-case escapes (the engine lowercases patterns)
     - fields inside lists (Okta `target`)
3. **End to end**:
   - A raw record in the source's own format is built from the rule's
     detection: a Winlogbeat Sysmon record with the right event id, an NXLog
     Security record, a CloudTrail record, an audit.log line, and so on.
   - The record is run through the pack's pipeline, and the rule must fire on
     the result.
   - The raw record is the rule's true-positive fixture, and a line of the
     pack's samples is its true negative.
   - The pack loader re-runs both through the pipeline on every load, so a
     pipeline change that drops a field a rule needs fails pack CI.
4. **Backtest**:
   - The rule runs over every pack's parsed sample events and the benign
     corpus.
   - It is rejected if it fires on another source's events, or on more than
     25% of its own source's sample events.

Every imported rule gets a source selection, `lf_source`, which is ANDed with
the rule's condition:

- service `windows`, Sysmon, event id 1 for `process_creation`
- channel `Security` for the Security log
- service `cloudtrail` for CloudTrail

So a rule only ever looks at its own source's events.

To refresh from a newer SigmaHQ commit:

```bash
git clone --depth 1 https://github.com/SigmaHQ/sigma /tmp/sigma
```

```bash
cd apps/api && python sigmahq_import.py /tmp/sigma --write --report ../../docs/sigmahq-report.md
```

This regenerates every pack's `rules/sigmahq.yml` and the report. Then run
`tests/test_sigmahq_import.py` and pack CI.

## Recorded attack data

For many rules, SigmaHQ keeps the Windows events a host actually wrote while
the technique ran (its `regression_data`: EVTX, rendered as JSON). For an
imported Windows rule with such a recording, the importer requires the rule
to match it. The recording is sent as NXLog would send it and parsed by the
Windows pack's pipeline.

**256 imported rules have recordings (257 samples, 278 events), and every one
matches.** No rule was rejected at this step: the field mapping holds on real
Sysmon and Security events, not only on the synthesised ones.

The samples are kept in `tests/fixtures/sigmahq/regression.jsonl`.
`tests/test_sigmahq_regression.py` replays them in CI through the detection
engine, as ingest runs it, with every rule of the pack, and checks two
things:

- **Expected detections:** each sample raises its rule.
- **Noise:** how many other rules fire on a recorded attack. In 173 of the
  257 samples, no other rule fires. The mean is 0.54 and the maximum is 5,
  typically a renamed or suspicious binary that related rules also catch.

The test fails if the median rises above zero or the maximum above 8.

These recordings cover Windows only. Cloud and Linux rules rest on
synthesised records.

## Pipeline changes this needed

- The Windows pipeline keeps the event's own fields under `attrs.win`, with
  Windows names (`Image`, `OriginalFileName`, `TargetObject`, `ServiceName`
  and so on); before, it kept only a dozen of them. The rendered message text
  is still dropped (windows 1.1.0).
- The Azure Activity pipeline keeps the record under `attrs.az` (azure 1.1.0).

## Cost at ingest

1,500 more rules per Windows event needed engine work:

- An index groups rules by the plain values their first, required selection
  needs (service, event id, channel), so an event is only matched against
  its own event type's rules.
- Selections are evaluated as the condition needs them, so `a and b` skips
  `b` when `a` fails.
- Lists of `contains`, `startswith` and `endswith` values lower the event's
  value once instead of once per value.

Matches are unchanged: `tests/test_sigmahq_import.py` compares the index with
evaluating every rule, over every sample event and imported fixture.

| 500 Windows sample events (one core) | Rules | Time |
|---|---:|---:|
| before the import | 5 | 0.02 s |
| with the import, before the engine work | 1,494 | 7.3 s |
| with the import, after | 1,494 | 1.15 s (2.3 ms per event) |

So a Windows-heavy tenant with the Windows pack installed costs about
2.3 ms of detection CPU per Sysmon event, about 430 events per second per
core. Detection workers scale out ([deployment](deployment.md)). Installing the Windows
pack writes 1,494 rules in about 10 s; the plan reads the tenant's existing
rules in one query.

## Duplicates with the default library

When a tenant has a pack's copy of a SigmaHQ rule (`windows-sigma-<uuid>`),
the default library's copy (`sigma_default_<uuid>`) is not evaluated for that
tenant, so one event raises one alert. The default library still serves
tenants without the pack.

## Limits

- **Most fixtures are synthetic.** Only 256 rules (all Windows) are also
  proven on recorded attack events; the others rest on a record built from
  their own detection. The benign sample corpus is small (about 170 events
  across the packs). So the backtest catches broken or overly broad rules,
  not false-positive rates in a real estate. Before enabling, use the
  [detection lifecycle](detection-lifecycle.md) to stage rules and backtest
  them on your own data.
- Rules that need a field a pack drops (Okta `debugContext`), a `null` check,
  keyword search, or a regex-only selection with nothing to synthesise from
  are not imported (see the report).
- PowerShell script-block rules (`ps_script`, 115 of 165) are mapped onto
  event 4104 in the windows pack; proxy rules onto Zscaler's NSS web log
  (ZIA's URL has no scheme, so rules that need one are left out); web-server
  rules onto the nginx and Apache access log, whose request URI holds both
  the path and the query.
- Not yet mapped: Microsoft Entra sign-in and audit logs (the Graph API
  format differs from the Log Analytics one SigmaHQ writes for), Microsoft
  365, and Linux `process_creation` (auditd has no command line in one
  record).
