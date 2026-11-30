"""pipeline.py - automated image pipeline.

    new base image  ->  one build per variant (regular CVM, TKE-safe)
                    ->  post-boot OpenSCAP verification (done by build_runner)
                    ->  release gate (verified audit + optional minimum score)
                    ->  name/describe the image, share it to the account list

The controller does not run Packer itself. It asks the app to start a build
(the same code path as the UI, so the single-build lock still applies) and polls
the build record. Everything that touches Tencent Cloud goes through an
``ImageCloud`` object, and the build starter / reader are injected, so the whole
flow is unit-testable offline.

Safety defaults:
  * Disabled unless CIS_PIPELINE_ENABLED=1.
  * The first discovery only RECORDS the base images that already exist. Only
    images that appear afterwards trigger builds (CIS_PIPELINE_BUILD_EXISTING=1
    overrides). Nothing is built or shared by surprise when you switch it on.
  * Images are shared only to CIS_SHARE_ACCOUNTS. Empty list = nothing shared.
  * A build that fails the gate is kept (never deleted) and can be approved by
    an operator.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Optional

log = logging.getLogger("cis.pipeline")

HERE = os.path.dirname(os.path.abspath(__file__))

IMG_RE = re.compile(r"^img-[0-9a-z]{6,}$")
UIN_RE = re.compile(r"^\d{6,20}$")

# variant -> preset used to build it, and the short name used in the image name.
VARIANTS = {
    "cvm": {"preset": "cvm-full", "short": "cvm", "label": "Regular CVM"},
    "tke": {"preset": "tke-safe-full", "short": "tke-safe", "label": "TKE-safe"},
}

TERMINAL = ("done", "failed", "rejected", "distribution_failed")


class PipelineError(Exception):
    pass


class BuildBusy(Exception):
    """The app already has a build running (the single build lock is held)."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _env_bool(v: Optional[str], default: bool) -> bool:
    if v is None or str(v).strip() == "":
        return default
    return str(v).strip().lower() in ("1", "true", "yes", "on")


# ── configuration ────────────────────────────────────────────────────────────
@dataclass
class PipelineConfig:
    enabled: bool = False
    interval: int = 300                       # seconds between base-image scans
    variants: tuple = ("cvm", "tke")          # build order
    base_tag_key: str = "cis-role"            # tag cis-role=base-rhel9|base-rhel10
    base_name_prefix: str = "base-rhel"       # or an image name base-rhel9... / base-rhel10...
    min_score: Optional[float] = None         # None = only require a verified audit
    share_accounts: tuple = ()
    auto_distribute: bool = True
    build_existing: bool = False
    store_path: str = os.path.join(HERE, "pipeline_store.json")
    region: str = "ap-singapore"
    invalid_accounts: tuple = field(default_factory=tuple)

    @classmethod
    def from_env(cls, env=None) -> "PipelineConfig":
        e = os.environ if env is None else env
        variants = tuple(v.strip() for v in (e.get("CIS_PIPELINE_VARIANTS") or "cvm,tke").split(",")
                         if v.strip() in VARIANTS)
        accounts, bad = [], []
        for a in (e.get("CIS_SHARE_ACCOUNTS") or "").split(","):
            a = a.strip()
            if not a:
                continue
            (accounts if UIN_RE.match(a) else bad).append(a)
        if bad:
            log.warning("ignoring invalid CIS_SHARE_ACCOUNTS entries: %s", bad)
        ms = (e.get("CIS_RELEASE_MIN_SCORE") or "").strip()
        try:
            min_score = float(ms) if ms else None
        except ValueError:
            log.warning("CIS_RELEASE_MIN_SCORE=%r is not a number; ignoring", ms)
            min_score = None
        try:
            interval = max(30, int(e.get("CIS_PIPELINE_INTERVAL") or 300))
        except ValueError:
            interval = 300
        return cls(
            enabled=_env_bool(e.get("CIS_PIPELINE_ENABLED"), False),
            interval=interval,
            variants=variants or ("cvm", "tke"),
            base_tag_key=(e.get("CIS_PIPELINE_BASE_TAG_KEY") or "cis-role").strip(),
            base_name_prefix=(e.get("CIS_PIPELINE_BASE_NAME_PREFIX") or "base-rhel").strip(),
            min_score=min_score,
            share_accounts=tuple(accounts),
            auto_distribute=_env_bool(e.get("CIS_PIPELINE_AUTO_DISTRIBUTE"), True),
            build_existing=_env_bool(e.get("CIS_PIPELINE_BUILD_EXISTING"), False),
            store_path=e.get("CIS_PIPELINE_STORE") or os.path.join(HERE, "pipeline_store.json"),
            region=e.get("TENCENTCLOUD_REGION") or "ap-singapore",
            invalid_accounts=tuple(bad),
        )

    def public(self) -> dict:
        return {
            "enabled": self.enabled, "interval_seconds": self.interval,
            "variants": list(self.variants), "base_tag": f"{self.base_tag_key}=base-rhel9|base-rhel10",
            "base_name_prefix": self.base_name_prefix, "min_score": self.min_score,
            "share_accounts": list(self.share_accounts), "auto_distribute": self.auto_distribute,
            "build_existing": self.build_existing, "region": self.region,
        }


