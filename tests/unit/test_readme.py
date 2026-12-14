"""The common coda README: one format for every generated package and coda repository."""

from __future__ import annotations

import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any, override

import pytest

from codapact.core.errors import ConfigError, PluginError
from codapact.model.api import Api, AuthKind, AuthScheme, ParamLocation
from codapact.pipeline import pipeline as pipeline_module
from codapact.pipeline import writer
from codapact.pipeline.config import ProjectConfig
from codapact.pipeline.defaults import default_registry
from codapact.pipeline.pipeline import Pipeline
from codapact.plugins.protocol import GenerationRequest
from codapact.sources.loader import Fetcher, SourceDocument
from codapact.surface.derive import derive_surface
from codapact.targets.python.library import CAPABILITIES
from codapact.targets.python.readme import (
    Package,
    PythonReadmeTarget,
    ReadmeSettings,
    render_readme,
    tool,
)
from tests.support import EXAMPLES

API = Api(
    "Pet Store",
    "2.1.0",
    (),
    auth_schemes=(
        AuthScheme("bearer", AuthKind.BEARER),
        AuthScheme("login", AuthKind.BASIC),
        AuthScheme("key", AuthKind.API_KEY, ParamLocation.HEADER, "X-Key"),
    ),
)
CLI = Package("codapact_pets", "codapact-pets", "codapact-pets", "PETS")
CODA = ReadmeSettings(
    name="Pets API",
    docs="https://pets.example.com/docs",
    repository="acme/codapact-pets",
    pypi=True,
    examples=("pets list", "pets get 1 -o table"),
    sections=(("Notes", "Pets are friends.\n"),),
    source_type="openapi",
    location="openapi.yaml",
    contract="../openapi.yaml",
    contract_path="openapi.yaml",
    upstream="https://pets.example.com/openapi.yaml",
    sha256="ab" * 32,
    auth_docs={"bearer": "Create a token\n  under Settings."},
    package_dir="gen/python",
)


def test_github_coda_readme_has_badges_pinned_source_and_uvx_usage() -> None:
    text = render_readme(API, CLI, CODA, "1.2.3")
    assert text.startswith("# codapact-pets\n\n[![CI](https://github.com/acme/codapact-pets/")
    for badge in (
        "actions/workflows/ci.yml/badge.svg",
        "img.shields.io/pypi/v/codapact-pets",
        "img.shields.io/pypi/pyversions/codapact-pets",
        "img.shields.io/github/license/acme/codapact-pets",
        "[![Pets API](https://img.shields.io/badge/Pets_API-2.1.0-blue)]"
        "(https://pets.example.com/docs)",
        "badge/generated_by-codapact_1.2.3-blue",
    ):
        assert badge in text
    assert "command-line tool for the [Pets API](https://pets.example.com/docs)" in text
    assert "| API | [Pets API](https://pets.example.com/docs) |" in text
    assert (
        "| Contract | OpenAPI [`openapi.yaml`]"
        "(https://github.com/acme/codapact-pets/blob/HEAD/openapi.yaml), "
        "pinned copy of <https://pets.example.com/openapi.yaml> |"
    ) in text
    assert "| Version | `2.1.0` |" in text and f"| SHA-256 | `{'ab' * 32}` |" in text
    assert "uvx codapact-pets --help\n" in text
    assert "uvx --refresh-package codapact-pets codapact-pets --version" in text
    assert "uvx codapact-pets pets get 1 -o table\n" in text
    assert "`bearer`: `PETS_BEARER`. Create a token under Settings.\n" in text
    assert "`login`: `PETS_LOGIN_USERNAME`, `PETS_LOGIN_PASSWORD`\n" in text
    assert "## Notes\n\nPets are friends.\n" in text
    assert "uvx codapact==1.2.3 sync --check" in text
    assert "uv run --directory gen/python pytest" in text
    assert "PETS_E2E_LIVE=1 uv run --directory gen/python pytest -k live" in text
    assert "uv tool install" not in text


