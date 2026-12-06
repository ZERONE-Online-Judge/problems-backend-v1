import importlib.util
from pathlib import Path
import subprocess

import pytest

spec = importlib.util.spec_from_file_location('deployment', Path(__file__).parents[1] / 'deploy/bluegreen.py')
deployment = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deployment)


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args], text=True).strip()


@pytest.fixture
def repository(tmp_path):
    repo = tmp_path / 'repo'
    subprocess.run(['git', 'init', '-q', '-b', 'main', str(repo)], check=True)
    git(repo, 'config', 'user.name', 'Deployment Test')
    git(repo, 'config', 'user.email', 'deployment@example.test')
    (repo / 'Dockerfile').write_text('FROM fixture\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'Initial release')
    return repo, git(repo, 'rev-parse', 'HEAD')


def test_archive_is_exact_main_commit_and_does_not_copy_runtime_environment(repository, tmp_path):
    repo, revision = repository
    target = tmp_path / 'release'
    deployment.pinned_source(repo, revision, target)
    assert (target / 'Dockerfile').read_bytes() == (repo / 'Dockerfile').read_bytes()
    assert not (target / '.git').exists()
    assert not (target / 'environment').exists()


@pytest.mark.parametrize('dirty', ['tracked', 'untracked'])
def test_dirty_source_is_rejected_before_archive(repository, tmp_path, dirty):
    repo, revision = repository
    (repo / ('Dockerfile' if dirty == 'tracked' else 'secret.env')).write_text('changed')
    target = tmp_path / 'release'
    with pytest.raises(deployment.DeploymentError, match='Dirty'):
        deployment.pinned_source(repo, revision, target)
    assert not target.exists()


def test_unmerged_revision_is_not_deployable(repository, tmp_path):
    repo, revision = repository
    git(repo, 'checkout', '-qb', 'topic')
    (repo / 'new.py').write_text('pass\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'Unreviewed release')
    candidate = git(repo, 'rev-parse', 'HEAD')
    with pytest.raises(deployment.DeploymentError, match='main ref'):
        deployment.pinned_source(repo, candidate, tmp_path / 'release')


def test_commit_abbreviation_is_rejected(repository, tmp_path):
    repo, revision = repository
    with pytest.raises(deployment.DeploymentError, match='full'):
        deployment.pinned_source(repo, revision[:12], tmp_path / 'release')
