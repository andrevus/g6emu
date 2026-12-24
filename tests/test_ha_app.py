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


def test_app_image_matches_the_keystone_pin():
    # The image installs g6emu over Keystone's Intel image; the detect extra pins the same Keystone release.
    base = next(line.split()[1] for line in (ROOT / "ha-app" / "Dockerfile").read_text().splitlines()
                if line.startswith("FROM "))
    detect = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["optional-dependencies"]["detect"]
    pin = next(dep for dep in detect if dep.startswith("keystone")).split("@v", 1)[1].split()[0]
    assert base == f"ghcr.io/seearms/keystone:{pin}-intel"
