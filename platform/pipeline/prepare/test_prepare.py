import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import prepare


class CacheAndBoundedPassTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name); self.part = self.root / "parts/a"; self.part.mkdir(parents=True)
        self.out = self.root / "build/plate"; self.out.mkdir(parents=True)
        self.job = prepare.Preparation(self.root, {}, self.part, self.out, {}, {})
        self.artifact = self.out / "result.txt"; self.counter = self.out / "calls.txt"
        script = (f"from pathlib import Path; p=Path({str(self.counter)!r}); "
                  "n=int(p.read_text())+1 if p.exists() else 1; p.write_text(str(n)); "
                  f"Path({str(self.artifact)!r}).write_text('result '+str(n))")
        self.command = [sys.executable, "-c", script]

    def stage(self, key=None):
        return self.job.stage("example", key or {"source": "a", "tool": "b", "config": "c"},
                              [self.command], [self.artifact])

    def test_unchanged_inputs_reuse_without_invocation(self):
        self.assertTrue(self.stage()); self.assertTrue(self.stage())
        self.assertEqual(self.counter.read_text(), "1")
        self.assertEqual(self.job.events[-1]["action"], "reuse")

    def test_each_source_dependency_tool_config_change_invalidates(self):
        for field in ("source", "dependency", "tool", "config", "profile", "post_hook"):
            self.assertTrue(self.stage({field: "one"})); before = int(self.counter.read_text())
            self.assertTrue(self.stage({field: "two"}))
            self.assertEqual(int(self.counter.read_text()), before + 1)

    def test_missing_or_tampered_artifact_invalidates(self):
        self.stage(); self.artifact.unlink(); self.stage()
        self.artifact.write_text("tampered"); self.stage()
        self.assertEqual(self.counter.read_text(), "3")

    def test_incomplete_output_manifest_is_not_reusable(self):
        self.stage()
        self.job.state["stages"]["example"]["outputs"] = {}
        self.stage(); self.assertEqual(self.counter.read_text(), "2")

    def test_failed_command_cannot_reuse_old_success(self):
        self.stage()
        self.assertFalse(self.job.stage("example", {"changed": True},
            [[sys.executable, "-c", "raise SystemExit(7)"]], [self.artifact]))
        self.assertNotIn("example", self.job.state["stages"])
        self.assertFalse(self.artifact.exists())
        self.assertIn("exit 7", self.job.problems[-1])

    def test_success_without_required_output_fails_not_inherits_old_file(self):
        self.stage()
        self.assertFalse(self.job.stage("example", {"changed": True},
            [[sys.executable, "-c", "pass"]], [self.artifact]))
        self.assertIn("missing required outputs", self.job.problems[-1])

    def test_zero_support_plot_is_still_required(self):
        image = self.out / "supports.png"
        self.assertFalse(self.job.stage("supports", {"support": 0},
            [[sys.executable, "-c", "pass"]], [image]))
        self.assertIn("supports.png", self.job.problems[-1])

    def test_source_and_plate_location_are_frozen(self):
        self.job.save()
        with self.assertRaisesRegex(ValueError, "relocated"):
            prepare.Preparation(self.root / "linked", {}, self.part, self.out, {}, {})

    def test_only_one_targeted_repair_then_explicit_escalation(self):
        prepare.attempt_allowed({})
        with self.assertRaisesRegex(ValueError, "repair-reason"):
            prepare.attempt_allowed({"failed_attempts": 1})
        prepare.attempt_allowed({"failed_attempts": 1}, repair="correct missing dependency")
        with self.assertRaisesRegex(ValueError, "escalate-reason"):
            prepare.attempt_allowed({"failed_attempts": 2}, repair="another lap")
        prepare.attempt_allowed({"failed_attempts": 2}, escalation="specific blocker, changed input, next action")

    def test_no_changed_input_means_no_repeat_even_with_escalation(self):
        with self.assertRaisesRegex(ValueError, "no relevant input"):
            prepare.attempt_allowed({"failed_attempts": 1}, repair="same pass", changed=False)
        with self.assertRaises(ValueError):
            prepare.attempt_allowed({"failed_attempts": 2}, escalation="same pass", changed=False)

    def test_approval_and_force_bypasses_are_not_inherited(self):
        with patch.dict(prepare.os.environ, {"APPROVED": "1", "FORCE": "1", "UNSTAMPED_OK": "1"}):
            job = prepare.Preparation(self.root, {}, self.part, self.out, {}, {})
        self.assertNotIn("APPROVED", job.env); self.assertNotIn("FORCE", job.env)
        self.assertNotIn("UNSTAMPED_OK", job.env)

    def test_failed_preparation_removes_handoff_authority(self):
        for name in ("handoff.txt", "qualification_manifest.json"):
            (self.out / name).write_text("old authority")
        self.job.problems.append("failed slice")
        with patch.object(self.job, "attempt_identity", return_value="blocked"):
            self.assertEqual(self.job.finish(prepare.time.monotonic(), "before"), 1)
        self.assertFalse((self.out / "handoff.txt").exists())
        self.assertFalse((self.out / "qualification_manifest.json").exists())
        self.assertEqual(json.loads(self.job.path.read_text())["status"], "BLOCKED")

    def test_resource_bytes_not_mtime_control_cache(self):
        profile = self.root / "profile.ini"; profile.write_text("layer_height=0.2")
        first = prepare.resource_hash([str(profile)])
        prepare.os.utime(profile, (1, 1))
        self.assertEqual(first, prepare.resource_hash([str(profile)]))
        profile.write_text("layer_height=0.3"); prepare.os.utime(profile, (1, 1))
        self.assertNotEqual(first, prepare.resource_hash([str(profile)]))

    def test_slice_options_cannot_redirect_paths_or_hide_postprocessors(self):
        for args in (["build/elsewhere"], ["--spec", "another/spec.yaml"],
                     ["--set", "post_process=send.sh"], ["--set"], ["--unknown"],
                     ["--set", "bad" + chr(10) + "second=value"]):
            with self.subTest(args=args), self.assertRaises(ValueError):
                prepare.validate_slice_args(args)
        prepare.validate_slice_args(["--machine", "Example", "--infill", "15", "--set", "perimeters=2"])
        prepare.validate_slice_args(["--label-pieces", "--brim", "0"])     # a flag: per-piece Cancel Object labels

    def test_colour_regions_must_be_declared_outputs(self):
        ok = {"parts/x/stl/x-white.stl"}
        prepare.validate_slice_args(["--colour", "parts/x/stl/x-white.stl=2",
                                     "--colour-names", "black,white"], ok)
        with self.assertRaises(ValueError):
            prepare.validate_slice_args(["--colour-names", "black;send.sh"], ok)
        for value in ("parts/elsewhere/white.stl=2", "parts/x/stl/x-white.stl=1",
                      "parts/x/stl/x-white.stl", "parts/x/stl/x-white.stl=b"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                prepare.validate_slice_args(["--colour", value], ok)

    def test_check_discovery_directory_is_bound_not_just_one_test_file(self):
        qa = self.part / "qa"; qa.mkdir(); (qa / "test_one.py").write_text("# test one")
        recipe = {"checks": [["python", "-m", "unittest", "discover", "-s", "{part}/qa"]]}
        first = prepare.check_input_snapshot(self.root, self.part, recipe, sys.executable)
        (qa / "test_new.py").write_text("# a newly discovered test must invalidate verify reuse")
        self.assertNotEqual(first, prepare.check_input_snapshot(self.root, self.part, recipe, sys.executable))

    def test_interrupted_pass_requires_a_reasoned_repair(self):
        self.job.state["status"] = "PREPARING"; self.job.save()
        resumed = prepare.Preparation(self.root, {}, self.part, self.out, {}, {})
        self.assertEqual(resumed.state["failed_attempts"], 1)
        with self.assertRaises(ValueError): prepare.attempt_allowed(resumed.state)

    def test_preflight_surfaces_the_actual_design_gate_without_building(self):
        import contextlib
        self.part = self.root / 'parts/demo'; self.part.mkdir()
        (self.part/'prepare.yaml').write_text('schema: 1\nkind: prototype\nobjective: Fit test\nstop_condition: Review\nplate: build/demo\nprofile_resources: []\nslice_args: []\n')
        (self.part/'spec.yaml').write_text('part_id: demo\nstatus: draft\ndesign:\n  schema: 1\n  mode: originate\n  references: [{id: art, role: form, evidence: [drawing]}]\n')
        # Only stub Git/tool discovery; run real YAML loading, real preflight and real qualification.
        with contextlib.ExitStack() as stack:
            for obj, name, val in [(prepare.scope, 'repo_root', self.root), (prepare.scope, 'canonical_root', self.root),
                                   (prepare.scope, 'assert_committed', []), (prepare.producer, 'build_inputs', {'files': []}),
                                   (prepare.producer, 'interpreter_identity', {}), (prepare, 'executable', {})]:
                stack.enter_context(patch.object(obj, name, return_value=val))
            with self.assertRaisesRegex(ValueError, r'design.references\[0\].role must be source, interface, or standard'):
                prepare.preflight(self.root, self.part/'prepare.yaml')
        self.assertFalse((self.root/'build/demo').exists())

    def test_missing_profile_resource_fails(self):
        with self.assertRaisesRegex(ValueError, "missing tool/profile"):
            prepare.resource_hash([str(self.root / "absent")])

    def test_parse_plate_models_defaults_and_multi_part_and_multi_output(self):
        frame = self.root / "parts/frame"; frame.mkdir(parents=True)
        shims = self.root / "parts/shims"; shims.mkdir(parents=True)
        frame_spec = {
            "part_id": "demo/frame",
            "primary_stl": "stl/frame.stl",
            "primary_step": "step/frame.step",
            "build": {"source": "src/frame.py"},
        }
        shims_spec = {
            "part_id": "demo/shims",
            "primary_stl": "stl/shims.stl",
            "primary_step": "step/shims.step",
            "build": {"source": "src/shims.py", "outputs": ["stl/t-shim-04.stl", "stl/t-shim-12.stl"]},
        }
        (frame / "spec.yaml").write_text(prepare.yaml.safe_dump(frame_spec))
        (shims / "spec.yaml").write_text(prepare.yaml.safe_dump(shims_spec))
        with patch.object(prepare.scope, "repo_root", return_value=self.root):
            default = prepare.parse_plate_models(self.root, frame, frame_spec, {})
            self.assertEqual(len(default), 1)
            self.assertEqual(default[0]["stl"], frame / "stl/frame.stl")
            self.assertEqual(default[0]["qty"], 1)
            self.assertTrue(default[0]["is_primary"])

            multi_copy = prepare.parse_plate_models(self.root, frame, frame_spec, {"models": [{"qty": 7}]})
            self.assertEqual(len(multi_copy), 1)
            self.assertEqual(multi_copy[0]["qty"], 7)
            self.assertTrue(multi_copy[0]["is_primary"])

            mixed = prepare.parse_plate_models(self.root, frame, frame_spec, {
                "models": [
                    {"qty": 1},
                    {"part": "parts/shims", "stl": "stl/t-shim-04.stl", "qty": 2},
                    {"part": "parts/shims", "stl": "stl/t-shim-12.stl", "qty": 2},
                ]
            })
            self.assertEqual([e["qty"] for e in mixed], [1, 2, 2])
            self.assertEqual([e["is_primary"] for e in mixed], [True, False, False])
            self.assertEqual(mixed[1]["part"], shims)
            self.assertEqual(mixed[1]["stl"], shims / "stl/t-shim-04.stl")

    def test_parse_plate_models_rejects_invalid_entries(self):
        frame = self.root / "parts/frame"; frame.mkdir(parents=True)
        other = self.root / "parts/other"; other.mkdir(parents=True)
        nospec = self.root / "parts/nospec"; nospec.mkdir(parents=True)
        frame_spec = {
            "part_id": "demo/frame",
            "primary_stl": "stl/frame.stl",
            "primary_step": "step/frame.step",
            "build": {"source": "src/frame.py"},
        }
        other_spec = {
            "part_id": "demo/other",
            "primary_stl": "stl/other.stl",
            "primary_step": "step/other.step",
            "build": {"source": "src/other.py"},
        }
        (frame / "spec.yaml").write_text(prepare.yaml.safe_dump(frame_spec))
        (other / "spec.yaml").write_text(prepare.yaml.safe_dump(other_spec))
        bad_recipes = [
            {"models": []},
            {"models": ["not-a-dict"]},
            {"models": [{"qty": 1, "bogus": 2}]},
            {"models": [{"qty": 0}]},
            {"models": [{"qty": -2}]},
            {"models": [{"qty": True}]},
            {"models": [{"qty": "2"}]},
            {"models": [{"stl": "stl/undeclared.stl"}]},
            {"models": [{"part": "parts/nospec"}]},
            {"models": [{"part": "parts/other", "qty": 1}]},  # missing owning part
        ]
        with patch.object(prepare.scope, "repo_root", return_value=self.root):
            for bad in bad_recipes:
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    prepare.parse_plate_models(self.root, frame, frame_spec, bad)

    def test_preflight_rejects_colour_with_multiple_plate_models(self):
        import contextlib
        part = self.root / "parts/demo"; part.mkdir(parents=True)
        (part / "prepare.yaml").write_text(
            "schema: 1\nkind: prototype\nobjective: Multi\nstop_condition: Review\n"
            "plate: build/demo-multi\nprofile_resources: []\n"
            "models:\n  - {qty: 2}\n"
            "slice_args: [--machine, M, --process, P, --filament, F, --colour, parts/demo/stl/accent.stl=2]\n"
        )
        (part / "spec.yaml").write_text(
            "part_id: demo\nstatus: draft\nprimary_stl: stl/demo.stl\nprimary_step: step/demo.step\n"
            "build: {source: src/demo.py, outputs: [stl/accent.stl]}\n"
            "design: {schema: 1, mode: originate, purpose: test, references: []}\n"
            "acceptance: {printed: [check]}\n"
        )
        with contextlib.ExitStack() as stack:
            for obj, name, val in [
                (prepare.scope, "repo_root", self.root),
                (prepare.scope, "canonical_root", self.root),
                (prepare.scope, "assert_committed", []),
                (prepare.producer, "build_inputs", {"files": []}),
                (prepare.producer, "interpreter_identity", {}),
                (prepare, "executable", {}),
                (prepare.plate_inventory, "inputs", ({}, "flat", {})),
            ]:
                stack.enter_context(patch.object(obj, name, return_value=val))
            with self.assertRaisesRegex(ValueError, r"--colour requires a single model"):
                prepare.preflight(self.root, part / "prepare.yaml")

    def test_shared_part_stage_cache_reuses_across_plates_and_invalidates(self):
        cache_path = prepare.part_stage_cache_path(self.root, self.part)
        shared_artifact = self.part / "verify.stamp"
        counter = self.root / "shared_calls.txt"
        script = (
            f"from pathlib import Path; p=Path({str(counter)!r}); "
            "n=int(p.read_text())+1 if p.exists() else 1; p.write_text(str(n)); "
            f"Path({str(shared_artifact)!r}).write_text('verdict=PASS run=' + str(n))"
        )
        cmd = [sys.executable, "-c", script]
        key = {"geometry": "g1", "checks": [], "code": "c1"}

        out1 = self.root / "build/plate-1"; out1.mkdir(parents=True)
        out2 = self.root / "build/plate-2"; out2.mkdir(parents=True)
        job1 = prepare.Preparation(self.root, {}, self.part, out1, {}, {})
        job2 = prepare.Preparation(self.root, {}, self.part, out2, {}, {})

        self.assertTrue(job1.stage("verify", key, [cmd], [shared_artifact],
                                   shared_cache=cache_path, shared_name="verify"))
        self.assertEqual(counter.read_text(), "1")

        # Separate brand-new plate directory reuses the exact verified part stage without re-running.
        self.assertTrue(job2.stage("verify", key, [cmd], [shared_artifact],
                                   shared_cache=cache_path, shared_name="verify"))
        self.assertEqual(counter.read_text(), "1")
        self.assertEqual(job2.events[-1]["action"], "reuse")

        # Key change invalidates across plates.
        out3 = self.root / "build/plate-3"; out3.mkdir(parents=True)
        job3 = prepare.Preparation(self.root, {}, self.part, out3, {}, {})
        self.assertTrue(job3.stage("verify", {**key, "checks": ["extra"]}, [cmd], [shared_artifact],
                                   shared_cache=cache_path, shared_name="verify"))
        self.assertEqual(counter.read_text(), "2")

        # Tampered artifact invalidates even with matching key.
        shared_artifact.write_text("tampered")
        out4 = self.root / "build/plate-4"; out4.mkdir(parents=True)
        job4 = prepare.Preparation(self.root, {}, self.part, out4, {}, {})
        self.assertTrue(job4.stage("verify", {**key, "checks": ["extra"]}, [cmd], [shared_artifact],
                                   shared_cache=cache_path, shared_name="verify"))
        self.assertEqual(counter.read_text(), "3")

        # Corrupt cache JSON fails closed and reruns cleanly.
        cache_path.write_text("{corrupt json")
        out5 = self.root / "build/plate-5"; out5.mkdir(parents=True)
        job5 = prepare.Preparation(self.root, {}, self.part, out5, {}, {})
        self.assertTrue(job5.stage("verify", {**key, "checks": ["extra"]}, [cmd], [shared_artifact],
                                   shared_cache=cache_path, shared_name="verify"))
        self.assertEqual(counter.read_text(), "4")

    def test_multi_model_plate_reuses_unchanged_parts_on_second_plate(self):
        import contextlib
        frame = self.root / "parts/frame"; (frame / "stl").mkdir(parents=True); (frame / "preview").mkdir()
        shims = self.root / "parts/shims"; (shims / "stl").mkdir(parents=True); (shims / "preview").mkdir()
        (frame / "stl/frame.stl").write_text("frame")
        (shims / "stl/shim-a.stl").write_text("shim-a")
        (shims / "stl/shim-b.stl").write_text("shim-b")
        frame_spec = {
            "part_id": "demo/frame",
            "primary_stl": "stl/frame.stl",
            "primary_step": "step/frame.step",
            "build": {"source": "src/frame.py"},
        }
        shims_spec = {
            "part_id": "demo/shims",
            "primary_stl": "stl/shims.stl",
            "primary_step": "step/shims.step",
            "build": {"source": "src/shims.py", "outputs": ["stl/shim-a.stl", "stl/shim-b.stl"]},
        }
        (frame / "spec.yaml").write_text(prepare.yaml.safe_dump(frame_spec))
        (shims / "spec.yaml").write_text(prepare.yaml.safe_dump(shims_spec))
        recipe = {
            "schema": 1,
            "kind": "prototype",
            "objective": "Frame + paired shims",
            "stop_condition": "Review",
            "plate": "build/plate-p1",
            "models": [
                {"qty": 1},
                {"part": "parts/shims", "stl": "stl/shim-a.stl", "qty": 2},
                {"part": "parts/shims", "stl": "stl/shim-b.stl", "qty": 2},
            ],
            "slice_args": ["--machine", "M", "--process", "P", "--filament", "F", "--brim", "0", "--label-pieces"],
            "profile_resources": [],
            "tool_resources": [],
            "checks": [],
            "check_inputs": [],
            "post_hooks": [],
        }
        tools = {
            "cadquery": {"executable": sys.executable},
            "python": {"executable": sys.executable},
            "freecadcmd": {"version": "1"},
            "openscad": {"version": "1"},
            "prusa_slicer": {"version": "1"},
            "profiles": {},
            "resources": {},
        }
        prods = {
            frame: {
                "interpreter": tools["cadquery"],
                "inputs": {"f": "1"},
                "outputs": {"parts/frame/stl/frame.stl": "sha-frame"},
                "physical_samples": 1,
            },
            shims: {
                "interpreter": tools["cadquery"],
                "inputs": {"s": "1"},
                "outputs": {
                    "parts/shims/stl/shims.stl": "sha-shims",
                    "parts/shims/stl/shim-a.stl": "sha-a",
                    "parts/shims/stl/shim-b.stl": "sha-b",
                },
                "physical_samples": 2,
            },
        }
        invocations = []

        def fake_run(cmd, cwd=None, env=None, stdout=None, stderr=None):
            invocations.append(cmd)
            exe = Path(cmd[0]).name
            if exe == "verify.sh":
                (Path(cmd[1]) / "verify.stamp").write_text("verdict=PASS\n")
            elif exe == "render.sh":
                stl_p, prev = Path(cmd[1]), Path(cmd[2])
                prev.mkdir(parents=True, exist_ok=True)
                for v in prepare.VIEWS:
                    (prev / f"{stl_p.stem}_{v}.png").write_bytes(b"png")
                (prev / f"{stl_p.stem}.stamp").write_text("geom=12345678\n")
            elif exe == "slice.sh":
                out_dir = Path(cmd[cmd.index("--spec") + 2])
                for name in ("plate.3mf", "plate_1.gcode", ".overrides.ini",
                             "plate_geom.txt", "plate_parts.txt", "slice_meta.json",
                             "gcode_manifest.json", "slice_exit.txt"):
                    (out_dir / name).write_text("ok\n")
            elif exe == "verify-slice.sh":
                out_dir = Path(cmd[cmd.index("--spec") + 2])
                (out_dir / "verify_slice.txt").write_text("PASS\n")
            elif len(cmd) >= 3 and Path(cmd[1]).name == "plot-supports.py":
                Path(cmd[3]).write_bytes(b"png")
            elif exe == "handoff.sh":
                out_dir = Path(cmd[1])
                for name in ("handoff.txt", "qualification_manifest.json",
                             "verify_report.txt", "plate-inventory.json"):
                    (out_dir / name).write_text("ok\n")
            return type("R", (), {"returncode": 0})()

        def fake_validate(p, require_committed=False):
            return prods[Path(p)], {"commit": "abc"}

        def fake_inputs(root, p, spec):
            return {"files": [str(Path(p).relative_to(root))]}

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(prepare.scope, "repo_root", return_value=self.root))
            stack.enter_context(patch.object(prepare.scope, "git", side_effect=ValueError("untracked")))
            stack.enter_context(patch.object(prepare.producer, "validate", side_effect=fake_validate))
            stack.enter_context(patch.object(prepare.producer, "build_inputs", side_effect=fake_inputs))
            stack.enter_context(patch.object(prepare, "code_hash", return_value={"p": "1"}))
            stack.enter_context(patch.object(prepare, "preflight", return_value=(recipe, frame, self.root / "build/plate-p1", frame_spec, tools)))
            stack.enter_context(patch.object(prepare.subprocess, "run", side_effect=fake_run))

            out1 = self.root / "build/plate-p1"; out1.mkdir(parents=True)
            job1 = prepare.Preparation(self.root, recipe, frame, out1, frame_spec, tools)
            self.assertEqual(job1.run(), 0)
            self.assertIsNone(job1.state["physical_samples"])
            self.assertEqual(job1.state["plate_models"], 5)

            slice_cmds = [c for c in invocations if Path(c[0]).name == "slice.sh"]
            self.assertEqual(len(slice_cmds), 1)
            self.assertEqual(
                [Path(x).name for x in slice_cmds[0][-5:]],
                ["frame.stl", "shim-a.stl", "shim-a.stl", "shim-b.stl", "shim-b.stl"],
            )
            render_cmds = [c for c in invocations if Path(c[0]).name == "render.sh"]
            self.assertEqual(len(render_cmds), 3)  # deduplicated per unique STL

            # Second fresh plate reusing the exact same unchanged parts must skip verify & render.
            invocations.clear()
            out2 = self.root / "build/plate-p2"; out2.mkdir(parents=True)
            job2 = prepare.Preparation(self.root, recipe, frame, out2, frame_spec, tools)
            self.assertEqual(job2.run(), 0)
            second_exes = [Path(c[0]).name if Path(c[0]).name != Path(sys.executable).name else Path(c[1]).name
                           for c in invocations]
            self.assertNotIn("verify.sh", second_exes)
            self.assertNotIn("render.sh", second_exes)
            self.assertIn("slice.sh", second_exes)
            self.assertIn("verify-slice.sh", second_exes)
            self.assertIn("handoff.sh", second_exes)


if __name__ == "__main__":
    unittest.main()
