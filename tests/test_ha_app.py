import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_app_version_matches_the_package():
    # The app's Dockerfile installs the git tag v<app version>, so a release must bump both together.
    app = (ROOT / "ha-app" / "config.yaml").read_text()
    app_version = next(line.split(":", 1)[1].strip().strip('"') for line in app.splitlines()
                       if line.startswith("version:"))
    package = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    assert app_version == package
