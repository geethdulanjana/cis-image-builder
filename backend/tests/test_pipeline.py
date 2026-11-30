"""Unit tests for the image pipeline: base-image discovery, build sequencing, the
release gate, naming and sharing. No cloud, no Packer: everything is injected."""
import json

import pytest

import pipeline as pl


# ── fakes ────────────────────────────────────────────────────────────────────
class FakeCloud(pl.ImageCloud):
    def __init__(self, images=None):
        self.images = list(images or [])
        self.annotated, self.shared = [], []
        self.fail_share = False
        self.fail_annotate = False
        self.already = set()

    def list_private_images(self):
        return list(self.images)

    def annotate(self, image_id, name, description):
        if self.fail_annotate:
            raise pl.PipelineError("rename denied")
        self.annotated.append((image_id, name, description))

    def share(self, image_id, accounts):
        if self.fail_share:
            raise pl.PipelineError("share denied")
        todo = [a for a in accounts if a not in self.already]
        self.shared.append((image_id, todo))
        return {"shared": todo, "already": [a for a in accounts if a in self.already]}


class FakeApp:
    """Stands in for the app: start_build / get_build with scriptable builds."""

    def __init__(self):
        self.builds = {}
        self.started = []
        self.busy = False
        self.n = 0

    def start_build(self, *, preset, distro, base_image_id, label):
        if self.busy:
            raise pl.BuildBusy("a build is already running")
        self.n += 1
        bid = f"b{self.n:07d}"
        self.started.append({"preset": preset, "distro": distro, "base": base_image_id, "label": label})
        self.builds[bid] = {"build_id": bid, "status": "running"}
        return {"build_id": bid}

    def get_build(self, bid):
        return self.builds.get(bid)

    def finish(self, bid, image_id="img-built0001", score=96.5, verified=True):
        self.builds[bid] = {
            "build_id": bid, "status": "succeeded", "image_id": image_id,
            "finished_at": "2026-12-01T00:00:00Z",
            "audit_verified": ({"verified": True, "available": True, "score": score}
                               if verified else {"available": False, "error": "no results"}),
        }

    def fail(self, bid, reason="packer exited 1"):
        self.builds[bid] = {"build_id": bid, "status": "failed", "reason": reason,
                            "finished_at": "2026-12-01T00:00:00Z"}


def img(iid, name="base-rhel10-2026", state="NORMAL", tags=None):
    return {"ImageId": iid, "ImageName": name, "ImageState": state, "Tags": tags or []}


@pytest.fixture()
def make(tmp_path):
    def _make(images=None, accounts=("200050575241",), **cfg_over):
        cfg = pl.PipelineConfig(enabled=True, share_accounts=tuple(accounts),
                                store_path=str(tmp_path / "p.json"), **cfg_over)
        cloud, app = FakeCloud(images), FakeApp()
        p = pl.Pipeline(cfg, cloud, app.start_build, app.get_build)
        return p, cloud, app
    return _make


def run_all(p, app, finish_with=None, max_steps=20):
    """Drive the state machine; finish each started build immediately."""
    for _ in range(max_steps):
        for bid, b in list(app.builds.items()):
            if b["status"] == "running":
                (finish_with or app.finish)(bid)
        if not p.step() and not any(r["status"] in ("queued", "building") for r in p.store.load()["runs"].values()):
            break


# ── classification ───────────────────────────────────────────────────────────
def test_base_distro_by_tag_and_by_name():
    cfg = pl.PipelineConfig()
    assert pl.base_distro(img("img-a", "whatever", tags=[{"Key": "cis-role", "Value": "base-rhel9"}]), cfg) == "rhel9"
    assert pl.base_distro(img("img-a", "base-rhel10-20261130"), cfg) == "rhel10"
    assert pl.base_distro(img("img-a", "base-rhel9-x"), cfg) == "rhel9"
    assert pl.base_distro(img("img-a", "cis-cvm-rhel10-20261201-abc"), cfg) is None      # our own output
    assert pl.base_distro(img("img-a", "base-rhel100"), cfg) is None
    assert pl.base_distro(img("img-a", "x", tags=[{"Key": "cis-role", "Value": "other"}]), cfg) is None


