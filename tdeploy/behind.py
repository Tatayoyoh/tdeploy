"""Services deployed behind a gateway service: the ones docker-rollout cannot scale up (container_name,
ports, too big to run twice), whose calls a gateway service (e.g. a proxy) sends elsewhere meanwhile.

    heavy-service:
      container_name: heavy-service
      labels:
        - "tdeploy.behind=proxy"

To deploy them, tdeploy:
  1. rolls the gateway out with its answers for the update (its tdeploy.<name>.option<N> questions, e.g.
     gateway=<URL of a standby server>): zero downtime, and once docker-rollout has stopped the old gateway
     container, no call is left in progress on the services;
  2. recreates the services (`docker compose up --no-deps --force-recreate`) and waits until they are healthy;
  3. rolls the gateway out again as it was before (with its own answers when it is deployed too).

A service that does not become healthy stops the deployment with the gateway left switched: nothing goes
back to it. The gateway healthcheck should fail as long as it cannot serve with its answers for the update:
docker-rollout then rolls step 1 back and nothing is recreated.
"""

import time
from pathlib import Path

from tdeploy.compose import BEHIND_LABEL, load_services, rollout_exclusions, service_labels
from tdeploy.docker_rollout import rollout_service
from tdeploy.questions import format_env
from tdeploy.runner import CommandError, capture, run_streaming
from tdeploy.ui import console, print_error, print_success

# Longest wait for the recreated services to be healthy (a big dataset can take minutes to load)
WAIT_TIMEOUT = 30 * 60
POLL_INTERVAL = 5


def gateway_of(config) -> str:
    """Gateway service of a service deployed behind one, empty otherwise."""
    return service_labels(config).get(BEHIND_LABEL, "").strip()


def behind_groups(compose_file: Path, selected: list[str]) -> dict[str, list[str]]:
    """Selected services deployed behind a gateway, by gateway. ValueError for an unusable gateway."""
    services = load_services(compose_file)
    groups: dict[str, list[str]] = {}
    for name in selected:
        gateway = gateway_of(services.get(name))
        if not gateway:
            continue
        if gateway not in services:
            raise ValueError(f"{name}: {BEHIND_LABEL}={gateway} is not a service of {compose_file.name}")
        if gateway == name or gateway_of(services[gateway]):
            raise ValueError(f"{name}: its gateway {gateway} is itself deployed behind a gateway")
        reasons = rollout_exclusions(services[gateway])
        if reasons:
            raise ValueError(f"{name}: its gateway {gateway} cannot be rolled out ({', '.join(reasons)})")
        groups.setdefault(gateway, []).append(name)
    return groups


def _container_states(compose_file: Path, services: list[str]) -> list[tuple[str, str, str]]:
    """(name, status, health) of the containers of the services; health is empty without healthcheck."""
    states = []
    for service in services:
        ids = capture(["docker", "compose", "-f", str(compose_file), "ps", "--all", "--quiet", service]).split()
        if not ids:
            states.append((service, "missing", ""))
            continue
        output = capture(
            [
                "docker",
                "inspect",
                "--format",
                "{{.Name}} {{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}",
                *ids,
            ]
        )
        for line in output.splitlines():
            name, status, health = (line.strip().lstrip("/").split(" ") + ["", ""])[:3]
            states.append((name, status, health))
    return states


def wait_healthy(compose_file: Path, services: list[str], timeout: int = WAIT_TIMEOUT) -> bool:
    """Wait until every container of the services runs, healthy when it has a healthcheck."""
    start = time.monotonic()
    with console.status("[bold cyan]Waiting for healthy containers...[/bold cyan]", spinner="dots") as status:
        while True:
            try:
                states = _container_states(compose_file, services)
            except CommandError as error:
                print_error(f"Cannot read the containers state: {error.stderr.strip() or error}")
                return False
            pending = []
            for name, state, health in states:
                if state in ("exited", "dead"):
                    print_error(f"{name} {state}")
                    return False
                if state != "running" or health not in ("", "healthy"):
                    pending.append(f"{name} {health or state}")
            if not pending:
                return True
            elapsed = int(time.monotonic() - start)
            if elapsed > timeout:
                print_error(f"Not healthy after {timeout}s: {', '.join(pending)}")
                return False
            status.update(f"[bold cyan]Waiting for healthy containers ({elapsed}s): {', '.join(pending)}[/bold cyan]")
            time.sleep(POLL_INTERVAL)


def deploy_behind(
    compose_file: Path,
    gateway: str,
    services: list[str],
    during: dict[str, str] | None,
    after: dict[str, str],
    env: dict[str, str],
) -> bool:
    """Recreate the services behind their gateway, switched with the `during` answers meanwhile (None:
    it already runs with them) and rolled out with the `after` ones at the end; env: the answers of the
    services. False on failure, the error printed, with what state the gateway is left in."""
    names = ", ".join(services)

    # 1. Gateway switched: docker-rollout ends once the old container finished its calls in progress
    if during is None:
        during = {}
        print_success(f"'{gateway}' already on its setting for the update: not switched")
    elif rollout_service(compose_file, gateway, during) != 0:
        print_error(f"'{gateway}' could not be switched ({format_env(during)}): {names} not restarted")
        return False
    else:
        print_success(f"'{gateway}' switched ({format_env(during) or 'unchanged'})")

    # 2. Services recreated without traffic
    command = ["docker", "compose", "-f", str(compose_file), "up", "--detach", "--no-deps", "--force-recreate"]
    if run_streaming(command + services, status_message=f"Recreating {names}...", env=env) != 0 or not wait_healthy(
        compose_file, services
    ):
        print_error(
            f"{names} not healthy: '{gateway}' left as it is ({format_env(during) or 'not switched'}). "
            f"Once they are healthy, deploy '{gateway}' to switch it back."
        )
        return False
    print_success(f"{names} recreated and healthy")

    # 3. Gateway back
    if rollout_service(compose_file, gateway, after) != 0:
        print_error(f"'{gateway}' could not be switched back ({format_env(after)}): deploy it again")
        return False
    print_success(f"'{gateway}' switched back ({format_env(after) or 'compose defaults'})")
    return True
