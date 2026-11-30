"""What the builder hands to Packer: the base image, the image identity, and the
Satellite settings (which must never appear on the command line)."""
import os

import pytest

import build_runner as br


def test_var_args_carry_base_image_and_identity():
    args = br.packer_var_args("abc123def456", {"preset": "cvm-full", "variant": "cvm", "distro": "rhel10"},
                              "img-base00001")
    pairs = [args[i + 1] for i in range(0, len(args), 2) if args[i] == "-var"]
    assert "source_image_id=img-base00001" in pairs
    assert "cis_build_id=abc123def456" in pairs
    assert "cis_preset=cvm-full" in pairs and "cis_variant=cvm" in pairs and "cis_distro=rhel10" in pairs


def test_var_args_without_meta_still_pass_the_build_id():
    assert br.packer_var_args("b1") == ["-var", "cis_build_id=b1"]


def test_values_are_sanitised_before_reaching_packer_or_the_image():
    args = br.packer_var_args("b1; rm -rf /", {"preset": 'x" y\nz'})
    assert args == ["-var", "cis_build_id=b1__rm_-rf__", "-var", "cis_preset=x__y_z"]

def test_satellite_env_empty_when_not_configured():
    assert br.satellite_pkr_env({}) == {}
    assert br.satellite_pkr_env({"CIS_SATELLITE_URL": "  "}) == {}


def test_satellite_env_maps_to_pkr_var():
    env = br.satellite_pkr_env({
        "CIS_SATELLITE_URL": "sat.internal", "CIS_SATELLITE_ORG": "Acme",
        "CIS_SATELLITE_ACTIVATION_KEY": "s3cret", "CIS_SATELLITE_CLIENT_PACKAGES": "a b",
        "CIS_SATELLITE_REQUIRED": "0", "UNRELATED": "x"})
    assert env == {
        "PKR_VAR_satellite_url": "sat.internal", "PKR_VAR_satellite_org": "Acme",
        "PKR_VAR_satellite_activation_key": "s3cret", "PKR_VAR_satellite_client_packages": "a b",
        "PKR_VAR_satellite_required": "0"}


class FakePopen:
    last = None

    def __init__(self, cmd, **kw):
        FakePopen.last = {"cmd": cmd, "env": kw.get("env")}
        self.stdout = iter(["==> Builds finished.\n", "--> tencentcloud-cvm.x: Image ID: img-newbuild01\n"])
        self.returncode = 0

    def wait(self):
        return 0


@pytest.fixture()
def real_run(tmp_path, monkeypatch):
    """run_build down the non-dry-run path with packer and the metadata service faked."""
    packer_dir = tmp_path / "packer"
    packer_dir.mkdir()
    monkeypatch.setattr(br, "PACKER_DIR", str(packer_dir))
    monkeypatch.setattr(br, "LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(br, "GROUP_VARS_PATH", str(tmp_path / "all.yml"))
    monkeypatch.setattr(br, "POSTBOOT_VALIDATE", False)
    monkeypatch.setattr(br, "refresh_credentials", lambda env: env)
    monkeypatch.setattr(br.subprocess, "Popen", FakePopen)
    os.makedirs(br.LOG_DIR, exist_ok=True)
    for k in br.SATELLITE_ENV:
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


def test_run_build_passes_identity_and_keeps_the_key_off_the_command_line(real_run):
    real_run.setenv("CIS_SATELLITE_URL", "sat.internal")
    real_run.setenv("CIS_SATELLITE_ORG", "Acme")
    real_run.setenv("CIS_SATELLITE_ACTIVATION_KEY", "TOP-SECRET-KEY")
    rec = br.run_build("build00001", "---\nx: 1\n", base_image_id="img-base00001", distro="rhel10",
                       image_meta={"preset": "cvm-full", "variant": "cvm"})
    assert rec["status"] == "succeeded" and rec["image_id"] == "img-newbuild01"
    cmd, env = FakePopen.last["cmd"], FakePopen.last["env"]
    assert "cis_build_id=build00001" in cmd and "cis_variant=cvm" in cmd and "cis_distro=rhel10" in cmd
    assert "source_image_id=img-base00001" in cmd
    assert not any("TOP-SECRET-KEY" in c for c in cmd)                    # never in argv / ps / the log's Running: line
    assert env["PKR_VAR_satellite_activation_key"] == "TOP-SECRET-KEY"
    assert env["PKR_VAR_satellite_url"] == "sat.internal"
    logs = [os.path.join(br.LOG_DIR, f) for f in os.listdir(br.LOG_DIR) if f.endswith(".log")]
    assert logs, "no build log written"
    log = open(logs[0], encoding="utf-8").read()
    assert "TOP-SECRET-KEY" not in log


def test_run_build_without_satellite_sets_no_satellite_env(real_run):
    br.run_build("build00002", "---\nx: 1\n", distro="rhel10")
    env = FakePopen.last["env"]
    assert not any(k.startswith("PKR_VAR_satellite") for k in env)
    assert "cis_build_id=build00002" in FakePopen.last["cmd"]
