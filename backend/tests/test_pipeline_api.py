"""The pipeline wired into the real FastAPI app, in DRY_RUN mode (no Packer, no
cloud). Proves the endpoints, the shared build lock and a complete run."""
import importlib
import sys
import time

import pytest


@pytest.fixture()
def api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    for k in ("CIS_AUTH_TOKEN", "CIS_PIPELINE_ENABLED", "CIS_SHARE_ACCOUNTS", "CIS_RELEASE_MIN_SCORE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("DRY_RUN", "1")
    monkeypatch.setenv("CIS_STORE_PATH", str(tmp_path / "builds.json"))
    monkeypatch.setenv("CIS_PIPELINE_STORE", str(tmp_path / "pipeline.json"))
    monkeypatch.setenv("CIS_PIPELINE_DIR", str(tmp_path / "pipe"))
    monkeypatch.setenv("CIS_GROUP_VARS_PATH", str(tmp_path / "all.yml"))
    monkeypatch.setenv("CIS_BUILD_LOG_DIR", str(tmp_path / "logs"))
    (tmp_path / "logs").mkdir()

    def make(enabled=True, accounts=""):
        monkeypatch.setenv("CIS_PIPELINE_ENABLED", "1" if enabled else "0")
        monkeypatch.setenv("CIS_SHARE_ACCOUNTS", accounts)
        for m in ("app", "build_runner", "pipeline"):
            sys.modules.pop(m, None)
        app_mod = importlib.import_module("app")
        return TestClient(app_mod.app), app_mod
    yield make
    for m in ("app", "build_runner", "pipeline"):
        sys.modules.pop(m, None)


def wait_for(fn, seconds=15):
    end = time.time() + seconds
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.05)
    raise AssertionError("timed out")


def test_status_works_when_disabled_but_actions_are_refused(api):
    c, _ = api(enabled=False)
    r = c.get("/api/pipeline")
    assert r.status_code == 200 and r.json()["config"]["enabled"] is False
    assert c.post("/api/pipeline/runs", json={"base_image_id": "img-abcdef01", "distro": "rhel10"}).status_code == 409
    assert c.post("/api/pipeline/discover").status_code == 409


def test_enqueue_validation(api):
    c, _ = api()
    assert c.post("/api/pipeline/runs", json={"base_image_id": "nope", "distro": "rhel10"}).status_code == 400
    assert c.post("/api/pipeline/runs", json={"base_image_id": "img-abcdef01", "distro": "rhel7"}).status_code == 400
    assert c.post("/api/pipeline/runs/zzz/retry").status_code == 409


def test_a_run_goes_from_queued_to_done_through_the_real_build_path(api):
    c, app_mod = api(accounts="200050575241")
    runs = c.post("/api/pipeline/runs", json={"base_image_id": "img-abcdef01", "distro": "rhel10",
                                                "variants": ["cvm"]}).json()["runs"]
    assert [r["preset"] for r in runs] == ["cvm-full"]
    p = app_mod.get_pipeline()
    for _ in range(300):                       # build runs on a background thread (dry-run)
        p.step()
        if p.snapshot()["runs"][0]["status"] == "done":
            break
        time.sleep(0.05)
    run = c.get("/api/pipeline").json()["runs"][0]
    assert run["status"] == "done", run
    assert run["image_id"] == "img-dryrun00" and run["shared_to"] == ["200050575241"]
    # The build went through the normal build store, with the CVM preset's variables.
    build = app_mod._get_build_record(run["build_id"])
    assert build["label"].startswith("pipeline cvm rhel10")
    assert "rhel10cis_is_router" not in build["vars_yaml"]           # no Kubernetes exceptions
    assert "rhel10cis_selinux_enforce" not in build["vars_yaml"]


def test_ui_build_and_pipeline_share_one_build_lock(api):
    c, app_mod = api()
    assert app_mod._build_lock.acquire(blocking=False)                # pretend a build is running
    try:
        r = c.post("/api/builds", json={"preset": "cvm-full", "distro": "rhel10"})
        assert r.status_code == 409
        with pytest.raises(app_mod.pipeline_mod.BuildBusy):
            app_mod.start_build(app_mod.BuildRequest(preset="cvm-full", distro="rhel10"))
    finally:
        app_mod._build_lock.release()


def test_cvm_preset_is_listed_and_previewable(api):
    c, _ = api(enabled=False)
    assert "cvm-full" in c.get("/api/presets").json()["presets"]
    y = c.post("/api/preview", json={"preset": "cvm-full", "distro": "rhel10"}).text
    assert "rhel10cis_section7: true" in y and "rhel10cis_is_router" not in y
