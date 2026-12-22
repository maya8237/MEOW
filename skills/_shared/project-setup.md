# Project ignore boundary

Apply this before onboarding writes MEOW state. Each caller owns
repair and verification; do not assume another flow already applied it.
Preserve unrelated rules and remove obsolete broad MEOW rules when safe.

```gitignore
.meow/*
!.meow/
!.meow/config.toml
!.meow/skills/
!.meow/agents/
!.meow/workflows/
!.meow/hooks/
!.claude/
!.claude/skills/
!.claude/agents/
!.claude/commands/
!.claude/rules/
!.claude/workflows/
!.claude/settings.json
.claude/settings.local.json
```

Verify with `git check-ignore`: shared `.meow/config.toml` must be trackable;
`.meow/config.local.toml` and a sample runtime path must be ignored. A single
`.meow/` rule hides shared configuration and is insufficient.

Native `.claude/skills/NAME/` and `.claude/agents/NAME.md` sources stay shared.
Local generated copies use `.git/info/exclude`; do not add wrapper folders.
