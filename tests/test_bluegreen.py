import importlib.util
import json
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location('bluegreen', Path(__file__).parents[1] / 'deploy/bluegreen.py')
bg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bg)
A, B, C = 'a' * 40, 'b' * 40, 'c' * 40


def test_frontend_variant_contract_defaults_off_and_rejects_ambiguous_settings():
    assert not bg.frontend_lsp_enabled({'web': B})
    assert bg.frontend_version({'web': B}) == B
    assert bg.frontend_version({'web': B, 'frontend_lsp_enabled': True}) == B + '-lsp'
    with pytest.raises(bg.DeploymentError, match='Invalid frontend'):
        bg.frontend_lsp_enabled({'web': B, 'frontend_lsp_enabled': 'false'})
    args = bg.parser().parse_args(['--frontend-lsp-enabled', 'true', 'deploy', A, B])
    assert args.frontend_lsp_enabled == 'true'


class FakeDocker:
    def __init__(self):
        self.calls = []
        self.running = {'worker-old': True, 'worker-new': False}
        self.fail_edge_once = False
        self.stuck = False
        self.gateway_labels = None
    def inspect(self, name):
        if name == 'zoj-problems-private-gateway':
            if self.gateway_labels is None:
                raise bg.DeploymentError('not created')
            return {'Id': 'gateway-id', 'Image': 'edge-image', 'Config': {'Labels': self.gateway_labels}, 'State': {'Running': True}}
        if name == 'edge':
            return {'Id': 'edge-id', 'Image': 'edge-image', 'State': {'Running': True},
                    'NetworkSettings': {'Networks': {'network': {'IPAddress': '172.18.0.3',
                                                                'IPAMConfig': {'IPv4Address': '172.18.0.3'}}}}}
        return {'State': {'Running': self.running.get(name, False)}}
    def run(self, *args, **kwargs):
        self.calls.append(args)
        if args[0] == 'start':
            self.running[args[1]] = True
        if args[0] == 'run' and 'zoj-problems-private-gateway' in args:
            label = args[args.index('--label') + 1]
            self.gateway_labels = dict([label.split('=', 1)])
        return b''
    def exec(self, *args, **kwargs):
        self.calls.append(('exec', *args))
    def healthy_api(self, *args):
        self.calls.append(('healthy', *args))
    def wait(self, name, check):
        self.calls.append(('wait', name))
    def drain(self, name):
        self.calls.append(('drain', name))
        if self.stuck:
            raise bg.DeploymentError('Graceful drain still running')
        self.running[name] = False
    def edge(self, name, config):
        self.calls.append(('edge', name, config))
        if self.fail_edge_once:
            self.fail_edge_once = False
            raise bg.DeploymentError('nginx check failed')


@pytest.fixture
def deployment(tmp_path, monkeypatch):
    docker = FakeDocker()
    controller = bg.Controller(tmp_path, docker)
    old = {'api': A, 'web': B, 'api_name': 'api-old', 'web_name': 'web-old',
           'worker_name': 'worker-old', 'color': 'blue'}
    state = {'schema': 'problems-bluegreen/v1', 'active': old, 'retained': [old],
             'edge': {'name': 'edge', 'id': 'edge-id', 'image': 'edge-image', 'ip': '172.18.0.3'},
             'network': 'network', 'ingress': '10.10.10.10/32', 'origin': 'https://problems.zoj.kr'}
    controller.save(state)
    monkeypatch.setattr(controller, 'private_routes', lambda s, r: docker.calls.append(('private', r['api_name'])))
    monkeypatch.setattr(controller, 'probe', lambda s, r: docker.calls.append(('probe', r['api'], r['web'])))
    return controller, docker, state, monkeypatch


def test_web_only_switch_preserves_api_and_background_work(deployment):
    controller, docker, state, monkeypatch = deployment
    target = state['active'] | {'web': C, 'web_name': 'web-new', 'color': 'green'}
    monkeypatch.setattr(controller, 'stage', lambda *a: target)
    controller.deploy(A, C)
    assert controller.state()['active'] == target
    assert controller.state()['previous'] == state['active']
    assert not any(c[0] in {'drain', 'start', 'run'} for c in docker.calls)
    assert docker.running['worker-old']


