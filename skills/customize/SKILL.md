---
name: customize
description: Create, override, attach, or remove MEOW skills, agents, and workflows in project, local, or user scope. Use for changing role prompts, tools, models, delegates, sessions, or workflow steps without editing MEOW source.
---

# Customize MEOW

Definitions load on every run; no reinstall is needed. Use the Workflows guide in
`meow ui` or the [online docs](https://maya8237.github.io/MEOW/) for agent/workflow
formats and the Integrations guide there for configured sources,
skills, models, and permissions. Dependency or install problems: [dependencies](../_shared/dependencies.md).

## See what is customized, by scope

Show the user where each scope's customizations and configuration live (the
table below). On Windows, write user paths as `$env:USERPROFILE\.meow\...`,
not `~`. `meow agents list` and `meow workflows list` report what is in effect
and its scope. Built-ins are viewed with `list`/`show` and changed by ejecting a copy into a scope (section 2). Last, mention that `meow ui` (`--no-browser` prints the URL)
shows the same catalog visually and manages workflows and sessions.

## 1. Resolve the request and scope

Use a skill for reusable instructions, an agent definition for a role with its
own prompt/tools/model, and a workflow for a different sequence of operations.
Ask only for choices the request leaves open; use clear defaults when possible.

| Scope | `agents/`, `workflows/`, `hooks/` in | Skills in | Config |
|---|---|---|---|
| Project | `.meow/` | `.claude/skills/meow-project/skills/` | `.meow/config.toml` |
| Local project | `.meow/local/` | `.claude/skills/meow-local/skills/` | `.meow/config.local.toml` |
| User | `~/.meow/` | `~/.meow/plugin/skills/` | `~/.meow/config.toml` |

These conventional directories need no `[custom]` entry; skills and hooks also
need the Claude Code sync below. Higher scopes replace
whole definitions: local > project > user > builtin. Duplicate names within
one scope fail. Share project definitions in version control; never put a
personal absolute path in shared config. Extra directories can be registered
through `[custom]` using its documented scope/path rules.

## 2. Inspect before editing

Run `meow agents list` and/or `meow workflows list` with `--work-dir PATH` when
needed. Use `show NAME` to inspect the effective definition and its scope.
To customize a shipped definition, eject it:

```bash
meow agents eject reviewer --scope project
meow workflows eject quick --scope local
```

Eject copies the shipped file even when an override exists elsewhere and
refuses to overwrite. It records its shipped origin hash. Explain any override
the new file will create. Update drift is reported by `show` and workflow
`validate`; use `meow agents diff NAME` to inspect agent differences.

## 3. Write the definition

**Agent:** `<name>.md` (Claude Code Markdown), with lowercase letters/digits
separated by single hyphens (at most 64 characters). `description` and the body
(the prompt) are required.

```markdown
---
name: migration-check
description: Check migrations for locking and rollback safety
tools: Read, Grep, Glob, Write
---
Review migrations in {{active_dir}}. {{feedback}}
Write the verdict to {{output_file}}.
{{verdict_format}}
```

Use `meow-session: persistent` to retain a role session within a workflow loop.
Trailing `<!-- meow:variant NAME -->` and `<!-- meow:fragment NAME -->`
sections keep alternate prompts and reusable text. Templates support variables, fragments, and conditional blocks; unknown
values fail before an agent starts. A missing dotted key is empty. Explicit
`[models].role` wins over the agent model; hyphens map to underscores in role
config. `explorer` is customizable. TOML agents remain readable; convert only
when requested with `meow agents migrate` (`--check` previews).

Agents you write (user, project, local) and kit agents become Claude Code
subagents by default when their prompt renders without run values; run `meow sync`.
Set `meow-claude-agent: false` to keep one MEOW-only, or `true` to force it (add
a `standalone` variant if it needs run values). `meow-claude-tools` sets that
copy's tools. Project copies are committed. Builtins and ejected copies sync
only with explicit `[claude] agents` or `true`. Kit agents must declare `tools`.
Details: `docs/CUSTOM.md`.

The standalone prompt: a synced agent runs in Claude Code with no run values
(`plan_file`, `feedback`, `output_file`, ...), so a prompt printing one fails
config loading. Add a `<!-- meow:variant standalone -->` section for that copy only;
`prompt` still serves MEOW's runs. Example and rules: `docs/CUSTOM.md`.

An agent's `agents` list names explicit delegates. Each delegate's tools are
capped to its parent and exclude `Agent`. Agents registered through
`[custom].agents` also retain planner/generator delegate compatibility, with
optional `roles`. Conventional definitions are used when explicitly named.
Resolved tools remain subject to `[permissions]`; prompts never bypass policy.

