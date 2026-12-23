"""The compose stack must name no deployment until one supplies its identity.

``docker compose up`` on a fresh clone is how most people first run this
project. If the compose file carried one site's name, links, CORS origins and
analytics ids as defaults, that clone would come up impersonating the site --
emailing from its domain, reporting traffic into its analytics account, and
telling users to call its API. So the defaults here name nobody, and the
values that make a deployment *itself* live in that distribution's overlay,
fed to ``docker compose --env-file`` by its deploy script.

That arrangement only holds while three things stay true, and each is easy to
undo by accident, so each gets a test: the compose defaults stay neutral, the
overlay still supplies everything they gave up, and the deploy scripts still
read the overlay. No Docker is required -- the files are parsed directly.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[3]
COMPOSE = REPO / "deploy" / "docker" / "docker-compose.yml"

sys.path.insert(0, str(REPO / "apps" / "backend"))

# ${VAR-default} and ${VAR:-default}
_INTERPOLATION = re.compile(r"^\$\{(?P<var>[A-Z_]+):?-(?P<default>.*)\}$", re.DOTALL)

# Anything that would identify one particular deployment. Matched
# case-insensitively against every key and value in the Compose files below,
# variable names aside.
_DEPLOYMENT_MARKERS = (
    "freeinference",
    "junchengyang",
    "madsys",
    "harvard",
    "13224568",  # the site's Statcounter project
    "2d8ab84a",  # ...and its security key
)

# The base file and the overlays the Makefile and gateway_ops layer on it. A
# deployment's own overlay lives in its distribution, with its identity.
_COMPOSE_FILES = sorted(COMPOSE.parent.glob("docker-compose*.yml"))

# A variable's name is wiring, not something a fresh clone shows, so it is
# blanked before matching: `${NAME:-default}` keeps only its default, and
# `$NAME` (or the shell's `$$NAME`) drops out.
_VARIABLE_NAME = re.compile(r"\$\{?[A-Za-z_][A-Za-z0-9_]*")

# Blocks whose keys, or `NAME=` list entries, are variable names.
_VARIABLE_BLOCKS = frozenset({"environment", "args"})


def _compose() -> dict:
    return yaml.safe_load(COMPOSE.read_text())


def _compose_defaults() -> dict[str, str]:
    """Every backend env var and frontend build arg, mapped to its default."""
    compose = _compose()
    raw: dict[str, str] = {}
    raw.update(compose["services"]["backend"]["environment"])
    raw.update(compose["services"]["frontend"]["build"]["args"])

    defaults: dict[str, str] = {}
    for name, value in raw.items():
        match = _INTERPOLATION.match(str(value))
        if match:
            defaults[name] = match.group("default")
    return defaults


def _keys_and_values(
    node: object, where: str = "", variables: bool = False
) -> list[tuple[str, str]]:
    """Every key and scalar in a parsed Compose file, with where it sits.

    ``variables`` is set inside an ``environment`` or build ``args`` block,
    whose keys (or ``NAME=`` list entries) are variable names and are left out.
    """
    found: list[tuple[str, str]] = []
    if isinstance(node, dict):
        for key, value in node.items():
            here = f"{where}.{key}" if where else str(key)
            if not variables:
                found.append((here, str(key)))
            found += _keys_and_values(value, here, key in _VARIABLE_BLOCKS)
    elif isinstance(node, list):
        for index, item in enumerate(node):
            if variables and isinstance(item, str):
                name, _, value = item.partition("=")
                found += _keys_and_values(value, f"{where}.{name}")
            else:
                found += _keys_and_values(item, f"{where}[{index}]")
    elif node is not None:
        found.append((where, _VARIABLE_NAME.sub("$", str(node))))
    return found


def _offenders(compose: dict) -> dict[str, str]:
    """What in a parsed Compose file names a deployment, keyed by where it sits."""
    return {
        where: text
        for where, text in _keys_and_values(compose)
        # The upstream container publisher is not a gateway site identity.
        if not (
            where == "services.nimbus-manager.image"
            and re.fullmatch(r"\$:-ghcr\.io/harvardmadsys/nimbus:v\d+\.\d+\.\d+}", text)
        )
        and any(marker in text.lower() for marker in _DEPLOYMENT_MARKERS)
    }


@pytest.mark.parametrize("path", _COMPOSE_FILES, ids=lambda path: path.name)
def test_no_compose_file_names_a_deployment(path: Path) -> None:
    """A clone that supplies nothing must not come up as somebody's site.

    All of a Compose file reaches a fresh clone as written: every service's
    environment, build args, labels, image, command and env_file, and the
    project, network and volume names. So all of it is checked.
    """
    offenders = _offenders(yaml.safe_load(path.read_text()))
    assert not offenders, (
        f"{path.name} would brand a fresh clone as someone else's deployment; "
        f"move these into a distribution overlay: {offenders}"
    )


@pytest.mark.parametrize(
    ("service", "offender"),
    [
        (
            {"environment": {"SITE_HINT": "${SITE_HINT-https://freeinference.org}"}},
            "environment.SITE_HINT",
        ),
        ({"environment": {"SITE_TAGLINE": "FreeInference"}}, "environment.SITE_TAGLINE"),
        (
            {"environment": {"ORIGIN": "https://${HOST:-api.freeinference.org}"}},
            "environment.ORIGIN",
        ),
        ({"environment": ["SITE_NAME=FreeInference", "PASSTHROUGH"]}, "environment.SITE_NAME"),
        ({"build": {"args": ["NEXT_PUBLIC_SITE=FreeInference"]}}, "build.args.NEXT_PUBLIC_SITE"),
        (
            {"labels": {"org.opencontainers.image.vendor": "Harvard MadSys"}},
            "labels.org.opencontainers.image.vendor",
        ),
        ({"labels": {"org.freeinference.site": "true"}}, "labels.org.freeinference.site"),
        ({"image": "registry.freeinference.org/backend:latest"}, "image"),
        ({"container_name": "freeinference-backend"}, "container_name"),
        ({"command": ["serve", "--site", "freeinference"]}, "command[2]"),
        ({"env_file": "${ENV_FILE:-/srv/freeinference/.env}"}, "env_file"),
    ],
)
def test_a_deployment_is_found_wherever_it_is_named(service: dict, offender: str) -> None:
    """Each place a fresh clone could get a deployment's name from is caught."""
    assert list(_offenders({"services": {"svc": service}})) == [f"services.svc.{offender}"]


