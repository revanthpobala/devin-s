"""PreToolUse hook: hard-block any access to .env and service_account.json."""
import json
import os
import re
import sys

ALLOWED_ENV_SUFFIXES = (".template", ".example", ".sample", ".schema", ".dist")

CMD_ENV_RE = re.compile(
    r"""(?:^|[\s'"`/\\=<>:(\[{,;])\.env(?:\.(?!template\b|example\b|sample\b|schema\b|dist\b)[A-Za-z0-9_.-]+|\.+)?(?=$|[\s'"`:/\\)>\]};,])""",
    re.IGNORECASE,
)
CMD_SA_RE = re.compile(
    r"""service[_-]?account[^/\s'"`<>|*?]*\.json""",
    re.IGNORECASE,
)
CMD_DOTENV_DUMP_RE = re.compile(
    r"""\bdotenv_values\s*\(""",
)
PATCH_HEADER_RE = re.compile(
    r"""^(?:\*\*\*\s+(?:Update|Add|Delete)\s+File:\s+|(?:\+\+\+|---)\s+[ab]/)?(.+)$"""
)


def _ForbiddenName(name: str) -> str | None:
    cleaned = name.split("::")[0]
    cleaned = re.sub(r":\$data$", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.strip().strip("'\"").rstrip(". ").lower()
    if not cleaned:
        return None
    if cleaned == ".env":
        return ".env"
    if cleaned.startswith(".env.") and not cleaned.endswith(ALLOWED_ENV_SUFFIXES):
        return cleaned
    if cleaned.endswith(".json") and ("service_account" in cleaned or "service-account" in cleaned):
        return cleaned
    return None


def check_path(raw: str) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    norm = raw.replace("\\", "/")
    for part in norm.split("/"):
        hit = _ForbiddenName(part)
        if hit:
            return hit
        # Also catch wildcards directly targeting .env or service_account.json (e.g. ".env*", "*service_account*")
        stripped = part.strip("*?[]{}")
        if stripped in (".env", "service_account", "service-account", "service_account.json", "service-account.json"):
            return part
        if part.lower().startswith(".env*") and not part.lower().endswith(ALLOWED_ENV_SUFFIXES):
            return part
        if any(ch in part for ch in "*?[") and (
            "service_account" in part.lower() or "service-account" in part.lower()
        ):
            return part
    return None


def check_command(cmd: str) -> str | None:
    if not isinstance(cmd, str) or not cmd.strip():
        return None
    if CMD_ENV_RE.search(cmd):
        return ".env reference in shell command"
    if CMD_SA_RE.search(cmd):
        return "service_account.json reference in shell command"
    if CMD_DOTENV_DUMP_RE.search(cmd):
        return "dotenv_values() secret dump in shell command"
    if "load_dotenv" in cmd and "environ" in cmd:
        return "load_dotenv() + os.environ dump in shell command"
    return None


def inspect_payload(data: dict) -> str | None:
    tool = (data.get("tool_name") or "").lower()
    inp = data.get("tool_input") or {}
    if not isinstance(inp, dict):
        return None

    for key in ("file_path", "notebook_path", "path", "resource_uri", "uri", "target_file"):
        if key in inp:
            hit = check_path(inp.get(key))
            if hit:
                return f"Access to '{hit}' via {tool or 'tool'}.{key}"

    if "glob_pattern" in inp:
        hit = check_path(inp.get("glob_pattern"))
        if hit:
            return f"Glob targeting '{hit}' via {tool}.glob_pattern"

    if tool in ("glob", "find_file_by_name") and "pattern" in inp:
        hit = check_path(inp.get("pattern"))
        if hit:
            return f"File search targeting '{hit}' via {tool}.pattern"

    if "patch" in inp and isinstance(inp["patch"], str):
        for line in inp["patch"].splitlines():
            if line.startswith(("*** ", "+++ ", "--- ")):
                m = PATCH_HEADER_RE.match(line.strip())
                if m:
                    hit = check_path(m.group(1))
                    if hit:
                        return f"Patch targeting '{hit}'"

    for key in ("command", "text_input", "bytes_input"):
        if key in inp:
            hit = check_command(inp.get(key))
            if hit:
                return hit

    return None


def block(reason: str) -> None:
    msg = (
        f"BLOCKED BY STRICT SECURITY POLICY: {reason}. "
        ".env and service_account.json are strictly off-limits and must NEVER be read, searched, or modified."
    )
    sys.stdout.write(json.dumps({"decision": "block", "reason": msg}) + "\n")
    sys.stdout.flush()
    sys.stderr.write(msg + "\n")
    sys.stderr.flush()
    sys.exit(2)


def main() -> None:
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            sys.exit(0)
        data = json.loads(raw)
    except Exception:
        sys.exit(0)

    violation = inspect_payload(data)
    if violation:
        block(violation)
    sys.exit(0)


if __name__ == "__main__":
    main()