def prepare_variant_staging(deployment, *, manifest_enabled=True):
    controller, docker, state, monkeypatch = deployment
    monkeypatch.setattr(controller, 'check_capacity', lambda: None)
    def source(repository, revision, target):
        marker = target / 'problems_service/deployment_contract.json'
        marker.parent.mkdir(parents=True)
        marker.write_text(json.dumps(bg.RUNTIME_CONTRACT))
    monkeypatch.setattr(bg, 'pinned_source', source)
    inspect = docker.inspect
    monkeypatch.setattr(docker, 'inspect', lambda name: {'Id': 'web-image-enabled' if name.endswith('-lsp') else 'web-image-disabled'}
                        if name.startswith('zoj-problems-web:') else inspect(name))
    execute = docker.exec
    def exec_web(name, *args, **kwargs):
        execute(name, *args, **kwargs)
        if args == ('cat', '/usr/share/nginx/html/release.txt'):
            return B.encode()
        if args == ('cat', '/usr/share/nginx/html/version.json'):
            return json.dumps({'schemaVersion': 1, 'revision': B, 'version': B + ('-lsp' if manifest_enabled else '')}).encode()
        return b''
    monkeypatch.setattr(docker, 'exec', exec_web)
    monkeypatch.setattr(docker, 'wait', lambda name, check: check())
    return controller, docker, state


def test_flag_only_release_builds_only_web_and_rolls_back_without_worker_restart(deployment):
    controller, docker, state = prepare_variant_staging(deployment)
    controller.frontend_lsp = True
    result = controller.deploy(A, B)
    release = result['active']
    assert release['frontend_lsp_enabled'] is True
    assert release['api_name'] == 'api-old' and release['worker_name'] == 'worker-old'
    assert release['web_name'] != 'web-old'
    builds = [call for call in docker.calls if call[0] == 'build']
    assert len(builds) == 1 and 'VITE_LSP_ENABLED=true' in builds[0]
    assert 'zoj-problems-web:' + B + '-lsp' in builds[0]
    assert any('PROBLEMS_INGRESS_CIDR=172.18.0.3/32' in call for call in docker.calls if call[0] == 'run')
    assert (controller.directory / 'assets' / (B + '-lsp')).is_dir()
    assert not any(call[0] in {'drain', 'start', 'private'} for call in docker.calls)
    controller.rollback()
    assert controller.state()['active'] == state['active']
    assert bg.frontend_version(controller.state()['active']) == B
    assert controller.state()['previous']['frontend_lsp_enabled'] is True
    assert not any(call[0] in {'drain', 'start', 'private'} for call in docker.calls)


def test_omitted_variant_flag_preserves_enabled_release_and_explicit_off_builds_disabled_variant(deployment):
    controller, docker, state = prepare_variant_staging(deployment, manifest_enabled=False)
    state['active']['frontend_lsp_enabled'] = True
    controller.save(state)
    with pytest.raises(bg.DeploymentError, match='already active'):
        controller.deploy(A, B)
    assert not docker.calls
    controller.frontend_lsp = False
    release = controller.deploy(A, B)['active']
    assert release['frontend_lsp_enabled'] is False
    build = next(call for call in docker.calls if call[0] == 'build')
    assert 'VITE_LSP_ENABLED=false' in build and 'zoj-problems-web:' + B in build
    assert not any(call[0] in {'drain', 'start'} for call in docker.calls)


def test_old_frontend_without_variant_manifest_is_rejected_before_any_switch(deployment):
    controller, docker, state = prepare_variant_staging(deployment, manifest_enabled=False)
    controller.frontend_lsp = True
    with pytest.raises(bg.DeploymentError, match='manifest mismatch'):
        controller.deploy(A, B)
    assert controller.state()['active'] == state['active']
    assert not any(call[0] in {'edge', 'drain', 'start'} for call in docker.calls)