def test_config_from_env():
    cfg = pl.PipelineConfig.from_env({
        "CIS_PIPELINE_ENABLED": "1", "CIS_PIPELINE_VARIANTS": "cvm, bogus",
        "CIS_SHARE_ACCOUNTS": "200050575241, abc, 200054369397", "CIS_RELEASE_MIN_SCORE": "90.5",
        "CIS_PIPELINE_INTERVAL": "5"})
    assert cfg.enabled and cfg.variants == ("cvm",)
    assert cfg.share_accounts == ("200050575241", "200054369397") and cfg.invalid_accounts == ("abc",)
    assert cfg.min_score == 90.5 and cfg.interval == 30          # interval has a floor
    d = pl.PipelineConfig.from_env({})
    assert not d.enabled and d.variants == ("cvm", "tke") and d.share_accounts == () and d.min_score is None


# ── discovery ────────────────────────────────────────────────────────────────
def test_first_scan_only_baselines_existing_images(make):
    p, cloud, app = make([img("img-old00001")])
    r = p.discover()
    assert r == {"queued_runs": [], "baselined_images": ["img-old00001"]}
    assert p.snapshot()["runs"] == []
    cloud.images.append(img("img-new00001", "base-rhel9-new"))
    r = p.discover()
    assert len(r["queued_runs"]) == 2
    runs = sorted(p.snapshot()["runs"], key=lambda x: x["created_at"])
    assert [x["variant"] for x in runs] == ["cvm", "tke"]                 # regular CVM first
    assert {x["distro"] for x in runs} == {"rhel9"}
    assert [x["preset"] for x in runs] == ["cvm-full", "tke-safe-full"]


def test_discover_is_idempotent_and_waits_for_normal_state(make):
    p, cloud, app = make([])
    p.discover()                                                           # seed
    cloud.images.append(img("img-new00001", state="IMPORTING"))
    assert p.discover()["queued_runs"] == []                               # not ready yet
    cloud.images[0]["ImageState"] = "NORMAL"
    assert len(p.discover()["queued_runs"]) == 2
    assert p.discover()["queued_runs"] == []                               # already seen


def test_build_existing_option(make):
    p, cloud, app = make([img("img-old00001")], build_existing=True)
    assert len(p.discover()["queued_runs"]) == 2


def test_manual_enqueue_validates(make):
    p, *_ = make()
    assert len(p.enqueue("img-manual001", "rhel10", ["cvm"])) == 1
    for args in (("bad", "rhel10"), ("img-manual001", "rhel8"), ("img-manual001", "rhel10", ["nope"])):
        with pytest.raises(pl.PipelineError):
            p.enqueue(*args)


# ── sequencing ───────────────────────────────────────────────────────────────
def test_full_happy_path_builds_gates_names_and_shares(make):
    p, cloud, app = make(accounts=("200050575241", "200054369397"))
    p.enqueue("img-base00001", "rhel10")
    run_all(p, app)
    runs = sorted(p.snapshot()["runs"], key=lambda x: x["created_at"])
    assert [r["status"] for r in runs] == ["done", "done"]
    assert [s["preset"] for s in app.started] == ["cvm-full", "tke-safe-full"]     # one at a time, CVM first
    assert all(s["base"] == "img-base00001" for s in app.started)
    cvm = runs[0]
    assert cvm["image_name"].startswith("cis-cvm-rhel10-") and len(cvm["image_name"]) <= 60
    assert cvm["shared_to"] == ["200050575241", "200054369397"]
    img_id, name, desc = cloud.annotated[0]
    assert "base=img-base00001" in desc and "preset=cvm-full" in desc and "score=96.5" in desc
    assert cloud.shared[0] == ("img-built0001", ["200050575241", "200054369397"])


def test_one_build_at_a_time_and_busy_keeps_run_queued(make):
    p, cloud, app = make()
    p.enqueue("img-base00001", "rhel10")
    app.busy = True
    assert p.step() is False
    assert all(r["status"] == "queued" for r in p.snapshot()["runs"])
    app.busy = False
    assert p.step() is True
    st = [r["status"] for r in sorted(p.snapshot()["runs"], key=lambda x: x["created_at"])]
    assert st == ["building", "queued"]
    assert p.step() is False                                               # waiting on the build; tke not started
    assert len(app.started) == 1


def test_build_is_not_final_until_finished_at(make):
    p, cloud, app = make()
    p.enqueue("img-base00001", "rhel10", ["cvm"])
    p.step()
    bid = p.snapshot()["runs"][0]["build_id"]
    app.builds[bid] = {"build_id": bid, "status": "succeeded", "image_id": "img-built0001"}   # still verifying
    assert p.step() is False
    assert p.snapshot()["runs"][0]["status"] == "building"