# ── base-image classification ────────────────────────────────────────────────
def base_distro(image: dict, cfg: PipelineConfig) -> Optional[str]:
    """'rhel9' / 'rhel10' if this private image is a pipeline base image, else None.

    A base image is either tagged <base_tag_key>=base-rhel9|base-rhel10 or named
    <base_name_prefix>9... / <base_name_prefix>10... ."""
    for t in image.get("Tags") or []:
        if t.get("Key") == cfg.base_tag_key:
            m = re.fullmatch(r"base-rhel(9|10)", str(t.get("Value", "")).strip())
            if m:
                return "rhel" + m.group(1)
    m = re.match(re.escape(cfg.base_name_prefix) + r"(9|10)(?!\d)", image.get("ImageName") or "")
    return ("rhel" + m.group(1)) if m else None


# ── release gate ─────────────────────────────────────────────────────────────
def evaluate_gate(build: dict, min_score: Optional[float], dry_run: bool = False) -> tuple[bool, str]:
    """Should this finished build be released?

    Requires the post-boot (rebooted-image) OpenSCAP audit to exist. If a minimum
    score is configured the verified score must reach it."""
    if dry_run:
        return True, "dry-run: gate skipped"
    v = build.get("audit_verified") or {}
    if not (v.get("verified") and v.get("available")):
        return False, v.get("error") or v.get("note") or "no verified post-boot OpenSCAP audit"
    score = v.get("score")
    if min_score is not None:
        if score is None:
            return False, "verified audit has no score"
        if score < min_score:
            return False, f"verified score {score} is below the minimum {min_score}"
    return True, f"verified score {score}"


def build_finished(build: dict) -> bool:
    """A build record is final only when finished_at is set (build_runner sets
    status=succeeded before the post-boot validation has run)."""
    st = build.get("status")
    if st in ("failed", "canceled"):
        return True
    return st == "succeeded" and bool(build.get("finished_at"))


# ── cloud adapter ────────────────────────────────────────────────────────────
class ImageCloud:
    """The three Tencent Cloud operations the pipeline needs."""

    def list_private_images(self) -> list[dict]:
        raise NotImplementedError

    def annotate(self, image_id: str, name: str, description: str) -> None:
        raise NotImplementedError

    def share(self, image_id: str, accounts: list[str]) -> dict:
        """Share with every account in the list that does not have it yet.
        Returns {"shared": [...], "already": [...]}."""
        raise NotImplementedError


class DryRunCloud(ImageCloud):
    """No cloud access: lists nothing, records what it was asked to do."""

    def __init__(self):
        self.calls: list[tuple] = []

    def list_private_images(self):
        return []

    def annotate(self, image_id, name, description):
        self.calls.append(("annotate", image_id, name, description))

    def share(self, image_id, accounts):
        self.calls.append(("share", image_id, list(accounts)))
        return {"shared": list(accounts), "already": []}


