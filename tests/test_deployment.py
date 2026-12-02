import json
import os
from pathlib import Path
import subprocess

import pytest


SCRIPT = Path(__file__).parents[1] / "deploy" / "release.sh"


def git(directory, *args):
    return subprocess.check_output(["git", "-C", str(directory), *args], text=True).strip()


@pytest.fixture
def deployment(tmp_path):
    root = tmp_path / "zoj"
    root.mkdir()
    repos = []
    revisions = []
    for name in ("problems_backend_v1", "problems_frontend_v1"):
        repo = root / name
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        git(repo, "config", "user.name", "Deployment Test")
        git(repo, "config", "user.email", "deployment@example.test")
        (repo / "compose.yaml").write_text("services: {}\n")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "Initial release")
        repos.append(repo)
        revisions.append(git(repo, "rev-parse", "HEAD"))
    config = tmp_path / "problems.env"
    config.write_text("PRIVATE_SETTING=only-in-protected-snapshot\n")
    config.chmod(0o600)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker = fake_bin / "docker"
    docker.write_text("""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ['DEPLOYMENT_CALLS'], 'a') as file:
    file.write(json.dumps({'args': args, 'api': os.environ.get('PROBLEMS_BACKEND_REVISION'), 'web': os.environ.get('PROBLEMS_FRONTEND_REVISION')}) + '\\n')
if 'up' in args and os.environ.get('FAIL_API') == os.environ.get('PROBLEMS_BACKEND_REVISION'):
    sys.exit(1)
if 'exec' in args and 'web' in args:
    print('incorrect-release' if os.environ.get('FAIL_WEB') else os.environ['PROBLEMS_FRONTEND_REVISION'])
""")
    docker.chmod(0o755)
    calls = tmp_path / "docker-calls.jsonl"
    env = {**os.environ, "PATH": str(fake_bin) + os.pathsep + os.environ["PATH"],
           "ZOJ_DEPLOY_ROOT": str(root), "DEPLOYMENT_CALLS": str(calls)}
    return root, repos, revisions, config, env, calls


def run_release(state, *, revisions=None, **extra):
    _, _, default, config, env, _ = state
    return subprocess.run(["bash", str(SCRIPT), "deploy", *(revisions or default), str(config)],
                          env=env | extra, capture_output=True, text=True)


def calls(state):
    path = state[-1]
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_release_records_verified_revisions_and_protects_environment(deployment):
    root, _, revisions, config, _, _ = deployment
    result = run_release(deployment)
    assert result.returncode == 0, result.stderr
    record = root / ".deploy/problems.last-good.json"
    metadata = json.loads(record.read_text())
    assert (metadata["api"], metadata["web"]) == tuple(revisions)
    release = Path(metadata["directory"])
    assert (release / "environment").read_text() == config.read_text()
    assert (release / "environment").stat().st_mode & 0o777 == 0o600
    assert record.stat().st_mode & 0o777 == 0o600
    # The source files copied into the unprivileged API image must remain readable.
    assert (release / "api/compose.yaml").stat().st_mode & 0o444 == 0o444
    assert "PRIVATE_SETTING" not in result.stdout + result.stderr


def test_failed_update_restores_previous_healthy_release_without_touching_data(deployment):
    root, repos, initial, _, _, _ = deployment
    assert run_release(deployment).returncode == 0
    previous = (root / ".deploy/problems.last-good.json").read_text()
    backend = repos[0]
    (backend / "next.py").write_text("print('new release')\n")
    git(backend, "add", ".")
    git(backend, "commit", "-qm", "Second release")
    changed = [git(backend, "rev-parse", "HEAD"), initial[1]]
    result = run_release(deployment, revisions=changed, FAIL_API=changed[0])
    assert result.returncode != 0
    assert (root / ".deploy/problems.last-good.json").read_text() == previous
    starts = [call for call in calls(deployment) if "up" in call["args"]]
    assert [call["api"] for call in starts][-2:] == [changed[0], initial[0]]
    assert all("down" not in call["args"] and "volume" not in call["args"] for call in calls(deployment))


def test_first_deployment_failure_stops_services_and_preserves_named_volume(deployment):
    result = run_release(deployment, FAIL_WEB="1")
    assert result.returncode != 0
    assert not (deployment[0] / ".deploy/problems.last-good.json").exists()
    assert any("stop" in call["args"] for call in calls(deployment))
    assert all("down" not in call["args"] and "volume" not in call["args"] for call in calls(deployment))


def test_dirty_source_is_rejected_before_any_build_or_start(deployment):
    (deployment[1][0] / "compose.yaml").write_text("uncommitted changes\n")
    result = run_release(deployment)
    assert result.returncode != 0
    assert not any("build" in call["args"] or "up" in call["args"] for call in calls(deployment))
