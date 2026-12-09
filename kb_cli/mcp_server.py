"""Expose the read-only CLI query commands as MCP tools."""

from __future__ import annotations

import inspect
import json
import subprocess
from pathlib import Path
from typing import Any

import anyio
import typer
from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server
from typer.core import TyperCommand
from typer.main import get_command

from kb_cli.core.cli_process import cli_command
from kb_cli.core.envelope import KBError, make_envelope
from kb_cli.core.skills_release import READ_ONLY_QUERY_COMMANDS


def _tool(name: str, command: TyperCommand) -> types.Tool:
    signatures = inspect.signature(command.callback, eval_str=True).parameters
    json_types = {str: "string", str | None: "string", int: "integer", int | None: "integer", bool: "boolean"}
    properties: dict[str, Any] = {}
    required = []
    for param in command.params:
        if param.name in ("root_opt", "json_opt"):
            continue
        schema = {"type": json_types[signatures[param.name].annotation], "description": param.help}
        if param.required:
            required.append(param.name)
        elif param.default is not None:
            schema["default"] = param.default
        properties[param.name] = schema
    return types.Tool(
        name=name,
        description=command.help,
        inputSchema={"type": "object", "properties": properties, "required": required, "additionalProperties": False},
        annotations=types.ToolAnnotations(readOnlyHint=True),
    )


def _cli_args(command: TyperCommand, arguments: dict[str, Any], tool: types.Tool) -> list[str]:
    options = []
    positionals = []
    for param in command.params:
        if param.name not in arguments:
            continue
        value = arguments[param.name]
        if getattr(param, "is_flag", False):
            options.extend((param.opts if value else param.secondary_opts)[:1])
            continue
        if tool.inputSchema["properties"][param.name]["type"] == "integer":
            value = int(value)
        if param.opts[0].startswith("-"):
            options.append(f"{param.opts[0]}={value}")
        else:
            positionals.append(str(value))
    return [*options, "--", *positionals] if positionals else options


async def _run_cli(args: list[str]) -> bytes:
    """Run the CLI with stdio detached from the MCP pipes."""
    result = await anyio.run_process(
        args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
    )
    return result.stdout or b""


def serve_mcp(root: Path, app: typer.Typer) -> None:
    """Run an MCP server that delegates calls to the installed CLI."""
    cli = get_command(app)
    queries: dict[str, tuple[tuple[str, ...], TyperCommand, types.Tool]] = {}
    for query in READ_ONLY_QUERY_COMMANDS:
        path = tuple(query.split())
        command = cli
        for part in path:
            command = command.commands[part]
        name = "kb_" + "_".join(path)
        queries[name] = (path, command, _tool(name, command))

    server = Server("kb-cli")

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return [tool for _, _, tool in queries.values()]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        path, command, tool = queries[name]
        args = [*cli_command(), "--root", str(root), "--json", *path]
        args.extend(_cli_args(command, arguments, tool))
        try:
            envelope = json.loads(await _run_cli(args))
        except (OSError, ValueError):
            error = KBError("QUERY_EXECUTION_ERROR", "The CLI did not return a JSON query result.")
            envelope = make_envelope(ok=False, command=" ".join(path), errors=[error.to_dict()])
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(envelope, ensure_ascii=False))],
            structuredContent=envelope,
            isError=not envelope["ok"],
        )

    async def run() -> None:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, server.create_initialization_options())

    anyio.run(run)
