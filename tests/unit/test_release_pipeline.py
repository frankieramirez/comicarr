#  Copyright (C) 2025–2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""A release publishes only what CI passed and the smoke test booted."""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WAIT_FOR_CI = ROOT / "scripts" / "release" / "wait-for-ci.sh"


def _workflow(name):
    return yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))


def _needs(job):
    needs = job.get("needs", [])
    return {needs} if isinstance(needs, str) else set(needs)


def test_each_release_step_waits_for_the_one_before_it():
    jobs = _workflow("release.yml")["jobs"]

    assert "ci-passed" in _needs(jobs["docker-build"])
    assert "docker-build" in _needs(jobs["docker-smoke"])
    assert "docker-smoke" in _needs(jobs["publish"])
    assert {row["arch"] for row in jobs["docker-smoke"]["strategy"]["matrix"]["include"]} == {"amd64", "arm64"}


def test_only_the_publish_job_moves_public_tags_or_creates_the_release():
    jobs = _workflow("release.yml")["jobs"]
    steps = [step.get("name") for step in jobs["publish"]["steps"]]

    assert steps.index("Tag the tested image") < steps.index("Create GitHub release")
    build = next(step for step in jobs["docker-build"]["steps"] if step.get("id") == "build")
    assert build["with"]["tags"] == "ghcr.io/frankieramirez/comicarr:candidate"
    others = [str(job) for name, job in jobs.items() if name != "publish"]
    assert not any("gh release create" in job or ":latest" in job for job in others)


def test_repository_guards_run_on_every_pull_request():
    """They scan frontend/ and docs/, so a path filter would skip them there."""
    steps = _workflow("ci.yml")["jobs"]["backend-lint"]["steps"]
    guards = next(step for step in steps if step.get("run") == "npm run lint:guards")

    assert "if" not in guards


@pytest.mark.parametrize(
    "answers, passes",
    [
        (["completed success http://run"], True),
        (["", "in_progress null http://run", "completed success http://run"], True),
        (["in_progress null http://run", "completed failure http://run"], False),
        (["completed cancelled http://run"], False),
        ([""], False),
    ],
)
def test_wait_for_ci(tmp_path, answers, passes):
    """A fake gh gives one answer per poll and repeats the last one."""
    for number, answer in enumerate(answers):
        (tmp_path / str(number)).write_text(answer)
    gh = tmp_path / "gh"
    gh.write_text(
        "#!/usr/bin/env bash\n"
        'cd "$(dirname "$0")"\n'
        "n=$(cat count 2>/dev/null || echo 0)\n"
        '[ -f "$((n + 1))" ] && echo $((n + 1)) >count\n'
        'cat "$n"\n'
    )
    gh.chmod(0o755)
    # Not the full environment: BASH_ENV may define a `gh` function that wins over PATH.
    env = {
        "PATH": "%s:%s" % (tmp_path, os.environ["PATH"]),
        "WAIT_INTERVAL_SECONDS": "0",
        "WAIT_TIMEOUT_SECONDS": "1" if answers == [""] else "30",
    }

    result = subprocess.run(
        [str(WAIT_FOR_CI), "owner/repo", "abc123", "test.yml"], env=env, capture_output=True, text=True, timeout=60
    )

    assert (result.returncode == 0) is passes, result.stdout + result.stderr