@pytest.mark.parametrize(
    "service",
    [
        {"environment": {"REGION": "${MADSYS_REGION:-}"}},
        {"environment": {"MADSYS_REGION": "us-east"}},
        {"environment": ["MADSYS_REGION=us-east", "MADSYS_ZONE"]},
        {"build": {"args": {"MADSYS_BUILD": "1"}}},
        {"command": ["sh", "-c", "echo $${MADSYS_SITE} $$MADSYS_ZONE"]},
    ],
)
def test_a_variable_named_after_a_deployment_is_wiring_not_identity(service: dict) -> None:
    """A clone never sees a variable's name, only its value or default."""
    assert _offenders({"services": {"svc": service}}) == {}


@pytest.mark.parametrize(
    ("var", "expected"),
    [
        ("SITE_NAME", "HybridInference"),
        ("SITE_PUBLIC_BASE_URL", ""),
        ("SITE_DOCS_URL", ""),
        ("SITE_SUPPORT_EMAIL", ""),
        ("SITE_QUOTA_NOTE", ""),
        ("SMTP_FROM_EMAIL", "noreply@localhost"),
        ("SMTP_FROM_NAME", "HybridInference"),
        ("BASE_URL", ""),
        ("FRONTEND_URL", "http://localhost:3001"),
    ],
)
def test_compose_neutral_default_matches_the_code_default(
    var: str, expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compose and the code must agree, or the two neutral defaults drift.

    Compose has to name each variable to pass it into the container, so the
    neutral value ends up written twice. This pins them together.
    """
    from serving.config.settings import Settings
    from serving.config.site_identity import NEUTRAL_DEFAULT

    # The subject is the *default*, so the ambient environment must not
    # answer for it -- another test setting BASE_URL would otherwise decide
    # this one's verdict.
    monkeypatch.delenv(var, raising=False)
    settings = Settings()
    code_default = {
        "SITE_NAME": NEUTRAL_DEFAULT.name,
        "SITE_PUBLIC_BASE_URL": NEUTRAL_DEFAULT.public_base_url,
        "SITE_DOCS_URL": NEUTRAL_DEFAULT.docs_url,
        "SITE_SUPPORT_EMAIL": NEUTRAL_DEFAULT.support_email,
        "SITE_QUOTA_NOTE": NEUTRAL_DEFAULT.quota_note,
        "SMTP_FROM_EMAIL": settings.smtp_from_email,
        "SMTP_FROM_NAME": settings.smtp_from_name,
        "BASE_URL": settings.base_url,
        "FRONTEND_URL": settings.frontend_url,
    }[var]

    assert _compose_defaults()[var] == expected
    assert code_default == expected


def test_compose_cors_default_admits_only_local_development(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The site's public origins belong to the site, not to every clone."""
    from serving.config.settings import Settings

    monkeypatch.delenv("CORS_ALLOWED_ORIGINS", raising=False)
    origins = _compose_defaults()["CORS_ALLOWED_ORIGINS"].split(",")
    assert origins == Settings().cors_allowed_origins
    assert all("localhost" in o or "127.0.0.1" in o for o in origins)


def test_the_makefile_feeds_the_overlay_too() -> None:
    """`make build` rebuilds the console, and its identity is a build arg.

    The deploy scripts assemble their own compose command, but then call
    `make build` to rebuild images — and the Makefile builds a second command
    of its own. Missing the overlay there ships a frontend with none of the
    deployment's identity compiled in, which no test of the scripts would
    catch, and which only shows up as an unbranded production console.
    """
    makefile = (REPO / "Makefile").read_text()
    compose_line = next(
        (line for line in makefile.splitlines() if line.startswith("COMPOSE :=")), ""
    )
    assert compose_line, "Makefile no longer defines COMPOSE"
    assert "$(DISTRIBUTION_ENV_FILES)" in compose_line, (
        "make build/up must pass the distribution overlay, or a rebuild drops "
        f"the deployment's console identity: {compose_line}"
    )
    # Discovered by default, because the runbooks have operators run `make
    # build` by hand on the server: requiring a flag there would mean a routine
    # rebuild silently ships a console with no identity. The clone case is
    # handled by announcing the pick and offering DISTRIBUTION=none, and stops
    # existing once the overlay lives outside this repository.
    assert "$(DISTRIBUTION_PATH)/deploy/*.env" in makefile, (
        "the overlay must resolve through DISTRIBUTION, not a bare glob"
    )
    # One root, and a marker file -- not a directory name -- decides which
    # overlays auto-discovery is allowed to start.
    assert "distributions/$(DISTRIBUTION)" in makefile
    assert "EXAMPLE_OVERLAY" in makefile
    assert "DISTRIBUTION ?=" in makefile, "DISTRIBUTION must stay overridable"
    assert "ifeq ($(DISTRIBUTION),none)" in makefile, (
        "there must be a way to ask for a stack that names no deployment"
    )
    assert "$(info Using distribution" in makefile, (
        "compiling a deployment's identity into the console must not be silent"
    )
    assert "$(LOCAL_ENV_ARGS)" in compose_line
    assert "LOCAL_ENV_ARGS := $(if $(wildcard .env),--env-file .env,)" in makefile
    assert compose_line.index("$(DISTRIBUTION_ENV_FILES)") < compose_line.index(
        "$(LOCAL_ENV_ARGS)"
    ), "the server's .env must come last so per-host overrides still win"


def test_the_makefile_accepts_extra_env_files_before_the_server_env() -> None:
    """Staging overrides must reach the Compose command used by `make build`."""
    makefile = (REPO / "Makefile").read_text()
    compose_line = next(
        (line for line in makefile.splitlines() if line.startswith("COMPOSE :=")), ""
    )
    assert "COMPOSE_EXTRA_ENV_FILES ?=" in makefile
    assert "$(wildcard $(COMPOSE_EXTRA_ENV_FILES))" in makefile
    assert "$(COMPOSE_EXTRA_ENV_ARGS)" in compose_line
    assert compose_line.index("$(DISTRIBUTION_ENV_FILES)") < compose_line.index(
        "$(COMPOSE_EXTRA_ENV_ARGS)"
    )
    assert compose_line.index("$(COMPOSE_EXTRA_ENV_ARGS)") < compose_line.index("$(LOCAL_ENV_ARGS)")
