"""Load skills and agents from every source and resolve scope precedence."""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from meow.infrastructure.logging import get_logger
from meow.project.custom import frontmatter
from meow.project.custom.agent_files import (
    is_generated,
    read_agent_toml,
    read_markdown_settings,
)
from meow.project.custom.agent_markdown import split_sections
from meow.project.custom.hook_files import read_hook_toml
from meow.project.custom.hook_json import read_hook_json
from meow.project.custom.sources import (
    AGENT_ROLES,
    SCOPES,
    CustomSource,
    source_files,
    validate_source_path,
)

if TYPE_CHECKING:
    from meow.project.custom.workflows import WorkflowFile

# The synthesized plugin every custom skill is served from; the SDK addresses
# its skills as `meow-custom:<name>`.
PLUGIN_NAME = "meow-custom"
_NAME = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_NAME_MAX = 64
logger = get_logger(__name__)


@dataclass(frozen=True)
class CustomSkill:
    name: str
    description: str
    directory: Path
    source: CustomSource

    @property
    def qualified_name(self) -> str:
        return f"{PLUGIN_NAME}:{self.name}"

    def applies_to(self, role: str) -> bool:
        roles = dict(self.source.skill_roles).get(self.name) or self.source.roles
        return not roles or role in roles


@dataclass(frozen=True)
class CustomAgent:
    name: str
    description: str
    prompt: str
    file: Path
    source: CustomSource
    tools: tuple[str, ...] | None = None  # None: inherit the parent role's tools
    model: str | None = None
    skills: tuple[str, ...] = ()
    agents: tuple[str, ...] = ()  # delegates, by agent name
    session: str = "one-shot"
    lint_on_edit: bool = False
    # None: the default for its source (see `standalone.syncs`)
    claude_agent: bool | None = None
    claude_tools: tuple[str, ...] | None = (
        None  # the synced copy's tools, if not `tools`
    )
    ejected_from: str | None = None
    variants: Mapping[str, str] = field(default_factory=dict, hash=False)
    fragments: Mapping[str, str] = field(default_factory=dict, hash=False)

    @property
    def claude_code_tools(self) -> tuple[str, ...] | None:
        """Tools of the copy synced to Claude Code (None: all of its tools)."""
        return self.tools if self.claude_tools is None else self.claude_tools

    @property
    def role(self) -> str:
        """The name `[permissions]`, `[models]`, and the run journal use."""
        return self.name.replace("-", "_")

    def applies_to(self, role: str) -> bool:
        return role in (self.source.roles or AGENT_ROLES)


@dataclass(frozen=True)
class CustomHook:
    name: str
    description: str
    event: str
    command: str
    file: Path
    source: CustomSource
    matcher: str | None = None
    timeout: float = 30.0
    roles: tuple[str, ...] = ()  # empty: the source's roles, else every role
    native_matcher: bool = False  # Claude JSON matches substrings, TOML whole names

    def applies_to(self, role: str) -> bool:
        allowed = self.roles or self.source.roles
        return not allowed or role in allowed


@dataclass(frozen=True)
class Customizations:
    """Every skill and agent in effect, after scope precedence."""

    skills: tuple[CustomSkill, ...] = ()
    # Agents offered to planner/generator as subagents: those from a
    # `[custom].agents` entry that do not replace a builtin definition.
    agents: tuple[CustomAgent, ...] = ()
    # "<kind> <name>: <scope> overrides <scope>" for each shadowed definition.
    overrides: tuple[str, ...] = ()
    # One sentence per configured user-scope directory that does not exist.
    skipped: tuple[str, ...] = ()
    # Every resolved agent definition, builtin ones included.
    catalog: tuple[CustomAgent, ...] = ()
    # Every source read, for workflow discovery.
    sources: tuple[CustomSource, ...] = ()
    workflows: tuple["WorkflowFile", ...] = ()
    hooks: tuple[CustomHook, ...] = ()
    # Explicit builtin sync selections from each config layer.
    claude_builtins: tuple[tuple[str, str], ...] = ()

    def hooks_for(self, event: str, role: str | None = None) -> list[CustomHook]:
        """Hooks on `event`; with `role`, only those that apply to it."""
        return [
            hook
            for hook in self.hooks
            if hook.event == event and (role is None or hook.applies_to(role))
        ]

    def skills_for(self, role: str) -> list[str]:
        return [s.qualified_name for s in self.skills if s.applies_to(role)]

    def agents_for(self, role: str) -> list[CustomAgent]:
        return [agent for agent in self.agents if agent.applies_to(role)]

    def agent(self, name: str) -> CustomAgent:
        for agent in self.catalog:
            if agent.name == name:
                return agent
        known = ", ".join(sorted(agent.name for agent in self.catalog))
        raise KeyError(f"no agent named {name!r}; defined agents: {known}")

    def workflow(self, name: str) -> "WorkflowFile":
        for workflow in self.workflows:
            if workflow.name == name:
                return workflow
        known = ", ".join(sorted(item.name for item in self.workflows))
        raise KeyError(f"no workflow named {name!r}; defined workflows: {known}")


