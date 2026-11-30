# ATT&CK coverage per source

The enterprise plan's target (3.1) is 70% ATT&CK coverage per source. This page measures it for each
source pack, from `scripts/attack_coverage.py`:

- **What a pack's logs can show.** `apps/api/config/schema/attack_data_components.yml` lists the ATT&CK
  data components a pack's pipelines keep: Process Creation, Cloud Service Modification, Network
  Traffic Flow and so on. A technique counts as detectable from a pack when ATT&CK lists one of those
  components as detecting it, using the "detects" relationships of ATT&CK v16.1 (snapshot in
  `apps/api/config/attack_detections.json`). Sub-techniques count for their parent: 203 enterprise
  techniques, 197 of them with a detecting component.
- **What its rules cover.** A detectable technique counts as covered when one of the pack's rules (its
  own and its imported SigmaHQ rules) is tagged with it or one of its sub-techniques.

Two packs are left out: `aws-security`, which relays other tools' findings rather than raw activity,
and `overview`, which has no events of its own.

## Results (2026-11-29)

| Pack | Data components | Techniques its logs can show | Covered by its rules | Share | Target 70% |
|---|---:|---:|---:|---:|---|
| windows | 27 | 155 | 118 | 76% | met |
| azure | 18 | 19 | 5 | 26% | not met |
| aws | 28 | 88 | 15 | 17% | not met |
| identity | 7 | 31 | 5 | 16% | not met |
| gcp | 16 | 29 | 4 | 14% | not met |
| github | 3 | 49 | 6 | 12% | not met |
| duo | 3 | 26 | 3 | 12% | not met |
| pingone | 3 | 26 | 3 | 12% | not met |
| linux | 13 | 140 | 15 | 11% | not met |
| slack | 4 | 57 | 6 | 10% | not met |
| zscaler | 2 | 68 | 7 | 10% | not met |
| entra | 10 | 35 | 3 | 9% | not met |
| m365 | 4 | 57 | 4 | 7% | not met |
| cisco-asa | 4 | 74 | 5 | 7% | not met |
| proofpoint | 1 | 44 | 3 | 7% | not met |
| suricata | 3 | 75 | 5 | 7% | not met |
| zeek | 3 | 75 | 5 | 7% | not met |
| fortinet | 5 | 89 | 5 | 6% | not met |
| panos | 3 | 75 | 4 | 5% | not met |
| kubernetes | 8 | 128 | 6 | 5% | not met |
| crowdstrike | 4 | 138 | 6 | 4% | not met |
| osquery | 7 | 127 | 5 | 4% | not met |
| web | 2 | 81 | 3 | 4% | not met |
| falco | 6 | 139 | 4 | 3% | not met |
| mde | 4 | 138 | 4 | 3% | not met |
| tetragon | 6 | 138 | 4 | 3% | not met |

1 of 26 packs meet the target.

**Only Windows meets the target.** Its 1,604 SigmaHQ rules cover 118 of the 155 techniques its logs can
show. Every other source is far below it, for two reasons:

- **Broad data components.** "Network Traffic: Network Traffic Content" alone detects 75 techniques,
  and "Application Log Content" detects 44 or more. So a network or SaaS pack with five or six rules
  covers a few percent of what its logs could show, not 70%.
- **Few community rules.** For most cloud, SaaS and network sources, SigmaHQ has a handful of rules,
  or none for the formats these packs parse.

The measurement is an upper bound of what a pack *could* detect: a component in the list says the
events are kept, not that every technique ATT&CK maps to it is practically detectable from them. Read
the share as how much of that space has a rule, not as detection quality. The `missing` list per pack
(`scripts/attack_coverage.py --json`) is the backlog: the techniques a source's logs show with no rule
yet.

`tests/test_attack_coverage.py` checks that the mapping names only real ATT&CK components and packs,
and that this table matches the script.
