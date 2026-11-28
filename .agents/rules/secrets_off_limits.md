# Secrets Rule: `.env` and `service_account.json` Strictly Off-Limits

**CRITICAL SECURITY DIRECTIVE FROM USER (ZERO EXCEPTIONS):**
- **`.env` (including `.env.local`, `.env.production`, `.env.development`) and `service_account.json` (including `*service_account*.json`) are strictly off-limits and MUST NOT be read, searched, or modified at all.**
- **NEVER access these files via any tool or command:** Do NOT call `read`, `edit`, `write`, `grep`, `glob`/`find_file_by_name`, shell commands (`cat`, `type`, `Get-Content`, `head`, `tail`, `Select-String`, `git diff`), Python/Node snippets (`open()`, `Path.read_text()`, `dotenv_values()`, dumping `os.environ` after `load_dotenv()`), or subagents on them — even if IDE metadata shows them open in the editor.
- **Safe alternative:** Check `.env.template` or `src/config.py` to see expected environment variable names, and ask the user to update `.env` directly if a new secret is needed.