class TccliImageCloud(ImageCloud):
    """tccli on the builder, using the builder CAM role's temporary credentials."""

    def __init__(self, region: str, env_provider: Optional[Callable[[], dict]] = None,
                 runner: Optional[Callable] = None):
        self.region = region
        self._env_provider = env_provider or self._default_env
        self._runner = runner or self._default_runner

    @staticmethod
    def _default_env() -> dict:
        import build_runner
        env = dict(os.environ)
        build_runner.refresh_credentials(env)
        return env

    @staticmethod
    def _default_runner(cmd, env, timeout):
        try:
            p = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=timeout)
        except FileNotFoundError:
            return 127, "", "tccli not found on PATH"
        except subprocess.TimeoutExpired:
            return 124, "", "tccli timed out"
        return p.returncode, p.stdout, p.stderr

    def _call(self, action: str, params: dict, timeout: int = 90) -> dict:
        try:
            env = self._env_provider()
        except Exception as e:  # noqa: BLE001
            raise PipelineError(f"credential refresh failed: {e}") from e
        cmd = ["tccli", "cvm", action, "--region", self.region, "--output", "json"]
        for k, v in params.items():
            cmd += [f"--{k}", v if isinstance(v, str) else json.dumps(v)]
        rc, out, err = self._runner(cmd, env, timeout)
        if rc != 0:
            raise PipelineError(f"{action} failed: {(err or out).strip()[:300]}")
        try:
            doc = json.loads(out or "{}")
        except json.JSONDecodeError as e:
            raise PipelineError(f"{action} returned non-JSON: {out[:200]}") from e
        return doc.get("Response", doc)

    def list_private_images(self) -> list[dict]:
        images, offset = [], 0
        while True:
            r = self._call("DescribeImages", {
                "Filters": [{"Name": "image-type", "Values": ["PRIVATE_IMAGE"]}],
                "Offset": offset, "Limit": 100})
            batch = r.get("ImageSet") or []
            images += batch
            offset += len(batch)
            if not batch or offset >= int(r.get("TotalCount") or 0):
                return images

    def annotate(self, image_id, name, description):
        self._call("ModifyImageAttribute", {
            "ImageId": image_id, "ImageName": name[:60],
            "ImageDescription": description[:256]})

    def share(self, image_id, accounts):
        cur = self._call("DescribeImageSharePermission", {"ImageId": image_id})
        have = {str(s.get("AccountId")) for s in (cur.get("SharePermissionSet") or [])}
        todo = [a for a in accounts if a not in have]
        for i in range(0, len(todo), 10):
            self._call("ModifyImageSharePermission", {
                "ImageId": image_id, "AccountIds": todo[i:i + 10], "Permission": "SHARE"})
        return {"shared": todo, "already": [a for a in accounts if a in have]}


# ── store ────────────────────────────────────────────────────────────────────
class Store:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()

    def load(self) -> dict:
        with self._lock:
            if not os.path.exists(self.path):
                return {"seeded": False, "seen": {}, "runs": {}}
            with open(self.path, encoding="utf-8-sig") as f:
                d = json.load(f)
            d.setdefault("seen", {}); d.setdefault("runs", {}); d.setdefault("seeded", False)
            return d

    def save(self, d: dict) -> None:
        with self._lock:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, indent=2)
            os.replace(tmp, self.path)