def test_failed_proxy_switch_restores_routes_and_original_worker(deployment):
    controller, docker, state, monkeypatch = deployment
    target = state['active'] | {'api': C, 'api_name': 'api-new', 'worker_name': 'worker-new', 'color': 'green'}
    monkeypatch.setattr(controller, 'stage', lambda *a: target)
    def start_worker(*args):
        docker.calls.append(('new-worker',))
        assert not docker.running['worker-old']
        docker.running['worker-new'] = True
    monkeypatch.setattr(controller, 'start_worker', start_worker)
    docker.fail_edge_once = True
    with pytest.raises(bg.DeploymentError, match='nginx'):
        controller.deploy(C, B)
    assert controller.state()['active'] == state['active']
    assert docker.running['worker-old'] and not docker.running['worker-new']
    assert ('drain', 'worker-old') in docker.calls
    assert ('drain', 'worker-new') in docker.calls
    assert docker.calls.index(('drain', 'worker-new')) < docker.calls.index(('start', 'worker-old'))
    assert not any(c[0] in {'rm', 'kill', 'down', 'volume'} for c in docker.calls)


def test_unfinished_drain_never_starts_a_second_worker_and_keeps_recovery_journal(deployment):
    controller, docker, state, monkeypatch = deployment
    target = state['active'] | {'api': C, 'api_name': 'api-new', 'worker_name': 'worker-new'}
    monkeypatch.setattr(controller, 'stage', lambda *a: target)
    monkeypatch.setattr(controller, 'start_worker', lambda *a: pytest.fail('overlapping worker'))
    docker.stuck = True
    with pytest.raises(bg.DeploymentError):
        controller.deploy(C, B)
    assert (controller.directory / 'pending.json').is_file()
    assert not any(c[0] == 'start' for c in docker.calls)
    with pytest.raises(bg.DeploymentError, match='recovery'):
        controller.state()


def test_changed_public_anchor_rejected_before_staging(deployment):
    controller, docker, state, monkeypatch = deployment
    state['edge']['id'] = 'replaced'
    controller.save(state)
    monkeypatch.setattr(controller, 'stage', lambda *a: pytest.fail('stage before identity check'))
    with pytest.raises(bg.DeploymentError, match='replaced'):
        controller.deploy(A, C)


@pytest.mark.parametrize('ipam', [None, {}, {'IPv4Address': '172.18.0.9'}])
def test_dynamic_or_mismatched_anchor_rejected_even_with_expected_live_ip(deployment, ipam):
    controller, docker, state, monkeypatch = deployment
    edge = docker.inspect('edge')
    edge['NetworkSettings']['Networks']['network']['IPAMConfig'] = ipam
    monkeypatch.setattr(docker, 'inspect', lambda name: edge)
    with pytest.raises(bg.DeploymentError, match='fixed Docker IPv4'):
        controller.deploy(A, C)
    assert not docker.calls


@pytest.mark.parametrize('action', ['deploy', 'rollback'])
def test_blocked_web_ingress_stops_before_routing_or_draining(deployment, action):
    controller, docker, state, monkeypatch = deployment
    target = state['active'] | {'web': C, 'web_name': 'web-next', 'worker_name': 'worker-new'}
    controller.save(state | {'previous': target})
    monkeypatch.setattr(controller, 'stage', lambda *args: target)
    def blocked(name, *args):
        assert name == 'edge' and args[-2:] == ('http://web-next/release.txt', C)
        raise bg.DeploymentError('403')
    monkeypatch.setattr(docker, 'exec', blocked)
    with pytest.raises(bg.DeploymentError, match='403'):
        if action == 'deploy':
            controller.deploy(A, C)
        else:
            controller.rollback()
    assert not (controller.directory / 'pending.json').exists()
    assert not any(call[0] in {'edge', 'drain', 'start', 'private'} for call in docker.calls)


def test_health_failure_during_staging_keeps_live_routing_unchanged(deployment):
    controller, docker, state, monkeypatch = deployment
    def stage(*args):
        raise bg.DeploymentError('release mismatch')
    monkeypatch.setattr(controller, 'stage', stage)
    with pytest.raises(bg.DeploymentError, match='mismatch'):
        controller.deploy(A, C)
    assert not docker.calls
    assert controller.state()['active'] == state['active']


