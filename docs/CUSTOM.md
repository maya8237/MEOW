# Custom sources

Use Claude Code's native project folders directly:

```text
.claude/skills/NAME/SKILL.md
.claude/agents/NAME.md
```

MEOW discovers both automatically and reads the original files. No wrapper,
copy, registration, or `meow-*` folder is needed. Existing skills and agents
remain usable in Claude Code too. Personal definitions use the same folders
under `~/.claude/`.

Select skills and models in `.meow/config.toml` as usual:

```toml
[agent_skills]
default = ["my-skill"]
reviewer = ["review-checklist"]

[models]
my_agent = "sonnet"
```

Workflow steps and agent delegate lists reference agents by name. Hyphens in
agent names become underscores in model and permission role keys.

## Extra sources and scope

Use `[custom]` for definitions stored elsewhere or for role restrictions:

```toml
[custom]
skills = ["tools/meow/skills"]
agents = [{ path = "tools/meow/agents", roles = ["generator"] }]
workflows = ["tools/meow/workflows"]
```

Entries are paths or tables with `path`; skills/agents may also set `roles`.
Workflows cannot restrict roles. Hooks use the same source mechanism.

| Scope | Config | Source path rules |
|---|---|---|
| Local | `.meow/config.local.toml` | Project-relative, absolute, or `~/...` |
| Project | `.meow/config.toml` | Repository-relative, inside the repo, not ignored |
| User | `~/.meow/config.toml` | Absolute, `~/...`, or relative to `~/.meow` |

Whole-file precedence is local > project > user > builtin. Same-scope duplicate
names fail; configured entries override discovery of the same folder so their
roles apply. Project sources come from the launch checkout, including when a
run uses a task worktree. Escaping or ignored project paths fail validation.
Missing user folders are reported and skipped; missing project/local folders fail.

MEOW-specific templates and existing definitions in `.meow/agents/`,
`.meow/workflows/`, `.meow/hooks/`, and the corresponding user folders remain
supported. Private definitions can live in `.meow/local/`. Older user skill
sources under `~/.meow/plugin/skills/` still load for compatibility.

## Claude Code registration

Native project/user skills and agents are used in place. `meow sync` publishes
only definitions that need a Claude-readable copy, such as local definitions,
kit definitions, and extra configured sources:

| Kind | Published location |
|---|---|
| Skill | `.claude/skills/NAME/` |
| Agent | `.claude/agents/NAME.md` |
| JS workflow | `.claude/workflows/NAME.js` |
| Hook bindings | `.claude/settings.json` or `.claude/settings.local.json` |

User-scope copies go under `~/.claude/`; hooks use `~/.claude/settings.json`.
Project copies are shared; local copies are excluded through `.git/info/exclude`.
Skills carry a `.meow-managed` marker; agents carry `meow-managed` frontmatter;
workflows carry an ownership comment. Sync replaces/removes only its own copies
and reports collisions with user-authored files. Tracked project skill and agent
copies are preserved when local overrides share their names; local definitions
remain available to MEOW. Other settings and hooks stay.

The plugin runs `meow sync --auto` at startup and after relevant edits. Running
sessions discover native definitions; `/reload-plugins` rescans if needed.
Sync also repairs ignore rules for shared definitions and private local copies.
No `meow-project`, `meow-local`, `meow-*-linked`, or agent `meow/` wrapper is
created under `.claude/`.

### Agent publishing

An original agent already in `.claude/agents/` is never rewritten or copied.
Agents from other sources publish when their prompt renders without run values;
`meow-claude-agent: false` opts out and `true` forces it, failing validation if
standalone rendering is impossible. Builtins and ejected builtin copies require
explicit opt-in (`[claude] agents` or `meow-claude-agent: true`). Kit agents also
need declared tools and the normal approval checks ([kits](KITS.md)).

A generated agent contains only its rendered standalone prompt and allowlisted
name, description, tools, model, skills, and ownership metadata. MEOW's runs deny
these generated copies as delegates; the resolved agent definitions remain
available through MEOW's own tool and permission checks.

A standalone variant handles prompts that need `plan_file`, `feedback`, or other
run values. Only the Claude copy uses that variant:

```markdown
---
name: change-review
description: Reviews changes.
meow-claude-agent: true
meow-claude-tools: Read, Grep, Glob
---
Review {{plan_file}} in {{active_dir}}. {{verdict_format}}

<!-- meow:variant standalone -->
Review the current changes and report concrete defects.
```

`meow agents eject NAME` writes a Markdown template with variants/fragments and
its origin drift check. Template/model/session/delegate semantics are in
[WORKFLOWS.md](WORKFLOWS.md#agents).

## Migration

Run `meow migrate` once to migrate user definitions, all projects remembered by
MEOW, and the current MEOW project. It moves old folders, converts supported
definitions, repairs ignore rules, and syncs Claude registration. Linked worktrees
resolve to their main checkout. `meow migrate --check` previews without writes.
Each project gets a result; failures do not stop the others and return nonzero.
Unregistered projects can be included with `--work-dir /path/to/project`.

Layout migration moves older MEOW wrapper sources into native folders (local
sources into `.meow/local/`). It never overwrites user definitions. Conflicting
sources, edited generated skill copies, and leftover metadata are retained under
`.meow/migrations/`; generated agent copies are flattened, while unmarked files
are preserved. Old directory
marketplaces and user plugin-directory settings are removed. Review and commit
shared source moves. Sync does not recreate the retired wrappers.

Definition format conversion remains explicit and preserves instructions:

```bash
meow agents migrate --check
meow agents migrate
meow workflows migrate --check
meow workflows migrate
meow hooks migrate --check
meow hooks migrate
```

`--check` previews. Conversion includes owned configured/conventional folders,
excludes downloaded kits, and refuses existing destination files. TOML definitions
still load; ordinary commands do not convert their formats. MEOW configuration
stays TOML; Claude settings and hook bindings use JSON.
