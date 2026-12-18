from pathlib import Path

from InquirerPy import inquirer
from InquirerPy.base.control import Choice

from tdeploy.behind import behind_groups, deploy_behind, gateway_of
from tdeploy.compose import (
    ComposeFileNotFoundError,
    classify_services,
    find_compose_file,
    load_services,
    parse_services,
    service_labels,
)
from tdeploy.docker_rollout import check_or_install, rollout_service
from tdeploy.history import get_current_commit, record_commit
from tdeploy.questions import ask, parse_questions, running_env, unused_variables
from tdeploy.registry import login_if_configured
from tdeploy.runner import CommandError, run_streaming
from tdeploy.ui import confirm, console, print_banner, print_error, print_step, print_success, print_warning

TOTAL_STEPS = 8


def select_services(services: list[str], gateways: dict[str, str] | None = None) -> list[str]:
    """gateways: gateway of each service deployed behind one, shown next to it."""
    gateways = gateways or {}
    # Single service -> nothing to choose, auto-select it.
    if len(services) == 1:
        console.print("  [dim]Only one service available — auto-selected.[/dim]")
        return list(services)
    return inquirer.checkbox(
        message="Select services to deploy:",
        choices=[
            Choice(value=s, name=f"{s}  (restarted behind {gateways[s]})" if s in gateways else s) for s in services
        ],
        validate=lambda result: len(result) >= 1,
        invalid_message="Select at least one service.",
        instruction="(Space = toggle, Enter = confirm)",
    ).execute()


def _questions(configs: dict, service: str):
    """Questions of a service (tdeploy.<name>.option<N> labels), warning about the ones its config ignores."""
    config = configs.get(service)
    questions = parse_questions(service_labels(config))
    for var in unused_variables(config, questions) if isinstance(config, dict) else []:
        print_warning(f"'{service}': {var} is not interpolated in its compose config (e.g. {var}=${{{var}}})")
    return questions


def ask_options(
    compose_file: Path, configs: dict, selected: list[str], groups: dict[str, list[str]]
) -> tuple[dict[str, dict[str, str]], dict[str, tuple[dict[str, str], dict[str, str]]]]:
    """Ask the deploy questions: (answers of each selected service, (during, after) answers of each gateway)."""
    questions = {service: _questions(configs, service) for service in dict.fromkeys([*selected, *groups])}

    switches = {}
    answers = {}
    for gateway, behind in groups.items():
        names = ", ".join(behind)
        current = running_env(compose_file, gateway)
        if not current:
            print_warning(f"'{gateway}' is not running")
        # Its setting while they restart, then the one it keeps (preselected: the current one)
        during, after = {}, {}
        if questions[gateway]:
            during = ask(gateway, questions[gateway], current, context=f" while {names} restart")
            after = ask(gateway, questions[gateway], current, context=f" after {names} restart")
        unchanged = bool(current) and all(current.get(key) == value for key, value in during.items())
        if unchanged:
            print_warning(
                f"'{gateway}' keeps its current setting while {names} restart: "
                "the calls it sends them fail meanwhile, unless that setting already sends them elsewhere"
            )
            if not confirm("Continue?", default=False):
                raise SystemExit(1)
        answers[gateway] = after
        # None: already on that setting (e.g. a retry after a failed update), not rolled out again
        switches[gateway] = (None if unchanged else during, after)

    for service in selected:
        if questions[service] and service not in answers:
            answers[service] = ask(service, questions[service], running_env(compose_file, service))

    if not answers and not switches:
        console.print("  [dim]No deployment option declared — skipping.[/dim]")
    return answers, switches


