# Cloud and exposure context

An alert on a host or identity matters more when an attacker can reach that host from the internet,
when it has an exploitable vulnerability, or when the identity can become an administrator. Logforge
reads the inventories and findings a customer already has. It isn't a CNAPP: it doesn't scan
anything itself. It uses this context to rank alerts.

All routes are under `/v1/exposure`. Imports need `security:write` and reads need `security:read`.
The request body is the tool's own export, unchanged, up to 64 MB per import.

## Assets

```bash
aws configservice select-resource-config --expression "SELECT *" --output json > config.json
curl -X POST "$API/v1/exposure/assets/import?source=aws_config" -H "Authorization: Bearer $TOKEN" --data-binary @config.json
```

| `source` | Export |
|---|---|
| `aws_config` | AWS Config configuration items (`select-resource-config`, a snapshot, or the advanced query API) |
| `azure_resource_graph` | `az graph query -q "Resources"` |
| `gcp_asset` | `gcloud asset export --content-type=resource` (JSON lines) |
| `kubernetes` | `kubectl get nodes,pods,services,ingresses -A -o json` (add `&cluster=name`) |
| `endpoint` | osquery `system_info` + `interface_addresses` rows, or Velociraptor clients |

Each asset records:

- its kind (host, container, service, database, storage, identity, network, function or cluster);
- its owner;
- its criticality, from `criticality`, `tier` or `data-classification` tags; production assets
  count as high;
- every handle an alert might name it by: id or ARN, host names, and addresses.

An asset is internet-exposed when the inventory itself shows it:

- an instance, VM or interface has a public address;
- the asset is a `LoadBalancer` service or an ingress;
- an RDS instance is publicly accessible;
- an S3 bucket's public access block is off;
- an Azure public IP resource is attached to the asset's NIC.

Importing the same asset again replaces the old record (ReplacingMergeTree on tenant and id).

`GET /v1/exposure/assets?q=web-01` finds assets by id, host name, address or name.

## Findings

```bash
trivy image --format json ghcr.io/acme/api:1.2 > trivy.json
curl -X POST "$API/v1/exposure/findings/import?source=trivy" -H "Authorization: Bearer $TOKEN" --data-binary @trivy.json
```

| `source` | Export | Kept |
|---|---|---|
| `prowler` | Prowler v4+ `--output-formats json-ocsf` | FAIL |
| `trivy` | `trivy image\|fs\|k8s --format json` | vulnerabilities and failed misconfigurations |
| `steampipe` | Steampipe or Powerpipe benchmark `--export json`, or CloudQuery policy rows | alarm |
| `tenable` | Tenable.io or Tenable.sc vulnerability export | all; fixed is marked `resolved` |
| `qualys` | Qualys VM detections as CSV | all; fixed and closed are marked `resolved` |
| `wiz` | Wiz issues or vulnerability findings export | all; resolved and fixed are marked `resolved` |
| `prisma` | Prisma Cloud alerts export | all; resolved and dismissed are marked `resolved` |

Findings are normalised to the OCSF Vulnerability Finding class (2002) or the Compliance Finding
class (2003). Each one keeps:

- severity, CVEs, CVSS score, whether an exploit is available, and remediation;
- every handle the source gives (resource id or ARN, host names, addresses), so it joins both
  assets and alert entities.

`GET /v1/exposure/findings?handle=web-01` lists a handle's open findings (`&status=resolved` for the others).

## Exposure in the risk score

`GET /v1/exposure/entity?type=host&value=web-01` lists what an entity is exposed to: its assets,
their open findings and, for an identity, its attack paths. It also returns the risk points they add.

The entity risk score ([entities](entities.md)) adds an `exposure` factor to each of its top
alerting hosts and identities. These are the points:

| Exposure | Points |
|---|---|
| Critical finding or attack path | 25 |
| High finding or attack path | 12 |
| Reachable from the internet | 15 |
| Critical asset | 10 |
| Medium / low finding | 5 / 1 |

The total is capped at 50. Exposure only counts when the entity has alerts in the window: an
unpatched server nobody is attacking isn't a risk to triage. If the exposure tables can't be read in
time, the ranking falls back to alerts alone and carries the flag `exposure_unavailable`.

**UC10.** Two hosts raise the same alert. One of them is internet-facing and has an exploitable
critical vulnerability. That host ranks first, and its factors say why. This is shown in
`tests/test_exposure.py::test_uc10_exposure_changes_the_ranking` and, against ClickHouse, in
`tests/test_exposure_live.py`. The data in both is synthetic. The plan's exit criterion asks for this
on partner data, which hasn't happened yet.

## Attack paths

```bash
aws iam get-account-authorization-details --output json > iam.json
curl -X POST "$API/v1/exposure/iam/import?account=111122223333" -H "Authorization: Bearer $TOKEN" --data-binary @iam.json
curl "$API/v1/exposure/attack-paths?principal=ci-deploy" -H "Authorization: Bearer $TOKEN"
```

For each user or role, Logforge collects its effective Allow statements: inline, attached, and its
groups'. A statement that explicitly denies an action takes it away. Logforge then checks the
identity against these capabilities:

| Capability | Severity | Any of |
|---|---|---|
| admin | critical | `*` on `*` |
| iam_write | critical | iam:CreateUser, Attach*/Put* policy, PassRole, UpdateAssumeRolePolicy, CreateAccessKey, AddUserToGroup |
| logging_tamper | high | cloudtrail:StopLogging/DeleteTrail/UpdateTrail, guardduty:DeleteDetector, config:StopConfigurationRecorder |
| secrets_read | high | secretsmanager:GetSecretValue, ssm:GetParameter, kms:Decrypt |
| data_read | medium | s3:GetObject, dynamodb:Scan, rds:DownloadDBLogFilePortion |
| compute_control | medium | ec2:RunInstances, lambda:UpdateFunctionCode, ssm:SendCommand |

A role is reachable when two things hold:

- its trust policy names the identity, its account, or `*`;
- the identity may call `sts:AssumeRole` on it.

Chains of roles are followed up to 4 hops, and each capability is reported by its shortest chain.
A principal can be named by ARN, user or role name, access key id, or an `assumed-role` session
ARN, so cloud alerts are ranked by what their identity can reach (UC3).

This is an upper bound. Conditions, SCPs, permission boundaries and resource policies aren't
evaluated, and the route says so in its response. Only AWS IAM is read so far.