def test_readme_checksum_command_reproduces_the_manifest_digest(tmp_path: Path) -> None:
    text = render_readme(API, CLI, CODA, "1.2.3")
    command = text.split("reads CRLF line endings as LF")[1].split("```\n")[1].strip()
    contract = tmp_path / "openapi.yaml"
    for data in (b"a\r\nb\r\r\n", b'{"a": 1}\r', b"plain\n"):
        contract.write_bytes(data)
        program, *argv, placeholder = shlex.split(command)
        assert (program, placeholder) == ("python", "FILE")
        run = [sys.executable, *argv, str(contract)]
        shown = subprocess.run(run, capture_output=True, check=True)
        assert shown.stdout.decode().strip() == writer.input_digest(data)


def test_coda_without_a_published_api_has_no_source_section_or_badges() -> None:
    settings = ReadmeSettings(
        about="A command-line tool for making calls to Acme.",
        source_type="openapi",
        location="acme.yaml",
        contract="acme.yaml",
        contract_path="acme.yaml",
        sha256="cd" * 32,
    )
    info = Package("codapact_acme", "codapact-acme", "codapact-acme", None)
    text = render_readme(Api("Acme", "", ()), info, settings, "1.0.0")
    assert text.startswith(
        "# codapact-acme\n\nA command-line tool for making calls to Acme.\n\n## Run"
    )
    assert "## API source" not in text and "[![" not in text and "sync" not in text
    assert "from this directory (the package is not published)" in text
    assert "uvx --from . codapact-acme --help" in text and "--refresh-package" not in text
    assert "## Credentials" not in text
    assert "\nuv run pytest" in text and "CODAPACT_ACME_E2E_LIVE=1" in text


def test_credentials_list_declared_sign_in_fields() -> None:
    api = Api("Acme", "", (), auth_schemes=(AuthScheme("session", AuthKind.CUSTOM),))
    info = Package("codapact_acme", "codapact-acme", "codapact-acme", "ACME")
    settings = ReadmeSettings(auth_fields={"session": ("username", "password")})
    text = render_readme(api, info, settings, "1.0.0")
    assert "- `session`: `ACME_SESSION_USERNAME`, `ACME_SESSION_PASSWORD`\n" in text


def test_library_only_readme() -> None:
    info = Package("pets", "pets")
    text = render_readme(Api(" ", "1", ()), info, ReadmeSettings(), "1.0.0")
    assert text.startswith("# pets\n\nTyped Python client for API, generated by")
    assert "## Run" not in text and "## Use\n\n```python\nfrom pets import Client" in text
    assert "uvx codapact==1.0.0 generate" in text and "pytest" not in text


def test_source_from_a_url_and_badge_choice() -> None:
    settings = ReadmeSettings(
        repository="acme/x",
        badges=("ci", "api", "pypi"),
        source_type="graphql",
        location="https://x.example.com/schema.graphql",
        upstream=None,
        docs="https://x.example.com",
    )
    text = render_readme(Api("X", "", ()), Package("x", "x", "x"), settings, "1.0.0")
    assert "| Contract | GraphQL at <https://x.example.com/schema.graphql> |" in text
    assert "| Version" not in text and "| SHA-256" not in text
    assert "reads CRLF line endings as LF" not in text
    assert "[![CI]" in text and "License" not in text and "shields.io/badge/X" not in text
    assert "PyPI" not in text  # pypi is off unless set or a repository is given
    local = ReadmeSettings(upstream="https://u.example.com/c.yaml", contract="c.yaml")
    text = render_readme(Api("X", "", ()), Package("x", "x", "x"), local, "1.0.0")
    assert "| Contract | Contract [`c.yaml`](c.yaml), pinned copy" in text


def test_uvx_tool_names_the_distribution_when_the_command_differs() -> None:
    info = Package("acme", "acme-api", "acme")
    assert tool(info, ReadmeSettings(pypi=True)) == "--from acme-api acme"
    assert tool(info, ReadmeSettings(package_dir="gen/python")) == "--from ./gen/python acme"
    assert tool(info, ReadmeSettings(package_dir="../pkg")) == "--from ../pkg acme"
    assert tool(Package("acme", "acme"), ReadmeSettings(pypi=True)) == "acme"


def test_settings_from_options_defaults_pypi_to_having_a_repository() -> None:
    assert ReadmeSettings.from_options({}) == ReadmeSettings()
    hosted = ReadmeSettings.from_options(
        {"readme": {"settings": {"repository": "a/b", "sections": [{"title": "T", "body": "B"}]}}}
    )
    assert hosted.pypi and hosted.sections == (("T", "B"),)


