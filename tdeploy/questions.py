"""Deploy-time questions declared in the labels of a compose service.

    labels:
      - "tdeploy.maintenance.option1=false"
      - "tdeploy.maintenance.option2=true"
      - "tdeploy.gateway.option1=local"
      - "tdeploy.gateway.option2=https://service.example.com/router"

Each name (maintenance, gateway) is one question, its options in the order of their number. The answer
sets the environment variable of the name in upper case (MAINTENANCE, GATEWAY) for the docker compose
commands that deploy the service. The compose file uses it by interpolation, so that a `docker compose up`
run without tdeploy falls back to .env or to the default:

    environment:
      - GATEWAY=${GATEWAY:-local}

An option is either a plain value, or a list of assignments `name=value;name=value` setting several
variables: `tdeploy.gateway.option2=gateway=https://service.example.com/router;gateway_timeout=30`.

The option preselected is the one the running container has: Enter keeps the service as it is.
"""

import json
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from tdeploy.runner import CommandError, capture

QUESTION_LABEL = re.compile(r"^tdeploy\.(?P<name>[A-Za-z0-9_-]+)\.option(?P<number>\d+)$")
ASSIGNMENTS = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def env_name(name: str) -> str:
    """Environment variable of a question or assignment name: gateway-url -> GATEWAY_URL."""
    return re.sub(r"[^A-Za-z0-9_]", "_", name).upper()


@dataclass
class Option:
    text: str  # as the label writes it
    env: dict[str, str]  # the variables it sets

    def matches(self, env: dict[str, str]) -> bool:
        return bool(self.env) and all(env.get(key) == value for key, value in self.env.items())


@dataclass
class Question:
    name: str
    options: list[Option]

    @property
    def variables(self) -> list[str]:
        return list(dict.fromkeys(var for option in self.options for var in option.env))


def parse_option(name: str, text: str) -> Option:
    text = text.strip()
    if ASSIGNMENTS.match(text):
        env = {}
        for assignment in text.split(";"):
            key, _, value = assignment.partition("=")
            if key.strip():
                env[env_name(key.strip())] = value.strip()
        return Option(text, env)
    return Option(text, {env_name(name): text})


def parse_questions(labels: dict[str, str]) -> list[Question]:
    """Questions of the tdeploy.<name>.option<N> labels, in the order of their first label."""
    found: dict[str, list[tuple[int, Option]]] = {}
    for key, value in labels.items():
        match = QUESTION_LABEL.match(key.strip())
        if match:
            option = parse_option(match["name"], value)
            found.setdefault(match["name"], []).append((int(match["number"]), option))
    return [
        Question(name, [option for _, option in sorted(options, key=lambda item: item[0])])
        for name, options in found.items()
    ]


def unused_variables(config: dict, questions: list[Question]) -> list[str]:
    """Variables of the questions the service config never interpolates: their answer would change nothing."""
    text = yaml.safe_dump({key: value for key, value in config.items() if key != "labels"})
    return [
        var
        for question in questions
        for var in question.variables
        if not re.search(r"\$\{?" + re.escape(var) + r"(?![A-Za-z0-9_])", text)
    ]


def running_env(compose_file: Path, service: str) -> dict[str, str]:
    """Environment of the running container of a service (its first one), empty when none runs."""
    try:
        ids = capture(["docker", "compose", "-f", str(compose_file), "ps", "--quiet", service]).split()
        if not ids:
            return {}
        raw = capture(["docker", "inspect", "--format", "{{json .Config.Env}}", ids[0]])
    except CommandError:
        return {}
    env = {}
    for item in json.loads(raw or "null") or []:
        key, _, value = item.partition("=")
        env[key] = value
    return env


def ask(service: str, questions: list[Question], current: dict[str, str], context: str = "") -> dict[str, str]:
    """Ask the questions of a service, return the variables of the answers."""
    from InquirerPy import inquirer
    from InquirerPy.base.control import Choice

    env: dict[str, str] = {}
    for question in questions:
        if len(question.options) == 1:
            env.update(question.options[0].env)
            continue
        default = next((i for i, option in enumerate(question.options) if option.matches(current)), 0)
        choices = [
            Choice(value=i, name=option.text + ("  (current)" if option.matches(current) else ""))
            for i, option in enumerate(question.options)
        ]
        index = inquirer.select(
            message=f"{service}{context} — {question.name}:",
            choices=choices,
            default=default,
        ).execute()
        env.update(question.options[index].env)
    return env


def format_env(env: dict[str, str]) -> str:
    return " ".join(f"{key}={value}" for key, value in env.items())
