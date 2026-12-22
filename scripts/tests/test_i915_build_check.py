#!/usr/bin/env python3
"""Offline checks for the host driver build check; no downloads, no compiler."""

import importlib.util
import json
import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
ROOT = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))

REGISTRY = "https://download.proxmox.com/debian/pve?suite=trixie&components=pve-no-subscription&binaryArch=amd64"
PIN = '# renovate: datasource=deb depName=proxmox-kernel-7.0 registryUrl=%s\ni915_sriov_pinned_kernel: "7.0.14-29-pve"\n'
SETTINGS = 'i915_sriov_version: "2026.11.26"\n\n# The kernel the host boots.\n' + PIN % REGISTRY
INDEX = """Package: proxmox-headers-7.0.14-29-pve
Version: 7.0.14-29
Filename: dists/trixie/pve-no-subscription/binary-amd64/proxmox-headers-7.0.14-29-pve_7.0.14-29_amd64.deb
SHA256: %s

Package: proxmox-headers-7.0.14-36-pve
Version: 7.0.14-36
Filename: dists/trixie/pve-no-subscription/binary-amd64/proxmox-headers-7.0.14-36-pve_7.0.14-36_amd64.deb
SHA256: %s
""" % ("a" * 64, "b" * 64)
CHECK = "Build the host driver against the pinned kernel"


class TestBuildCheck(unittest.TestCase):
    def setUp(self):
        path = SCRIPTS / "i915_build_check.py"
        self.assertTrue(path.is_file(), "The host driver build check has not been implemented")
        spec = importlib.util.spec_from_file_location("i915_build_check", path)
        self.check = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.check)

    def test_settings_give_driver_kernel_and_index_urls(self):
        self.assertEqual(self.check.read_settings(SETTINGS), {
            "driver": "2026.11.26",
            "kernel": "7.0.14-29-pve",
            "index_url": "https://download.proxmox.com/debian/pve/dists/trixie/pve-no-subscription/binary-amd64/Packages.gz",
            "pool_url": "https://download.proxmox.com/debian/pve",
        })

    def test_settings_without_one_pin_or_registry_fail(self):
        driver = 'i915_sriov_version: "2026.11.26"\n'
        for name, text in (
            ("no pin", driver),
            ("pin twice", SETTINGS + 'i915_sriov_pinned_kernel: "7.0.14-36-pve"\n'),
            ("no driver", PIN % REGISTRY),
            ("comment without registryUrl", driver + '# renovate: datasource=deb depName=proxmox-kernel-7.0\ni915_sriov_pinned_kernel: "7.0.14-29-pve"\n'),
            ("comment not above the pin", driver + PIN.split("\n")[0] % REGISTRY + '\n\ni915_sriov_pinned_kernel: "7.0.14-29-pve"\n'),
            ("registryUrl without suite", driver + PIN % REGISTRY.replace("suite=trixie&", "")),
        ):
            with self.subTest(name), self.assertRaises(ValueError):
                self.check.read_settings(text)

    def test_repository_settings_parse(self):
        settings = self.check.read_settings((ROOT / "group_vars/proxmox_hosts/i915_sriov.yml").read_text())
        self.assertRegex(settings["kernel"], r"^[0-9][0-9.]*-[0-9]+-pve$")
        self.assertEqual(
            settings["index_url"],
            "https://download.proxmox.com/debian/pve/dists/trixie/pve-no-subscription/binary-amd64/Packages.gz",
        )

    def test_find_package_returns_filename_and_hash(self):
        self.assertEqual(self.check.find_package(INDEX, "proxmox-headers-7.0.14-29-pve"), (
            "dists/trixie/pve-no-subscription/binary-amd64/proxmox-headers-7.0.14-29-pve_7.0.14-29_amd64.deb",
            "a" * 64,
        ))

    def test_find_package_missing_or_duplicate_fails(self):
        doubled = INDEX + "\n" + INDEX.split("\n\n")[0] + "\n"
        for name, index in (("proxmox-headers-7.0.14-40-pve", INDEX), ("proxmox-headers-7.0.14-29-pve", doubled)):
            with self.subTest(name), self.assertRaisesRegex(ValueError, name):
                self.check.find_package(index, name)

    def test_failure_report_tells_driver_errors_from_toolchain_faults(self):
        compiler = "make: Entering\n/w/source/xe/x.c:9:5: error: implicit declaration of 'f'\nmake: *** Error 2\n"
        modpost = 'ERROR: modpost: "f" [/w/source/drivers/gpu/drm/i915/i915.ko] undefined!\n'
        loader = "gendwarfksyms: error while loading shared libraries: libdw.so.1: cannot open shared object file\n"
        self.assertEqual(self.check.failure_report(compiler), ["/w/source/xe/x.c:9:5: error: implicit declaration of 'f'"])
        self.assertEqual(self.check.failure_report(modpost), [modpost.strip()])
        report = self.check.failure_report(loader)
        self.assertIn(loader.strip(), report[0])
        self.assertIn("CI toolchain", report[-1])

    def test_compiler_warning_only_when_ci_and_kernel_compilers_differ(self):
        gcc = "gcc (Debian 14.2.0-19) 14.2.0"
        # include/config/auto.conf leaves string values unquoted (as in proxmox-headers-7.0.14-29-pve).
        conf = 'CONFIG_CC_IS_GCC=y\nCONFIG_CC_VERSION_TEXT=gcc (Debian 14.2.0-19) 14.2.0\nCONFIG_GCC_VERSION=140200\n'
        self.assertIsNone(self.check.compiler_warning(gcc, conf))
        newer = self.check.compiler_warning("gcc (Debian 14.2.0-20) 14.2.0", conf)
        self.assertIn("14.2.0-20", newer)
        self.assertIn("14.2.0-19", newer)
        self.assertIsNotNone(self.check.compiler_warning(gcc, "CONFIG_CC_IS_GCC=y\n"))

    def test_build_check_is_required_by_the_versioned_policy(self):
        policy = json.loads((ROOT / ".github/required-status-checks.json").read_text())
        self.assertIn(CHECK, {check["context"] for check in policy["checks"]})
        workflow = (ROOT / ".github/workflows/i915-compat.yml").read_text()
        self.assertIn("name: " + CHECK, workflow)
        self.assertIn("python3 scripts/i915_build_check.py", workflow)


if __name__ == "__main__":
    unittest.main()
