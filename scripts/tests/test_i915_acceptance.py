#!/usr/bin/env python3
"""Offline acceptance-evidence checks; no SSH, Kubernetes or GPU access."""

import copy
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))


def snapshot(masters=("kube-master-01",)):
    machines = {}
    for index, name in enumerate(("pve", *masters, "kube-worker-01", "kube-worker-02"), 1):
        machines[name] = {
            "node_name": name,
            "boot_id": f"00000000-0000-4000-8000-{index:012d}",
            "machine_id": f"{index:032x}",
            "kernel": "6.17.13-13-pve" if name == "pve" else "6.12.107+deb13-amd64",
            "module": "2026.09.14-sriov" if name == "pve" else "2026.03.05.7-sriov",
            "gpu_hangs": 0,
            "xelp_enable_ccs": "1",
            "render_gids": [992],
        }
    for name in masters:
        # What a live master reports: no GPU, so no i915 module, CCS parameter or render node.
        machines[name].update(module="", xelp_enable_ccs="", render_gids=[])
    return {
        "schema": 1,
        "expected": {
            "host_version": "2026.09.14",
            "host_kernel": "6.17.13-13-pve",
            "guest_version": "2026.03.05.7",
            "guest_kernel_series": "6.12",
        },
        "inventory": {
            "hosts": ["pve"],
            "masters": list(masters),
            "workers": ["kube-worker-01", "kube-worker-02"],
        },
        "machines": machines,
        "cluster_nodes": [*masters, "kube-worker-01", "kube-worker-02"],
    }


def probes(state):
    return [
        {
            "node": state["machines"][name]["node_name"],
            "kernel": state["machines"][name]["kernel"],
            "module": state["machines"][name]["module"],
            "boot_id": state["machines"][name]["boot_id"],
            "uid": 1000,
            "frames": {
                "h264_low_power": 30,
                "hevc_low_power": 30,
                "hdr_decode_tonemap_encode": 30,
                "hdr_opencl_tonemap_encode": 30,
            },
        }
        for name in state["inventory"]["workers"]
    ]


def hangs(state):
    return {name: state["machines"][name]["gpu_hangs"] for name in state["inventory"]["workers"]}


def after_reboot(before):
    result = copy.deepcopy(before)
    for index, item in enumerate(result["machines"].values(), 1):
        item["boot_id"] = f"11111111-1111-4111-8111-{index:012d}"
    return result


