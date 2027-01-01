#!/usr/bin/env python3
"""Pinned Problems releases; no operation runs without an explicit action.

The existing web container remains the public :80 anchor. Blue/green HTTP
processes never migrate or dispatch. A single, separately drained worker owns
background work. Retired HTTP processes can stop without deleting rollback data.
"""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from urllib.request import urlopen

SHA = re.compile(r"[0-9a-f]{40}\Z")
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*\Z")
HERE = Path(__file__).resolve().parent
RUNTIME_CONTRACT = {"version": 1, "http_only_role": "api", "worker_module": "problems_service.worker",
                    "worker_lock": "/data/.dispatch.lock", "standby_schema_check": "readonly-v1"}


def validate_api_contract(directory):
    marker = directory / "problems_service/deployment_contract.json"
    require(marker.is_file(), "API revision predates the safe HTTP-only/worker deployment contract")
    require(json.loads(marker.read_text()) == RUNTIME_CONTRACT, "Unsupported API deployment contract")


class DeploymentError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise DeploymentError(message)


def fixed_edge_ip(container, network):
    # Web slots only trust this /32. A dynamic lease can move on daemon restart.
    endpoint = container["NetworkSettings"]["Networks"].get(network) or {}
    current = endpoint.get("IPAddress")
    configured = (endpoint.get("IPAMConfig") or {}).get("IPv4Address")
    require(current and current == configured, "The public anchor needs a fixed Docker IPv4 address")
    return str(ipaddress.IPv4Address(current))


def command(args, *, data=None, timeout=180):
    result = subprocess.run([str(a) for a in args], input=data, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, timeout=timeout)
    # Docker config/env errors may include credentials. Never echo raw output.
    require(result.returncode == 0, "Deployment command failed: " + str(args[0]) + " " + str(args[1]))
    return result.stdout


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        os.fchmod(file.fileno(), 0o600)
        file.write(data)
        file.flush()
        os.fsync(file.fileno())
        staged = file.name
    os.replace(staged, path)
    descriptor = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def write_json(path, data):
    atomic(path, (json.dumps(data, sort_keys=True, indent=2) + "\n").encode())


def frontend_lsp_enabled(release):
    enabled = release.get("frontend_lsp_enabled", False)
    require(isinstance(enabled, bool), "Invalid frontend language service release setting")
    return enabled


def frontend_version(release):
    return release["web"] + ("-lsp" if frontend_lsp_enabled(release) else "")


def render_edge(api, web, previous, ingress):
    for target in (api, web, previous):
        require(re.fullmatch(r"[a-zA-Z0-9_.-]+:(?:80|8073)", target), "Invalid upstream")
    ipaddress.ip_network(ingress, strict=True)
    search_dry_run = os.environ.get("PROBLEMS_SEARCH_DRY_RUN", "on")
    require(search_dry_run in {"on", "off"}, "Invalid search dry run mode")
    text = (HERE / "bluegreen/edge.conf.template").read_text()
    for key, value in {"PROBLEMS_API_UPSTREAM": api, "PROBLEMS_WEB_UPSTREAM": web,
                       "PROBLEMS_PREVIOUS_WEB_UPSTREAM": previous,
                       "PROBLEMS_SEARCH_DRY_RUN": search_dry_run,
                       "PROBLEMS_INGRESS_CIDR": ingress}.items():
        text = text.replace("${" + key + "}", value)
    require("${PROBLEMS_" not in text, "Unresolved gateway setting")
    return text.encode()


def render_private(api):
    require(NAME.fullmatch(api), "Invalid API container")
    return ('''server {
    listen 8073;
    client_max_body_size 2g;
    location / {
        proxy_pass http://''' + api + ''':8073;
        proxy_http_version 1.1;
        proxy_set_header Host $http_host;
        proxy_set_header Origin $http_origin;
        proxy_set_header Authorization $http_authorization;
        proxy_set_header Cookie $http_cookie;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Connection "";
        proxy_request_buffering off;
        proxy_connect_timeout 3s;
        proxy_read_timeout 300s;
        proxy_send_timeout 300s;
    }
}
''').encode()


def pinned_source(repository, revision, target):
    require(SHA.fullmatch(revision), "A full lowercase commit SHA is required")
    command(["git", "-C", repository, "cat-file", "-e", revision + "^{commit}"])
    require(not command(["git", "-C", repository, "status", "--porcelain"]).strip(), "Dirty source checkout")
    refs = command(["git", "-C", repository, "for-each-ref", "--contains", revision,
                    "--format=%(refname)", "refs/remotes/origin/main", "refs/heads/main"])
    require(refs.strip(), "Revision must belong to a verified main ref")
    archive = command(["git", "-C", repository, "archive", revision])
    with tempfile.TemporaryFile() as file:
        file.write(archive)
        file.seek(0)
        with tarfile.open(fileobj=file) as tar:
            tar.extractall(target, filter="data")