def _name(value: object, where: Path) -> str:
    if not isinstance(value, str) or not _NAME.match(value) or len(value) > _NAME_MAX:
        raise ValueError(
            f"{where}: name {value!r} must be lowercase letters, digits, and "
            f"single hyphens (at most {_NAME_MAX} characters)"
        )
    return value


def _description(data: dict, where: Path) -> str:
    value = data.get("description")
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{where}: frontmatter must set a 'description'")
    return value.strip()


def _names(value: object, key: str, where: Path) -> tuple[str, ...]:
    if isinstance(value, str):
        value = [item.strip() for item in value.split(",")]
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item for item in value
    ):
        raise ValueError(f"{where}: {key!r} must be a list of names")
    return tuple(dict.fromkeys(value))


def _load_skill(directory: Path, source: CustomSource) -> CustomSkill:
    source_files(directory, source)
    skill_file = directory / "SKILL.md"
    data, _ = frontmatter.parse(skill_file)
    name = _name(data.get("name", directory.name), skill_file)
    if name != directory.name:
        raise ValueError(
            f"{skill_file}: name {name!r} must match its directory {directory.name!r}"
        )
    return CustomSkill(name, _description(data, skill_file), directory, source)


def load_hook(hook_file: Path, source: CustomSource) -> CustomHook:
    validate_source_path(hook_file, source)
    name = _name(hook_file.stem, hook_file)
    return CustomHook(
        name=name, file=hook_file, source=source, **read_hook_toml(hook_file)
    )


def load_hooks(hook_file: Path, source: CustomSource) -> list[CustomHook]:
    """A legacy single hook, or a Claude Code JSON file of event matchers."""
    if hook_file.suffix != ".json":
        return [load_hook(hook_file, source)]
    validate_source_path(hook_file, source)
    _name(hook_file.stem, hook_file)
    return [
        CustomHook(file=hook_file, source=source, **data)
        for data in read_hook_json(hook_file)
    ]


def load_agent(agent_file: Path, source: CustomSource) -> CustomAgent:
    validate_source_path(agent_file, source)
    if agent_file.suffix == ".toml":  # retired format, still read until migrated
        return CustomAgent(
            name=_name(agent_file.stem, agent_file),
            file=agent_file,
            source=source,
            **read_agent_toml(agent_file),
        )
    data, body = frontmatter.parse(agent_file)
    name = _name(data.get("name", agent_file.stem), agent_file)
    prompt, variants, fragments = split_sections(body or "", agent_file)
    if not prompt:
        raise ValueError(f"{agent_file}: the body after the frontmatter is the prompt")
    tools = _names(data["tools"], "tools", agent_file) if "tools" in data else None
    model = data.get("model")
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise ValueError(f"{agent_file}: 'model' must be a model name")
    return CustomAgent(
        name=name,
        description=_description(data, agent_file),
        prompt=prompt,
        file=agent_file,
        source=source,
        tools=tools,
        model=model if model and model != "inherit" else None,
        skills=_names(data.get("skills", []), "skills", agent_file),
        variants=variants,
        fragments=fragments,
        **read_markdown_settings(data, agent_file),
    )


def _discovered_skill(path, source):
    try:
        return _load_skill(path, source)
    except (ValueError, UnicodeError) as exc:
        if source.path.name != "skills" or source.path.parent.name != ".claude":
            raise
        logger.warning("native_skill_skipped", path=str(path), reason=str(exc))
        return None


def _discovered_agent(path, source):
    try:
        return load_agent(path, source)
    except (ValueError, UnicodeError) as exc:
        if source.path.name != "agents" or source.path.parent.name != ".claude":
            raise
        logger.warning("native_agent_skipped", path=str(path), reason=str(exc))
        return None


def _definitions(source: CustomSource) -> list:
    if source.missing:
        return []
    if source.kind == "skills":
        return [
            skill
            for child in sorted(source.path.iterdir())
            if (child / "SKILL.md").is_file()
            and not (child / ".meow-managed").is_file()
            and (skill := _discovered_skill(child, source)) is not None
        ]
    if source.kind == "agents":
        files = sorted(
            child
            for child in source.path.iterdir()
            if child.suffix in {".md", ".toml"}
            and child.is_file()
            and not is_generated(child)
        )
        return [
            agent
            for child in files
            if (agent := _discovered_agent(child, source)) is not None
        ]
    if source.kind == "workflows":
        from meow.project.custom.workflows import load_workflow

        load, suffixes = load_workflow, {".js", ".toml"}  # .toml: retired
    else:
        load, suffixes = load_hooks, {".json", ".toml"}
    return [
        item
        for path in sorted(source.path.iterdir())
        if path.suffix in suffixes and path.is_file()
        for item in (
            load_hooks(path, source)
            if source.kind == "hooks"
            else [load(validate_source_path(path, source), source)]
        )
    ]


