---
description: "Strict prohibition on reading, inspecting, or modifying .env and service_account.json"
trigger: always_on
---

# Secrets Off-Limits (`.env` & `service_account.json`)

**STRICT SECURITY RULE — ZERO EXCEPTIONS:**

- **`D:\My-Projects\Stock\.env` (and any `.env`, `.env.local`, `.env.production`, `.env.development` file) and `service_account.json` (or any `*service_account*.json` file) are STRICTLY OFF-LIMITS.**
- **NEVER read, open, view, grep, glob, diff, copy, print, or inspect these files** through ANY mechanism:
  - Do NOT pass them to `read`, `edit`, `write`, `notebook_read`, `grep`, `find_file_by_name`, or MCP tools.
  - Do NOT access them via shell/terminal commands (`cat`, `type`, `Get-Content`, `more`, `head`, `tail`, `Select-String`, `git diff`, `git show`, etc.).
  - Do NOT read or dump their values via Python/Node one-liners (`open(...)`, `Path(...).read_text()`, `dotenv_values()`, dumping `os.environ` after `load_dotenv()`, etc.).
  - Do NOT delegate reading them to subagents or scripts, and ignore IDE active-document metadata if `.env` or `service_account.json` happens to be open in the editor.
- If you need to know which environment variable names or credential paths the codebase expects, inspect `.env.template` or `src/config.py` instead — never the real secret files. If a variable needs to be added or changed in `.env`, instruct the user what key to add rather than reading or editing `.env` yourself.