**Hook:** `<name>.json` under `hooks/`, with Claude Code event/matcher/handler
groups. MEOW executes synchronous `command` handlers; prompt/agent hooks in
Claude settings are preserved. Role-limited and lifecycle hooks remain TOML.
See `docs/HOOKS.md`. Convert only on request with `meow hooks migrate`
(`--check` previews). Sync never converts definitions.

**Workflow:** `<name>.js`, a Claude Code workflow script. Start from a copy
(`meow workflows eject default`, or the UI) and edit only `meta` (name,
description) and the JSON `steps` between `/*meow:workflow*/` and `/*meow:end*/`;
the runtime below them is generated. Steps use `uses` ("builtin.NAME"), `agent`,
`gate`, `loop`, `parallel`, and `call`:

```js
const MEOW = /*meow:workflow*/ {"steps": [
  {"id": "migrations", "gate": "migration-checker"},
  {"uses": "builtin.checks"}
]} /*meow:end*/
```

Blocking loops require a gate or `builtin.review`. Parallel branches must use
read-only agent/gate definitions as specified in the Workflows guide in `meow ui` or the
[online docs](https://maya8237.github.io/MEOW/). Gates
need a verdict artifact with `SUMMARY:` and `STATUS: PASS|FAIL`; MEOW enforces
the contract even if an override omits it. Conditions can use run flags,
`round`, `steps`, and string `inputs`. Run with `--workflow NAME` and repeated
`--input name=value`, or set `[workflow].default = "NAME"`. Custom workflow
execution uses CLI mode in `/meow:run`.

**Skill:** `<name>/SKILL.md` in the scope's skills folder (table above), with
frontmatter `name` matching its directory and `description` explaining when it
applies. Supporting files may sit beside it. Use
`[custom].skills` only for an existing directory elsewhere or to limit `roles`.
Definition `skills` and `[agent_skills]` can also name installed skills.
Ordinary `.claude/skills/NAME/SKILL.md` folders can coexist and be committed;
sync only owns folders carrying its `.meow-managed` marker.

Register extra directories with `[custom]` using the configuration example in the
Integrations guide in `meow ui` or the [online docs](https://maya8237.github.io/MEOW/).
Workflow sources do not take `roles`.

## Kits

A kit bundles `skills/`, `agents/`, `workflows/`, `hooks/` and an optional
`meow-kit.toml` ([roles], [config]). Install it into a scope (user default,
`--scope project|local`), not from the kit itself:

- `meow kits add owner/repo`, `github:`/`gitlab:` shorthand, an https/ssh git
  URL; `--ref`, `--only skills,agents`, `--yes`, `--update pinned`.
- `meow kits add ./my-kit` links a local folder in place (kit authors; no git,
  user/local scope only). Run `meow sync` after editing it.
- `meow kits list | show NAME | update [NAME] [--check] [--accept] | uninstall NAME`.
- Authoring: `meow kits init DIR`, `meow kits validate .`.
- Hooks, and kit agents that gain tools, wait for `--accept`; project
  kits are pinned by a committed `rev`, so commit it after `meow kits update`.
- Your own files beat a kit's within a scope; `meow native custom` shows overrides.

Details: `docs/KITS.md`. After adding or removing a kit, run `meow sync`.

## 4. Verify and report

Run `meow workflows validate [NAME]`, `meow agents show NAME`, and
`meow native verify` as applicable. Use `meow native workflow NAME` for expanded
JSON, `meow native prompt ROLE` for resolved role instructions, and
`meow native custom --role ROLE` for compatibility delegates and custom skills.
For project scope, confirm files are committable with `git status`.

After creating, changing, or removing any skill or hook (or a `[custom]` skills
entry), always run `meow sync` yourself before reporting; the automatic hook can
miss edits. `meow sync --check` only reports. Tell the user to run
`/reload-plugins` if the new item is not listed yet. No restart is needed:
skills and hooks are published where Claude Code watches them.

Report paths, scope, overrides, selection/config changes, the `meow sync`
result, and verification. Skills appear as `/<name>`.
Role-limited and `sprint_*` hooks stay in MEOW's SDK agents and need no sync.
Commit only when the user requests it. Remove a file to remove a definition;
remove a configured directory entry to unregister its contents. Follow the
chosen scope's path rules when moving definitions.

## Changing MEOW source

Editable shipped role prose lives in
`src/meow/project/custom/builtin/agents/*.md`, shipped workflows beside them
under `builtin/workflows/`. `project/prompts.py` owns computed context and gate
contracts. Engine and permission changes belong in their owning packages.
Update the CLI/native documentation together when changing shared behavior.