def _winning_hooks(source, owners, overrides):
    if source.missing:
        return []
    found = []
    for path in sorted(source.path.iterdir()):
        if path.suffix not in {".json", ".toml"} or not path.is_file():
            continue
        owner = owners.setdefault(path.stem, (source, path))
        if owner == (source, path):
            found.extend(load_hooks(path, source))
        elif owner[0].scope == source.scope and (owner[0].kit is None) == (
            source.kit is None
        ):
            raise ValueError(
                f"custom hook {path.stem!r} is defined twice in {source.scope} scope"
            )
        else:
            overrides.append(
                f"hook {path.stem}: {_origin(owner[0])} overrides {_origin(source)}"
            )
    return found


def _merge(kind: str, sources: list[CustomSource]) -> tuple[list, list[str]]:
    """Apply precedence: higher scopes win; a repeat within one scope errors."""
    chosen: dict[str, CustomSkill | CustomAgent | CustomHook] = {}
    overrides = []
    hook_files: dict[str, tuple[CustomSource, Path]] = {}
    label = kind.removesuffix("s")
    # Within a scope, the user's own files outrank a kit's.
    ordered = sorted(
        (s for s in sources if s.kind == kind),
        key=lambda s: (SCOPES.index(s.scope), s.kit is not None),
    )
    for source in ordered:
        items = (
            _winning_hooks(source, hook_files, overrides)
            if kind == "hooks"
            else _definitions(source)
        )
        for item in items:
            previous = chosen.get(item.name)
            if previous is None:
                chosen[item.name] = item
            elif previous.source.scope == source.scope and (
                previous.source.kit is None
            ) == (source.kit is None):
                raise ValueError(
                    f"custom {label} {item.name!r} is defined twice in "
                    f"{source.scope} scope: {previous.source.path} and {source.path}"
                )
            else:
                overrides.append(
                    f"{label} {item.name}: {_origin(previous.source)} "
                    f"overrides {_origin(source)}"
                )
    return list(chosen.values()), overrides


def _origin(source: CustomSource) -> str:
    return f"{source.scope} kit {source.kit}" if source.kit else source.scope


def _skipped(sources: list[CustomSource]) -> tuple[str, ...]:
    notes = []
    for source in sources:
        if not source.missing:
            continue
        if source.kit:
            notes.append(
                f"kit {source.kit} ({source.scope} scope) is not downloaded; "
                "run: meow kits update"
            )
            continue
        notes.append(
            f"custom {source.kind} directory {source.path} does not exist "
            f"(user scope, from {source.config_file}); skipped"
        )
        logger.warning(
            "custom_source_missing",
            kind=source.kind,
            path=str(source.path),
            config_file=str(source.config_file),
        )
    return tuple(notes)


def _unique(sources: list[CustomSource]) -> list[CustomSource]:
    """One source per directory; a configured entry wins over the same
    directory found by convention, so its `roles` still apply."""
    chosen: dict[tuple[str, Path], CustomSource] = {}
    for source in sources:
        key = (source.kind, source.path.resolve())
        if key not in chosen or chosen[key].config_file is None:
            chosen[key] = source
    return list(chosen.values())


def discover(sources: list[CustomSource]) -> Customizations:
    """Read every source and resolve scope precedence.

    An agent's `skills` entry naming a custom skill is qualified to the
    synthesized plugin; any other entry is passed through as installed.
    """
    sources = _unique(sources)
    skills, skill_overrides = _merge("skills", sources)
    agents, agent_overrides = _merge("agents", sources)
    workflows, workflow_overrides = _merge("workflows", sources)
    hooks, hook_overrides = _merge("hooks", sources)
    names = {skill.name for skill in skills}
    agents = [
        replace(
            agent,
            skills=tuple(
                f"{PLUGIN_NAME}:{name}" if name in names else name
                for name in agent.skills
            ),
        )
        for agent in agents
    ]
    builtin_names = {
        agent.name
        for source in sources
        if source.kind == "agents" and source.scope == "builtin"
        for agent in _definitions(source)
    }
    delegates = [
        agent
        for agent in agents
        if agent.source.delegate and agent.name not in builtin_names
    ]
    return Customizations(
        tuple(skills),
        tuple(delegates),
        tuple(skill_overrides + agent_overrides + workflow_overrides + hook_overrides),
        _skipped(sources),
        tuple(agents),
        tuple(sources),
        tuple(workflows),
        tuple(hooks),
    )
