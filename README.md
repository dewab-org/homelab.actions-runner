# homelab.actions-runner

[![Publish Runner Image](https://github.com/dewab-org/homelab.actions-runner/actions/workflows/publish-image.yml/badge.svg)](https://github.com/dewab-org/homelab.actions-runner/actions/workflows/publish-image.yml)

Custom GitHub Actions runner image for ARC, published privately to GHCR.

The image extends `ghcr.io/actions/actions-runner:latest`, installs a homelab CA into the container trust store at build time, and adds common infrastructure tooling:

- Python 3.12 via the base distro `python3`
- `pip`
- `ansible-core` 2.21 in an isolated virtualenv (`/opt/ansible`): the newest line on Python 3.12, still supporting Python 3.9 (EL9) targets
- Packer
- Terraform
- `sshpass`
- `xorriso`
- `git`, `curl`, `jq`, `rsync`, `zip`, `unzip`

It also removes what the runner never uses, because it only adds findings:
Docker Engine (the scale set runs `containerMode: kubernetes`, so there is no
daemon; images are built with `buildctl` against a BuildKit daemon) and
npm from the runner's bundled Node. The build fails if either comes back.

Packer and Terraform are fetched in a separate builder stage and only the final binaries are copied into the runtime image.

## Build-Time CA Injection

The CA is stored as an organization Actions secret and passed to Docker BuildKit as a secret during the publish workflow. The Docker build installs it into `/usr/local/share/ca-certificates/` and runs `update-ca-certificates`, so the trust store is present in the final image without carrying long-lived credentials into the container.

Local build example:

```bash
vault kv get -field=ca_crt secret/github-arc > /tmp/homelab-ca.crt
docker build \
  --secret id=homelab_ca,src=/tmp/homelab-ca.crt \
  --build-arg PACKER_VERSION=1.14.2 \
  --build-arg TERRAFORM_VERSION=1.14.6 \
  -t ghcr.io/<owner>/actions-runner:dev .
```

## GitHub Actions Publishing

The workflow at `.github/workflows/publish-image.yml` runs on `ubuntu-latest` and uses the hosted runner's Docker Engine directly.

The workflow:

1. Reads the CA PEM from the `HOMELAB_CA_PEM` Actions secret.
2. Resolves the latest stable Packer and Terraform releases from GitHub.
3. Builds the image.
4. Publishes it to `ghcr.io/<owner>/actions-runner`.

Expected repository configuration:

- Organization or repository secret `HOMELAB_CA_PEM`: the PEM bundle baked into the runner image
- Organization or repository secret `GHCR_USERNAME`: account name used to push the image
- Organization or repository secret `GHCR_TOKEN`: token with `write:packages` for `ghcr.io`

## Shared image pipeline

Other repositories build their images with these pieces. Pin them to a
commit SHA.

**`.github/workflows/build-image.yml`** (reusable workflow) builds one image and
publishes it to Harbor and GHCR. `builder` picks where the build runs:

| `builder` | Where | Notes |
| --- | --- | --- |
| `cluster` (default) | BuildKit in k3s (`homelab.k8s-workloads/buildkit`) | 4 CPU, on `k3s-n02` |
| `docker01` | BuildKit on docker01 (`homelab.awx-automations` `playbooks/deploy-buildkit.yml`) | 6 CPU; needs the client certificate mounted in the runner pods. Falls back to `cluster` with a warning when it does not answer |

`prepare` runs shell commands in the checkout first, for a build context that has
to be generated. `publish: false` builds without pushing, for pull requests.
`immutable: true` refuses to overwrite a tag that is already published. The
`build_secrets` secret passes `id=value` lines to `RUN --mount=type=secret`.

There is no Docker on the runners, so an image is tested by a `test` stage in its
own Dockerfile that the last stage depends on. A failing test then fails the
build and nothing is pushed.

Start a test that opens ports with `RUN --network=none`. Builds on docker01 share
one network, so two at once collide on `127.0.0.1`: on 2026-12-29 two NetBox
tests met in one PostgreSQL.

**`.github/actions/harbor-scan`** (composite action) fails a job on fixable
HIGH/CRITICAL findings, using the scan Harbor runs on every push. The runner
downloads and scans nothing. It also writes the findings as SARIF for GitHub's
Security tab:

```yaml
scan:
  needs: build
  runs-on: arc-runners
  permissions:
    contents: read
    security-events: write
  steps:
    - uses: dewab-org/homelab.actions-runner/.github/actions/harbor-scan@<sha>
      with:
        image: harbor.lab.local/homelab/my-image:1.2.3
        packages: os # or `all`
        severity: high # or `critical`
        sarif_file: scan.sarif
    - if: always()
      uses: github/codeql-action/upload-sarif@v4
      with:
        sarif_file: scan.sarif
```

A missing, failed or unreadable scan fails the job; it never passes for clean.
Harbor's report has no file paths, so alerts name the image and package.

**`.github/actions/promote-tag`** (composite action) points a moving tag such as
`latest` at an image already in GHCR. Use it after the scan gate. With
`overwrite: false` it leaves an existing tag alone.

## Quality Checks

The repo includes `.pre-commit-config.yaml` for local checks:

- `gitleaks`
- `hadolint` for the Dockerfile
- basic YAML and whitespace checks

Local usage:

```bash
python3 -m pip install pre-commit
pre-commit run --all-files
```

## ARC Usage

Point your ARC runner scale set at the published image:

```yaml
template:
  spec:
    containers:
      - name: runner
        image: ghcr.io/<owner>/actions-runner:latest
```

If your workflows use job containers or DinD, those containers still need their own CA trust strategy.