def test_python_readme_target_needs_a_package() -> None:
    api = Api("X", "1", ())
    request = GenerationRequest(api, derive_surface(api), None, {})
    with pytest.raises(PluginError, match="needs a python target"):
        PythonReadmeTarget(CAPABILITIES).generate(request)


def _config(tmp_path: Path, readme: dict[str, Any], **source: Any) -> ProjectConfig:
    contract = tmp_path / "openapi.yaml"
    contract.write_bytes((EXAMPLES / "petstore" / "openapi.yaml").read_bytes())
    return ProjectConfig.from_data(
        {
            "version": 1,
            "source": {"type": "openapi", "path": "openapi.yaml", **source},
            "cli": {"env_prefix": "PETS", "auth": {"token": {"docs": "Ask the shop."}}},
            "readme": readme,
            "targets": [
                {
                    "name": "python",
                    "output": "gen/python",
                    "options": {"package": "codapact_pets", "distribution": "codapact-pets"},
                },
                {"name": "python-cli", "output": "gen/python"},
                {"name": "python-readme", "output": "."},
            ],
        },
        base=tmp_path,
    )


def test_pipeline_writes_the_same_format_at_the_root_and_next_to_the_package(
    tmp_path: Path,
) -> None:
    config = _config(
        tmp_path,
        {"repository": "https://github.com/acme/codapact-pets.git", "docs": "https://p.example"},
        upstream="https://p.example/openapi.yaml",
    )
    result = Pipeline(default_registry()).run(config)
    assert not result.diagnostics.has_errors, [str(d) for d in result.diagnostics]
    root = (tmp_path / "README.md").read_text()
    package = (tmp_path / "gen" / "python" / "README.md").read_text()
    for text in (root, package):
        assert text.startswith("# codapact-pets\n\n[![CI](https://github.com/acme/codapact-pets/")
        assert "blob/HEAD/openapi.yaml" in text and "uvx codapact-pets --help" in text
        assert "`PETS_TOKEN`. Ask the shop." in text
    assert "uv run --directory gen/python pytest" in root
    assert "\nuv run pytest" in package


def test_python_readme_without_a_python_target_fails(tmp_path: Path) -> None:
    config = ProjectConfig.from_data(
        {
            "version": 1,
            "source": {"type": "openapi", "path": str(EXAMPLES / "petstore" / "openapi.yaml")},
            "targets": [{"name": "python-readme", "output": "."}],
        },
        base=tmp_path,
    )
    with pytest.raises(PluginError, match="needs a python target"):
        Pipeline(default_registry()).run(config, dry_run=True)


def test_remote_contract_has_no_local_link(tmp_path: Path) -> None:
    config = ProjectConfig.from_data(
        {
            "version": 1,
            "source": {"type": "openapi", "path": "https://p.example/openapi.yaml"},
            "readme": {"docs": "https://p.example"},
            "targets": [{"name": "python", "output": "out"}],
        },
        base=tmp_path,
    )
    result = Pipeline(default_registry(), _PetstoreFetcher()).run(config, dry_run=True)
    files = {f.path: f.content for f in result.outputs[tmp_path / "out"]}
    assert "OpenAPI at <https://p.example/openapi.yaml>" in files["README.md"]


class _PetstoreFetcher(Fetcher):
    """Serve the petstore example for any location."""

    @override
    def fetch(
        self, location: str, *, base: Path | None = None, max_bytes: int | None = None
    ) -> SourceDocument:
        return super().fetch(str(EXAMPLES / "petstore" / "openapi.yaml"))


