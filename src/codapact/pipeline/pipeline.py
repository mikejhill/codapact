"""Orchestrate the layers. Every stage is a separate method with explicit inputs.

```
acquire → translate → validate → shape → surface → commands → generate → write
   L0        L1          L2        L3       L4         L5        L4/L6     L7
```
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from codapact import __version__
from codapact.commands.derive import derive_commands
from codapact.commands.model import CommandTree
from codapact.core.diagnostics import Diagnostics, Severity
from codapact.core.errors import ConfigError, PluginError, expect
from codapact.model.api import Api
from codapact.model.merge import Part, merge
from codapact.model.settings import check_setting_variables
from codapact.model.validate import validate
from codapact.pipeline import patch, writer
from codapact.pipeline.config import ProjectConfig, SourceConfig, TargetConfig
from codapact.plugins.external import ExternalTarget
from codapact.plugins.protocol import GeneratedFile, GenerationRequest, Target
from codapact.plugins.registry import Registry
from codapact.shaping.engine import Shaper
from codapact.shaping.transforms import selection
from codapact.sources.base import SourceInput
from codapact.sources.loader import Fetcher, SourceDocument, parse_structured
from codapact.surface.derive import SurfaceOptions, derive_surface
from codapact.surface.model import Surface


@dataclass(slots=True)
class PipelineResult:
    """Every intermediate artifact, for inspection and testing."""

    diagnostics: Diagnostics = field(default_factory=Diagnostics)
    api: Api | None = None
    surface: Surface | None = None
    commands: CommandTree | None = None
    shape_report: list[dict[str, Any]] = field(default_factory=list)
    outputs: dict[Path, tuple[GeneratedFile, ...]] = field(default_factory=dict)
    plans: dict[Path, writer.WritePlan] = field(default_factory=dict)
    source: dict[str, Any] = field(default_factory=dict)
    """What was generated from: contract location, upstream and SHA-256 digests."""


class Pipeline:
    """Run a ``ProjectConfig`` through the registered plugins."""

    def __init__(self, registry: Registry, fetcher: Fetcher | None = None) -> None:
        """Bind plugins and the contract fetcher."""
        self.registry = registry
        self.fetcher = fetcher or Fetcher()

    def model(self, config: ProjectConfig, result: PipelineResult) -> Api | None:
        """L0-L3: read, translate, validate, and shape the contract (or merge several)."""
        if not config.merged:
            api, content, companions = self._contract(config, config.source, config.shape, result)
            result.source = source_metadata(config, content, companions)
            return api
        parts = []
        listed = []
        for source in config.sources:
            api, content, companions = self._contract(config, source, source.shape, result)
            listed.append({"name": source.name, **_source_entry(source, content, companions)})
            if api is not None:
                parts.append(Part(source.name, api, source.namespace))
        result.source = {
            "sources": listed,
            # One digest over every contract, so "is this output current?" stays one check.
            "sha256": hashlib.sha256(
                json.dumps(listed, sort_keys=True).encode()  # documents included
            ).hexdigest(),
        }
        if len(parts) != len(config.sources) or result.diagnostics.has_errors:
            return None
        merged = merge(parts, result.diagnostics, **config.api)
        structural = validate(merged)
        result.diagnostics.extend(structural)
        if structural.has_errors:
            return None
        shaped = Shaper(self.registry.transforms.values()).apply(merged, config.shape)
        result.diagnostics.extend(shaped.diagnostics)
        result.shape_report.extend(shaped.report)
        result.api = shaped.api
        return shaped.api

    def _contract(
        self,
        config: ProjectConfig,
        source: SourceConfig,
        shape: tuple[Any, ...],
        result: PipelineResult,
    ) -> tuple[Api | None, bytes, list[bytes]]:
        """Read, translate, validate and shape one contract."""
        reader = self.registry.source(source.type)
        limit = source.max_bytes
        document = self.fetcher.fetch(source.location, base=config.base, max_bytes=limit)
        companions = tuple(
            self.fetcher.fetch(d, base=config.base, max_bytes=limit) for d in source.documents
        )
        content, contents = document.content, [c.content for c in companions]
        if source.patch:
            where = f"sources[{source.name}].patch" if source.name else "source.patch"
            patched = patch.apply(parse_structured(document), source.patch, where)
            document = SourceDocument(document.uri, json.dumps(patched).encode())
        keep = selection(shape[0]["select"]) if _selects_first(shape) else None
        translated = reader.parse(SourceInput(document, companions, source.options, keep=keep))
        result.diagnostics.extend(translated.diagnostics)
        if translated.api is None:
            return None, content, contents
        structural = validate(translated.api)
        deferred = structural.has_errors and _selects_first(shape)
        if structural.has_errors and not deferred:
            result.diagnostics.extend(structural)
            return None, content, contents
        if not deferred:
            result.diagnostics.extend(structural)
        shaped = Shaper(self.registry.transforms.values()).apply(translated.api, shape)
        if deferred and shaped.api is not None:
            # The leading ``select`` decides what is generated: problems it removed do not
            # block generation, and problems it kept are re-reported by the shaper.
            count = len([d for d in structural if d.severity is Severity.ERROR])
            where = f" in source {source.name!r}" if source.name else ""
            result.diagnostics.warning(
                "model.outside-selection",
                f"{count} model error(s){where} in parts removed by select were ignored",
            )
        result.diagnostics.extend(shaped.diagnostics)
        result.shape_report.extend(
            {**entry, "source": source.name} if source.name else entry for entry in shaped.report
        )
        if not config.merged:
            result.api = shaped.api
        return shaped.api, content, contents

    def describe(self, config: ProjectConfig, result: PipelineResult) -> None:
        """L4/L5 descriptors: library surface and command tree."""
        api = expect(result.api, "model")
        result.surface = derive_surface(
            api, SurfaceOptions.from_config(config.surface), result.diagnostics
        )
        program = config.cli.get("program") or _distribution_program(config)
        prefix = config.cli.get("env_prefix")
        result.commands = derive_commands(
            api,
            result.surface,
            program=str(program) if program else None,
            env_prefix=str(prefix) if prefix else None,
            diagnostics=result.diagnostics,
            reserved=frozenset({"persona"}) if config.cli.get("personas") else frozenset(),
        )

    def target(self, target: TargetConfig, base: Path) -> Target:
        """Resolve a configured target; relative plugin paths resolve against ``base``."""
        if target.plugin is not None:
            head, *rest = target.plugin
            if "/" in head and not Path(head).is_absolute():
                head = str(base / head)
            return ExternalTarget.describe((head, *rest))
        return self.registry.target(expect(target.name, "target name"))

    def generate(self, config: ProjectConfig, result: PipelineResult) -> None:
        """Invoke every target and collect files by output directory."""
        api = expect(result.api, "model")
        surface = expect(result.surface, "surface")
        shared = _shared_options(config)
        for target_config in config.targets:
            target = self.target(target_config, config.base)
            self.registry.check(target, api)
            options = {**shared.get(target_config.output, {}), **target_config.options}
            if "include" in options:
                options["include_files"] = _read_includes(options["include"], config.base)
            package_output = _package_output(config, target_config)
            if package_output is not None:
                if target.name == "python-readme":
                    for key, value in shared.get(package_output, {}).items():
                        options.setdefault(key, value)
                if any(
                    t.name == "python-cli" and t.output == package_output for t in config.targets
                ):
                    options.setdefault("mcp", _mcp_option(config))
                    options.setdefault(
                        "command", result.commands.program.kebab if result.commands else None
                    )
                    options.setdefault(
                        "env_prefix", result.commands.env_prefix if result.commands else None
                    )
                options.setdefault(
                    "readme", _readme_context(config, result, target_config.output, package_output)
                )
            if target.needs_commands:
                for key in ("auth_plugin", "auth", "previous_programs", "extensions", "slim"):
                    if key in config.cli:
                        options.setdefault(key, config.cli[key])
                if _skill_enabled(config):
                    options.setdefault("skill", _skill_option(config))
                options.setdefault("mcp", _mcp_option(config))
                personas, default = resolve_personas(config.cli, api)
                if personas:
                    options.setdefault("personas", personas)
                    if default:
                        options.setdefault("default_persona", default)
                if config.e2e:
                    options.setdefault("e2e", dict(config.e2e))
            request = GenerationRequest(
                api=api,
                surface=surface,
                commands=result.commands if target.needs_commands else None,
                options=options,
                generator_version=__version__,
            )
            response = target.generate(request)
            result.diagnostics.extend(response.diagnostics)
            existing = result.outputs.get(target_config.output, ())
            clash = {f.path for f in existing} & {f.path for f in response.files}
            if clash:
                raise PluginError(f"targets write the same files: {sorted(clash)}")
            result.outputs[target_config.output] = existing + response.files

    def run(self, config: ProjectConfig, *, dry_run: bool = False) -> PipelineResult:
        """Run every stage; write files unless ``dry_run``."""
        result = PipelineResult()
        if self.model(config, result) is None or result.diagnostics.has_errors:
            return result
        self.describe(config, result)
        if result.diagnostics.has_errors:
            return result
        self.generate(config, result)
        if result.diagnostics.has_errors:
            return result
        for root, files in result.outputs.items():
            result.plans[root] = writer.plan(root, files)
        if not dry_run:
            for plan in result.plans.values():
                metadata: dict[str, Any] = {"source": result.source}
                if config.digest:
                    metadata["config_sha256"] = config.digest
                writer.write(plan, generator=f"codapact/{__version__}", metadata=metadata)
        return result


def source_metadata(
    config: ProjectConfig, content: bytes, companions: list[bytes]
) -> dict[str, Any]:
    """Describe the contract an output was generated from, for the manifest."""
    return _source_entry(config.source, content, companions)


def _source_entry(source: SourceConfig, content: bytes, companions: list[bytes]) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "type": source.type,
        "location": source.location,
        "sha256": writer.input_digest(content),
    }
    if source.upstream:
        metadata["upstream"] = source.upstream
    if source.documents:
        metadata["documents"] = {
            name: writer.input_digest(data)
            for name, data in zip(source.documents, companions, strict=True)
        }
    return metadata


def _package_output(config: ProjectConfig, target: TargetConfig) -> Path | None:
    """The Python package a ``python`` or ``python-readme`` target documents."""
    if target.name == "python":
        return target.output
    if target.name == "python-readme":
        return next((t.output for t in config.targets if t.name == "python"), None)
    return None


def _relative(path: Path, start: Path) -> str:
    """``path`` relative to ``start``, or absolute when they are on different drives."""
    try:
        return Path(os.path.relpath(path.absolute(), start.absolute())).as_posix()
    except ValueError:  # Windows: no relative path between drives
        return path.absolute().as_posix()


def _readme_context(
    config: ProjectConfig, result: PipelineResult, output: Path, package: Path
) -> dict[str, Any]:
    """What a README needs beyond the model: settings, the pinned source, credential docs."""
    source = _readme_source(config, config.source, result.source, output)
    sources = (
        [
            {"name": src.name, **_readme_source(config, src, entry, output)}
            for src, entry in zip(config.sources, result.source.get("sources", []), strict=True)
        ]
        if config.merged
        else []
    )
    cli = _cli_options(config, package)
    raw_auth = cli.get("auth")
    auth: dict[Any, Any] = raw_auth if isinstance(raw_auth, dict) else {}  # python-cli validates
    docs = {
        str(name): str(spec["docs"])
        for name, spec in auth.items()
        if isinstance(spec, dict) and isinstance(spec.get("docs"), str)
    }
    fields = {
        str(name): [str(f) for f in spec["fields"]]
        for name, spec in auth.items()
        if isinstance(spec, dict) and isinstance(spec.get("fields"), dict)
    }
    browser = [
        str(name)
        for name, spec in auth.items()
        if isinstance(spec, dict) and spec.get("browser") is not None and not spec.get("fields")
    ]
    return {
        "settings": dict(config.readme),
        "source": source,
        "sources": sources,
        "auth_docs": docs,
        "auth_fields": fields,
        "auth_browser": browser,
        "auth_plugin": bool(cli.get("auth_plugin")),
        "package_dir": _relative(package, output),
        "skill": _skill_enabled(config),
        "mcp": config.cli.get("mcp") not in (None, False),
    }


def _cli_options(config: ProjectConfig, package: Path) -> dict[str, Any]:
    """``cli`` settings as the python-cli target writing to ``package`` sees them."""
    options = dict(config.cli)
    for target in config.targets:
        if target.name == "python-cli" and target.output == package:
            options.update(
                {k: v for k, v in target.options.items() if k in ("auth", "auth_plugin")}
            )
    return options


def _readme_source(
    config: ProjectConfig, source: SourceConfig, entry: dict[str, Any], output: Path
) -> dict[str, Any]:
    """One contract as the README shows it: where it came from and its digest."""
    location = source.location
    described: dict[str, Any] = {
        "type": source.type,
        "location": location,
        "sha256": entry.get("sha256", ""),
        "upstream": source.upstream,
        "contract": None,
        "contract_path": None,
    }
    if not location.startswith(("https://", "http://")):
        contract = config.base / location
        described["contract"] = _relative(contract, output)
        described["contract_path"] = _relative(contract, config.base)
    return described


PERSONA_KEYS = frozenset({"description", "include", "exclude"})
_PERSONA_NAME = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")


def resolve_personas(cli: Mapping[str, Any], api: Api) -> tuple[dict[str, dict[str, Any]], str]:
    """Resolve ``cli.personas`` to the operations each persona shows.

    ```yaml
    cli:
      default_persona: jira
      personas:
        jira:
          description: Everyday issue work
          include: [{namespace: "jira.issue*"}]
          exclude: ["*_bulk_*"]
    ```

    Selectors are the ones ``select`` takes. A selector that matches nothing, a persona
    that shows nothing, and the reserved name ``all`` are configuration errors.
    """
    raw = cli.get("personas")
    default = cli.get("default_persona")
    if raw is None:
        if default is not None:
            raise ConfigError("cli.default_persona needs cli.personas")
        return {}, ""
    check_setting_variables(api, ("persona",), "cli.personas", cli.get("auth"))
    if not isinstance(raw, Mapping) or not raw:
        raise ConfigError("cli.personas must map persona names to settings")
    resolved: dict[str, dict[str, Any]] = {}
    for name, spec in raw.items():
        where = f"cli.personas.{name}"
        if not isinstance(name, str) or not _PERSONA_NAME.fullmatch(name):
            raise ConfigError(f"{where}: names are lower kebab case, e.g. jira or service-desk")
        if name == ALL_PERSONAS:
            raise ConfigError(f"{where}: '{ALL_PERSONAS}' is reserved; it always shows everything")
        if not isinstance(spec, Mapping) or set(spec) - PERSONA_KEYS:
            raise ConfigError(f"{where} takes {', '.join(sorted(PERSONA_KEYS))}")
        description = spec.get("description")
        if not isinstance(description, str) or not description.strip():
            raise ConfigError(f"{where}.description must be a non-empty string")
        if not spec.get("include"):
            raise ConfigError(f"{where}.include must list at least one selector")
        selector = {"include": spec.get("include"), "exclude": spec.get("exclude", [])}
        keep = selection(selector)
        try:
            for key in ("include", "exclude"):
                for entry in selector[key]:
                    if not any(selection({"include": [entry]})(op) for op in api.operations):
                        raise ConfigError(f"{where}.{key}: {entry!r} matches no operation")
            operations = sorted(op.name for op in api.operations if keep(op))
        except ValueError as error:  # e.g. an unknown kind
            raise ConfigError(f"{where}: {error}") from None
        if not operations:
            raise ConfigError(f"{where} shows no operation")
        resolved[name] = {"description": " ".join(description.split()), "operations": operations}
    if default is not None and default not in (*resolved, ALL_PERSONAS):
        raise ConfigError(f"cli.default_persona {default!r} is not a persona")
    return resolved, str(default or "")


ALL_PERSONAS = "all"


SKILL_KEYS = frozenset({"description", "api_name", "path"})


def _skill_enabled(config: ProjectConfig) -> bool:
    """``cli.skill`` is set to anything but ``false``/``null`` (``{}`` enables it too)."""
    return config.cli.get("skill") not in (None, False)


def _skill_option(config: ProjectConfig) -> dict[str, Any]:
    """Resolve ``cli.skill`` for the python-cli target.

    ``true`` or ``{description, api_name}`` selects the standard thin skill;
    ``{path}`` names a hand-written ``SKILL.md`` or a folder holding one (relative to the
    project file), copied as is.
    """
    raw = config.cli["skill"]
    if raw is True:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigError("cli.skill must be true or a mapping (description, api_name, or path)")
    unknown = set(raw) - SKILL_KEYS
    if unknown:
        raise ConfigError(f"cli.skill: unknown keys {sorted(unknown)}")
    for key, value in raw.items():
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(f"cli.skill.{key} must be a non-empty string")
    if "path" not in raw:
        return {"enabled": True, **raw}
    if set(raw) != {"path"}:
        raise ConfigError("cli.skill.path cannot be combined with description or api_name")
    root = config.base.resolve()
    path = (config.base / raw["path"]).resolve()
    if not path.is_relative_to(root):
        raise ConfigError(f"cli.skill.path {raw['path']!r} is outside the project directory")
    if path.is_file():
        sources = {"SKILL.md": path}
    elif path.is_dir():
        sources = {
            p.relative_to(path).as_posix(): p
            for p in sorted(path.rglob("*"))
            if p.is_file() and not any(part.startswith(".") for part in p.relative_to(path).parts)
        }
        for rel, source in sources.items():  # a symlink must not reach outside the project
            if not source.resolve().is_relative_to(root):
                raise ConfigError(f"cli.skill.path: {rel} links outside the project directory")
    else:
        raise ConfigError(f"cli.skill.path {raw['path']!r} does not exist")
    if "SKILL.md" not in sources:
        raise ConfigError(f"cli.skill.path {raw['path']!r} has no SKILL.md")
    files: dict[str, str] = {}
    for rel, source in sources.items():
        try:
            files[rel] = source.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigError(
                f"cli.skill.path: cannot read {rel} (skills can only ship UTF-8 text files): {exc}"
            ) from None
    return {"files": files}


MCP_CHOICES = {"access": ("read", "write", "all"), "tools": ("auto", "all", "search")}


def _mcp_option(config: ProjectConfig) -> dict[str, str] | None:
    """Resolve ``cli.mcp``: ``true`` or ``{access, tools, instructions}``; ``None`` when off."""
    raw = config.cli.get("mcp")
    if raw in (None, False):
        return None
    if raw is True:
        return {}
    if not isinstance(raw, dict) or set(raw) - {*MCP_CHOICES, "instructions"}:
        raise ConfigError("cli.mcp must be true or a mapping (access, tools, instructions)")
    for key, choices in MCP_CHOICES.items():
        if key in raw and raw[key] not in choices:
            raise ConfigError(f"cli.mcp.{key} must be one of {', '.join(choices)}")
    text = raw.get("instructions", "")
    if not isinstance(text, str):
        raise ConfigError("cli.mcp.instructions must be a string")
    return {key: str(value).strip() for key, value in raw.items()}


def _read_includes(include: Any, base: Path) -> dict[str, str]:
    """Read hand-written files a target copies into its output (``include`` option).

    ``include`` maps an output path (relative to the target's package or output root)
    to a source file relative to the project file; sources outside the project
    directory are refused.
    """
    if not isinstance(include, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in include.items()
    ):
        raise ConfigError("target option 'include' must map output paths to source files")
    root = base.resolve()
    files: dict[str, str] = {}
    for output, source in include.items():
        path = (base / source).resolve()
        if not path.is_relative_to(root):
            raise ConfigError(f"include {source!r} is outside the project directory")
        try:
            files[output] = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigError(f"include {source!r}: {exc.strerror or exc}") from None
        except UnicodeDecodeError:
            raise ConfigError(f"include {source!r} is not UTF-8 text") from None
    return files


def _selects_first(shape: tuple[Any, ...]) -> bool:
    """Return whether shaping starts with ``select``, which may drop invalid parts."""
    return bool(shape) and isinstance(shape[0], dict) and set(shape[0]) == {"select"}


def _distribution_program(config: ProjectConfig) -> str | None:
    """Default program name: the distribution of the Python package that ships the CLI.

    A CLI installed as ``acme-api`` is then also run as ``acme-api``, so
    ``uvx acme-api`` works without ``--from``. Falls back to the API name when no
    Python target names a distribution or package.
    """
    outputs = {t.output for t in config.targets if t.name == "python-cli"}
    shared = _shared_options(config)
    for output in outputs:
        options = shared.get(output, {})
        name = options.get("distribution") or options.get("package")
        if name:
            return str(name).replace("_", "-")
    return None


def _shared_options(config: ProjectConfig) -> dict[Path, dict[str, Any]]:
    """Targets sharing an output directory share options (e.g. the package name)."""
    shared: dict[Path, dict[str, Any]] = {}
    for target in config.targets:
        merged = shared.setdefault(target.output, {})
        for key in ("package", "distribution", "version", "protocols"):
            if key in target.options:
                merged.setdefault(key, target.options[key])
    return shared
