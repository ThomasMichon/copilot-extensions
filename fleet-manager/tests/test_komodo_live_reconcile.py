"""Unit tests for native live Komodo reconciler and systemd timer renderer."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from fleet_manager.__main__ import main
from fleet_manager.komodo_live_reconcile import (
    DEFAULT_SERVICE_MAP,
    LiveKomodoClient,
    ReconcileTimerSpec,
    parse_service_map,
    reconcile_komodo_live,
    render_reconcile_timer_units,
    write_reconcile_timer_units,
)
from fleet_manager.loadout_templates import SERVICE_REF_TO_TEMPLATE_ID
from fleet_manager.planning import PlanError, canonical
from fleet_manager.suite_release import (
    build_suite_release_document,
    build_suite_release_lock,
    generate_ed25519_keypair,
    sign_suite_release,
    verify_suite_release,
)


def _signed_release_pair(
    *,
    release_id: str,
    published_at: int,
    digest_hex_char: str,
    priv_bytes: bytes,
    pub_b64: str,
    key_id: str = "suite-release-test-2026",
) -> tuple[dict[str, Any], dict[str, Any]]:
    digest_hex = digest_hex_char * 64
    services: dict[str, dict[str, Any]] = {}
    specs = (
        ("services/dispatch", "agent-dispatch-service", "dispatch"),
        ("services/chat", "agent-chat-service", "chat"),
        ("services/index", "agent-index-service", "index"),
        ("services/pr", "agent-pull-requests-service", "pull-requests"),
        ("services/gateway", "fleet-gateway-service", "gateway"),
    )
    for ref, svc_id, domain in specs:
        services[ref] = {
            "service_id": svc_id,
            "domain": domain,
            "template_id": SERVICE_REF_TO_TEMPLATE_ID[ref],
            "image": f"ghcr.io/example/{svc_id}@sha256:{digest_hex}",
            "service_contract_sha256": "a" * 64,
            "protocol_versions": {"api": {"min": 1, "max": 1}, "gateway_conduit": 2},
            "state_schema_version": 1,
            "compatible_from": 1,
        }
    unsigned = build_suite_release_document(
        release_id=release_id,
        git_commit="1" * 40,
        published_at=published_at,
        host_apps={"fleet-manager": {"version": "0.1.0-dev1", "source_path": "fleet-manager/pyproject.toml"}},
        services=services,
    )
    signed = sign_suite_release(unsigned, key_id=key_id, private_key_bytes=priv_bytes)
    verified = verify_suite_release(signed, trusted_public_keys={key_id: pub_b64})
    lock = build_suite_release_lock(verified)
    return signed, lock


class _FakeKomodoAPI:
    def __init__(
        self,
        initial_images: dict[str, str],
        *,
        deploy_success: bool = True,
        flags: dict[str, tuple[bool, bool]] | None = None,
        runtime_info: dict[str, tuple[str, str]] | None = None,
    ) -> None:
        self.images = dict(initial_images)
        self.flags: dict[str, tuple[bool, bool]] = dict(flags or {})
        self.runtime_info: dict[str, tuple[str, str]] = dict(runtime_info or {})
        self.deploy_success = deploy_success
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._poll_count = 0

    def __call__(self, path: str, body: Mapping[str, Any], jwt: str | None) -> Any:
        self.calls.append((path, dict(body)))
        if path == "/auth/login/LoginLocalUser":
            assert body["username"] == "admin" and body["password"] == "secret"
            return {"data": {"jwt": "jwt-token-1"}}
        assert jwt == "jwt-token-1"
        if path == "/read/ListDeployments":
            assert body == {"limit": 0}
            out = []
            for name in sorted(self.images):
                r_state, r_img = self.runtime_info.get(name, ("running", self.images[name]))
                out.append(
                    {
                        "name": name,
                        "id": f"id-{name}",
                        "info": {"state": r_state, "image": r_img},
                    }
                )
            return out
        if path == "/read/GetDeployment":
            dep_name = body["deployment"].removeprefix("id-")
            auto_upd, poll_upd = self.flags.get(dep_name, (False, False))
            return {
                "config": {
                    "image": {"type": "Image", "params": {"image": self.images[dep_name]}},
                    "auto_update": auto_upd,
                    "poll_for_updates": poll_upd,
                }
            }
        if path == "/write/UpdateDeployment":
            dep_name = body["id"].removeprefix("id-")
            assert body["config"]["auto_update"] is False
            assert body["config"]["poll_for_updates"] is False
            self.images[dep_name] = body["config"]["image"]["params"]["image"]
            self.flags[dep_name] = (False, False)
            return {"ok": True}
        if path == "/execute/Deploy":
            if self.deploy_success:
                dep_name = body["deployment"].removeprefix("id-")
                self.runtime_info[dep_name] = ("running", self.images[dep_name])
            return {"_id": {"$oid": f"upd-{body['deployment']}"}}
        if path == "/read/GetUpdate":
            self._poll_count += 1
            return {"status": "Complete", "success": self.deploy_success}
        raise AssertionError(f"unexpected Komodo path: {path}")


def test_reconcile_komodo_live_converges_and_caches_etag(tmp_path: Path) -> None:
    priv, _, pub_b64 = generate_ed25519_keypair()
    rel_doc, lock_doc = _signed_release_pair(
        release_id="suite-oci-v2026.12.19-aaaa1111",
        published_at=1_766_100_000,
        digest_hex_char="b",
        priv_bytes=priv,
        pub_b64=pub_b64,
    )
    pubkeys_path = tmp_path / "pubkeys.json"
    pubkeys_path.write_text(
        json.dumps({"keys": {"suite-release-test-2026": pub_b64}}), encoding="utf-8"
    )
    state_path = tmp_path / "reconcile-state.json"
    history_path = tmp_path / "reconcile-history.jsonl"

    releases_payload = [
        {"tag_name": "other-tag", "draft": False, "assets": []},
        {
            "tag_name": "suite-oci-v2026.12.19-aaaa1111",
            "draft": False,
            "assets": [
                {
                    "name": "suite-release.json",
                    "browser_download_url": "https://example.invalid/assets/suite-release.json",
                },
                {
                    "name": "suite-release.lock.json",
                    "browser_download_url": "https://example.invalid/assets/suite-release.lock.json",
                },
            ],
        },
    ]

    def fake_get(url: str, etag: str | None) -> tuple[int, bytes, str | None]:
        if url.endswith("/releases?per_page=100"):
            if etag == '"etag-1"':
                return 304, b"", etag
            return 200, json.dumps(releases_payload).encode("utf-8"), '"etag-1"'
        if url.endswith("suite-release.json"):
            return 200, canonical(rel_doc), None
        if url.endswith("suite-release.lock.json"):
            return 200, canonical(lock_doc), None
        raise AssertionError(url)

    api = _FakeKomodoAPI(
        {
            "fleet-dispatch": "ghcr.io/example/old@sha256:" + "1" * 64,
            "fleet-chat": rel_doc["services"]["services/chat"]["image"],
            "fleet-index": "ghcr.io/example/old@sha256:" + "1" * 64,
            "fleet-pull-requests": "ghcr.io/example/old@sha256:" + "1" * 64,
        }
    )
    client = LiveKomodoClient("http://127.0.0.1:9121", http_post=api, sleep=lambda _: None)

    res = reconcile_komodo_live(
        pubkeys_path=pubkeys_path,
        state_path=state_path,
        history_path=history_path,
        releases_url="https://api.github.com/repos/example/repo/releases?per_page=100",
        komodo_url="http://127.0.0.1:9121",
        admin_username="admin",
        admin_password="secret",
        http_get=fake_get,
        komodo_client=client,
        now_fn=lambda: 1_766_100_050,
    )
    assert res["status"] == "converged"
    assert [c["deployment"] for c in res["converged"]] == [
        "fleet-dispatch",
        "fleet-index",
        "fleet-pull-requests",
    ]
    assert res["unchanged"] == ["fleet-chat"]
    assert state_path.is_file()
    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert persisted["etag"] == '"etag-1"'
    assert persisted["published_at"] == 1_766_100_000
    assert history_path.is_file() and len(history_path.read_text(encoding="utf-8").splitlines()) == 1

    # Second run with matching ETag returns unchanged_etag without hitting Komodo
    res2 = reconcile_komodo_live(
        pubkeys_path=pubkeys_path,
        state_path=state_path,
        history_path=history_path,
        releases_url="https://api.github.com/repos/example/repo/releases?per_page=100",
        komodo_url="http://127.0.0.1:9121",
        admin_username="admin",
        admin_password="secret",
        http_get=fake_get,
        komodo_client=client,
    )
    assert res2["status"] == "unchanged_etag"


def test_reconcile_refuses_monotonic_downgrade_and_bad_signature(tmp_path: Path) -> None:
    priv, _, pub_b64 = generate_ed25519_keypair()
    older_rel, older_lock = _signed_release_pair(
        release_id="suite-oci-v2026.12.18-00001111",
        published_at=1_766_000_000,
        digest_hex_char="c",
        priv_bytes=priv,
        pub_b64=pub_b64,
    )
    pubkeys_path = tmp_path / "pubkeys.json"
    pubkeys_path.write_text(
        json.dumps({"keys": {"suite-release-test-2026": pub_b64}}), encoding="utf-8"
    )
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({"published_at": 1_766_100_000}), encoding="utf-8")

    def fake_get_older(url: str, _etag: str | None) -> tuple[int, bytes, str | None]:
        if "releases" in url:
            return (
                200,
                json.dumps(
                    [
                        {
                            "tag_name": "suite-oci-v2026.12.18-00001111",
                            "draft": False,
                            "assets": [
                                {
                                    "name": "suite-release.json",
                                    "browser_download_url": "https://example.invalid/rel.json",
                                },
                                {
                                    "name": "suite-release.lock.json",
                                    "browser_download_url": "https://example.invalid/lock.json",
                                },
                            ],
                        }
                    ]
                ).encode("utf-8"),
                None,
            )
        if url.endswith("rel.json"):
            return 200, canonical(older_rel), None
        return 200, canonical(older_lock), None

    with pytest.raises(PlanError, match="downgrade"):
        reconcile_komodo_live(
            pubkeys_path=pubkeys_path,
            state_path=state_path,
            http_get=fake_get_older,
            admin_username="admin",
            admin_password="secret",
        )

    # Tampered signature fails closed before touching Komodo
    tampered = dict(older_rel)
    tampered["published_at"] = 1_766_200_000

    def fake_get_tampered(url: str, _etag: str | None) -> tuple[int, bytes, str | None]:
        if url.endswith("rel.json"):
            return 200, canonical(tampered), None
        return fake_get_older(url, None)

    with pytest.raises(PlanError):
        reconcile_komodo_live(
            pubkeys_path=pubkeys_path,
            state_path=state_path,
            http_get=fake_get_tampered,
            admin_username="admin",
            admin_password="secret",
        )


def test_reconcile_dry_run_does_not_mutate_komodo_or_state(tmp_path: Path) -> None:
    priv, _, pub_b64 = generate_ed25519_keypair()
    rel_doc, lock_doc = _signed_release_pair(
        release_id="suite-oci-v2026.12.19-dddd1111",
        published_at=1_766_100_000,
        digest_hex_char="d",
        priv_bytes=priv,
        pub_b64=pub_b64,
    )
    pubkeys_path = tmp_path / "pubkeys.json"
    pubkeys_path.write_text(
        json.dumps({"keys": {"suite-release-test-2026": pub_b64}}), encoding="utf-8"
    )
    state_path = tmp_path / "state.json"

    def fake_get(url: str, _etag: str | None) -> tuple[int, bytes, str | None]:
        if "releases" in url:
            return (
                200,
                json.dumps(
                    [
                        {
                            "tag_name": "suite-oci-v2026.12.19-dddd1111",
                            "draft": False,
                            "assets": [
                                {
                                    "name": "suite-release.json",
                                    "browser_download_url": "https://example.invalid/rel.json",
                                },
                                {
                                    "name": "suite-release.lock.json",
                                    "browser_download_url": "https://example.invalid/lock.json",
                                },
                            ],
                        }
                    ]
                ).encode("utf-8"),
                '"e2"',
            )
        return (200, canonical(rel_doc), None) if url.endswith("rel.json") else (200, canonical(lock_doc), None)

    api = _FakeKomodoAPI({"fleet-dispatch": "ghcr.io/example/old@sha256:" + "1" * 64})
    client = LiveKomodoClient("http://127.0.0.1:9121", http_post=api, sleep=lambda _: None)
    res = reconcile_komodo_live(
        pubkeys_path=pubkeys_path,
        state_path=state_path,
        komodo_url="http://127.0.0.1:9121",
        admin_username="admin",
        admin_password="secret",
        dry_run=True,
        http_get=fake_get,
        komodo_client=client,
    )
    assert res["status"] == "dry_run_ok"
    assert len(res["converged"]) == 1
    assert not any(path.startswith(("/write/", "/execute/")) for path, _ in api.calls)
    assert not state_path.exists()


def test_render_and_write_reconcile_timer_units_and_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = ReconcileTimerSpec(
        fleet_manager_bin="/home/user/.local/bin/fleet-manager",
        pubkeys_path="/home/user/.local/share/fleet-bootstrap/trusted/suite-release-pubkeys.json",
        state_path="/home/user/.local/share/fleet-bootstrap/reconcile-state.json",
        history_path="/home/user/.local/share/fleet-bootstrap/reconcile-history.jsonl",
        komodo_url="http://127.0.0.1:9121",
        on_unit_active_sec="5m",
    )
    units = render_reconcile_timer_units(spec)
    assert set(units) == {"fleet-reconcile.service", "fleet-reconcile.timer"}
    assert "komodo-reconcile" in units["fleet-reconcile.service"]
    assert "OnUnitActiveSec=5m" in units["fleet-reconcile.timer"]

    summary = write_reconcile_timer_units(spec, tmp_path / "systemd")
    assert Path(summary["units"]["fleet-reconcile.service"]).is_file()
    assert Path(summary["units"]["fleet-reconcile.timer"]).is_file()

    # CLI round-trip
    rc = main(
        [
            "render-reconcile-timer",
            "--fleet-manager-bin",
            "/usr/local/bin/fleet-manager",
            "--pubkeys-path",
            "/etc/fleet/pubkeys.json",
            "--state-path",
            "/var/lib/fleet/state.json",
            "--history-path",
            "/var/lib/fleet/history.jsonl",
            "--output-dir",
            str(tmp_path / "cli-units"),
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["unit_name"] == "fleet-reconcile"
    assert Path(out["units"]["fleet-reconcile.timer"]).is_file()

    # Fail-closed rejections
    with pytest.raises(PlanError, match="interval"):
        render_reconcile_timer_units(
            ReconcileTimerSpec(
                fleet_manager_bin="/usr/bin/fleet-manager",
                pubkeys_path="/etc/pub.json",
                state_path="/var/state.json",
                history_path="/var/hist.jsonl",
                on_unit_active_sec="5m;rm -rf /",
            )
        )
    with pytest.raises(PlanError, match="loopback"):
        LiveKomodoClient("http://10.0.0.5:9120")
    assert parse_service_map(None) == DEFAULT_SERVICE_MAP
    assert parse_service_map(["services/pr=my-pr"]) == (("services/pr", "my-pr"),)

    # Systemd ExecStart escapes % and $ and quotes arguments safely
    escaped_units = render_reconcile_timer_units(
        ReconcileTimerSpec(
            fleet_manager_bin="/usr/local/bin/fleet-manager",
            pubkeys_path="/etc/fleet/pubkeys.json",
            state_path="/var/lib/fleet/state.json",
            history_path="/var/lib/fleet/history.jsonl",
            releases_url="https://api.github.com/repos/example/repo%2F${CHANNEL}/releases?per_page=100",
        )
    )
    assert "repo%%2F$${CHANNEL}" in escaped_units["fleet-reconcile.service"]


def test_reconcile_304_repairs_drift_enforces_auto_update_and_retries_failed_deploy(
    tmp_path: Path,
) -> None:
    priv, _, pub_b64 = generate_ed25519_keypair()
    rel_doc, lock_doc = _signed_release_pair(
        release_id="suite-oci-v2026.12.19-eeee1111",
        published_at=1_766_100_000,
        digest_hex_char="e",
        priv_bytes=priv,
        pub_b64=pub_b64,
    )
    pubkeys_path = tmp_path / "pubkeys.json"
    pubkeys_path.write_text(
        json.dumps({"keys": {"suite-release-test-2026": pub_b64}}), encoding="utf-8"
    )
    state_path = tmp_path / "state.json"

    def fake_get(url: str, etag: str | None) -> tuple[int, bytes, str | None]:
        if "releases" in url:
            if etag == '"e-drift"':
                return 304, b"", etag
            return (
                200,
                json.dumps(
                    [
                        {
                            "tag_name": "suite-oci-v2026.12.19-eeee1111",
                            "draft": False,
                            "assets": [
                                {
                                    "name": "suite-release.json",
                                    "browser_download_url": "https://example.invalid/rel.json",
                                },
                                {
                                    "name": "suite-release.lock.json",
                                    "browser_download_url": "https://example.invalid/lock.json",
                                },
                            ],
                        }
                    ]
                ).encode("utf-8"),
                '"e-drift"',
            )
        return (200, canonical(rel_doc), None) if url.endswith("rel.json") else (200, canonical(lock_doc), None)

    target_dispatch = rel_doc["services"]["services/dispatch"]["image"]
    # Initial deploy fails AFTER UpdateDeployment updates image -> pending_deployments retained
    failing_api = _FakeKomodoAPI(
        {"fleet-dispatch": "ghcr.io/example/old@sha256:" + "1" * 64},
        deploy_success=False,
    )
    failing_client = LiveKomodoClient("http://127.0.0.1:9121", http_post=failing_api, sleep=lambda _: None)
    with pytest.raises(PlanError, match="failed"):
        reconcile_komodo_live(
            pubkeys_path=pubkeys_path,
            state_path=state_path,
            komodo_url="http://127.0.0.1:9121",
            admin_username="admin",
            admin_password="secret",
            http_get=fake_get,
            komodo_client=failing_client,
        )
    # Next run gets 304 AND image already matches, yet retries Deploy because it is pending!
    failing_api.deploy_success = True
    res_retry = reconcile_komodo_live(
        pubkeys_path=pubkeys_path,
        state_path=state_path,
        komodo_url="http://127.0.0.1:9121",
        admin_username="admin",
        admin_password="secret",
        http_get=fake_get,
        komodo_client=failing_client,
    )
    assert res_retry["status"] == "converged"
    assert [c["deployment"] for c in res_retry["converged"]] == ["fleet-dispatch"]

    # Drift with auto_update=True even when image matches is repaired on 304!
    failing_api.images["fleet-dispatch"] = target_dispatch
    failing_api.flags["fleet-dispatch"] = (True, False)
    res_flags = reconcile_komodo_live(
        pubkeys_path=pubkeys_path,
        state_path=state_path,
        komodo_url="http://127.0.0.1:9121",
        admin_username="admin",
        admin_password="secret",
        http_get=fake_get,
        komodo_client=failing_client,
    )
    assert res_flags["status"] == "converged"
    assert failing_api.flags["fleet-dispatch"] == (False, False)

    # Runtime drift (config matches target image, but container is stopped) triggers redeploy on 304!
    failing_api.runtime_info["fleet-dispatch"] = ("stopped", target_dispatch)
    res_stopped = reconcile_komodo_live(
        pubkeys_path=pubkeys_path,
        state_path=state_path,
        komodo_url="http://127.0.0.1:9121",
        admin_username="admin",
        admin_password="secret",
        http_get=fake_get,
        komodo_client=failing_client,
    )
    assert res_stopped["status"] == "converged"
    assert failing_api.runtime_info["fleet-dispatch"] == ("running", target_dispatch)

    # Changing --tag-prefix invalidates 304 cache reuse (does not deploy old prefix's cached release)
    res_other_prefix = reconcile_komodo_live(
        pubkeys_path=pubkeys_path,
        state_path=state_path,
        tag_prefix="canary-oci-",
        komodo_url="http://127.0.0.1:9121",
        admin_username="admin",
        admin_password="secret",
        http_get=fake_get,
        komodo_client=failing_client,
    )
    assert res_other_prefix["status"] == "no_release"

    # Live OS-held exclusive lock keyed by Komodo Core URL blocks overlapping runs even with another state file
    from fleet_manager.komodo_live_reconcile import _reconcile_lease

    with _reconcile_lease("http://LOCALHOST:9121"), pytest.raises(PlanError, match="lease"):
        reconcile_komodo_live(
            pubkeys_path=pubkeys_path,
            state_path=tmp_path / "other-state.json",
            komodo_url="http://localhost:9121",
            admin_username="admin",
            admin_password="secret",
            http_get=fake_get,
            komodo_client=failing_client,
        )
    # After lock release, reacquisition succeeds immediately
    res_after_unlock = reconcile_komodo_live(
        pubkeys_path=pubkeys_path,
        state_path=state_path,
        komodo_url="http://127.0.0.1:9121",
        admin_username="admin",
        admin_password="secret",
        http_get=fake_get,
        komodo_client=failing_client,
    )
    assert res_after_unlock["status"] == "unchanged_etag"


def test_default_releases_url_and_byte_limit_fit_busy_release_feeds(tmp_path: Path) -> None:
    from fleet_manager.komodo_live_reconcile import (
        _MAX_RELEASES_LIST_BYTES,
        _MAX_RELEASES_PAGES,
        DEFAULT_RELEASES_URL,
    )

    assert DEFAULT_RELEASES_URL.endswith("/releases?per_page=20")
    assert _MAX_RELEASES_LIST_BYTES == 16 * 1024 * 1024
    assert _MAX_RELEASES_PAGES == 5

    # Mixed feed regression: 20 newer non-suite releases on page 1 push the signed
    # suite-oci-* release onto page 2; bounded pagination finds it and retains page-1 ETag.
    priv, _, pub_b64 = generate_ed25519_keypair()
    rel_doc, lock_doc = _signed_release_pair(
        release_id="suite-oci-v2026.12.20-ffff2222",
        published_at=1_766_200_000,
        digest_hex_char="f",
        priv_bytes=priv,
        pub_b64=pub_b64,
    )
    pubkeys_path = tmp_path / "pubkeys.json"
    pubkeys_path.write_text(
        json.dumps({"keys": {"suite-release-test-2026": pub_b64}}), encoding="utf-8"
    )
    state_path = tmp_path / "state.json"
    seen_calls: list[tuple[str, str | None]] = []

    def paged_get(url: str, etag: str | None) -> tuple[int, bytes, str | None]:
        seen_calls.append((url, etag))
        if url == DEFAULT_RELEASES_URL:
            if etag == '"page1-etag"':
                return 304, b"", etag
            noise = [
                {"tag_name": f"python-artifacts-{i:04d}", "draft": False, "assets": []}
                for i in range(20)
            ]
            return 200, json.dumps(noise).encode("utf-8"), '"page1-etag"'
        if "page=2" in url:
            assert etag is None
            page2 = [
                {
                    "tag_name": "suite-oci-v2026.12.20-ffff2222",
                    "draft": False,
                    "assets": [
                        {
                            "name": "suite-release.json",
                            "browser_download_url": "https://example.invalid/rel.json",
                        },
                        {
                            "name": "suite-release.lock.json",
                            "browser_download_url": "https://example.invalid/lock.json",
                        },
                    ],
                }
            ]
            return 200, json.dumps(page2).encode("utf-8"), '"page2-etag"'
        if url.endswith("rel.json"):
            return 200, canonical(rel_doc), None
        return 200, canonical(lock_doc), None

    api = _FakeKomodoAPI({"fleet-dispatch": "ghcr.io/example/old@sha256:" + "1" * 64})
    client = LiveKomodoClient("http://127.0.0.1:9121", http_post=api, sleep=lambda _: None)
    res1 = reconcile_komodo_live(
        pubkeys_path=pubkeys_path,
        state_path=state_path,
        komodo_url="http://127.0.0.1:9121",
        admin_username="admin",
        admin_password="secret",
        http_get=paged_get,
        komodo_client=client,
    )
    assert res1["status"] == "converged"
    assert res1["tag_name"] == "suite-oci-v2026.12.20-ffff2222"
    assert any("page=2" in url for url, _ in seen_calls)

    # Because the release came from page 2, page-1's ETag is NOT persisted so later
    # polls still recheck page 2+ if assets or releases change there while page 1 is static.
    seen_calls.clear()
    res2 = reconcile_komodo_live(
        pubkeys_path=pubkeys_path,
        state_path=state_path,
        komodo_url="http://127.0.0.1:9121",
        admin_username="admin",
        admin_password="secret",
        http_get=paged_get,
        komodo_client=client,
    )
    assert res2["status"] == "up_to_date"
    assert seen_calls[0] == (DEFAULT_RELEASES_URL, None)
    assert any("page=2" in url for url, _ in seen_calls)


def test_select_latest_suite_release_prefers_newest_published_at_over_tag_order() -> None:
    from fleet_manager.komodo_live_reconcile import select_latest_suite_release

    def _entry(tag: str, published_at: str | None, rel_id: int) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "id": rel_id,
            "tag_name": tag,
            "draft": False,
            "assets": [
                {"name": "suite-release.json", "browser_download_url": f"https://example.invalid/{tag}/rel.json"},
                {"name": "suite-release.lock.json", "browser_download_url": f"https://example.invalid/{tag}/lock.json"},
            ],
        }
        if published_at is not None:
            doc["published_at"] = published_at
        return doc

    # GitHub returns same-day tags sorted lexicographically (fe... before 52...)
    # even though 52... was published nearly 3 hours later.
    releases = [
        _entry("suite-oci-v2026.12.20-fe9d523032", "2026-12-20T10:09:53Z", 100),
        _entry("suite-oci-v2026.12.20-beb76f6e1b", "2026-12-20T12:38:02Z", 102),
        _entry("suite-oci-v2026.12.20-52549700a4", "2026-12-20T13:00:39Z", 103),
    ]
    selected = select_latest_suite_release(releases, tag_prefix="suite-oci-", etag='"e1"')
    assert selected is not None
    assert selected.tag_name == "suite-oci-v2026.12.20-52549700a4"
    assert selected.etag == '"e1"'

    # Same-second tie breaks deterministically by higher GitHub release id.
    tied = [
        _entry("suite-oci-v2026.12.20-ffff111111", "2026-12-20T13:00:39Z", 200),
        _entry("suite-oci-v2026.12.20-0000222222", "2026-12-20T13:00:39Z", 205),
    ]
    tied_sel = select_latest_suite_release(tied)
    assert tied_sel is not None
    assert tied_sel.tag_name == "suite-oci-v2026.12.20-0000222222"

    # Naive/malformed timestamps never outrank a valid timezone-aware published_at.
    mixed = [
        _entry("suite-oci-v2026.12.20-ffff999999", "2026-12-20T23:59:59", 999),
        _entry("suite-oci-v2026.12.20-1111000000", "2026-12-20T13:00:39Z", 101),
    ]
    mixed_sel = select_latest_suite_release(mixed)
    assert mixed_sel is not None
    assert mixed_sel.tag_name == "suite-oci-v2026.12.20-1111000000"


def test_reconcile_invalidates_legacy_etag_and_ranks_across_pages(tmp_path: Path) -> None:
    from fleet_manager.komodo_live_reconcile import DEFAULT_RELEASES_URL

    priv, _, pub_b64 = generate_ed25519_keypair()
    older_rel, older_lock = _signed_release_pair(
        release_id="v2026.12.20-fe9d523032",
        published_at=1_766_200_000,
        digest_hex_char="a",
        priv_bytes=priv,
        pub_b64=pub_b64,
    )
    newer_rel, newer_lock = _signed_release_pair(
        release_id="v2026.12.20-0011223344",
        published_at=1_766_210_000,
        digest_hex_char="c",
        priv_bytes=priv,
        pub_b64=pub_b64,
    )
    pubkeys_path = tmp_path / "pubkeys.json"
    pubkeys_path.write_text(
        json.dumps({"keys": {"suite-release-test-2026": pub_b64}}), encoding="utf-8"
    )
    state_path = tmp_path / "reconcile-state.json"
    # Pre-upgrade state lacks selection_algorithm and carries a stale ETag pinned to fe9d523032.
    state_path.write_text(
        json.dumps(
            {
                "schema": "fleet-manager.komodo-live-reconcile-state",
                "version": 1,
                "releases_url": DEFAULT_RELEASES_URL,
                "tag_prefix": "suite-oci-",
                "etag": '"stale-pre-upgrade-etag"',
                "tag_name": "suite-oci-v2026.12.20-fe9d523032",
                "published_at": 1_766_200_000,
            }
        ),
        encoding="utf-8",
    )

    seen_etags: list[str | None] = []

    def multi_page_get(url: str, etag: str | None) -> tuple[int, bytes, str | None]:
        seen_etags.append(etag)
        if url == DEFAULT_RELEASES_URL:
            # Full page 1 (20 suite-oci-* entries overflowing onto page 2) with older fe... tag first.
            page1: list[dict[str, Any]] = [
                {
                    "id": 100,
                    "tag_name": "suite-oci-v2026.12.20-fe9d523032",
                    "published_at": "2026-12-20T10:09:53Z",
                    "draft": False,
                    "assets": [
                        {"name": "suite-release.json", "browser_download_url": "https://example.invalid/old-rel.json"},
                        {"name": "suite-release.lock.json", "browser_download_url": "https://example.invalid/old-lock.json"},
                    ],
                }
            ] + [
                {
                    "id": 50 + i,
                    "tag_name": f"suite-oci-v2026.12.19-{i:010x}",
                    "published_at": "2026-12-19T10:00:00Z",
                    "draft": False,
                    "assets": [],
                }
                for i in range(19)
            ]
            return 200, json.dumps(page1).encode("utf-8"), '"page1-etag"'
        if "page=2" in url:
            # Page 2 holds the newer published_at release pushed down by tag sort.
            page2 = [
                {
                    "id": 105,
                    "tag_name": "suite-oci-v2026.12.20-0011223344",
                    "published_at": "2026-12-20T13:00:39Z",
                    "draft": False,
                    "assets": [
                        {"name": "suite-release.json", "browser_download_url": "https://example.invalid/new-rel.json"},
                        {"name": "suite-release.lock.json", "browser_download_url": "https://example.invalid/new-lock.json"},
                    ],
                }
            ]
            return 200, json.dumps(page2).encode("utf-8"), '"page2-etag"'
        if url.endswith("new-rel.json"):
            return 200, canonical(newer_rel), None
        if url.endswith("new-lock.json"):
            return 200, canonical(newer_lock), None
        if url.endswith("old-rel.json"):
            return 200, canonical(older_rel), None
        return 200, canonical(older_lock), None

    api = _FakeKomodoAPI({"fleet-dispatch": "ghcr.io/example/agent-dispatch-service@sha256:" + "a" * 64})
    client = LiveKomodoClient("http://127.0.0.1:9121", http_post=api, sleep=lambda _: None)
    res = reconcile_komodo_live(
        pubkeys_path=pubkeys_path,
        state_path=state_path,
        komodo_url="http://127.0.0.1:9121",
        admin_username="admin",
        admin_password="secret",
        http_get=multi_page_get,
        komodo_client=client,
    )
    # Pre-upgrade ETag was ignored (unconditional fetch) and newer page-2 release won over page-1 fe... tag.
    assert seen_etags[0] is None
    assert res["status"] == "converged"
    assert res["tag_name"] == "suite-oci-v2026.12.20-0011223344"
    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert persisted["selection_algorithm"] == "published-at-v1"
    assert persisted["etag"] is None