# ── gate ─────────────────────────────────────────────────────────────────────
def test_gate_rejects_unverified_and_keeps_the_image(make):
    p, cloud, app = make()
    p.enqueue("img-base00001", "rhel10", ["cvm"])
    p.step()
    bid = p.snapshot()["runs"][0]["build_id"]
    app.finish(bid, verified=False)
    p.step()
    r = p.snapshot()["runs"][0]
    assert r["status"] == "rejected" and r["image_id"] == "img-built0001"
    assert cloud.shared == [] and cloud.annotated == []


def test_gate_min_score(make):
    p, cloud, app = make(min_score=95.0)
    p.enqueue("img-base00001", "rhel10", ["cvm"])
    p.step(); bid = p.snapshot()["runs"][0]["build_id"]
    app.finish(bid, score=91.0)
    p.step()
    r = p.snapshot()["runs"][0]
    assert r["status"] == "rejected" and "below the minimum" in r["gate"]["reason"]


def test_gate_function_cases():
    ok = {"audit_verified": {"verified": True, "available": True, "score": 90}}
    assert pl.evaluate_gate(ok, None)[0]
    assert pl.evaluate_gate(ok, 90)[0]
    assert not pl.evaluate_gate(ok, 90.1)[0]
    assert not pl.evaluate_gate({"audit_verified": {"verified": True, "available": True}}, 50)[0]   # no score
    assert not pl.evaluate_gate({"audit_verified": {"available": True, "score": 99}}, None)[0]       # pre-reboot audit only
    assert not pl.evaluate_gate({}, None)[0]
    assert pl.evaluate_gate({}, 99, dry_run=True)[0]


def test_operator_can_approve_a_rejected_run(make):
    p, cloud, app = make()
    p.enqueue("img-base00001", "rhel10", ["cvm"])
    p.step(); bid = p.snapshot()["runs"][0]["build_id"]
    app.finish(bid, verified=False)
    p.step()
    rid = p.snapshot()["runs"][0]["run_id"]
    out = p.approve(rid)
    assert out["status"] == "done" and cloud.shared
    with pytest.raises(pl.PipelineError):
        p.approve(rid)                                                     # no longer rejected


# ── failures + retry ─────────────────────────────────────────────────────────
def test_failed_build_and_retry(make):
    p, cloud, app = make()
    p.enqueue("img-base00001", "rhel10", ["cvm"])
    p.step(); bid = p.snapshot()["runs"][0]["build_id"]
    app.fail(bid)
    p.step()
    r = p.snapshot()["runs"][0]
    assert r["status"] == "failed" and r["error"] == "packer exited 1"
    p.retry(r["run_id"])
    r2 = p.snapshot()["runs"][0]
    assert r2["status"] == "queued" and r2["build_id"] is None and r2["error"] is None
    p.step()
    assert len(app.started) == 2


def test_missing_build_record_fails_the_run(make):
    p, cloud, app = make()
    p.enqueue("img-base00001", "rhel10", ["cvm"])
    p.step(); app.builds.clear()
    p.step()
    assert p.snapshot()["runs"][0]["status"] == "failed"


def test_start_failure_marks_run_failed(make):
    p, cloud, app = make()
    p.enqueue("img-base00001", "rhel10", ["cvm"])
    app.start_build = lambda **kw: (_ for _ in ()).throw(RuntimeError("boom"))
    p._start_build = app.start_build
    p.step()
    r = p.snapshot()["runs"][0]
    assert r["status"] == "failed" and "boom" in r["error"]


def test_retry_only_from_failed_or_rejected(make):
    p, *_ = make()
    rid = p.enqueue("img-base00001", "rhel10", ["cvm"])[0]["run_id"]
    with pytest.raises(pl.PipelineError):
        p.retry(rid)
    with pytest.raises(pl.PipelineError):
        p.retry("nope")


# ── distribution ─────────────────────────────────────────────────────────────
def _released(make, **kw):
    p, cloud, app = make(**kw)
    p.enqueue("img-base00001", "rhel10", ["cvm"])
    p.step(); bid = p.snapshot()["runs"][0]["build_id"]
    return p, cloud, app, bid


def test_no_accounts_means_nothing_is_shared(make):
    p, cloud, app, bid = _released(make, accounts=())
    app.finish(bid); p.step()
    r = p.snapshot()["runs"][0]
    assert r["status"] == "done" and cloud.shared == [] and r["shared_to"] == []
    assert any("nothing shared" in e["msg"] for e in r["events"])


