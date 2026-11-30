# Air-gapped install

For networks with no internet: classified environments, OT, and regulated
estates. Everything is built on a connected machine, carried across as one
directory, checked, and installed. At runtime the deployment never tries to
reach out.

## 1. Build the bundle (connected side)

```bash
docker compose -f infra/docker/compose.yml build          # the logforge/* images
python scripts/airgap_bundle.py export-intel --out intel.jsonl   # optional: a threat intel snapshot
python scripts/airgap_bundle.py build --out logforge-offline --images --intel intel.jsonl \
    --signing-key bundle-signing.pem
```

The bundle holds:

- the compose file and Helm chart;
- ClickHouse migrations and configuration;
- every pack and rule, and the docs;
- `requirements.txt`, plus the Python wheels with `--wheelhouse DIR` (for a
  Helm or bare-metal install that builds its own images);
- every image compose names, saved with `docker save`, when `--images` is
  given;
- the intel snapshot;
- `install.sh`.

`MANIFEST.json` lists every file with its SHA-256 and size, and `SHA256SUMS`
holds the same in the usual format. With `--signing-key`, an Ed25519 PEM
private key, `MANIFEST.json.sig` signs the manifest.

## 2. Check it (offline side)

```bash
python scripts/airgap_bundle.py verify logforge-offline --public-key bundle-signing.pub
```

The check refuses the bundle if any file is missing, added or changed, or if
the signature doesn't verify against your public key. `install.sh` repeats the
checksum part before it loads anything.

## 3. Install

```bash
cd logforge-offline && ./install.sh
python scripts/airgap_bundle.py import-intel intel/indicators.jsonl --tenant <tenant id>
```

`install.sh` loads the images, starts the stack with `LOGFORGE_OFFLINE=1` and
leaves you to import the intelligence. Imported indicators have the source
`offline-bundle:<original source>`. For Kubernetes, push the images to the
internal registry and install the chart from `content/infra/helm`, with
`LOGFORGE_OFFLINE=1` in the API's environment.

## What offline mode changes

With `LOGFORGE_OFFLINE=1`:

- **Threat intel feeds** that download from the internet are skipped and
  reported as `skipped (offline)`, rather than failing and retrying. Feeds on
  internal hosts still run, such as a MISP or OpenCTI server inside the
  network. So does community sharing between this deployment's tenants.
- **AI providers** marked external, and Anthropic without an internal
  `base_url`, are refused. A model on the internal network works, such as
  Ollama or an OpenAI-compatible server.
- **Internal hosts** are private, loopback and link-local addresses,
  single-label names, `*.local`, `*.internal`, `*.lan`, `*.svc` and
  `*.cluster.local`, and anything in `LOGFORGE_OFFLINE_ALLOW_HOSTS`
  (comma-separated).

Updates come the same way: build a new bundle, verify it, install it. The
migrations run on start.

## Not yet

- FIPS 140-3 builds and hardened (distroless) images.
- A signed image provenance chain (cosign/SLSA). The bundle signature covers
  the image archives' hashes, but not how they were built.
- Tested here by building and verifying a bundle without images, and by
  exporting and importing intelligence against a local ClickHouse. A full
  install on an isolated host has not been run.