class Docker:
    def run(self, *args, data=None, timeout=180):
        return command(["docker", *args], data=data, timeout=timeout)

    def inspect(self, name):
        return json.loads(self.run("inspect", name))[0]

    def exec(self, name, *args, data=None):
        return self.run("exec", "-i", name, *args, data=data)

    def healthy_api(self, name, revision, http_only=True):
        script = ("import json,sys,urllib.request;d=json.load(urllib.request.urlopen("
                  "'http://127.0.0.1:8073/api/health',timeout=3));"
                  "assert d['status']=='ok' and d['release']==sys.argv[1];"
                  "assert sys.argv[2]!='api' or d.get('process_role')=='api'")
        self.exec(name, "python", "-c", script, revision, "api" if http_only else "legacy")

    def wait(self, name, check, seconds=90):
        deadline = time.monotonic() + seconds
        while True:
            require(self.inspect(name)["State"]["Running"], "Staged container exited")
            try:
                check()
                return
            except DeploymentError:
                require(time.monotonic() < deadline, "Staged container did not become healthy")
                time.sleep(1)

    def drain(self, name, seconds=300):
        # No SIGKILL fallback: outstanding validation/dispatch threads must finish.
        self.run("update", "--restart=no", name)
        if not self.inspect(name)["State"]["Running"]:
            return
        self.run("kill", "--signal=SIGTERM", name)
        deadline = time.monotonic() + seconds
        while self.inspect(name)["State"]["Running"]:
            require(time.monotonic() < deadline,
                    "Graceful drain still running; retained process must be inspected before retry")
            time.sleep(1)

    def park(self, container_id, web):
        # Skip any remaining connections, including old Nginx workers that
        # are still draining. The next deployment can revisit this slot.
        sockets = self.exec(container_id, "cat", "/proc/net/tcp", "/proc/net/tcp6")
        if any(line.split()[3] == b"01" for line in sockets.splitlines() if len(line.split()) >= 4):
            return False
        self.run("update", "--restart=no", container_id)
        self.run("kill", "--signal=" + ("QUIT" if web else "TERM"), container_id)
        return True

    def put(self, name, path, data):
        # Write to the anchor's existing writable layer; do not recreate it.
        self.exec(name, "sh", "-c", 'cat > "$1"', "sh", path, data=data)

    def edge(self, name, config):
        self.put(name, "/etc/nginx/conf.d/default.conf.next", config)
        check = b"events {}\nhttp { include /etc/nginx/mime.types; include /etc/nginx/conf.d/default.conf.next; }\n"
        self.put(name, "/tmp/problems-nginx-check.conf", check)
        self.exec(name, "nginx", "-t", "-c", "/tmp/problems-nginx-check.conf")
        # Persist both forms: nginx image envsubst must not undo a route on restart.
        self.put(name, "/etc/nginx/templates/default.conf.template", config)
        self.put(name, "/etc/nginx/conf.d/default.conf", config)
        self.exec(name, "nginx", "-t")
        self.exec(name, "nginx", "-s", "reload")