class TestAcceptance(unittest.TestCase):
    def setUp(self):
        path = SCRIPTS / "i915_acceptance.py"
        self.assertTrue(path.is_file(), "The runtime evidence validator has not been implemented")
        spec = importlib.util.spec_from_file_location("i915_acceptance", path)
        self.runtime = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.runtime)

    def test_current_stack_does_not_claim_a_verified_reboot(self):
        state = snapshot()
        report = self.runtime.build_report(state, probes(state), hangs(state))
        self.assertEqual(report["mode"], "current-stack")
        self.assertFalse(report["fresh_boots_verified"])
        self.assertEqual(report["workers"], ["kube-worker-01", "kube-worker-02"])

    def test_post_reboot_requires_fresh_boots_and_all_gpu_checks(self):
        before = snapshot()
        before["machines"]["pve"]["module"] = "2026.08.12.1-sriov"
        after = after_reboot(before)
        after["machines"]["pve"]["module"] = "2026.09.14-sriov"
        report = self.runtime.build_report(after, probes(after), hangs(after), before)
        self.assertEqual(report["mode"], "post-reboot")
        self.assertTrue(report["fresh_boots_verified"])

    def test_one_stale_boot_blocks_acceptance(self):
        before = snapshot()
        for name in before["machines"]:
            with self.subTest(name=name):
                after = after_reboot(before)
                after["machines"][name]["boot_id"] = before["machines"][name]["boot_id"]
                with self.assertRaisesRegex(ValueError, "boot"):
                    self.runtime.build_report(after, probes(after), hangs(after), before)

    def test_wrong_loaded_host_driver_is_rejected(self):
        state = snapshot()
        state["machines"]["pve"]["module"] = "2026.09.16-sriov"
        with self.assertRaisesRegex(ValueError, "driver|module"):
            self.runtime.validate_snapshot(state)

    def test_known_bad_target_cannot_be_accepted(self):
        state = snapshot()
        state["expected"]["host_version"] = "2026.09.16"
        state["machines"]["pve"]["module"] = "2026.09.16-sriov"
        with self.assertRaisesRegex(ValueError, "blocked|Blocked"):
            self.runtime.validate_snapshot(state)

    def test_wrong_host_kernel_is_rejected(self):
        state = snapshot()
        state["machines"]["pve"]["kernel"] = "6.17.13-12-pve"
        with self.assertRaisesRegex(ValueError, "kernel"):
            self.runtime.validate_snapshot(state)

    def test_wrong_guest_driver_or_kernel_is_rejected(self):
        for field, value in (("module", "2026.03.05.6-sriov"), ("kernel", "6.120.1")):
            with self.subTest(field=field):
                state = snapshot()
                state["machines"]["kube-worker-02"][field] = value
                with self.assertRaises(ValueError):
                    self.runtime.validate_snapshot(state)

    def test_missing_machine_or_empty_worker_inventory_is_rejected(self):
        missing = snapshot()
        del missing["machines"]["kube-worker-02"]
        empty = snapshot()
        empty["inventory"]["workers"] = []
        for state in (missing, empty):
            with self.subTest(state=state), self.assertRaises(ValueError):
                self.runtime.validate_snapshot(state)

    def test_changed_machine_identity_is_not_a_driver_reboot(self):
        before = snapshot()
        after = after_reboot(before)
        after["machines"]["kube-worker-02"]["machine_id"] = "f" * 32
        with self.assertRaisesRegex(ValueError, "machine"):
            self.runtime.build_report(after, probes(after), hangs(after), before)

    def test_different_target_from_deployment_evidence_is_rejected(self):
        before = snapshot()
        after = after_reboot(before)
        after["expected"]["host_version"] = "2026.09.15"
        after["machines"]["pve"]["module"] = "2026.09.15-sriov"
        with self.assertRaisesRegex(ValueError, "target|expected"):
            self.runtime.build_report(after, probes(after), hangs(after), before)

    def test_missing_or_duplicate_worker_probe_is_rejected(self):
        state = snapshot()
        results = probes(state)
        for bad in (results[:1], [results[0], results[0]]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.runtime.build_report(state, bad, hangs(state))

    def test_zero_frames_or_missing_codec_is_not_success(self):
        state = snapshot()
        for check in probes(state)[0]["frames"]:
            with self.subTest(check=check):
                results = probes(state)
                results[0]["frames"][check] = 0
                with self.assertRaisesRegex(ValueError, "frame"):
                    self.runtime.build_report(state, results, hangs(state))
        results = probes(state)
        del results[0]["frames"]["hdr_decode_tonemap_encode"]
        with self.assertRaises(ValueError):
            self.runtime.build_report(state, results, hangs(state))

    def test_probe_must_match_the_observed_node_boot_and_nonroot_user(self):
        state = snapshot()
        for field, value in (("boot_id", "stale"), ("kernel", "6.12.1"), ("module", "wrong"), ("uid", 0)):
            with self.subTest(field=field):
                results = probes(state)
                results[0][field] = value
                with self.assertRaises(ValueError):
                    self.runtime.build_report(state, results, hangs(state))

    def test_gpu_hang_during_the_probe_blocks_acceptance(self):
        state = snapshot()
        state["machines"]["kube-worker-01"]["gpu_hangs"] = 2
        report = self.runtime.build_report(state, probes(state), hangs(state))
        self.assertEqual(report["gpu_hangs_after"]["kube-worker-01"], 2)
        grown = hangs(state)
        grown["kube-worker-01"] = 3
        with self.assertRaisesRegex(ValueError, "GPU HANG"):
            self.runtime.build_report(state, probes(state), grown)

    def test_missing_hang_or_ccs_evidence_is_rejected(self):
        state = snapshot()
        partial = hangs(state)
        del partial["kube-worker-02"]
        with self.assertRaisesRegex(ValueError, "hang"):
            self.runtime.build_report(state, probes(state), partial)
        for field in ("gpu_hangs", "xelp_enable_ccs"):
            with self.subTest(field=field):
                state = snapshot()
                del state["machines"]["kube-worker-02"][field]
                with self.assertRaises(ValueError):
                    self.runtime.build_report(state, probes(state), hangs(snapshot()))

    def test_several_masters_pass_every_mode(self):
        # inventory/proxmox.yml groups masters by tag, so an HA control plane is a longer list, not a new shape.
        before = snapshot(("kube-master-01", "kube-master-02", "kube-master-03"))
        before["machines"]["pve"]["module"] = "2026.08.12.1-sriov"
        self.runtime.validate_capture(before)
        after = after_reboot(before)
        after["machines"]["pve"]["module"] = "2026.09.14-sriov"
        report = self.runtime.build_report(after, probes(after), hangs(after), before)
        self.assertTrue(report["fresh_boots_verified"])
        self.assertEqual(report["workers"], ["kube-worker-01", "kube-worker-02"])

    def test_two_machines_claiming_one_kubernetes_node_are_rejected(self):
        for clash in ("kube-master-02", "kube-worker-01"):
            with self.subTest(clash=clash):
                state = snapshot(("kube-master-01", "kube-master-02"))
                state["machines"]["kube-master-01"]["node_name"] = state["machines"][clash]["node_name"]
                with self.assertRaisesRegex(ValueError, "Duplicate Kubernetes node"):
                    self.runtime.validate_capture(state)

    def test_kubernetes_nodes_must_match_the_tagged_inventory(self):
        # A guest whose Proxmox API call fails stays in the inventory but drops out of its tag groups
        # (community.proxmox fact_gathering_failed), so without this its node would pass unprobed.
        dropped = snapshot()
        dropped["inventory"]["workers"].remove("kube-worker-02")
        del dropped["machines"]["kube-worker-02"]
        untagged_join = snapshot()
        untagged_join["cluster_nodes"].append("kube-worker-03")
        never_joined = snapshot()
        never_joined["cluster_nodes"].remove("kube-worker-01")
        for case, state, missing in (("dropped", dropped, "kube-worker-02"),
                                     ("untagged", untagged_join, "kube-worker-03"),
                                     ("not joined", never_joined, "kube-worker-01")):
            for check in (self.runtime.validate_capture, self.runtime.validate_snapshot):
                with self.subTest(case=case, check=check.__name__):
                    with self.assertRaisesRegex(ValueError, "Kubernetes nodes.*%s" % missing):
                        check(state)

    def test_missing_or_malformed_kubernetes_node_list_is_rejected(self):
        tagged = snapshot()["cluster_nodes"]
        # The last two have the tagged set, so only the shape check can reject them.
        for value in (None, [], "kube-master-01", ["kube-master-01", ""], [1], tuple(tagged), tagged + tagged[-1:]):
            with self.subTest(cluster_nodes=value):
                state = snapshot()
                if value is None:
                    del state["cluster_nodes"]
                else:
                    state["cluster_nodes"] = value
                with self.assertRaisesRegex(ValueError, "malformed Kubernetes node list"):
                    self.runtime.validate_capture(state)

    def test_baseline_from_before_the_node_list_still_validates(self):
        before = snapshot()
        before["machines"]["pve"]["module"] = "2026.08.12.1-sriov"
        after = after_reboot(before)
        after["machines"]["pve"]["module"] = "2026.09.14-sriov"
        del before["cluster_nodes"]
        self.assertTrue(self.runtime.build_report(after, probes(after), hangs(after), before)["fresh_boots_verified"])

    def test_worker_without_render_node_group_is_rejected_before_probing(self):
        # Intel OpenCL opens /dev/dri/by-path/*-render, which keeps the worker's render group (2026-11-07).
        for value in (None, [], ["992"], [992, 992], [-1], 992, [True], [[992]]):
            with self.subTest(render_gids=value):
                state = snapshot()
                if value is None:
                    del state["machines"]["kube-worker-02"]["render_gids"]
                else:
                    state["machines"]["kube-worker-02"]["render_gids"] = value
                with self.assertRaisesRegex(ValueError, "render"):
                    self.runtime.validate_snapshot(state)

    def test_baseline_from_before_render_gid_evidence_still_validates(self):
        before = snapshot()
        for machine in before["machines"].values():
            del machine["render_gids"]
        self.runtime.validate_capture(before)
        self.runtime.validate_snapshot(after_reboot(snapshot()), before)

    def test_probe_log_requires_one_complete_result_record(self):
        expected = probes(snapshot())[0]
        log = "Probe starting\nI915_GPU_RESULT=" + json.dumps(expected) + "\n"
        self.assertEqual(self.runtime.parse_probe_log(log), expected)
        for invalid in ("", "Everything looked healthy", log + log, "I915_GPU_RESULT={bad}\n"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.runtime.parse_probe_log(invalid)

    def test_target_is_read_from_declared_versions_without_observed_value_fallback(self):
        self.assertTrue(hasattr(self.runtime, "read_target"), "Declared target reader is missing")
        host = 'i915_sriov_version: "2026.09.14"\ni915_sriov_pinned_kernel: "6.17.13-13-pve"\n'
        guest = 'i915_sriov_version = "2026.03.05.7"\ni915_sriov_kernel_series = "6.12"\n'
        target = self.runtime.read_target(host, guest)
        self.assertEqual(target, snapshot()["expected"])
        for host, guest in (
            ('i915_sriov_pinned_kernel: "6.17.13-13-pve"', guest),
            ('i915_sriov_version: "2026.09.14"', guest),
            (host + 'i915_sriov_pinned_kernel: "6.17.13-21-pve"\n', guest),
            (host, 'i915_sriov_version = "2026.03.05.7"'),
        ):
            with self.subTest(host=host, guest=guest), self.assertRaises(ValueError):
                self.runtime.read_target(host, guest)

    def test_repository_settings_declare_one_pin(self):
        settings = (SCRIPTS.parent / "group_vars/proxmox_hosts/i915_sriov.yml").read_text()
        guest = 'i915_sriov_version = "2026.03.05.7"\ni915_sriov_kernel_series = "6.12"\n'
        self.assertRegex(self.runtime.read_target(settings, guest)["host_kernel"], r"^[0-9][0-9.]*-[0-9]+-pve$")

    def test_capture_allows_the_old_host_driver_but_not_unexpected_guests(self):
        self.assertTrue(hasattr(self.runtime, "validate_capture"), "Baseline capture validation is missing")
        state = snapshot()
        state["machines"]["pve"]["module"] = "2026.08.12.1-sriov"
        self.runtime.validate_capture(state)
        state["machines"]["kube-worker-01"]["module"] = "2026.03.05.6-sriov"
        with self.assertRaisesRegex(ValueError, "guest"):
            self.runtime.validate_capture(state)

    def test_acceptance_cannot_silently_ignore_a_driver_override(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = snapshot()
            (root / "runtime.json").write_text(json.dumps(state))
            (root / "logs.json").write_text(json.dumps([
                "I915_GPU_RESULT=" + json.dumps(result) for result in probes(state)
            ]))
            result = subprocess.run([
                sys.executable, str(SCRIPTS / "i915_acceptance.py"), "accept",
                "--snapshot", str(root / "runtime.json"), "--mode", "current-stack",
                "--probe-logs", str(root / "logs.json"), "--host-version", "2026.09.16",
                "--output", str(root / "acceptance.json"),
            ], capture_output=True, text=True)
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertFalse((root / "acceptance.json").exists())


class TestOrchestration(unittest.TestCase):
    def test_installation_cache_does_not_walk_private_baseline_artifacts(self):
        workflow = (SCRIPTS.parent / ".github/workflows/i915-sriov-upgrade.yml").read_text()
        cache_key = next(line.strip() for line in workflow.splitlines() if line.strip().startswith("key:"))
        self.assertIn("hashFiles('requirements.txt')", cache_key)
        self.assertNotIn("**", cache_key)

    def test_delegated_machine_reads_do_not_inherit_controller_transport(self):
        playbook = (SCRIPTS.parent / "i915-acceptance.yml").read_text()
        self.assertNotRegex(
            playbook, r"(?m)^  connection:\s+local(?:\s|$)",
            "Play-level local transport also affects delegated hosts; use implicit localhost instead.",
        )

    def test_kubernetes_node_list_is_saved_in_every_mode(self):
        playbook = (SCRIPTS.parent / "i915-acceptance.yml").read_text()
        read = playbook.index("- jsonpath={.items[*].metadata.name}")
        self.assertLess(read, playbook.index("Finish baseline capture without touching the GPU or cluster"))
        self.assertLess(read, playbook.index("name: Save the runtime snapshot"))
        self.assertIn("'cluster_nodes': i915_acceptance_cluster_nodes.stdout.split()", playbook)

    def test_probe_job_joins_the_observed_render_node_groups(self):
        playbook = (SCRIPTS.parent / "i915-acceptance.yml").read_text()
        self.assertIn('glob.glob("/dev/dri/by-path/*-render")', playbook)
        self.assertRegex(
            playbook,
            r"supplementalGroups: \"\{\{ \[0\] \+ i915_acceptance_machines\[item\]\.render_gids \}\}\"",
            "The nonroot probe must join each worker's render-node group or Intel OpenCL finds no platform.",
        )


class TestGpuProbeFailure(unittest.TestCase):
    def setUp(self):
        self.script = SCRIPTS / "i915_gpu_probe.sh"
        self.assertTrue(self.script.is_file(), "The generic GPU probe has not been implemented")

    def test_ffmpeg_failure_cannot_emit_success_evidence(self):
        result = subprocess.run(
            ["sh", str(self.script), "/bin/false"], capture_output=True, text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("I915_GPU_RESULT=", result.stdout)

    def test_zero_encoded_frames_cannot_emit_success_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / "ffmpeg"
            fake.write_text(
                "#!/bin/sh\n"
                'while [ "$#" -gt 0 ]; do\n'
                '  if [ "$1" = "-progress" ]; then printf "frame=0\\nprogress=end\\n" > "$2"; fi\n'
                "  shift\n"
                "done\n"
            )
            fake.chmod(0o700)
            result = subprocess.run(
                ["sh", str(self.script), str(fake)], capture_output=True, text=True,
            )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("frames", result.stderr)
        self.assertNotIn("I915_GPU_RESULT=", result.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