def test_auto_distribute_off_approves_without_sharing(make):
    p, cloud, app, bid = _released(make, auto_distribute=False)
    app.finish(bid); p.step()
    r = p.snapshot()["runs"][0]
    assert r["status"] == "done" and cloud.shared == [] and cloud.annotated


def test_share_failure_then_redistribute(make):
    p, cloud, app, bid = _released(make)
    cloud.fail_share = True
    app.finish(bid); p.step()
    r = p.snapshot()["runs"][0]
    assert r["status"] == "distribution_failed" and "share denied" in r["error"]
    cloud.fail_share = False
    out = p.redistribute(r["run_id"])
    assert out["status"] == "done" and out["error"] is None and out["shared_to"] == ["200050575241"]


def test_sharing_is_idempotent(make):
    p, cloud, app, bid = _released(make, accounts=("200050575241", "200054369397"))
    cloud.already = {"200050575241"}
    app.finish(bid); p.step()
    r = p.snapshot()["runs"][0]
    assert cloud.shared[0][1] == ["200054369397"]                          # only the missing one
    assert r["shared_to"] == ["200050575241", "200054369397"]


def test_rename_failure_does_not_block_release(make):
    p, cloud, app, bid = _released(make)
    cloud.fail_annotate = True
    app.finish(bid); p.step()
    assert p.snapshot()["runs"][0]["status"] == "done" and cloud.shared


# ── tccli adapter ────────────────────────────────────────────────────────────
class Runner:
    def __init__(self, replies):
        self.replies, self.calls = replies, []

    def __call__(self, cmd, env, timeout):
        self.calls.append(cmd)
        action = cmd[2]
        r = self.replies[action]
        r = r.pop(0) if isinstance(r, list) else r
        return (0, json.dumps(r), "") if not isinstance(r, tuple) else r


def test_tccli_list_paginates():
    page1 = {"Response": {"ImageSet": [{"ImageId": f"img-{i:08d}"} for i in range(100)], "TotalCount": 130}}
    page2 = {"Response": {"ImageSet": [{"ImageId": f"img-{i:08d}"} for i in range(100, 130)], "TotalCount": 130}}
    run = Runner({"DescribeImages": [page1, page2]})
    c = pl.TccliImageCloud("ap-singapore", env_provider=lambda: {}, runner=run)
    assert len(c.list_private_images()) == 130
    assert "--Offset" in run.calls[1] and run.calls[1][run.calls[1].index("--Offset") + 1] == "100"


def test_tccli_share_only_missing_in_batches():
    accounts = [str(200000000000 + i) for i in range(25)]
    run = Runner({"DescribeImageSharePermission": {"SharePermissionSet": [{"AccountId": accounts[0]}]},
                  "ModifyImageSharePermission": {}})
    c = pl.TccliImageCloud("ap-singapore", env_provider=lambda: {}, runner=run)
    out = c.share("img-x0000001", accounts)
    assert out["already"] == [accounts[0]] and len(out["shared"]) == 24
    shares = [x for x in run.calls if x[2] == "ModifyImageSharePermission"]
    assert len(shares) == 3                                                # 10 + 10 + 4
    assert "SHARE" in shares[0]


def test_tccli_annotate_truncates_and_errors_surface():
    run = Runner({"ModifyImageAttribute": {}})
    c = pl.TccliImageCloud("ap-singapore", env_provider=lambda: {}, runner=run)
    c.annotate("img-x0000001", "n" * 100, "d" * 400)
    cmd = run.calls[0]
    assert len(cmd[cmd.index("--ImageName") + 1]) == 60
    assert len(cmd[cmd.index("--ImageDescription") + 1]) == 256
    bad = pl.TccliImageCloud("ap-singapore", env_provider=lambda: {}, runner=lambda *a: (1, "", "AuthFailure"))
    with pytest.raises(pl.PipelineError, match="AuthFailure"):
        bad.annotate("img-x0000001", "n", "d")


def test_tccli_credential_failure_is_a_pipeline_error():
    def boom():
        raise OSError("no metadata")
    c = pl.TccliImageCloud("ap-singapore", env_provider=boom, runner=lambda *a: (0, "{}", ""))
    with pytest.raises(pl.PipelineError, match="credential"):
        c.list_private_images()
