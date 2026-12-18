# TDeploy

Interactive CLI tool for **zero-downtime** Docker Compose deployments via [docker-rollout](https://github.com/wowu/docker-rollout).

## Features

- Automatic `docker-rollout` installation if missing
- Optional private registry login before pulling (`.tdeploy` config)
- Optional git pull before deployment (compose file re-read afterwards)
- Multi-select checkbox for service selection (auto-selected when only one service)
- Optional docker compose build
- Rolling deploy service by service (`docker rollout`)
- Deploy-time questions declared in compose labels, answers passed as environment variables
- Services that cannot be rolled out (`container_name`, `ports`) restarted behind a gateway service switched meanwhile
- Deployment history tracking (`.tdeploy`)
- One-command rollback to previous commit

Interactive rollout flow:
1. Checks/installs `docker-rollout`
2. Logs in to the registry if credentials are set in `.tdeploy`
3. Detects `docker-compose.yaml` / `docker-compose.yml` in current directory
4. Asks whether to git pull (before selection, so the compose file is up to date)
5. Presents service selection (multi-select checkbox; auto-selected if only one)
6. Asks the deployment options of the selected services (labels `tdeploy.<name>.option<N>`)
7. Asks whether to docker compose build
8. Restarts the services behind a gateway (label `tdeploy.behind`), then runs `docker rollout` for each other selected service
9. Records commit ID in `.tdeploy`

## Installation

### Quick install (prebuilt binary)

```bash
curl -LsSf https://raw.githubusercontent.com/Tatayoyoh/tdeploy/main/install.sh | sh
```

Downloads the latest release binary to `~/.local/bin/tdeploy`.

Server Prerequisites
- Docker with Docker Compose v2
- Git

## Usage

**Deploy**
```bash
tdeploy
```

**Rollback**
```bash
tdeploy rollback
```

Checks out the previous commit (from `.tdeploy`), then runs the deployment flow without the git pull prompt.

## Deployment options (compose labels)

A service declares the questions tdeploy asks when it is deployed, one per name, its options in the order of
their number:

```yaml
  proxy:
    environment:
      - MAINTENANCE=${MAINTENANCE:-false}
      - GATEWAY=${GATEWAY:-local}
    labels:
      - "tdeploy.maintenance.option1=false"
      - "tdeploy.maintenance.option2=true"
      - "tdeploy.gateway.option1=local"
      - "tdeploy.gateway.option2=https://standby.example.com/router"
```

- The answer sets the variable of the name in upper case (`MAINTENANCE`, `GATEWAY`; `-` and `.` become `_`) in
  the environment of the `docker rollout` / `docker compose` commands: the compose file uses it by interpolation,
  so a `docker compose up` run without tdeploy falls back to `.env` or to the default. tdeploy warns about a
  variable the service config never interpolates.
- An option is a plain value, or assignments `name=value;name=value` setting several variables:
  `tdeploy.gateway.option2=gateway=https://standby.example.com/router;gateway_timeout=30`.
- The option preselected is the one the running container has: Enter keeps the service as it is.
- A question with a single option is not asked, its option is applied.

## Services behind a gateway

A service docker-rollout cannot scale up (`container_name`, `ports`, too big to run twice) is excluded from the
rollout, unless it names the service that takes its calls while it restarts:

```yaml
  heavy-service:
    container_name: heavy-service
    labels:
      - "tdeploy.behind=proxy"
```

Selected, it is deployed in three steps, the questions of the gateway asked twice (while it restarts, after):

1. the gateway is rolled out with its answers for the restart (e.g. `gateway=https://standby…`): once
   docker-rollout has stopped the old gateway container, no call is in progress on the service;
2. the service is recreated (`docker compose up --no-deps --force-recreate`) and tdeploy waits until it is healthy
   (30 min at most);
3. the gateway is rolled out with its answers for after (preselected: its setting before the update).

- The gateway must be a rollable service of the same compose file. Its healthcheck should fail as long as it
  cannot serve with its answers for the restart: docker-rollout then rolls step 1 back and nothing is recreated.
- A service not healthy at step 2 stops the deployment with the gateway left switched. Run `tdeploy` again once it
  is fixed: a gateway already on its setting for the restart is not rolled out again.
- Several services behind the same gateway are recreated together, with a single switch.

## Configuration (`.tdeploy`)

`tdeploy` keeps its state and optional settings in a single `.tdeploy` YAML file in the current directory. It is created/updated automatically and should be **gitignored** (it may hold a registry token).

```yaml
# Optional — auto docker login before pulling private images.
# Omit this block entirely to rely on an existing `docker login`.
registry:
  login: myuser
  token: dckr_pat_xxxxx   # use a scoped, read-only access token
  url:                    # empty = Docker Hub; else e.g. registry.example.com

# Machine-managed — deployment history, oldest first.
history:
  - <commit-sha>
```

Notes:
- The token is passed to `docker login` via `--password-stdin` (never on the command line). `chmod 600 .tdeploy` and gitignore it.
- The file is rewritten on each recorded deploy, so hand-written comments are not preserved.
- A legacy `.tdeploy_history` file (one SHA per line) is still read as a fallback and migrated into `.tdeploy` on the next deploy.

## Development

```bash
uv sync
ln -s docker-compose-sample.yaml docker-compose.yaml
docker compose up -d
uv run tdeploy
```

Host Prerequisites
- Python >= 3.11
- Docker with Docker Compose v2
- Git
- [uv](https://docs.astral.sh/uv/) for project management

## Binary build (Nuitka)

System prerequisites:
```bash
sudo apt install patchelf ccache
```

Build:
```bash
uv run python -m nuitka --onefile --python-flag=-m --output-dir=dist --output-filename=tdeploy --include-package=rich._unicode_data tdeploy
```

Produces a standalone `dist/tdeploy` binary you can copy to any server.