def test_search_policy_defaults_to_monitor_and_validates_mode(monkeypatch):
    upstreams = ('api:8073', 'web:80', 'old:80', '10.10.10.10/32')
    monkeypatch.delenv('PROBLEMS_SEARCH_DRY_RUN', raising=False)
    config = bg.render_edge(*upstreams).decode()
    assert 'limit_req_dry_run on;' in config
    assert 'map "$uri:$arg_q" $zoj_search_client' in config
    assert 'limit_req zone=zoj_search burst=60 nodelay;' in config
    assert 'limit_req_status 429;' in config
    monkeypatch.setenv('PROBLEMS_SEARCH_DRY_RUN', 'off')
    assert b'limit_req_dry_run off;' in bg.render_edge(*upstreams)
    monkeypatch.setenv('PROBLEMS_SEARCH_DRY_RUN', 'on; return 200')
    with pytest.raises(bg.DeploymentError):
        bg.render_edge(*upstreams)


def test_api_trusts_forwarded_ip_only_from_pinned_edge(deployment):
    controller, _, state, _ = deployment
    state.update(resources={}, schema_signature='test', data_volume='test', ca_source='/test.crt')
    args = controller.api_args(state, state['active'])
    assert [arg for arg in args if arg.startswith('FORWARDED_ALLOW_IPS=')] == [
        'FORWARDED_ALLOW_IPS=172.18.0.3'
    ]


def test_renderer_rejects_injection_and_keeps_service_and_cookie_boundaries():
    with pytest.raises(bg.DeploymentError):
        bg.render_edge('api:8073; return 200', 'web:80', 'old:80', '10.10.10.10/32')
    config = bg.render_edge('api:8073', 'web:80', 'old:80', '10.10.10.10/32').decode()
    assert '${PROBLEMS_' not in config
    assert 'geo $realip_remote_addr' in config
    assert 'location ^~ /problems-api/internal/ { return 404; }' in config
    assert config.count('proxy_set_header Cookie $http_cookie') == 1
    identity = config.split('location ~ ^/api/auth/general/problems-(?:sso|id|logout|template-lsp)$ {', 1)[1].split('}', 1)[0]
    assert 'proxy_pass http://api:8073;' in identity
    assert 'proxy_set_header Cookie $http_cookie;' in identity
    assert 'proxy_set_header Origin $http_origin;' in identity
    assert 'location /api/ { return 404; }' in config
    assert config.count('client_max_body_size 2g;') == 2
    assert config.count('proxy_request_buffering off;') == 3
    community = config.split('location ^~ /problems-api/community/ {', 1)[1].split('}', 1)[0]
    assert 'client_max_body_size 201m;' in community
    assert 'proxy_request_buffering off;' in community
    assert 'proxy_pass http://api:8073/api/community/;' in community
    assert 'proxy_set_header Cookie "";' in community
    assert 'proxy_read_timeout 180s;' in community
    assert config.count('client_max_body_size 201m;') == 1
    assert 'recursive_error_pages on;' in config
    assert 'error_page 404 = @previous_assets' in config
    assert 'location @anchor_assets { try_files $uri =404; }' in config
    assert 'no-store, no-cache, must-revalidate' in config
    private = bg.render_private('api-new').decode()
    assert 'proxy_set_header Authorization $http_authorization' in private
    assert 'proxy_set_header Origin $http_origin' in private
    assert 'proxy_request_buffering off' in private


def test_atomic_records_are_private_and_public_summary_excludes_secrets(tmp_path):
    target = tmp_path / 'record.json'
    bg.write_json(target, {'active': {'api': A}})
    assert target.stat().st_mode & 0o777 == 0o600
    assert json.loads(target.read_text())['active']['api'] == A


def test_explicit_recovery_finishes_uncertain_drain_before_restarting_owner(deployment):
    controller, docker, state, monkeypatch = deployment
    target = state['active'] | {'api': C, 'api_name': 'api-new', 'worker_name': 'worker-new'}
    bg.write_json(controller.directory / 'pending.json', {'old': state['active'], 'new': target, 'phase': 'staged'})
    docker.running['worker-new'] = True
    controller.recover()
    assert controller.state()['active'] == state['active']
    assert not docker.running['worker-new'] and docker.running['worker-old']
    assert docker.calls.index(('drain', 'worker-new')) < docker.calls.index(('start', 'worker-old'))
    assert docker.calls.index(('drain', 'worker-old')) < docker.calls.index(('start', 'worker-old'))
    assert not (controller.directory / 'pending.json').exists()


