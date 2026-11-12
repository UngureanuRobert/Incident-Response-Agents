"""Unit tests for lab-platform logic that does not need Docker."""

import pytest
from labplatform.controller import LabController
from labplatform.store import Store
from services.common.config import ConfigError
from services.gateway.app import TokenBucket, parse_rate_limits


def test_rate_limit_parsing():
    assert parse_rate_limits("bot-1=5, web-2=1.5") == {"bot-1": 5.0, "web-2": 1.5}
    assert parse_rate_limits("") == {}
    with pytest.raises(ConfigError):
        parse_rate_limits("nonsense")


def test_token_bucket_limits_bursts():
    bucket = TokenBucket(2)
    assert [bucket.allow() for _ in range(3)] == [True, True, False]


def test_store_revisions_operations_and_secrets(tmp_path):
    store = Store(tmp_path / "lab.db")
    store.add_revision("payment", "2.3.0", "img:2.3.0", {"A": "1"}, "initial", "bootstrap", hidden=True)
    rev = store.add_revision("payment", "2.3.1", "img:2.3.1", {"A": "1", "DB_POOL_SIZE": "2"}, "release", "ci")
    assert rev["revision"] == 2 and store.latest_revision("payment")["version"] == "2.3.1"
    assert store.begin_operation("k1", "rollback") == (True, None)
    store.finish_operation("k1", "succeeded", {"ok": True})
    is_new, existing = store.begin_operation("k1", "rollback")
    assert not is_new and existing["result"] == {"ok": True}
    store.add_secret_version("db-pw", "v1-secret", "bootstrap")
    store.add_secret_version("db-pw", "v2-secret", "rotation")
    assert store.secret("db-pw")["version"] == 2


def test_masking_and_diff(tmp_path):
    store = Store(tmp_path / "lab.db")
    store.add_secret_version("payment-db-password", "s3cr3t", "bootstrap")
    controller = LabController.__new__(LabController)
    controller.store = store
    masked = controller.mask_env({"DB_PASSWORD": "s3cr3t", "API_TOKEN": "zzz", "DB_POOL_SIZE": "2"})
    assert masked == {"DB_PASSWORD": "<secret:payment-db-password@v1>", "API_TOKEN": "<redacted>", "DB_POOL_SIZE": "2"}
    diff = LabController.diff({"image": "a:1", "env": {"X": "1"}}, {"image": "a:2", "env": {"X": "2", "Y": "3"}})
    assert diff == {"image": ["a:1", "a:2"], "env": {"X": ["1", "2"], "Y": [None, "3"]}}


class FakeDockerAPI:
    """Just enough of docker.APIClient to exercise DockerRuntime.deploy without a daemon."""

    def __init__(self, port_bindings=None, new_health="healthy"):
        self.calls: list[tuple] = []
        self.new_health = new_health
        self.old = {
            "Id": "old", "Name": "/incident-agents-lab-payment", "State": {"Running": True},
            "Config": {"Labels": {"incident-agents.lab.workload": "payment", "incident-agents.lab.kind": "service"}, "Cmd": ["run"], "Entrypoint": None,
                       "WorkingDir": "/app", "Healthcheck": None, "StopSignal": None, "ExposedPorts": {"8000/tcp": {}}},
            "HostConfig": {"NetworkMode": "incident-agents", "Memory": 1, "PortBindings": port_bindings or {}},
            "NetworkSettings": {"Networks": {"incident-agents": {"Aliases": ["payment", "0123456789ab"]}}},
        }

    def containers(self, all=False, filters=None):  # docker SDK signature
        return [{"Id": "old", "Created": 1, "Labels": self.old["Config"]["Labels"]}]

    def inspect_container(self, cid):
        if cid == "old":
            return self.old
        return {"Id": cid, "State": {"Running": True, "Health": {"Status": self.new_health}, "Status": "running"}}

    def rename(self, cid, name):
        self.calls.append(("rename", cid, name))

    def stop(self, cid, timeout=None):
        self.calls.append(("stop", cid))

    def remove_container(self, cid, force=False):
        self.calls.append(("remove", cid))

    def create_networking_config(self, cfg):
        return cfg

    def create_endpoint_config(self, aliases=None):
        return {"aliases": aliases}

    def create_container(self, **kw):
        self.calls.append(("create", kw["name"], tuple(kw["networking_config"]["incident-agents"]["aliases"])))
        return {"Id": "new"}

    def connect_container_to_network(self, *a, **kw):
        pass

    def start(self, cid):
        self.calls.append(("start", cid))


def _runtime(api):
    import threading

    from labplatform.docker_runtime import DockerRuntime

    runtime = DockerRuntime.__new__(DockerRuntime)
    runtime.api, runtime._lock, runtime._stopped = api, threading.RLock(), set()
    return runtime


def test_deploy_starts_the_new_container_before_retiring_the_old_one():
    api = FakeDockerAPI()
    assert _runtime(api).deploy("payment", "incident-agents-lab/payment:2.5.0", {"A": "1"}, 7) == "new"
    order = [c[0] + ":" + c[1] for c in api.calls]
    assert order == ["rename:old", "create:incident-agents-lab-payment", "start:new", "stop:old", "remove:old"]
    assert api.calls[1][2] == ("payment",)  # same DNS alias as the old container (short container ids dropped)


def test_deploy_with_host_ports_recreates():
    api = FakeDockerAPI(port_bindings={"8000/tcp": [{"HostPort": "8081"}]})
    _runtime(api).deploy("payment", "img:2", {}, 2)
    assert [c[0] + ":" + c[1] for c in api.calls] == ["stop:old", "remove:old", "create:incident-agents-lab-payment", "start:new"]


def test_unhealthy_release_still_replaces_the_old_container(monkeypatch):
    import labplatform.docker_runtime as dr

    monkeypatch.setattr(dr, "READY_DEADLINE_S", 0.2)
    api = FakeDockerAPI(new_health="unhealthy")
    _runtime(api).deploy("payment", "img:bad", {}, 3)
    assert ("stop", "old") in api.calls and ("remove", "old") in api.calls
