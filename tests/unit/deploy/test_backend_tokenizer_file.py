"""The backend image carries the file the gateway estimates tokens with.

Parsed and run from the Dockerfile, so no Docker or network is needed.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

DOCKERFILE = Path(__file__).resolve().parents[3] / "deploy" / "docker" / "Dockerfile.backend"


def _bake_command() -> str:
    folded = DOCKERFILE.read_text().replace("\\\n", " ")
    (command,) = [
        line for line in folded.splitlines() if line.startswith("RUN ") and "tiktoken" in line
    ]
    return command.removeprefix("RUN ")


@pytest.mark.parametrize("reachable", [True, False])
def test_the_file_is_baked_when_it_can_be_and_the_build_goes_on_without_it(
    tmp_path: Path, reachable: bool
) -> None:
    python = tmp_path / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(
        '#!/bin/sh\ntouch "$TIKTOKEN_CACHE_DIR/file"\n' if reachable else "#!/bin/sh\nexit 1\n"
    )
    python.chmod(0o755)

    command = _bake_command().replace("/app/", f"{tmp_path}/")
    built = subprocess.run(["sh", "-c", command], capture_output=True, text=True, check=False)

    assert built.returncode == 0, built.stderr
    # COPY fails the build when its source is missing.
    assert (tmp_path / "tiktoken").is_dir()
    assert (tmp_path / "tiktoken" / "file").exists() is reachable
    assert ("WARNING" in built.stderr) is not reachable


def test_the_runtime_stage_reads_the_baked_file() -> None:
    runtime = DOCKERFILE.read_text().split("# ---- Stage 2")[1].splitlines()

    assert "COPY --from=builder /app/tiktoken tiktoken" in runtime
    assert "ENV TIKTOKEN_CACHE_DIR=/app/tiktoken" in runtime