class Controller:
    def __init__(self, root, docker=None, source_root=None, frontend_lsp=None):
        self.root = Path(root).resolve()
        self.source_root = Path(source_root).resolve() if source_root is not None else self.root
        self.explicit_source_root = source_root is not None
        require(frontend_lsp is None or isinstance(frontend_lsp, bool), "Invalid frontend language service setting")
        self.frontend_lsp = frontend_lsp
        self.directory = self.root / ".deploy/problems-bluegreen"
        self.record = self.directory / "state.json"
        self.docker = docker or Docker()

    def state(self):
        require(self.record.is_file(), "Run bootstrap before using blue/green deployment")
        state = json.loads(self.record.read_text())
        require(state["schema"] == "problems-bluegreen/v1", "Unsupported state")
        require(not (self.directory / "pending.json").exists(),
                "An interrupted deployment needs explicit recovery before another change")
        if not self.explicit_source_root and state.get("source_root"):
            self.source_root = Path(state["source_root"]).resolve()
        return state

    def attest_anchor(self, state):
        actual = self.docker.inspect(state["edge"]["name"])
        require(actual["Id"] == state["edge"]["id"] and actual["Image"] == state["edge"]["image"],
                "The public anchor was replaced; restore its durable gateway configuration first")
        require(actual["State"]["Running"], "The public anchor is not running")
        require(not actual.get("HostConfig", {}).get("ReadonlyRootfs", False), "Public anchor is read-only")
        require(fixed_edge_ip(actual, state["network"]) == state["edge"]["ip"], "The public anchor IP changed")
        return actual

    def save(self, state):
        write_json(self.record, state)

    def routes(self, state, release, previous):
        return render_edge(release["api_name"] + ":8073", release["web_name"] + ":80",
                           previous["web_name"] + ":80", state["ingress"])

    def private_routes(self, state, release):
        config = render_private(release["api_name"])
        atomic(self.directory / "private/default.conf", config)
        if state.get("private_gateway"):
            name = state["private_gateway"]
            actual = self.docker.inspect(name)
            require(actual["Id"] == state["private_gateway_id"], "Private gateway identity changed")
            self.docker.exec(name, "nginx", "-t")
            self.docker.exec(name, "nginx", "-s", "reload")

    def retain_assets(self, state, release):
        target = self.directory / "assets" / frontend_version(release)
        if not target.exists():
            target.mkdir(parents=True, mode=0o700)
            self.docker.run("cp", release["web_name"] + ":/usr/share/nginx/html/assets/.", str(target))
        require(all(p.is_file() or p.is_dir() for p in target.rglob("*"))
                and not any(p.is_symlink() for p in target.rglob("*")), "Unsafe static asset archive")
        # The anchor is the final 404 fallback and holds all retained hashed assets.
        self.docker.run("cp", str(target) + "/.", state["edge"]["name"] + ":/usr/share/nginx/html/assets/")

    def check_capacity(self):
        memory = {line.split(":", 1)[0]: int(line.split()[1]) * 1024
                  for line in Path("/proc/meminfo").read_text().splitlines()}
        require(memory.get("MemAvailable", 0) >= 2 * 1024**3,
                "Blue/green staging needs at least 2 GiB of available memory")
        require(shutil.disk_usage(self.root).free >= 4 * 1024**3,
                "Blue/green staging needs at least 4 GiB of available disk space")

    def stage(self, state, api, web):
        require(SHA.fullmatch(api) and SHA.fullmatch(web), "Full commit SHAs are required")
        self.check_capacity()
        old = state["active"]
        enabled = self.frontend_lsp if self.frontend_lsp is not None else frontend_lsp_enabled(old)
        nonce = uuid.uuid4().hex[:12]
        directory = self.root / "releases/problems-bluegreen" / (api[:12] + "-" + web[:12] + "-" + nonce)
        directory.mkdir(parents=True)
        pinned_source(self.source_root / "problems_backend_v1", api, directory / "api")
        pinned_source(self.source_root / "problems_frontend_v1", web, directory / "web")
        validate_api_contract(directory / "api")
        # Same-schema releases only. Migrations require a separate reviewed operation.
        if api != old["api"]:
            old_schema = command(["git", "-C", self.source_root / "problems_backend_v1", "show", old["api"] + ":problems_service/db.py"])
            require((directory / "api/problems_service/db.py").read_bytes() == old_schema,
                    "Database code changed; an explicit compatible migration review is required")
        release = {"api": api, "web": web, "frontend_lsp_enabled": enabled, "directory": str(directory),
                   "color": "green" if old.get("color") == "blue" else "blue",
                   "api_name": old["api_name"], "web_name": old["web_name"],
                   "worker_name": old.get("worker_name"), "api_image": old.get("api_image"), "web_image": old.get("web_image")}
        if old.get("archive_uuid"):
            release["archive_uuid"] = old["archive_uuid"]
            require((directory / "api/problems_service/archive_storage.py").is_file(),
                    "API revision predates dedicated archive storage")
        if api != old["api"] or state.get("bootstrapping"):
            release["api_name"] = "zoj-problems-api-" + nonce
            release["worker_name"] = "zoj-problems-worker-" + nonce
            image = "zoj-problems-api:" + api
            self.docker.run("build", "--pull", "-t", image, str(directory / "api"), timeout=900)
            built = self.docker.inspect(image)
            require(built["Config"].get("Labels", {}).get("kr.zoj.problems.runtime-contract") == "bluegreen-v1",
                    "Built API image lacks the safe runtime contract")
            release["api_image"] = built["Id"]
            self.start_api(state, release, release["api_image"])
            self.docker.wait(release["api_name"], lambda: self.docker.healthy_api(release["api_name"], api))
        if web != old["web"] or enabled != frontend_lsp_enabled(old) or state.get("bootstrapping"):
            release["web_name"] = "zoj-problems-web-" + nonce
            image = "zoj-problems-web:" + frontend_version(release)
            self.docker.run("build", "--pull", "--build-arg", "PROBLEMS_FRONTEND_REVISION=" + web,
                            "--build-arg", "VITE_LSP_ENABLED=" + str(enabled).lower(),
                            "-t", image, str(directory / "web"), timeout=900)
            release["web_image"] = self.docker.inspect(image)["Id"]
            self.docker.run("run", "-d", "--name", release["web_name"], "--restart=unless-stopped",
                            "--network", state["network"], "--label", "zoj.problems.release=" + nonce,
                            "--env", "PROBLEMS_API_UPSTREAM=" + release["api_name"] + ":8073",
                            "--env", "PROBLEMS_INGRESS_CIDR=" + state["edge"]["ip"] + "/32", release["web_image"])
            def web_health():
                actual = self.docker.exec(release["web_name"], "cat", "/usr/share/nginx/html/release.txt").decode().strip()
                require(actual == web, "Staged web revision mismatch")
                manifest = json.loads(self.docker.exec(release["web_name"], "cat", "/usr/share/nginx/html/version.json"))
                require(manifest.get("schemaVersion") == 1 and manifest.get("revision") == web
                        and manifest.get("version") == frontend_version(release), "Staged frontend update manifest mismatch")
                self.docker.exec(release["web_name"], "nginx", "-t")
            self.docker.wait(release["web_name"], web_health)
            self.retain_assets(state, release)
        return release

    def api_args(self, state, release):
        args = ["--init", "--network", state["network"], "--env-file", str(self.directory / "api.env"),
                "--env", "FORWARDED_ALLOW_IPS=" + state["edge"]["ip"],
                "--env", "PROBLEMS_RELEASE_SHA=" + release["api"],
                "--env", "PROBLEMS_PROCESS_ROLE=api", "--env", "PROBLEMS_SCHEMA_SIGNATURE=" + state["schema_signature"],
                "--mount", "type=volume,src=" + state["data_volume"] + ",dst=/data",
                "--mount", "type=bind,src=" + state["ca_source"] + ",dst=/etc/zoj-judge-tls/ca.crt,readonly"]
        marker = self.directory / "archive-uuid"
        expected = state["active"].get("archive_uuid")
        if marker.exists() or expected:
            archive_uuid = marker.read_text().strip()
            require(str(uuid.UUID(archive_uuid)) == archive_uuid and expected in (None, archive_uuid),
                    "Unexpected archive filesystem")
            volume = self.docker.inspect("zoj-problems-archives")
            require(volume.get("Driver") == "local" and (volume.get("Options") or {}).get("type") == "ext4",
                    "Missing archive device volume")
            release["archive_uuid"] = archive_uuid
            args += ["--mount", "type=volume,src=zoj-problems-archives,dst=/data/packages,volume-nocopy",
                     "--env", "PROBLEMS_ARCHIVE_UUID=" + archive_uuid]
        for key, flag in (("Memory", "--memory"), ("MemorySwap", "--memory-swap"),
                          ("MemoryReservation", "--memory-reservation"), ("CpuPeriod", "--cpu-period"),
                          ("CpuQuota", "--cpu-quota"), ("CpuShares", "--cpu-shares"), ("ShmSize", "--shm-size"),
                          ("NanoCpus", "--cpus"), ("CpusetCpus", "--cpuset-cpus"), ("PidsLimit", "--pids-limit")):
            value = state["resources"].get(key)
            if value:
                args += [flag, str(value / 1_000_000_000 if key == "NanoCpus" else value)]
        for limit in state["resources"].get("Ulimits") or []:
            args += ["--ulimit", f"{limit['Name']}={limit['Soft']}:{limit['Hard']}"]
        return args

    def start_api(self, state, release, image):
        self.docker.run("run", "-d", "--name", release["api_name"], "--restart=unless-stopped",
                        *self.api_args(state, release), image)

    def start_worker(self, state, release):
        self.docker.run("run", "-d", "--name", release["worker_name"], "--restart=unless-stopped",
                        *self.api_args(state, release), release["api_image"],
                        "python", "-m", "problems_service.worker")
        self.docker.wait(release["worker_name"], lambda: self.docker.exec(
            release["worker_name"], "python", "-m", "problems_service.worker", "health"))

    def public_json(self, url):
        with urlopen(url, timeout=10) as response:
            return json.load(response)

    def probe_web(self, state, release):
        # Run from the trusted source so a broken allowlist fails before cutover.
        edge = state["edge"]["name"]
        self.docker.exec(edge, "sh", "-c", 'test "$(wget -qO- "$1")" = "$2"', "sh",
                         "http://" + release["web_name"] + "/release.txt", release["web"])

    def probe_once(self, state, release):
        self.probe_web(state, release)
        self.docker.healthy_api(release["api_name"], release["api"])
        health = self.public_json(state["origin"] + "/problems-api/health?release=" + release["api"])
        manifest = self.public_json(state["origin"] + "/version.json?release=" + frontend_version(release))
        require(health.get("release") == release["api"] and health.get("status") == "ok",
                "Public gateway API release mismatch")
        require(manifest.get("schemaVersion") == 1 and manifest.get("revision") == release["web"]
                and manifest.get("version") == frontend_version(release),
                "Public gateway frontend release mismatch")

    def probe(self, state, release):
        # nginx -s reload is asynchronous; allow old workers/connections to drain
        # before treating an old release response as a failed cutover.
        deadline = time.monotonic() + 30
        while True:
            try:
                self.probe_once(state, release)
                return
            except (DeploymentError, OSError, ValueError):
                require(time.monotonic() < deadline, "Public gateway did not converge to the selected releases")
                time.sleep(1)

    def deploy(self, api, web):
        state = self.state()
        self.attest_anchor(state)
        old = state["active"]
        enabled = self.frontend_lsp if self.frontend_lsp is not None else frontend_lsp_enabled(old)
        require((api, web, enabled) != (old["api"], old["web"], frontend_lsp_enabled(old)), "Those revisions are already active")
        release = self.stage(state, api, web)
        self.probe_web(state, release)
        write_json(self.directory / "pending.json", {"old": old, "new": release, "phase": "staged", "previous": state.get("previous")})
        worker_changed = release["worker_name"] != old.get("worker_name")
        try:
            if worker_changed:
                self.docker.drain(old["worker_name"])
                self.start_worker(state, release)
            if release["api"] != old["api"]:
                self.private_routes(state, release)
            self.docker.edge(state["edge"]["name"], self.routes(state, release, old))
            self.probe(state, release)
        except Exception:
            # Routing rollback always comes first. Never interrupt the retained HTTP slots.
            if release["api"] != old["api"]:
                self.private_routes(state, old)
            self.docker.edge(state["edge"]["name"], self.routes(state, old, state.get("previous", old)))
            if worker_changed:
                self.restore_worker(state, old, release)
            (self.directory / "pending.json").unlink()
            raise
        state["previous"], state["active"] = old, release
        state["retained"].append(release)
        self.save(state)
        atomic(self.directory / "edge.conf", self.routes(state, release, old))
        (self.directory / "pending.json").unlink()
        return state

    def park_retired(self):
        state = self.state()  # Refuses an incomplete handoff or rollback.
        self.attest_anchor(state)
        current, previous = state["active"], state.get("previous")
        require(previous and previous.get("worker_name"), "Rollback slot unavailable")
        self.probe_once(state, current)
        self.probe_web(state, previous)
        self.docker.healthy_api(previous["api_name"], previous["api"])
        edge = state["edge"]["name"]
        expected = self.routes(state, current, previous)
        for file in ("/etc/nginx/conf.d/default.conf", "/etc/nginx/templates/default.conf.template"):
            require(self.docker.exec(edge, "cat", file) == expected, "Unexpected live edge routes")
        private = state["private_gateway"]
        require(self.docker.inspect(private)["Id"] == state["private_gateway_id"], "Private gateway replaced")
        require(self.docker.exec(private, "cat", "/etc/nginx/conf.d/default.conf") ==
                render_private(current["api_name"]), "Unexpected live gateway routes")
        keep = {edge, private}
        for release in (current, previous):
            keep.update(release[key] for key in ("web_name", "api_name", "worker_name"))
            # Frontend-only and API-only releases can reuse older instances.
            env = self.docker.inspect(release["web_name"])["Config"]["Env"]
            keep.update(e.split("=", 1)[1].split(":")[0] for e in env if e.startswith("PROBLEMS_API_UPSTREAM="))
        candidates = {}
        for release in state["retained"]:
            for kind in ("web", "api"):
                name = release[kind + "_name"]
                if name in keep or name in candidates:
                    continue
                require(re.fullmatch("zoj-problems-" + kind + "-[a-f0-9]{12}", name), "Invalid slot name")
                actual = self.docker.inspect(name)
                if not actual["State"]["Running"]:
                    continue
                require(actual["Name"] == "/" + name and actual["Image"] == release[kind + "_image"]
                        and not actual["HostConfig"].get("PortBindings"), "Unexpected HTTP slot")
                if kind == "web":
                    assets = self.directory / "assets" / frontend_version(release)
                    require(assets.is_dir() and any(assets.iterdir()), "Missing historical static assets")
                    require(actual["Config"]["Labels"].get("zoj.problems.release") == name.rsplit("-", 1)[1],
                            "Unknown frontend owner")
                else:
                    env = dict(e.split("=", 1) for e in actual["Config"]["Env"])
                    require(env.get("PROBLEMS_PROCESS_ROLE") == "api"
                            and env.get("PROBLEMS_RELEASE_SHA") == release["api"], "Slot is not an HTTP replica")
                candidates[name] = (actual["Id"], kind == "web")
        count = sum(self.docker.park(cid, web) for cid, web in candidates.values())
        self.probe(state, current)
        return count

    def restore_worker(self, state, old, release):
        # If a candidate exists, drain it too. A timeout leaves the journal intact.
        try:
            self.docker.inspect(release["worker_name"])
        except DeploymentError:
            pass
        else:
            self.docker.drain(release["worker_name"])
        require(not self.docker.inspect(old["worker_name"])["State"]["Running"],
                "Old worker has not finished draining; no second worker was started")
        self.docker.run("update", "--restart=unless-stopped", old["worker_name"])
        self.docker.run("start", old["worker_name"])
        self.docker.wait(old["worker_name"], lambda: self.docker.exec(
            old["worker_name"], "python", "-m", "problems_service.worker", "health"))

    def rollback(self):
        state = self.state()
        self.attest_anchor(state)
        target = state.get("previous")
        require(target and target.get("worker_name"), "No qualified previous release is retained")
        old = state["active"]
        require(target.get("archive_uuid") == old.get("archive_uuid"),
                "Cannot roll back to a different archive filesystem")
        self.docker.healthy_api(target["api_name"], target["api"])
        self.probe_web(state, target)
        write_json(self.directory / "pending.json", {"old": old, "new": target, "phase": "rollback", "previous": state.get("previous")})
        if target["worker_name"] != old["worker_name"]:
            self.docker.drain(old["worker_name"])
            self.docker.run("update", "--restart=unless-stopped", target["worker_name"])
            self.docker.run("start", target["worker_name"])
            self.docker.wait(target["worker_name"], lambda: self.docker.exec(
                target["worker_name"], "python", "-m", "problems_service.worker", "health"))
        if target["api"] != old["api"]:
            self.private_routes(state, target)
        self.docker.edge(state["edge"]["name"], self.routes(state, target, old))
        self.probe(state, target)
        state["active"], state["previous"] = target, old
        self.save(state)
        atomic(self.directory / "edge.conf", self.routes(state, target, old))
        (self.directory / "pending.json").unlink()
        return state

    def recover(self):
        """Restore the pre-transition state recorded before the first live change."""
        journal_path = self.directory / "pending.json"
        require(journal_path.is_file(), "No interrupted transition is recorded")
        journal = json.loads(journal_path.read_text())
        bootstrap = journal["phase"] == "bootstrap"
        state = journal["state"] if bootstrap else json.loads(self.record.read_text())
        self.attest_anchor(state)
        old, new = journal["old"], journal["new"]
        candidate_worker = new.get("worker_name")
        if candidate_worker and candidate_worker != old.get("worker_name"):
            try:
                self.docker.inspect(candidate_worker)
            except DeploymentError:
                pass
            else:
                self.docker.drain(candidate_worker)
        if bootstrap:
            # Free only the owned, stateless private proxy. Never remove data or
            # the API/web/worker release containers used as rollback evidence.
            gateway = "zoj-problems-private-gateway"
            try:
                gateway_info = self.docker.inspect(gateway)
            except DeploymentError:
                pass
            else:
                require(gateway_info["Image"] == state["edge"]["image"] and
                        gateway_info["Config"].get("Labels", {}).get("kr.zoj.problems.gateway-owner") == state["private_gateway_owner"],
                        "Unexpected private gateway identity")
                self.docker.drain(gateway)
                self.docker.run("rm", gateway)
            actual = self.docker.inspect(old["api_name"])
            require(actual["Id"] == journal["legacy_api_id"], "Legacy API identity changed")
            self.docker.drain(old["api_name"])
            self.docker.run("update", "--restart=unless-stopped", old["api_name"])
            self.docker.run("start", old["api_name"])
            self.docker.wait(old["api_name"], lambda: self.docker.healthy_api(old["api_name"], old["api"], http_only=False))
            self.docker.edge(state["edge"]["name"], (self.directory / "legacy-edge-config").read_bytes())
            self.docker.put(state["edge"]["name"], "/etc/nginx/templates/default.conf.template",
                            (self.directory / "legacy-edge-template").read_bytes())
            health = self.public_json(state["origin"] + "/problems-api/health")
            require(health.get("release") == old["api"], "Restored legacy API release mismatch")
            # save(state) may have committed immediately before an interrupted
            # bootstrap. Legacy is active again, so no blue/green state may remain.
            self.record.unlink(missing_ok=True)
            (self.directory / "edge.conf").unlink(missing_ok=True)
            journal_path.unlink()
            return state
        if new.get("worker_name") != old.get("worker_name"):
            # An interrupted SIGTERM may still be draining. Await it, then start
            # the retained old container only after both owners have exited.
            self.docker.drain(old["worker_name"])
            self.docker.run("update", "--restart=unless-stopped", old["worker_name"])
            self.docker.run("start", old["worker_name"])
            self.docker.wait(old["worker_name"], lambda: self.docker.exec(
                old["worker_name"], "python", "-m", "problems_service.worker", "health"))
        self.private_routes(state, old)
        previous = journal.get("previous") or old
        self.docker.edge(state["edge"]["name"], self.routes(state, old, previous))
        self.probe(state, old)
        # A crash may have happened immediately after the state file commit.
        state["active"] = old
        if journal.get("previous"):
            state["previous"] = journal["previous"]
        else:
            state.pop("previous", None)
        self.save(state)
        atomic(self.directory / "edge.conf", self.routes(state, old, previous))
        journal_path.unlink()
        return state

    def rollback_bootstrap(self, accept_gap):
        state = self.state()
        self.attest_anchor(state)
        require(accept_gap, "Legacy rollback requires acknowledgement of the private :8073 handoff")
        legacy = state.get("bootstrap_legacy")
        require(legacy, "No original legacy installation was retained")
        write_json(self.directory / "pending.json", {"phase": "bootstrap", "old": legacy["release"],
                   "new": state["active"], "state": state, "legacy_api_id": legacy["api_id"]})
        return self.recover()

    def bootstrap(self, api, web, expected_api, expected_edge, accept_gap):
        require(not self.record.exists(), "Blue/green is already initialized")
        require(not (self.directory / "pending.json").exists(), "An interrupted bootstrap needs recovery")
        require(accept_gap, "Bootstrap requires acknowledgement of the one-time private :8073 handoff")
        live = self.docker.inspect("zoj-problems-api-1")
        edge = self.docker.inspect("zoj-problems-web-1")
        require(live["Id"] == expected_api and edge["Id"] == expected_edge, "Legacy container identity changed")
        require(live["State"]["Running"] and edge["State"]["Running"], "Legacy services are not running")
        require(not self.docker.run("ps", "-aq", "--filter", "name=^/zoj-problems-private-gateway$").strip(),
                "The private gateway name is already occupied")
        env = dict(item.split("=", 1) for item in live["Config"]["Env"])
        require(SHA.fullmatch(env.get("PROBLEMS_RELEASE_SHA", "")), "Legacy API release is not pinned")
        legacy_web = self.docker.exec(edge["Id"], "cat", "/usr/share/nginx/html/release.txt").decode().strip()
        require(SHA.fullmatch(legacy_web), "Legacy frontend release is not pinned")
        network_names = set(live["NetworkSettings"]["Networks"]) & set(edge["NetworkSettings"]["Networks"])
        require(len(network_names) == 1, "A unique shared Problems network is required")
        network = network_names.pop()
        edge_ip = fixed_edge_ip(edge, network)
        web_env = dict(item.split("=", 1) for item in edge["Config"]["Env"])
        ingress = web_env.get("PROBLEMS_INGRESS_CIDR", "")
        ipaddress.ip_network(ingress, strict=True)
        mounts = live["Mounts"]
        require(len(mounts) == 2, "Unexpected legacy API mounts")
        data = next((m for m in mounts if m["Destination"] == "/data"), {})
        ca = next((m for m in mounts if m["Destination"] == "/etc/zoj-judge-tls/ca.crt"), {})
        require(data.get("Type") == "volume" and data.get("RW") and ca.get("Type") == "bind"
                and not ca.get("RW"), "Unexpected Problems data/CA mount policy")
        bindings = live["HostConfig"]["PortBindings"]
        require(set(bindings) == {"8073/tcp"} and len(bindings["8073/tcp"]) == 1,
                "Unexpected legacy API port bindings")
        bind = bindings["8073/tcp"][0]
        require(bind["HostPort"] == "8073" and not ipaddress.ip_address(bind["HostIp"]).is_unspecified,
                "Private API must keep its exact existing non-wildcard binding")
        self.directory.mkdir(parents=True, exist_ok=True)
        require(all("\n" not in item and "\r" not in item for item in live["Config"]["Env"]),
                "Legacy environment contains values not supported by a Docker env file")
        atomic(self.directory / "api.env", ("\n".join(live["Config"]["Env"]) + "\n").encode())
        # No code from a future release is executed against the production DB here.
        schema_script = """import sqlite3,json,hashlib;from pathlib import Path
p=Path('/data/problems.sqlite3');c=sqlite3.connect(p.as_uri()+'?mode=ro',uri=True)
r=c.execute(\"SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name\").fetchall()
print(hashlib.sha256(json.dumps(r,separators=(',',':')).encode()).hexdigest())"""
        signature = self.docker.exec(live["Id"], "python", "-c", schema_script).decode().strip()
        require(re.fullmatch(r"[0-9a-f]{64}", signature), "Invalid schema receipt")
        old = {"api": env["PROBLEMS_RELEASE_SHA"], "web": legacy_web,
               "api_name": "zoj-problems-api-1", "web_name": "zoj-problems-web-1", "worker_name": None, "color": "legacy"}
        state = {"schema": "problems-bluegreen/v1", "network": network, "ingress": ingress,
                 "source_root": str(self.source_root),
                 "origin": env.get("PROBLEMS_SITE_ORIGIN", "https://problems.zoj.kr").rstrip("/"),
                 "edge": {"name": "zoj-problems-web-1", "id": edge["Id"], "image": edge["Image"], "ip": edge_ip},
                 "data_volume": data["Name"], "ca_source": ca["Source"], "resources": live["HostConfig"],
                 "schema_signature": signature, "active": old, "retained": [], "bootstrapping": True,
                 "private_gateway_owner": uuid.uuid4().hex}
        # Do not retain full HostConfig or any secret environment in the public state.
        state["resources"] = {k: live["HostConfig"].get(k) for k in
                              ("Memory", "MemorySwap", "MemoryReservation", "NanoCpus", "CpuPeriod", "CpuQuota", "CpuShares", "ShmSize", "CpusetCpus", "PidsLimit", "Ulimits")}
        for label, path in (("template", "/etc/nginx/templates/default.conf.template"),
                            ("config", "/etc/nginx/conf.d/default.conf")):
            atomic(self.directory / ("legacy-edge-" + label), self.docker.exec(edge["Id"], "cat", path))
        # Keep old hashed assets even after several subsequent color changes.
        self.retain_assets(state, old)
        release = self.stage(state, api, web)
        self.probe_web(state, release)
        write_json(self.directory / "pending.json", {"old": old, "new": release, "phase": "bootstrap",
                                                   "state": state, "legacy_api_id": live["Id"]})
        drain_started = False
        try:
            # Public browser traffic is already on the new API before the private-port handoff.
            self.docker.edge(state["edge"]["name"], self.routes(state, release, release))
            self.probe(state, release)
            drain_started = True
            self.docker.drain(old["api_name"])
            self.start_worker(state, release)
            self.private_routes(state, release)
            gateway = "zoj-problems-private-gateway"
            self.docker.run("run", "-d", "--name", gateway, "--restart=unless-stopped", "--network", network,
                            "--label", "kr.zoj.problems.gateway-owner=" + state["private_gateway_owner"],
                            "--publish", bind["HostIp"] + ":8073:8073", "--mount",
                            "type=bind,src=" + str(self.directory / "private") + ",dst=/etc/nginx/conf.d,readonly",
                            "--entrypoint", "nginx", edge["Image"], "-g", "daemon off;")
            state["private_gateway"] = gateway
            state["private_gateway_id"] = self.docker.inspect(gateway)["Id"]
            self.docker.exec(gateway, "nginx", "-t")
            self.probe(state, release)
        except Exception:
            # Before drain, the legacy service can be restored immediately. During
            # an uncertain drain keep the healthy staged HTTP route: restoring a
            # process which is about to exit would create a second outage.
            if not drain_started:
                self.docker.edge(state["edge"]["name"], (self.directory / "legacy-edge-config").read_bytes())
            raise
        del state["bootstrapping"]
        state["bootstrap_legacy"] = {"release": old, "api_id": live["Id"]}
        state["active"] = release
        state["retained"] = [release]
        self.save(state)
        atomic(self.directory / "edge.conf", self.routes(state, release, release))
        (self.directory / "pending.json").unlink()
        return state


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", default=os.environ.get("ZOJ_DEPLOY_ROOT", "/opt/zoj"))
    p.add_argument("--source-root", help="Clean source repositories; keeps state and locks under --root")
    p.add_argument("--frontend-lsp-enabled", choices=("true", "false"),
                   help="Build a frontend variant; defaults to the active release setting, initially false")
    sub = p.add_subparsers(dest="action", required=True)
    sub.add_parser("status")
    sub.add_parser("park-retired")
    for action in ("deploy", "bootstrap"):
        command_parser = sub.add_parser(action)
        command_parser.add_argument("api")
        command_parser.add_argument("web")
        if action == "bootstrap":
            command_parser.add_argument("--expected-api-id", required=True)
            command_parser.add_argument("--expected-edge-id", required=True)
            command_parser.add_argument("--accept-private-port-handoff", action="store_true")
    sub.add_parser("rollback")
    sub.add_parser("recover")
    legacy = sub.add_parser("rollback-bootstrap")
    legacy.add_argument("--accept-private-port-handoff", action="store_true")
    return p