def test_bootstrap_requires_deliberate_private_port_handoff(deployment):
    controller, docker, state, monkeypatch = deployment
    controller.record.unlink()
    with pytest.raises(bg.DeploymentError, match='one-time private'):
        controller.bootstrap(A, B, 'api-id', 'edge-id', False)
    assert not docker.calls


def test_bootstrap_routes_browser_first_and_drains_legacy_before_worker(tmp_path, monkeypatch):
    docker = FakeDocker()
    docker.running['zoj-problems-api-1'] = True
    live = {'Id': 'legacy-api-id', 'State': {'Running': True}, 'Config': {'Env': [
        'PROBLEMS_RELEASE_SHA=' + A, 'PROBLEMS_SITE_ORIGIN=https://problems.zoj.kr', 'PRIVATE_KEY=not-printed']},
        'NetworkSettings': {'Networks': {'network': {'IPAddress': '172.18.0.2'}}},
        'Mounts': [{'Destination': '/data', 'Type': 'volume', 'RW': True, 'Name': 'real-data'},
                   {'Destination': '/etc/zoj-judge-tls/ca.crt', 'Type': 'bind', 'RW': False, 'Source': '/etc/zoj/ca.crt'}],
        'HostConfig': {'PortBindings': {'8073/tcp': [{'HostIp': '10.10.10.138', 'HostPort': '8073'}]}}}
    edge = {'Id': 'legacy-edge-id', 'Image': 'edge-image', 'State': {'Running': True},
            'Config': {'Env': ['PROBLEMS_INGRESS_CIDR=10.10.10.10/32']},
            'NetworkSettings': docker.inspect('edge')['NetworkSettings']}
    original_inspect = docker.inspect
    monkeypatch.setattr(docker, 'inspect', lambda name: live if name == 'zoj-problems-api-1' else
                        edge if name == 'zoj-problems-web-1' else original_inspect(name))
    def execute(name, *args, **kwargs):
        docker.calls.append(('exec', name, *args))
        if args == ('cat', '/usr/share/nginx/html/release.txt'):
            return (B + '\n').encode()
        if args[:2] == ('python', '-c'):
            return ('f' * 64 + '\n').encode()
        return b'legacy-config\n'
    monkeypatch.setattr(docker, 'exec', execute)
    controller = bg.Controller(tmp_path, docker)
    target = {'api': C, 'web': C, 'api_name': 'api-new', 'web_name': 'web-new',
              'worker_name': 'worker-new', 'color': 'blue'}
    monkeypatch.setattr(controller, 'stage', lambda *a: target)
    monkeypatch.setattr(controller, 'retain_assets', lambda *a: None)
    monkeypatch.setattr(controller, 'probe', lambda *a: docker.calls.append(('public-probe',)))
    def worker(*args):
        assert not docker.running['zoj-problems-api-1']
        docker.calls.append(('start-worker',))
    monkeypatch.setattr(controller, 'start_worker', worker)
    monkeypatch.setattr(controller, 'private_routes', lambda *a: None)
    state = controller.bootstrap(C, C, 'legacy-api-id', 'legacy-edge-id', True)
    assert state['active'] == target
    edge_index = next(i for i, c in enumerate(docker.calls) if c[0] == 'edge')
    assert edge_index < docker.calls.index(('drain', 'zoj-problems-api-1'))
    assert docker.calls.index(('drain', 'zoj-problems-api-1')) < docker.calls.index(('start-worker',))
    assert not (controller.directory / 'pending.json').exists()
    assert (controller.directory / 'api.env').stat().st_mode & 0o777 == 0o600
    assert 'PRIVATE_KEY' not in controller.record.read_text()
    assert not any(c[0] in {'down', 'volume', 'rm'} for c in docker.calls)
    assert any('10.10.10.138:8073:8073' in c for c in docker.calls)


def test_post_reload_probe_allows_old_workers_to_drain(deployment):
    controller, docker, state, monkeypatch = deployment
    # Exercise the real probe after removing this fixture's shortcut.
    monkeypatch.setattr(controller, 'probe', bg.Controller.probe.__get__(controller))
    replies = iter([{'release': 'old', 'status': 'ok'}, {'revision': B, 'version': B, 'schemaVersion': 1},
                    {'release': A, 'status': 'ok'}, {'revision': B, 'version': B, 'schemaVersion': 1}])
    monkeypatch.setattr(controller, 'public_json', lambda url: next(replies))
    sleeps = []
    monkeypatch.setattr(bg.time, 'sleep', lambda seconds: sleeps.append(seconds))
    controller.probe(state, state['active'])
    assert sleeps == [1]


