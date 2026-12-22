#  Copyright (C) 2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""The installed release version, as the frontend badge and the updater show it."""

from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent


def get_release_version():
    """Return the Changesets-managed release version (semver), not a git SHA.

    User-facing ``config.version`` must match the frontend package badge. The
    runtime ``current_version`` field is often a commit hash or an unexpanded
    export-subst placeholder; those stay on ``/api/system/version`` / build
    identity, not on the app version string.

    Preference order:
    1. ``pyproject.toml`` project.version (release SSOT in source/Docker trees)
    2. ``importlib.metadata`` for pure installs without a nearby pyproject
    """
    version = _read_pyproject_version()
    if version:
        return version
    try:
        from importlib.metadata import version as package_version

        return package_version("comicarr")
    except Exception:
        return None


def _read_pyproject_version():
    """Read [project].version from the repo pyproject.toml when present."""
    pyproject = _REPO_ROOT / "pyproject.toml"
    if not pyproject.is_file():
        return None
    try:
        try:
            import tomllib
        except ModuleNotFoundError:
            import tomli as tomllib
        with open(pyproject, "rb") as f:
            data = tomllib.load(f)
        version = data.get("project", {}).get("version")
        if not version or "%" in str(version) or "$" in str(version):
            return None
        return str(version)
    except Exception:
        return None
