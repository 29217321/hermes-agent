import uuid
from types import SimpleNamespace

import pytest

import isolation


def test_private_relay_is_limited_to_the_admin_https_endpoint():
    relay = isolation.private_relay("https://192.168.5.6/AgentService")
    rules = isolation.network_rules(relay)
    allow = "ip daddr 192.168.5.6 tcp dport 443 accept"
    assert rules.index("limit rate over") < rules.index(allow) < rules.index("10.0.0.0/8")
    assert isolation.private_relay("https://172.16.1.2:8443/") == "https://172.16.1.2:8443"
    for url in ("http://10.1.1.1", "https://example.com", "https://169.254.169.254", "https://127.0.0.1"):
        assert not isolation.private_relay(url)
    with pytest.raises(ValueError):
        isolation.network_rules("https://192.168.5.6:443/unsafe")
    with pytest.raises(ValueError):
        isolation.private_relay("https://10.0.2.2")


def test_host_policy_requires_matching_container_and_never_accepts_overrides(tmp_path, monkeypatch):
    service = isolation.Isolation(dict(root=str(tmp_path), uid=1000, gib=2, inode=1))
    monkeypatch.setattr(service, "check_root", lambda: None)
    user, container = uuid.uuid4(), uuid.uuid4()
    monkeypatch.setattr(isolation, "_running", lambda uid: {(user, container, 42)})
    calls = []
    monkeypatch.setattr(service, "apply", lambda *args, **kwargs: calls.append((args, kwargs)))
    request = dict(action="verify", root=str(tmp_path), gib=2, user=str(user), container=str(container), pid=42)
    for change in (dict(root="/other"), dict(gib=5), dict(mbps=100), dict(pid=43), dict(user=str(uuid.uuid4())),
                   dict(relay="https://192.168.5.6:443")):
        with pytest.raises(ValueError):
            service.handle(request | change)
    service.handle(request)
    assert calls == [((user, container, 42), {"verify_only": True})]


def test_network_drift_fails_verification_and_is_repaired_only_once(monkeypatch):
    healthy = "chain outbound\nchain inbound"
    table = ["changed"]
    writes = []

    def run(cmd, **options):
        if options["input"]:
            writes.append(options["input"])
            table[0] = healthy
        return SimpleNamespace(returncode=0, stdout=table[0])

    monkeypatch.setattr(isolation.subprocess, "run", run)
    previous = ("container", healthy)
    with pytest.raises(ValueError, match="Network isolation changed"):
        isolation._enforce(["nft"], 3, "container", previous, True)
    assert not writes
    for _ in range(2):
        assert isolation._enforce(["nft"], 3, "container", previous, False) == healthy
    assert len(writes) == 1


def test_reconcile_revokes_ready_marker_for_stopped_container(tmp_path, monkeypatch):
    service = isolation.Isolation(dict(root=str(tmp_path), uid=1000, gib=2, inode=1))
    user = uuid.uuid4()
    gate = tmp_path / str(user) / "ready"
    gate.parent.mkdir()
    gate.write_text("23:456")
    service.records[user] = (("42:23", 456, uuid.uuid4()), "rules")
    monkeypatch.setattr(isolation, "GATES", tmp_path)
    monkeypatch.setattr(isolation, "_running", lambda uid: set())
    service.reconcile()
    assert not gate.exists() and not service.records
