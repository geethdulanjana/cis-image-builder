"""The regular-CVM preset must carry NO Kubernetes exceptions, and the TKE
presets must be unchanged by adding it."""
import pytest
import yaml  # PyYAML is a dependency of ansible; installed with the test venv

import vars_generator as vg


def _vars(preset, distro):
    return yaml.safe_load(vg.generate(preset=preset, distro=distro))


@pytest.mark.parametrize("distro,prefix", [("rhel10", "rhel10cis"), ("rhel9", "rhel9cis")])
def test_cvm_full_has_no_tke_exceptions(distro, prefix):
    v = _vars("cvm-full", distro)
    # Every Kubernetes lever is absent, so the role defaults apply.
    for k in ("is_router", "ipv6_required", "firewall", "selinux_enforce",
              "selinux_pol", "selinux_disable", "rule_1_1_2_4_2", "rule_1_1_2_4_3"):
        assert f"{prefix}_{k}" not in v, f"{prefix}_{k} must not be set for a CVM"


@pytest.mark.parametrize("distro,prefix", [("rhel10", "rhel10cis"), ("rhel9", "rhel9cis")])
def test_cvm_full_enables_everything(distro, prefix):
    v = _vars("cvm-full", distro)
    assert v["cis_distro"] == distro
    for n in range(1, 8):
        assert v[f"{prefix}_section{n}"] is True
    assert v[f"{prefix}_level_1"] is True and v[f"{prefix}_level_2"] is True


@pytest.mark.parametrize("distro,prefix", [("rhel10", "rhel10cis"), ("rhel9", "rhel9cis")])
def test_cvm_full_keeps_only_cloud_image_exceptions_and_build_safety(distro, prefix):
    v = _vars("cvm-full", distro)
    assert v[f"{prefix}_set_boot_pass"] is False          # needs a secret
    assert v[f"{prefix}_enable_repogpg"] is False         # cloud/Satellite repo metadata is unsigned
    assert v[f"{prefix}_rule_5_1_20"] is False            # Packer disables root SSH as the last step
    assert v["skip_reboot"] is True                       # Packer does the reboot


def test_cvm_uses_its_own_authselect_profile_name():
    assert _vars("cvm-full", "rhel10")["rhel10cis_authselect_custom_profile_name"] == "cis_cvm_hardened"


def test_tke_presets_are_unchanged():
    v = _vars("tke-safe-full", "rhel10")
    assert v["rhel10cis_authselect_custom_profile_name"] == "cis_tke_hardened"
    assert v["rhel10cis_is_router"] is True
    assert v["rhel10cis_firewall"] is None                # YAML null, not the string 'none'
    assert v["rhel10cis_selinux_enforce"] == "permissive"
    assert v["rhel10cis_rule_1_1_2_4_2"] is False and v["rhel10cis_rule_1_1_2_4_3"] is False


def test_cvm_and_tke_differ_only_where_expected():
    cvm, tke = _vars("cvm-full", "rhel10"), _vars("tke-safe-full", "rhel10")
    only_tke = set(tke) - set(cvm)
    assert only_tke == {
        "rhel10cis_is_router", "rhel10cis_ipv6_required", "rhel10cis_firewall",
        "rhel10cis_selinux_enforce", "rhel10cis_selinux_pol", "rhel10cis_selinux_disable",
        "rhel10cis_rule_1_1_2_4_2", "rhel10cis_rule_1_1_2_4_3",
    }
    # ...and nothing the CVM sets is missing from the TKE variant except the profile name.
    assert set(cvm) - set(tke) == set()
    assert cvm["rhel10cis_authselect_custom_profile_name"] != tke["rhel10cis_authselect_custom_profile_name"]
