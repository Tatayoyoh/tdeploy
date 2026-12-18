import os
import subprocess
import sys

from tdeploy.ui import console, print_error


class CommandError(Exception):
    def __init__(self, command: str, returncode: int, stderr: str):
        self.command = command
        self.returncode = returncode
        self.stderr = stderr
        super().__init__(f"Command failed: {command} (exit {returncode})")


def run(
    command: list[str],
    status_message: str,
    capture_output: bool = False,
    cwd: str | None = None,
) -> subprocess.CompletedProcess:
    with console.status(f"[bold cyan]{status_message}[/bold cyan]", spinner="dots"):
        result = subprocess.run(
            command,
            capture_output=capture_output,
            text=True,
            cwd=cwd,
        )
    if result.returncode != 0:
        print_error(f"Command failed: {' '.join(command)}")
        raise CommandError(" ".join(command), result.returncode, result.stderr or "")
    return result


def capture(command: list[str]) -> str:
    """Run a command without spinner (usable inside another live display), return its stdout."""
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        raise CommandError(" ".join(command), result.returncode, result.stderr or "")
    return result.stdout.strip()


def run_streaming(
    command: list[str],
    status_message: str,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
) -> int:
    """Run command with full terminal access (supports interactive prompts like SSH passphrase).

    env: variables added to the environment of the command (e.g. for docker compose interpolation).
    """
    console.print(f"  [bold cyan]{status_message}[/bold cyan]")
    try:
        tty = open("/dev/tty", "r")
    except OSError:
        tty = None
    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            stdin=tty or sys.stdin,
            env={**os.environ, **env} if env else None,
        )
    finally:
        if tty:
            tty.close()
    return result.returncode