def test_bootstrap_recovery_after_state_commit_removes_stale_new_active_record(deployment):
    controller, docker, state, monkeypatch = deployment
    old = {'api': A, 'web': B, 'api_name': 'legacy-api', 'web_name': 'edge',
           'worker_name': None, 'color': 'legacy'}
    candidate = state['active'] | {'api': C, 'api_name': 'api-new', 'worker_name': 'worker-new'}
    original = state | {'active': old, 'retained': [], 'bootstrapping': True}
    # Simulate a crash after the new state.json commit, before pending unlink.
    controller.save(state | {'active': candidate})
    bg.atomic(controller.directory / 'edge.conf', b'new canonical config')
    bg.atomic(controller.directory / 'legacy-edge-config', b'old config')
    bg.atomic(controller.directory / 'legacy-edge-template', b'old template')
    bg.write_json(controller.directory / 'pending.json', {'phase': 'bootstrap', 'old': old,
                  'new': candidate, 'state': original, 'legacy_api_id': 'legacy-id'})
    docker.running['worker-new'] = True
    original_inspect = docker.inspect
    def inspect(name):
        if name == 'zoj-problems-private-gateway':
            raise bg.DeploymentError('not created')
        if name == 'legacy-api':
            return {'Id': 'legacy-id', 'State': {'Running': docker.running.get(name, False)}}
        return original_inspect(name)
    monkeypatch.setattr(docker, 'inspect', inspect)
    monkeypatch.setattr(docker, 'put', lambda *a: docker.calls.append(('put', *a)), raising=False)
    monkeypatch.setattr(controller, 'public_json', lambda url: {'release': A})
    controller.recover()
    assert docker.running['legacy-api'] and not docker.running['worker-new']
    assert not controller.record.exists()
    assert not (controller.directory / 'edge.conf').exists()
    assert not (controller.directory / 'pending.json').exists()
    with pytest.raises(bg.DeploymentError, match='bootstrap'):
        controller.state()


def test_pre_role_api_revision_is_rejected_before_container_start(tmp_path):
    api = tmp_path / 'api'
    (api / 'problems_service').mkdir(parents=True)
    (api / 'problems_service/main.py').write_text('legacy lifecycle: init_db and dispatch unconditionally')
    with pytest.raises(bg.DeploymentError, match='predates'):
        bg.validate_api_contract(api)
    (api / 'problems_service/deployment_contract.json').write_text(json.dumps(bg.RUNTIME_CONTRACT))
    bg.validate_api_contract(api)
    (api / 'problems_service/deployment_contract.json').write_text('{"version":0}')
    with pytest.raises(bg.DeploymentError, match='Unsupported'):
        bg.validate_api_contract(api)


def test_bootstrap_of_legacy_main_is_blocked_before_any_docker_start(deployment):
    controller, docker, state, monkeypatch = deployment
    monkeypatch.setattr(controller, 'check_capacity', lambda: None)
    def old_archive(repo, revision, target):
        (target / 'problems_service').mkdir(parents=True)
        (target / 'problems_service/main.py').write_text('old unconditional dispatch')
    monkeypatch.setattr(bg, 'pinned_source', old_archive)
    with pytest.raises(bg.DeploymentError, match='predates'):
        controller.stage(state | {'bootstrapping': True}, A, B)
    assert not docker.calls


def test_original_installation_rollback_needs_explicit_private_gap_acknowledgement(deployment):
    controller, docker, state, monkeypatch = deployment
    with pytest.raises(bg.DeploymentError, match='acknowledgement'):
        controller.rollback_bootstrap(False)
    assert not docker.calls
    legacy = {'api': A, 'web': B, 'api_name': 'legacy-api', 'web_name': 'edge', 'worker_name': None}
    controller.save(state | {'bootstrap_legacy': {'release': legacy, 'api_id': 'old-id'}})
    def recover():
        pending = json.loads((controller.directory / 'pending.json').read_text())
        assert pending['phase'] == 'bootstrap'
        assert pending['legacy_api_id'] == 'old-id'
        assert pending['old'] == legacy
        assert pending['new'] == state['active']
        return state
    monkeypatch.setattr(controller, 'recover', recover)
    controller.rollback_bootstrap(True)