def main():
    os.umask(0o077)
    args = parser().parse_args()
    controller = Controller(args.root, source_root=args.source_root,
                            frontend_lsp=None if args.frontend_lsp_enabled is None else args.frontend_lsp_enabled == "true")
    controller.directory.mkdir(parents=True, exist_ok=True)
    with (controller.directory / "controller.lock").open("a") as lock, (controller.root / ".deploy/problems.lock").open("a") as legacy_lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(legacy_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == "status":
            state = controller.state()
            controller.attest_anchor(state)
        elif args.action == "park-retired":
            print(json.dumps({"stopping": controller.park_retired()}))
            return
        elif args.action == "deploy":
            state = controller.deploy(args.api, args.web)
            try:
                controller.park_retired()
            except (DeploymentError, OSError, subprocess.TimeoutExpired, KeyError):
                print("Deferred retirement of prior HTTP slots", file=sys.stderr)
        elif args.action == "rollback":
            state = controller.rollback()
        elif args.action == "recover":
            state = controller.recover()
        elif args.action == "rollback-bootstrap":
            state = controller.rollback_bootstrap(args.accept_private_port_handoff)
        else:
            state = controller.bootstrap(args.api, args.web, args.expected_api_id,
                                         args.expected_edge_id, args.accept_private_port_handoff)
        # Safe revision/boolean summary, never environment or Docker inspection.
        print(json.dumps({"active": {k: state["active"][k] for k in ("api", "web", "color")},
                          "frontend_lsp_enabled": frontend_lsp_enabled(state["active"]),
                          "frontend_version": frontend_version(state["active"]),
                          "rollback_available": bool(state.get("previous")), "retained_releases": len(state["retained"])}))


if __name__ == "__main__":
    try:
        main()
    except (DeploymentError, subprocess.TimeoutExpired, BlockingIOError, ValueError) as error:
        print(str(error) if isinstance(error, DeploymentError) else "Problems deployment did not complete; inspect the protected journal", file=sys.stderr)
        raise SystemExit(1)
