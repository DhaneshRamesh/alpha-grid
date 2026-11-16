# Repository context and engineering discipline

Start with `docs/context/REPO_MAP.md` for architecture, entry points, contracts,
validation commands and dated research status. `docs/context/DECISIONS.md` holds
concise evidence-backed decision summaries and open questions.

These documents are navigation aids. Read the relevant implementation and tests
before changing behavior; dated documentation is not evidence of current remote
services or of ignored local datasets.

Run `powershell -NoProfile -File tools/repo-context.ps1 -Check` (or `python3 tools/repo_context.py --check` on macOS/Linux) to detect changes
against `docs/context/merkle.json`. A stale index is a prompt to inspect changed
files and revise affected summaries. Refresh it with
`powershell -NoProfile -File tools/repo-context.ps1` (or `python3 tools/repo_context.py`) after updating context.
Stage new source files or add them to the script's explicit support list before
refreshing so Git includes them in the inventory.

Record facts, assumptions, decisions and verification results in context notes;
do not record private internal chain-of-thought or credentials.

## Ponytail Engineering Discipline (Simplicity & Restraint)

The best code is the code never written. Solve the whole problem with the least new code.
Walk the Ladder of Simplicity before adding new code:
1. **Does it need to exist?** Skip speculative options, wrappers, and config nobody asked for.
2. **Already in this codebase?** Reuse existing helpers, services, components, and patterns.
3. **Standard library or platform feature?** Use built-in language and runtime capabilities.
4. **Installed dependency?** Use what is already in `pyproject.toml` or `package.json`. Never add dependencies for simple logic.
5. **One clean line?** Keep values in native forms; a one-liner a reader gets at a glance beats an abstraction.
6. **Otherwise: the minimum complete code that works.**

**Lazy about complexity, never negligent about engineering standards:**
- Never cut trust-boundary validation, fail-closed access controls, error handling that prevents data loss, or safety checks.
- Alpha Grid's `SIMULATION_ONLY · NO REAL ORDERS` invariant and fail-closed broker blocks are permanent and non-negotiable.
- Any new non-trivial logic (branch, loop, parser, math, security) must leave a fail-closed test behind.