# ── the controller ───────────────────────────────────────────────────────────
class Pipeline:
    def __init__(self, cfg: PipelineConfig, cloud: ImageCloud,
                 start_build: Callable[..., dict], get_build: Callable[[str], Optional[dict]],
                 *, dry_run: bool = False):
        """start_build(preset=, distro=, base_image_id=, label=) -> {"build_id": ...}
        and raises BuildBusy if the app's build lock is held.
        get_build(build_id) -> the build record or None."""
        self.cfg = cfg
        self.cloud = cloud
        self._start_build = start_build
        self._get_build = get_build
        self.dry_run = dry_run
        self.store = Store(cfg.store_path)
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # -- discovery ------------------------------------------------------------
    def discover(self) -> dict:
        """Scan private images for new base images and queue their builds."""
        with self._lock:
            images = self.cloud.list_private_images()
            d = self.store.load()
            first = not d["seeded"]
            queued, baselined = [], []
            for img in images:
                distro = base_distro(img, self.cfg)
                iid = img.get("ImageId")
                if not distro or not iid or iid in d["seen"]:
                    continue
                if img.get("ImageState") not in (None, "NORMAL"):
                    continue          # still importing; look again next time
                if first and not self.cfg.build_existing:
                    d["seen"][iid] = {"at": _now(), "distro": distro, "action": "baseline"}
                    baselined.append(iid)
                    continue
                d["seen"][iid] = {"at": _now(), "distro": distro, "action": "queued"}
                for run in self._new_runs(d, iid, distro, self.cfg.variants):
                    queued.append(run["run_id"])
            d["seeded"] = True
            self.store.save(d)
            if queued:
                self._wake.set()
            return {"queued_runs": queued, "baselined_images": baselined}

    def enqueue(self, base_image_id: str, distro: str, variants=None) -> list[dict]:
        """Queue builds for a base image by hand (UI/API)."""
        if not IMG_RE.match(base_image_id or ""):
            raise PipelineError(f"invalid image id: {base_image_id!r}")
        if distro not in ("rhel9", "rhel10"):
            raise PipelineError(f"unsupported distro {distro!r}")
        vs = tuple(variants or self.cfg.variants)
        bad = [v for v in vs if v not in VARIANTS]
        if bad:
            raise PipelineError(f"unknown variant(s): {bad}")
        with self._lock:
            d = self.store.load()
            d["seen"].setdefault(base_image_id, {"at": _now(), "distro": distro, "action": "manual"})
            runs = self._new_runs(d, base_image_id, distro, vs)
            self.store.save(d)
            self._wake.set()
            return runs

    def _new_runs(self, d: dict, base_image_id: str, distro: str, variants) -> list[dict]:
        out = []
        for v in variants:
            run_id = uuid.uuid4().hex[:10]
            run = {
                "run_id": run_id, "base_image_id": base_image_id, "distro": distro,
                "variant": v, "preset": VARIANTS[v]["preset"], "status": "queued",
                "build_id": None, "image_id": None, "image_name": None, "score": None,
                "gate": None, "shared_to": [], "error": None,
                "created_at": _now(), "updated_at": _now(), "events": [],
            }
            self._event(run, f"queued {VARIANTS[v]['label']} build on {base_image_id}")
            d["runs"][run_id] = run
            out.append(run)
        return out

    # -- state machine --------------------------------------------------------
    def step(self) -> bool:
        """Advance at most one run. Returns True if something changed."""
        with self._lock:
            d = self.store.load()
            runs = sorted(d["runs"].values(), key=lambda r: r["created_at"])
            active = next((r for r in runs if r["status"] == "building"), None)
            if active:
                changed = self._poll_build(active)
            else:
                nxt = next((r for r in runs if r["status"] == "queued"), None)
                if not nxt:
                    return False
                changed = self._start(nxt)
                active = nxt
            if changed:
                active["updated_at"] = _now()
                d["runs"][active["run_id"]] = active
                self.store.save(d)
            return changed

    def _start(self, run: dict) -> bool:
        try:
            res = self._start_build(
                preset=run["preset"], distro=run["distro"],
                base_image_id=run["base_image_id"],
                label=f"pipeline {run['variant']} {run['distro']} {run['base_image_id']}")
        except BuildBusy:
            return False                      # try again later; still queued
        except Exception as e:  # noqa: BLE001
            run["status"], run["error"] = "failed", f"could not start build: {e}"
            self._event(run, run["error"])
            return True
        run["status"], run["build_id"] = "building", res["build_id"]
        self._event(run, f"build {res['build_id']} started")
        return True

    def _poll_build(self, run: dict) -> bool:
        b = self._get_build(run["build_id"])
        if b is None:
            run["status"], run["error"] = "failed", f"build record {run['build_id']} not found"
            self._event(run, run["error"])
            return True
        if not build_finished(b):
            return False
        if b.get("status") != "succeeded":
            run["status"] = "failed"
            run["error"] = b.get("reason") or b.get("error") or f"build {b.get('status')}"
            self._event(run, f"build {b.get('status')}: {run['error']}")
            return True
        if not b.get("image_id"):
            run["status"], run["error"] = "failed", "build succeeded but produced no image id"
            self._event(run, run["error"])
            return True
        run["image_id"] = b["image_id"]
        run["score"] = (b.get("audit_verified") or {}).get("score")
        ok, why = evaluate_gate(b, self.cfg.min_score, self.dry_run)
        run["gate"] = {"passed": ok, "reason": why, "at": _now()}
        if not ok:
            run["status"] = "rejected"
            self._event(run, f"release gate rejected {run['image_id']}: {why}")
            return True
        self._event(run, f"release gate passed ({why})")
        self._release(run, b)
        return True

    def _release(self, run: dict, build: dict) -> None:
        """Name the image, then share it. Runs after the gate passed."""
        run["status"] = "approved"
        run["image_name"] = self.image_name(run, build)
        try:
            self.cloud.annotate(run["image_id"], run["image_name"], self.image_description(run, build))
            self._event(run, f"image named {run['image_name']}")
        except Exception as e:  # noqa: BLE001   naming is cosmetic; never block the release
            self._event(run, f"could not rename the image (continuing): {e}")
        if not self.cfg.auto_distribute:
            run["status"] = "done"
            self._event(run, "auto-distribute is off; image is approved but not shared")
            return
        self._distribute(run)

    def _distribute(self, run: dict) -> None:
        accounts = list(self.cfg.share_accounts)
        if not accounts:
            run["status"] = "done"
            self._event(run, "no CIS_SHARE_ACCOUNTS configured; nothing shared")
            return
        try:
            r = self.cloud.share(run["image_id"], accounts)
        except Exception as e:  # noqa: BLE001
            run["status"], run["error"] = "distribution_failed", str(e)
            self._event(run, f"sharing failed: {e}")
            return
        run["shared_to"] = sorted(set(run.get("shared_to") or []) | set(r.get("shared", [])) | set(r.get("already", [])))
        run["status"], run["error"] = "done", None
        self._event(run, f"shared to {len(run['shared_to'])} account(s)")

    # -- naming ---------------------------------------------------------------
    @staticmethod
    def image_name(run: dict, build: dict) -> str:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
        return f"cis-{VARIANTS[run['variant']]['short']}-{run['distro']}-{stamp}-{str(build.get('build_id') or run['run_id'])[:8]}"

    @staticmethod
    def image_description(run: dict, build: dict) -> str:
        return (f"cis-build={build.get('build_id')}; base={run['base_image_id']}; preset={run['preset']}; "
                f"variant={run['variant']}; score={run.get('score')}; distro={run['distro']}")

    # -- operator actions -----------------------------------------------------
    def retry(self, run_id: str) -> dict:
        """Queue a fresh build for a failed or rejected run."""
        return self._mutate(run_id, ("failed", "rejected"), "queued",
                            "retry requested", reset=True)

    def approve(self, run_id: str) -> dict:
        """Operator override: release a run the gate rejected."""
        with self._lock:
            d = self.store.load()
            run = self._get(d, run_id)
            if run["status"] != "rejected" or not run.get("image_id"):
                raise PipelineError(f"run {run_id} is {run['status']}; only a rejected run with an image can be approved")
            self._event(run, "operator approved a gate-rejected image")
            build = self._get_build(run["build_id"]) or {"build_id": run["build_id"]}
            self._release(run, build)
            run["updated_at"] = _now()
            d["runs"][run_id] = run
            self.store.save(d)
            return run

    def redistribute(self, run_id: str) -> dict:
        """Share again (new account list, or after a sharing failure)."""
        with self._lock:
            d = self.store.load()
            run = self._get(d, run_id)
            if run["status"] not in ("done", "distribution_failed") or not run.get("image_id"):
                raise PipelineError(f"run {run_id} is {run['status']}; nothing to distribute")
            self._distribute(run)
            run["updated_at"] = _now()
            d["runs"][run_id] = run
            self.store.save(d)
            return run

    def _mutate(self, run_id, allowed, new_status, msg, reset=False) -> dict:
        with self._lock:
            d = self.store.load()
            run = self._get(d, run_id)
            if run["status"] not in allowed:
                raise PipelineError(f"run {run_id} is {run['status']}; allowed: {', '.join(allowed)}")
            run["status"] = new_status
            if reset:
                run.update(build_id=None, image_id=None, image_name=None, score=None,
                           gate=None, error=None)
            self._event(run, msg)
            run["updated_at"] = _now()
            d["runs"][run_id] = run
            self.store.save(d)
            self._wake.set()
            return run

    @staticmethod
    def _get(d: dict, run_id: str) -> dict:
        run = d["runs"].get(run_id)
        if not run:
            raise PipelineError(f"no such run: {run_id}")
        return run

    @staticmethod
    def _event(run: dict, msg: str) -> None:
        run.setdefault("events", []).append({"at": _now(), "msg": msg})
        run["events"] = run["events"][-50:]
        log.info("run %s: %s", run.get("run_id"), msg)

    # -- views ----------------------------------------------------------------
    def snapshot(self, limit: int = 100) -> dict:
        d = self.store.load()
        runs = sorted(d["runs"].values(), key=lambda r: r["created_at"], reverse=True)[:limit]
        return {"config": self.cfg.public(), "running": self.is_running(),
                "base_images_seen": len(d["seen"]), "runs": runs}

    # -- background loop ------------------------------------------------------
    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self) -> None:
        if self.is_running() or not self.cfg.enabled:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="cis-pipeline", daemon=True)
        self._thread.start()
        log.info("pipeline started (every %ss, variants=%s)", self.cfg.interval, ",".join(self.cfg.variants))

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def _loop(self) -> None:
        next_scan = 0.0
        while not self._stop.is_set():
            progressed = False
            try:
                if time.time() >= next_scan:
                    self.discover()
                    next_scan = time.time() + self.cfg.interval
                progressed = self.step()
            except Exception:  # noqa: BLE001   one bad pass must not kill the loop
                log.exception("pipeline pass failed")
            self._wake.wait(2 if progressed else 15)
            self._wake.clear()