def run_deploy(skip_git_pull: bool = False):
    print_banner()

    # 1. docker-rollout check
    print_step(1, TOTAL_STEPS, "Checking docker-rollout...")
    check_or_install()
    print_success("docker-rollout ready")

    # Optional registry login from .tdeploy (no-op if not configured)
    login_if_configured()

    # 2. Find compose file
    print_step(2, TOTAL_STEPS, "Finding compose file...")
    try:
        compose_file = find_compose_file()
    except ComposeFileNotFoundError as e:
        print_error(str(e))
        raise SystemExit(1)

    console.print(f"  Found: [bold]{compose_file.name}[/bold]")

    # 3. Git pull (before service selection, so the compose file is up to date)
    if not skip_git_pull:
        if confirm("Git pull?", default=True):
            print_step(3, TOTAL_STEPS, "Pulling latest changes...")
            exit_code = run_streaming(["git", "pull"], status_message="Running git pull...")
            if exit_code != 0:
                print_error("Git pull failed.")
                raise SystemExit(1)
            print_success("Git pull complete")

    # 4. Parse services (after the pull) and select
    print_step(4, TOTAL_STEPS, "Service selection")
    services, excluded = parse_services(compose_file)
    configs = load_services(compose_file)

    if excluded:
        print_warning(
            "Excluded from rollout (incompatible with docker-rollout):"
        )
        for name, reasons in excluded.items():
            console.print(f"    [dim]- {name} ({', '.join(reasons)})[/dim]")

    if not services:
        print_error("No eligible services found in compose file.")
        raise SystemExit(1)

    gateways = {s: gateway_of(configs.get(s)) for s in services if gateway_of(configs.get(s))}
    selected = select_services(services, gateways)
    console.print(f"  Selected: [bold cyan]{', '.join(selected)}[/bold cyan]")

    try:
        groups = behind_groups(compose_file, selected)
    except ValueError as e:
        print_error(str(e))
        raise SystemExit(1)

    # 5. Deployment options (tdeploy.<name>.option<N> labels), all asked before building
    print_step(5, TOTAL_STEPS, "Deployment options")
    answers, switches = ask_options(compose_file, configs, selected, groups)

    # Split into build-based vs image-based services
    buildable, image_based = classify_services(compose_file, selected)

    # 6. Docker compose build — only for services that define a build: key
    if buildable:
        if confirm("Docker compose build?", default=True):
            print_step(6, TOTAL_STEPS, "Building services...")
            build_cmd = ["docker", "compose", "-f", str(compose_file), "build"] + buildable
            exit_code = run_streaming(build_cmd, status_message="Building images...")
            if exit_code != 0:
                print_error("Docker compose build failed.")
                raise SystemExit(1)
            print_success("Build complete")
    else:
        print_step(6, TOTAL_STEPS, "Building services...")
        console.print("  [dim]No build-based services selected — skipping build.[/dim]")

    # 7. Always pull images for image-based services
    if image_based:
        print_step(7, TOTAL_STEPS, "Pulling images...")
        pull_cmd = ["docker", "compose", "-f", str(compose_file), "pull"] + image_based
        exit_code = run_streaming(pull_cmd, status_message="Pulling images...")
        if exit_code != 0:
            print_error("Docker compose pull failed.")
            raise SystemExit(1)
        print_success("Pull complete")

    # 8. Deploy: services behind a gateway first (it stops on failure), then the rolling deploys
    print_step(8, TOTAL_STEPS, "Deploying services...")
    for gateway, behind in groups.items():
        during, after = switches[gateway]
        env = {key: value for service in behind for key, value in answers.get(service, {}).items()}
        if not deploy_behind(compose_file, gateway, behind, during, after, env):
            raise SystemExit(1)

    done = {service for behind in groups.values() for service in behind} | set(groups)
    failed = []
    for service in selected:
        if service in done:
            continue
        exit_code = rollout_service(compose_file, service, answers.get(service))
        if exit_code == 0:
            print_success(f"'{service}' rolled out")
        else:
            print_error(f"'{service}' rollout failed")
            failed.append(service)

    if failed:
        print_error(f"Failed services: {', '.join(failed)}")
        raise SystemExit(1)

    # Record commit
    try:
        commit_id = get_current_commit()
        record_commit(commit_id)
        print_success(f"Deployment recorded: {commit_id[:12]}")
    except CommandError:
        print_warning("Could not record commit (not a git repo?)")

    console.print("\n[bold green]Deployment complete![/bold green]")