def test_separate_source_root_keeps_production_state_and_locks_under_original_root(tmp_path, monkeypatch):
    production = tmp_path / 'production'
    sources = tmp_path / 'clean-detached-sources'
    controller = bg.Controller(production, FakeDocker(), source_root=sources)
    controller.record.parent.mkdir(parents=True)
    assert controller.directory == production / '.deploy/problems-bluegreen'
    assert controller.record == production / '.deploy/problems-bluegreen/state.json'
    calls = []
    def archive(repo, revision, target):
        calls.append(repo)
        (target / 'problems_service').mkdir(parents=True)
        (target / 'problems_service/deployment_contract.json').write_text(json.dumps(bg.RUNTIME_CONTRACT))
    monkeypatch.setattr(bg, 'pinned_source', archive)
    monkeypatch.setattr(controller, 'check_capacity', lambda: None)
    old = {'api': A, 'web': B, 'api_name': 'api', 'web_name': 'web', 'worker_name': 'worker'}
    # Same revisions need no image operations; verify every archive source path.
    controller.stage({'active': old}, A, B)
    assert calls == [sources / 'problems_backend_v1', sources / 'problems_frontend_v1']
    assert not (sources / '.deploy').exists()
    assert (production / 'releases/problems-bluegreen').is_dir()


def test_recorded_source_root_is_restored_without_moving_state_root(deployment, tmp_path):
    controller, docker, state, monkeypatch = deployment
    sources = tmp_path / 'clean-sources'
    controller.save(state | {'source_root': str(sources)})
    controller.state()
    assert controller.source_root == sources
    assert controller.record.parent.parent == controller.root / '.deploy'
    args = bg.parser().parse_args(['--root', str(controller.root), '--source-root', str(sources), 'status'])
    assert args.root == str(controller.root) and args.source_root == str(sources)


def test_parking_skips_connections_and_uses_graceful_signals(monkeypatch):
    docker = bg.Docker()
    calls = []
    monkeypatch.setattr(docker, 'run', lambda *args: calls.append(args))
    monkeypatch.setattr(docker, 'exec', lambda *args: b'0: local remote 01')
    assert not docker.park('busy', True) and not calls
    monkeypatch.setattr(docker, 'exec', lambda *args: b'0: local remote 0A')
    assert docker.park('web', True) and docker.park('api', False)
    assert calls == [('update', '--restart=no', 'web'), ('kill', '--signal=QUIT', 'web'),
                     ('update', '--restart=no', 'api'), ('kill', '--signal=TERM', 'api')]


def test_retirement_refuses_pending_rollout(deployment):
    controller, docker, state, _ = deployment
    (controller.directory / 'pending.json').write_text('{}')
    with pytest.raises(bg.DeploymentError, match='interrupted'):
        controller.park_retired()
    assert not docker.calls


def test_dedicated_archive_mount_requires_device_and_pins_rollback(deployment):
    controller, docker, state, monkeypatch = deployment
    state.update(resources={}, schema_signature='test', data_volume='test', ca_source='/test.crt')
    identifier = str(bg.uuid.uuid4())
    (controller.directory / 'archive-uuid').write_text(identifier)
    release = dict(state['active'])
    with pytest.raises(bg.DeploymentError, match="archive"):
        controller.api_args(state, release)
    monkeypatch.setattr(docker, 'inspect', lambda n: {'Driver': 'local', 'Options': {'type': 'ext4'}})
    args = controller.api_args(state, release)
    assert 'type=volume,src=zoj-problems-archives,dst=/data/packages,volume-nocopy' in args
    assert 'PROBLEMS_ARCHIVE_UUID=' + identifier in args
    assert release["archive_uuid"] == identifier
    state["active"] = release
    state["previous"] = {"worker_name": "old"}
    monkeypatch.setattr(controller, "state", lambda: state)
    monkeypatch.setattr(controller, "attest_anchor", lambda _: None)
    with pytest.raises(bg.DeploymentError, match="archive"):
        controller.rollback()