@pytest.mark.parametrize(
    ("readme", "message"),
    [
        ([], "readme must be a mapping"),
        ({"title": "x"}, "unknown keys"),
        ({"name": " "}, "readme.name must be a non-empty string"),
        ({"about": 3}, "readme.about must be a non-empty string"),
        ({"docs": "ftp://x"}, "readme.docs must be an http"),
        ({"repository": "not a repo"}, "readme.repository must be a GitHub repository"),
        ({"repository": 5}, "readme.repository must be a GitHub repository"),
        ({"pypi": "yes"}, "readme.pypi must be true or false"),
        ({"badges": ["stars"]}, "readme.badges must be a list"),
        ({"badges": "ci"}, "readme.badges must be a list"),
        ({"examples": [""]}, "readme.examples must be a list"),
        ({"examples": "x"}, "readme.examples must be a list"),
        ({"sections": [{"title": "T"}]}, "readme.sections must be a list"),
        ({"sections": [{"title": "T", "body": ""}]}, "readme.sections must be a list"),
        ({"sections": "x"}, "readme.sections must be a list"),
    ],
)
def test_readme_config_is_validated(readme: Any, message: str) -> None:
    data = {
        "version": 1,
        "source": {"type": "openapi", "path": "x.yaml"},
        "readme": readme,
        "targets": [{"name": "python", "output": "out"}],
    }
    with pytest.raises(ConfigError, match=message):
        ProjectConfig.from_data(data, base=Path())


def test_readme_repository_is_normalized() -> None:
    data = {
        "version": 1,
        "source": {"type": "openapi", "path": "x.yaml"},
        "readme": {"repository": "https://github.com/acme/cli/", "pypi": False},
        "targets": [{"name": "python", "output": "out"}],
    }
    assert ProjectConfig.from_data(data, base=Path()).readme == {
        "repository": "acme/cli",
        "pypi": False,
    }


def test_paths_on_different_drives_stay_absolute(monkeypatch: pytest.MonkeyPatch) -> None:
    def cross_drive(path: str, start: str) -> str:
        raise ValueError("path is on mount 'D:', start on mount 'C:'")

    monkeypatch.setattr(pipeline_module.os.path, "relpath", cross_drive)
    target = Path("/elsewhere/openapi.yaml")
    assert pipeline_module._relative(target, Path("/repo")) == target.absolute().as_posix()


def test_readme_credentials_follow_the_cli_target_and_browser_sign_in(tmp_path: Path) -> None:
    contract = tmp_path / "openapi.yaml"
    contract.write_bytes((EXAMPLES / "petstore" / "openapi.yaml").read_bytes())
    sign_in = {"login_url": "https://p.example/login", "cookies": ["sid"]}
    python = {"package": "codapact_pets", "distribution": "codapact-pets"}
    data: dict[str, Any] = {
        "version": 1,
        "source": {"type": "openapi", "path": "openapi.yaml"},
        "cli": {"env_prefix": "PETS", "auth": {"token": {"browser": sign_in}}},
        "readme": {"repository": "acme/codapact-pets"},
        "targets": [
            {"name": "python", "output": "gen/python", "options": python},
            {"name": "python-cli", "output": "gen/python", "options": {"auth_plugin": "x:y"}},
            {"name": "python-readme", "output": "."},
        ],
    }
    config = ProjectConfig.from_data(data, base=tmp_path)
    result = Pipeline(default_registry()).run(config)
    assert not result.diagnostics.has_errors, [str(d) for d in result.diagnostics]
    text = (tmp_path / "README.md").read_text()
    assert "- `token`: `uvx codapact-pets auth login --scheme token` (browser sign-in)" in text
    package = config.targets[1].output
    assert pipeline_module._cli_options(config, package)["auth_plugin"] == "x:y"
    plain = ProjectConfig.from_data({**data, "targets": data["targets"][::2]}, base=tmp_path)
    assert "auth_plugin" not in pipeline_module._cli_options(plain, package)


def test_a_bad_cli_target_auth_override_gets_the_clear_error(tmp_path: Path) -> None:
    contract = tmp_path / "openapi.yaml"
    contract.write_bytes((EXAMPLES / "petstore" / "openapi.yaml").read_bytes())
    python = {"package": "codapact_pets", "distribution": "codapact-pets"}
    data: dict[str, Any] = {
        "version": 1,
        "source": {"type": "openapi", "path": "openapi.yaml"},
        "cli": {"env_prefix": "PETS"},
        "targets": [
            {"name": "python", "output": "gen/python", "options": python},
            {"name": "python-readme", "output": "."},
            {"name": "python-cli", "output": "gen/python", "options": {"auth": "token"}},
        ],
    }
    with pytest.raises(PluginError, match="cli.auth must map scheme names"):
        Pipeline(default_registry()).run(ProjectConfig.from_data(data, base=tmp_path))
