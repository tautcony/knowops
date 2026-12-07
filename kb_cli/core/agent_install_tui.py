"""Interactive terminal wizard for Agent setup."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from prompt_toolkit.application import Application
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.key_processor import KeyPressEvent
from prompt_toolkit.layout import FormattedTextControl, Layout, Window
from prompt_toolkit.styles import Style
from rich.console import Console
from rich.panel import Panel
from rich.text import Text

from kb_cli import __version__
from kb_cli.core import agent_profiles
from kb_cli.core.agent_install import InstallScope, install_project_agents, selected_profiles
from kb_cli.core.install import standalone_command_path


def choose(
    console: Console, question: str, choices: dict[str, str], selected: set[str], *, multiple: bool = False,
) -> list[str] | None:
    """Select from an inline list and leave the answer in the terminal transcript."""
    options = list(choices)
    cursor = 0 if multiple else options.index(next(iter(selected)))
    bindings = KeyBindings()

    @bindings.add("up")
    def move_up(event: KeyPressEvent) -> None:
        nonlocal cursor
        cursor = (cursor - 1) % len(options)

    @bindings.add("down")
    def move_down(event: KeyPressEvent) -> None:
        nonlocal cursor
        cursor = (cursor + 1) % len(options)

    @bindings.add(" ")
    def toggle(event: KeyPressEvent) -> None:
        if multiple:
            selected.symmetric_difference_update({options[cursor]})

    @bindings.add("enter")
    def confirm(event: KeyPressEvent) -> None:
        result = [option for option in options if option in selected] if multiple else [options[cursor]]
        event.app.exit(result=result)

    @bindings.add("escape")
    @bindings.add("c-c")
    @bindings.add("c-d")
    def cancel(event: KeyPressEvent) -> None:
        event.app.exit(result=None)

    def render() -> FormattedText:
        fragments = [("class:guide", "◆  "), ("class:question", question + "\n")]
        for index, option in enumerate(options):
            focused = index == cursor
            checked = option in selected if multiple else focused
            mark_style = "class:checked" if checked else "class:hint"
            if multiple:
                mark = "■ " if checked else "□ "
            else:
                mark = "● " if checked else "○ "
            fragments.extend(
                [
                    ("class:guide", "│  "),
                    (mark_style, mark),
                    ("class:focus" if focused else "", choices[option] + "\n"),
                ]
            )
        keys = "↑/↓ move  ·  Enter confirm  ·  Esc cancel"
        if multiple:
            keys = "↑/↓ move  ·  Space toggle  ·  Enter confirm  ·  Esc cancel"
        fragments.extend([("class:guide", "└  "), ("class:hint", keys)])
        return FormattedText(fragments)

    window = Window(
        FormattedTextControl(render),
        dont_extend_height=True,
        always_hide_cursor=True,
        wrap_lines=True,
    )
    application: Application[list[str] | None] = Application(
        layout=Layout(window),
        key_bindings=bindings,
        erase_when_done=True,
        style=Style.from_dict(
            {"guide": "ansicyan", "question": "bold", "checked": "ansigreen", "focus": "bold", "hint": "dim"}
        ),
    )
    try:
        result = application.run()
    except (EOFError, KeyboardInterrupt):
        result = None
    if result is None:
        console.print(Text.assemble(("└  ", "yellow"), "Installation cancelled."))
    elif not result:
        console.print(Text.assemble(("└  ", "dim"), "No Agents selected."))
    else:
        answer = ", ".join(choices[option] for option in result)
        console.print(Text.assemble(("◇  ", "green"), question))
        console.print(Text.assemble(("│  ", "dim"), (answer, "dim")))
    return result


def select_agents(console: Console) -> list[str] | None:
    profiles = agent_profiles.AGENT_PROFILES
    detected = {agent for agent, profile in profiles.items() if profile.detected(agent)}
    choices = {}
    for agent, profile in profiles.items():
        detection = "detected" if agent in detected else "not found"
        hint = f" · {profile.hint}" if profile.hint else ""
        choices[agent] = f"{profile.label} ({detection}){hint}"
    return choose(console, "Which Agents should kb-cli configure?", choices, detected, multiple=True)


class InstallProgress:
    """Report each completed or failed installation step in the terminal."""

    def __init__(self, total: int, console: Console | None = None) -> None:
        self.console = console or Console()
        self.total = total
        self.current = 0

    @contextmanager
    def step(self, title: str) -> Generator[None, None, None]:
        self.current += 1
        message = f"[{self.current}/{self.total}] {title}"
        try:
            with self.console.status(Text(message), spinner="dots"):
                yield
        except (Exception, KeyboardInterrupt):
            self.console.print(Text.assemble(("×  ", "red"), message))
            raise
        self.console.print(Text.assemble(("◇  ", "green"), message))


def run_install_wizard(
    root: Path, agents: list[str] | None, scope: InstallScope | None, install_cli: bool | None,
) -> tuple[dict[str, Any], str] | None:
    """Gather install choices before running the shared installer."""
    console = Console()
    console.print(Text.assemble(("┌  ", "dim"), (f"kb-cli v{__version__}", "bold")))
    selected = agents or select_agents(console)
    if not selected:
        return None
    selected_profiles(selected)

    destination = standalone_command_path()
    if destination is not None and install_cli is None:
        answer = choose(
            console,
            "Place kb-cli in your command directory?",
            {"yes": f"Install at {destination}", "no": "Keep using this executable"},
            {"no"},
        )
        if answer is None:
            return None
        install_cli = answer[0] == "yes"
        if not install_cli:
            console.print("│  The MCP server will use this executable at its current path.")
    elif install_cli is None:
        console.print("│  Using the existing kb-cli installation.")
    if scope is None:
        answer = choose(
            console,
            "Where should kb-cli configure Agents?",
            {"project": f"Just this project ({root})", "global": "All projects (user configuration)"},
            {"project"},
        )
        if answer is None:
            return None
        scope = InstallScope(answer[0])

    total = 2 + len(set(selected)) + (scope == InstallScope.PROJECT) + bool(install_cli)
    progress = InstallProgress(total, console)
    data, _ = install_project_agents(
        root, selected, scope=scope, install_cli=bool(install_cli), progress_step=progress.step,
    )
    if data["binary_note"]:
        console.print(Text(data["binary_note"]))
    skills = data["skills"]
    skills_path = Path(data["root"]) / skills["skills_dir"]
    console.print(Text.assemble(("◇  ", "green"), f"Query skills: {skills_path}"))
    if data["agents_md"]:
        action = "Updated" if data["agents_md"] == "appended" else data["agents_md"].capitalize()
        console.print(Text.assemble(("◇  ", "green"), f"{action} {root / 'AGENTS.md'}"))
    console.print(Panel(Text("\n".join(data["next_steps"])), title="Next steps", title_align="left", expand=False))
    console.print(Text.assemble(("└  ", "green"), "Agent setup complete."))
    return data, ""
