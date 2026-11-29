"""Backend 'claude-code': run each model role as a headless Claude Code process (`claude -p`).

It uses the Claude Code login (subscription), not API tokens. Every call is a separate process with a
fresh context, so the blind second review and each verification really are independent. The model reads
the PDF and the page texts with its Read tool and recomputes numbers with local Python.
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

TIMEOUT = 60 * 60  # one role call may take long for big texts


class ClaudeCodeError(RuntimeError):
    pass


def _version_key(p: str):
    m = re.search(r"claude-code-(\d+)\.(\d+)\.(\d+)", p)
    return tuple(int(x) for x in m.groups()) if m else (0, 0, 0)


def find_cli(configured: str = "") -> str:
    """Configured path, then PATH, then the binary bundled with the VS Code / Cursor extension."""
    if configured:
        if Path(configured).exists():
            return configured
        raise ClaudeCodeError(f"models.claude_cli not found: {configured}")
    for name in ("claude", "claude.exe", "claude.cmd"):
        hit = shutil.which(name)
        if hit:
            return hit
    home = Path.home()
    candidates = []
    for ext_dir in (".vscode/extensions", ".vscode-insiders/extensions", ".cursor/extensions"):
        candidates += glob.glob(str(home / ext_dir / "anthropic.claude-code-*" / "resources" / "native-binary" / "claude*"))
    candidates += [str(home / ".local" / "bin" / "claude"), str(home / ".claude" / "local" / "claude")]
    candidates = [c for c in candidates if Path(c).is_file()]
    if candidates:
        return sorted(candidates, key=_version_key)[-1]
    raise ClaudeCodeError("Claude Code CLI not found. Install Claude Code, log in once with `claude`, "
                          "or set models.claude_cli in config.toml (or use models.backend = \"api\").")


def _env() -> dict:
    """Drop API credentials so the CLI uses the Claude Code login (subscription) instead of billing tokens."""
    env = dict(os.environ)
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        env.pop(k, None)
    return env


def command(cli: str, *, model: str, system: str, schema: dict, effort: str, web_search: bool, add_dirs: list[str]) -> list[str]:
    tools = ["Read", "Glob", "Grep", "Bash", "PowerShell"]
    allowed = ["Read", "Glob", "Grep",
               "Bash(python *)", "Bash(python3 *)", "PowerShell(python *)", "PowerShell(py *)"]
    if web_search:
        tools += ["WebSearch", "WebFetch"]
        allowed += ["WebSearch", "WebFetch"]
    cmd = [cli, "-p", "--output-format", "json", "--json-schema", json.dumps(schema, ensure_ascii=False),
           "--system-prompt", system, "--model", model, "--effort", effort,
           "--tools", *tools, "--allowedTools", *allowed,
           "--permission-mode", "dontAsk", "--no-session-persistence", "--strict-mcp-config"]
    for d in add_dirs:
        cmd += ["--add-dir", d]
    return cmd


def parse(stdout: str) -> tuple[dict, dict]:
    """Parse the `--output-format json` result of `claude -p`."""
    try:
        res = json.loads(stdout)
    except json.JSONDecodeError as e:
        raise ClaudeCodeError(f"no JSON from claude -p: {stdout[:300]!r}") from e
    if res.get("is_error") or res.get("subtype") != "success":
        raise ClaudeCodeError(f"claude -p failed ({res.get('subtype')}): {str(res.get('result'))[:300]}")
    data = res.get("structured_output")
    if data is None:
        try:
            data = json.loads(res.get("result") or "")
        except json.JSONDecodeError as e:
            raise ClaudeCodeError("claude -p returned no structured output") from e
    u = res.get("usage") or {}
    models = list((res.get("modelUsage") or {}).keys())
    meta = {
        "model": ", ".join(models) or "claude-code",
        "request_id": res.get("session_id"),
        "usage": {k: u.get(k, 0) or 0 for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")},
        "backend": "claude-code",
        "api_equivalent_usd": res.get("total_cost_usd"),
    }
    return data, meta


def validate(data: dict, schema: dict, path: str = "$") -> None:
    """Minimal structural check (required keys and types); the CLI already validates against the schema."""
    t = schema.get("type")
    if t == "object":
        if not isinstance(data, dict):
            raise ClaudeCodeError(f"{path}: expected object")
        for k in schema.get("required", []):
            if k not in data:
                raise ClaudeCodeError(f"{path}: missing '{k}'")
        for k, sub in schema.get("properties", {}).items():
            if k in data:
                validate(data[k], sub, f"{path}.{k}")
    elif t == "array":
        if not isinstance(data, list):
            raise ClaudeCodeError(f"{path}: expected array")
        for i, item in enumerate(data):
            validate(item, schema.get("items", {}), f"{path}[{i}]")
    elif t == "integer" and not isinstance(data, int):
        raise ClaudeCodeError(f"{path}: expected integer")
    elif t == "string" and not isinstance(data, str):
        raise ClaudeCodeError(f"{path}: expected string")


def structured(cfg, model: str, system: str, prompt: str, schema: dict, *, cwd: Path, add_dirs: list[str],
               effort: str = "high", web_search: bool = False, runner=None) -> tuple[dict, dict]:
    cli = find_cli(cfg["models"].get("claude_cli", ""))
    cmd = command(cli, model=model, system=system, schema=schema, effort=effort, web_search=web_search, add_dirs=add_dirs)
    proc = (runner or subprocess.run)(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8", errors="replace",
                  cwd=str(cwd), env=_env(), timeout=TIMEOUT)
    if proc.returncode != 0 and not proc.stdout.strip():
        raise ClaudeCodeError(f"claude -p exited with {proc.returncode}: {proc.stderr[:300]}")
    data, meta = parse(proc.stdout)
    validate(data, schema)
    return data, meta
