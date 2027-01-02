#!/usr/bin/env python3
"""The canary's decisions: when it runs, and what counts as a pass."""

import contextlib
import gzip
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import yaml

from tools import canary

ROOT = Path(__file__).resolve().parent.parent
CANARY = ROOT / ".github" / "workflows" / "canary.yml"
BUILD_STAGE = ROOT / ".github" / "workflows" / "build-stage.yml"


def job(name: str, build: str | None, restore: str | None, conclusion="success") -> dict:
    steps = []
    if restore is not None:
        steps.append({"name": canary.RESTORE_STEP, "conclusion": restore})
    if build is not None:
        steps.append({"name": canary.BUILD_STEP, "conclusion": build})
    return {"name": name, "conclusion": conclusion, "steps": steps}


SET = {"libical", "vulkan-headers", "vulkan-loader"}


def healthy_jobs() -> list[dict]:
    jobs = [
        job('pass1 / rebuild0 (["libical", "vulkan-headers"]) / build (libical)', "success", "success"),
        job('pass1 / rebuild0 (["libical", "vulkan-headers"]) / build (vulkan-headers)', "success", "success"),
        job('pass1 / rebuild4 (["vulkan-loader"]) / build (vulkan-loader)', "success", "success"),
        job("pass1 / precedence", None, None),
    ]
    for name in ("pass2", "pass3"):
        jobs += [
            job(f'{name} / rebuild0 (["libical"]) / build (libical)', "skipped", "success"),
            job(f'{name} / rebuild0 (["vulkan-headers"]) / build (vulkan-headers)', "skipped", "success"),
            job(f'{name} / rebuild4 (["vulkan-loader"]) / build (vulkan-loader)', "skipped", "success"),
        ]
    jobs.append(job(
        'pass3 / rebuild0 (["python-typing-inspection"]) / build (python-typing-inspection)',
        "success", "success",
    ))
    return jobs


class TouchesPipelineTests(unittest.TestCase):
    def test_pipeline_paths_run_the_canary(self) -> None:
        for path in (
            ".github/workflows/rebuild-rpms.yml",
            ".github/workflows/build-stage.yml",
            ".github/actions/load-buildroot/action.yml",
            "tools/publish_gate.py",
            "config/upstream-sources.json",
            "Containerfile.repo",
        ):
            with self.subTest(path=path):
                self.assertTrue(canary.touches_pipeline(["docs/x.md", path]))

    def test_recipes_and_docs_do_not(self) -> None:
        self.assertFalse(canary.touches_pipeline([
            "packages/fish/fish.spec", "docs/architecture.md", "AGENTS.md", "tests/test_x.py",
        ]))
        self.assertFalse(canary.touches_pipeline([]))

    def test_fork_range_includes_every_workflow(self) -> None:
        for path, expected in (
            ("packages/fish/fish.spec", False),
            (".github/workflows/unrelated.yml", True),
            ("tools/source_pipeline.py", True),
        ):
            with self.subTest(path=path):
                git = mock.Mock(return_value=f"M\0{path}\0")
                self.assertEqual(canary.range_relevant("base", "head", SET, git=git,
                                                       all_workflows=True), expected)
                git.assert_called_once_with(["diff", "--name-status", "-z", "-M", "base", "head"])


class SaltTests(unittest.TestCase):
    def test_the_salt_is_stable_and_covers_the_build_path(self) -> None:
        self.assertEqual(canary.salt(), canary.salt())
        self.assertRegex(canary.salt(), r"^canary-[0-9a-f]{16}$")
        self.assertIn(".github/workflows/build-stage.yml", canary.BUILD_PATH)
        for relative in canary.BUILD_PATH:
            self.assertTrue((ROOT / relative).is_file(), relative)

    def test_every_tool_the_build_scripts_run_is_salted(self) -> None:
        # A change to a script the build runs has to compile for real in the
        # canary. verify_hermetic_repo.py was missed (#1196's canary hit the
        # cache and never ran it).
        called = set()
        for script in ("tools/hermetic_build.sh", "tools/build_container.sh",
                       ".github/workflows/build-stage.yml"):
            text = (ROOT / script).read_text()
            for name in re.findall(r"/tools/([A-Za-z0-9_.-]+)", text):
                if (ROOT / "tools" / name).is_file():
                    called.add(f"tools/{name}")
        self.assertTrue(called)
        self.assertEqual(sorted(called - set(canary.BUILD_PATH)), [])

    def test_a_build_path_change_moves_the_salt(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for relative in canary.BUILD_PATH:
                (root / relative).parent.mkdir(parents=True, exist_ok=True)
                (root / relative).write_text("x")
            before = canary.salt(root)
            (root / canary.BUILD_PATH[0]).write_text("y")
            self.assertNotEqual(before, canary.salt(root))


class LayerTests(unittest.TestCase):
    def test_two_layers_metadata_first_is_accepted(self) -> None:
        manifest = {"layers": [{"size": 10_000}, {"size": 90_000_000}]}
        self.assertEqual(canary.check_layers(manifest), [])

    def test_one_layer_is_refused(self) -> None:
        self.assertTrue(canary.check_layers({"layers": [{"size": 2_000_000_000}]}))

    def test_payload_first_is_refused(self) -> None:
        manifest = {"layers": [{"size": 90_000_000}, {"size": 10_000}]}
        self.assertTrue(canary.check_layers(manifest))

    def test_primary_sources_reads_a_gzip_primary(self) -> None:
        body = (
            '<metadata xmlns="http://linux.duke.edu/metadata/common" '
            'xmlns:rpm="http://linux.duke.edu/metadata/rpm">'
            "<package><name>libical</name><format>"
            "<rpm:sourcerpm>libical-2.5.0-1.hum1.bfin.src.rpm</rpm:sourcerpm>"
            "</format></package></metadata>"
        )
        with tempfile.TemporaryDirectory() as directory:
            repodata = Path(directory)
            (repodata / "abc-primary.xml.gz").write_bytes(gzip.compress(body.encode()))
            self.assertEqual(canary.primary_sources(repodata), {"libical"})


class CacheVerdictTests(unittest.TestCase):
    def verdict(self, jobs: list[dict]) -> list[str]:
        return canary.cache_problems(
            canary.build_outcomes(jobs), SET, "python-typing-inspection"
        )

    def test_a_healthy_canary_passes(self) -> None:
        outcomes = canary.build_outcomes(healthy_jobs())
        self.assertEqual(outcomes["pass1"]["vulkan-loader"], "compiled")
        self.assertEqual(outcomes["pass2"]["vulkan-loader"], "cache hit")
        self.assertEqual(self.verdict(healthy_jobs()), [])

    def test_a_compile_in_pass2_fails(self) -> None:
        jobs = healthy_jobs()
        for entry in jobs:
            if entry["name"].startswith("pass2") and entry["name"].endswith("(vulkan-headers)"):
                entry["steps"][1]["conclusion"] = "success"
        problems = self.verdict(jobs)
        self.assertEqual(len(problems), 1)
        self.assertIn("pass2: vulkan-headers was compiled", problems[0])

    def test_a_miss_caused_by_the_perturbation_fails(self) -> None:
        jobs = healthy_jobs()
        for entry in jobs:
            if entry["name"].startswith("pass3") and entry["name"].endswith("(libical)"):
                entry["steps"][1]["conclusion"] = "success"
        self.assertIn("pass3: libical was compiled, not a cache hit", self.verdict(jobs))

    def test_the_perturbed_package_must_compile(self) -> None:
        jobs = healthy_jobs()
        jobs[-1]["steps"][1]["conclusion"] = "skipped"
        self.assertTrue(any("must compile" in p for p in self.verdict(jobs)))

    def test_a_missing_build_is_a_failure_not_a_pass(self) -> None:
        jobs = [j for j in healthy_jobs() if not j["name"].startswith("pass2")]
        self.assertTrue(any(p.startswith("pass2 built []") for p in self.verdict(jobs)))

    def test_a_compile_in_pass2_with_buildroot_nevra_shift_passes(self) -> None:
        jobs = healthy_jobs()
        for entry in jobs:
            if entry["name"].startswith("pass2") and entry["name"].endswith("(vulkan-headers)"):
                entry["steps"][1]["conclusion"] = "success"
        locks = {
            "pass1": {
                "vulkan-headers": {
                    "buildroot": {
                        "rpms": [{"name": "gettext", "version": "0.22", "release": "4.hum1", "arch": "x86_64"}]
                    }
                }
            },
            "pass2": {
                "vulkan-headers": {
                    "buildroot": {
                        "rpms": [{"name": "gettext", "version": "0.22", "release": "4.1.hum1", "arch": "x86_64"}]
                    }
                }
            },
        }
        outcomes = canary.build_outcomes(jobs)
        problems = canary.cache_problems(
            outcomes, SET, "python-typing-inspection", locks=locks
        )
        self.assertEqual(problems, [])

    def test_a_compile_in_pass2_with_identical_buildroot_fails(self) -> None:
        jobs = healthy_jobs()
        for entry in jobs:
            if entry["name"].startswith("pass2") and entry["name"].endswith("(vulkan-headers)"):
                entry["steps"][1]["conclusion"] = "success"
        locks = {
            "pass1": {
                "vulkan-headers": {
                    "buildroot": {
                        "rpms": [{"name": "gettext", "version": "0.22", "release": "4.hum1", "arch": "x86_64"}]
                    }
                }
            },
            "pass2": {
                "vulkan-headers": {
                    "buildroot": {
                        "rpms": [{"name": "gettext", "version": "0.22", "release": "4.hum1", "arch": "x86_64"}]
                    }
                }
            },
        }
        outcomes = canary.build_outcomes(jobs)
        problems = canary.cache_problems(
            outcomes, SET, "python-typing-inspection", locks=locks
        )
        self.assertEqual(len(problems), 1)
        self.assertIn("pass2: vulkan-headers was compiled", problems[0])

    def test_a_pure_buildroot_removal_names_the_removed_nevra(self) -> None:
        jobs = healthy_jobs()
        for entry in jobs:
            if entry["name"].startswith("pass2") and entry["name"].endswith("(vulkan-headers)"):
                entry["steps"][1]["conclusion"] = "success"
        gettext = {"name": "gettext", "version": "0.22", "release": "4.hum1", "arch": "x86_64"}
        bash = {"name": "bash", "version": "5.2", "release": "1.fc44", "arch": "x86_64"}
        locks = {
            "pass1": {"vulkan-headers": {"buildroot": {"rpms": [gettext, bash]}}},
            "pass2": {"vulkan-headers": {"buildroot": {"rpms": [gettext]}}},
        }
        tolerated: list[str] = []
        problems = canary.cache_problems(
            canary.build_outcomes(jobs), SET, "python-typing-inspection",
            locks=locks, tolerated=tolerated,
        )
        self.assertEqual(problems, [])
        self.assertEqual(tolerated, [
            "pass2: vulkan-headers recompiled due to buildroot NEVRA changes"
            " (-bash-5.2-1.fc44.x86_64)"
        ])

    def test_a_compile_in_pass2_without_a_pass2_lock_still_fails(self) -> None:
        """The lock download is continue-on-error: no pass2 lock means no tolerance."""
        jobs = healthy_jobs()
        for entry in jobs:
            if entry["name"].startswith("pass2") and entry["name"].endswith("(vulkan-headers)"):
                entry["steps"][1]["conclusion"] = "success"
        locks = {"pass1": {"vulkan-headers": {"buildroot": {"rpms": [
            {"name": "gettext", "version": "0.22", "release": "4.hum1", "arch": "x86_64"}
        ]}}}}
        tolerated: list[str] = []
        problems = canary.cache_problems(
            canary.build_outcomes(jobs), SET, "python-typing-inspection",
            locks=locks, tolerated=tolerated,
        )
        self.assertEqual(len(problems), 1)
        self.assertIn("pass2: vulkan-headers was compiled", problems[0])
        self.assertEqual(tolerated, [])

    def test_read_pass_locks_discovers_prefixes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            p1 = root / "p1-lock-s0-libical"
            p1.mkdir(parents=True)
            (p1 / "buildroot_lock.json").write_text(json.dumps({
                "buildroot": {"rpms": [{"name": "bash", "version": "5.2", "release": "1.fc44", "arch": "x86_64"}]}
            }))
            p2 = root / "p2-lock-s0-libical"
            p2.mkdir(parents=True)
            (p2 / "buildroot_lock.json").write_text(json.dumps({
                "buildroot": {"rpms": [{"name": "bash", "version": "5.2", "release": "2.fc44", "arch": "x86_64"}]}
            }))
            locks = canary.read_pass_locks(root)
            self.assertIn("pass1", locks)
            self.assertIn("pass2", locks)
            self.assertEqual(canary.lock_nevras(locks["pass1"]["libical"]), ["bash-5.2-1.fc44.x86_64"])
            self.assertEqual(canary.lock_nevras(locks["pass2"]["libical"]), ["bash-5.2-2.fc44.x86_64"])

    def test_the_summary_names_every_outcome(self) -> None:
        outcomes = canary.build_outcomes(healthy_jobs())
        text = canary.summary(outcomes, [])
        self.assertIn("| pass2 | `vulkan-headers` | cache hit |", text)

    def test_the_summary_keeps_tolerated_compiles_next_to_failures(self) -> None:
        outcomes = canary.build_outcomes(healthy_jobs())
        text = canary.summary(outcomes, ["pass2: libical was failed, not a cache hit"], ["pass3: vulkan-headers recompiled"])
        self.assertIn("**Failed:**", text)
        self.assertIn("- pass2: libical was failed, not a cache hit", text)
        self.assertIn("**Tolerated compiles**", text)
        self.assertIn("- pass3: vulkan-headers recompiled", text)


class FlakyCheckVerdictTests(unittest.TestCase):
    JOBS = [job('pass4 / rebuild0 (["libical"]) / build (libical)', "success", "success")]
    GOOD = [
        {"title": "flaky %check retry", "message": "libical failed in %check (exit 1); retrying the build once"},
        {"title": "flaky %check", "message": "libical failed %check once and passed on retry"},
    ]

    def test_a_retried_compile_passes(self) -> None:
        self.assertEqual(canary.flaky_problems(self.JOBS, "pass4", "libical", self.GOOD), [])

    def test_a_cache_hit_proves_nothing(self) -> None:
        hit = [job('pass4 / rebuild0 (["libical"]) / build (libical)', "skipped", "success")]
        self.assertTrue(canary.flaky_problems(hit, "pass4", "libical", self.GOOD))

    def test_a_missing_retry_annotation_fails(self) -> None:
        self.assertTrue(canary.flaky_problems(self.JOBS, "pass4", "libical", self.GOOD[1:]))
        self.assertTrue(canary.flaky_problems(self.JOBS, "pass4", "libical", self.GOOD[:1]))


class StateAndIncrementalTests(unittest.TestCase):
    def test_the_state_label_must_record_the_set(self) -> None:
        label = json.dumps({"inputs": {name: "0" * 16 for name in SET}, "failed": {}})
        config = {"config": {"Labels": {"org.projectbluefin.factory.state": label}}}
        self.assertEqual(canary.check_state(config, SET), [])
        self.assertTrue(canary.check_state({"config": {"Labels": {}}}, SET))
        self.assertTrue(canary.check_state(config, SET | {"extra"}))

    def test_incremental_selection_and_waves(self) -> None:
        jobs = [
            job('pass5 / rebuild0 (["vulkan-headers"]) / build (vulkan-headers)', "success", "success"),
            job('pass5 / rebuild1 (["vulkan-loader"]) / build (vulkan-loader)', "skipped", "success"),
        ]
        expected = {"vulkan-headers": 0, "vulkan-loader": 1}
        self.assertEqual(canary.incremental_problems(
            jobs, ["vulkan-headers", "vulkan-loader"], expected, "pass5"), [])
        # libical selected too: not incremental.
        self.assertTrue(canary.incremental_problems(
            jobs, ["libical", "vulkan-headers", "vulkan-loader"], expected, "pass5"))
        # vulkan-loader at its config stage 4: waves not solved.
        staged = [dict(jobs[0]), dict(jobs[1], name='pass5 / rebuild4 (["vulkan-loader"]) / build (vulkan-loader)')]
        self.assertTrue(canary.incremental_problems(
            staged, ["vulkan-headers", "vulkan-loader"], expected, "pass5"))
        # Nothing selected at all -- what a missing state label produces.
        self.assertTrue(canary.incremental_problems([], [], expected, "pass5"))


class HermeticVerdictTests(unittest.TestCase):
    @staticmethod
    def lock(*rpms):
        return {"buildroot": {"rpms": [{"name": n, "url": u} for n, u in rpms]},
                "bootstrap": {"pull_digest": "sha256:" + "a" * 64}}

    def locks(self):
        return {
            "libical": self.lock(("gcc", "https://x/gcc.rpm")),
            "vulkan-headers": self.lock(("cmake", "https://x/cmake.rpm")),
            "vulkan-loader": self.lock(
                ("vulkan-headers", "file:///work/prior/result/noarch/vulkan-headers.rpm")),
        }

    def test_a_locked_offline_build_of_the_set_passes(self) -> None:
        outcomes = {"libical": "compiled", "vulkan-headers": "cache hit", "vulkan-loader": "compiled"}
        self.assertEqual(canary.hermetic_problems(
            outcomes, self.locks(), SET, {"vulkan-loader": "vulkan-headers"}), [])

    def test_a_stage_provider_from_the_network_is_refused(self) -> None:
        locks = self.locks()
        locks["vulkan-loader"] = self.lock(("vulkan-headers", "https://fedora/vulkan-headers.rpm"))
        outcomes = dict.fromkeys(SET, "compiled")
        self.assertTrue(canary.hermetic_problems(
            outcomes, locks, SET, {"vulkan-loader": "vulkan-headers"}))

    def test_a_missing_lock_or_bootstrap_pin_is_refused(self) -> None:
        outcomes = dict.fromkeys(SET, "compiled")
        locks = self.locks()
        del locks["libical"]
        self.assertTrue(canary.hermetic_problems(outcomes, locks, SET, {}))
        locks = self.locks()
        locks["libical"]["bootstrap"] = {}
        self.assertTrue(canary.hermetic_problems(outcomes, locks, SET, {}))

    def test_read_locks_from_downloaded_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("p6-lock-s0-vulkan-headers", "p6-lock-s1-vulkan-loader"):
                (root / name / "lock").mkdir(parents=True)
                (root / name / "lock" / "buildroot_lock.json").write_text(json.dumps({"n": name}))
            locks = canary.read_locks(root)
        self.assertEqual(sorted(locks), ["vulkan-headers", "vulkan-loader"])

    def test_a_hermetic_offline_build_counts_as_compiled(self) -> None:
        jobs = [{"name": 'pass6 / rebuild0 (["libical"]) / build (libical)', "conclusion": "success",
                 "steps": [{"name": canary.RESTORE_STEP, "conclusion": "success"},
                           {"name": canary.BUILD_STEP, "conclusion": "skipped"},
                           {"name": canary.HERMETIC_BUILD_STEP, "conclusion": "success"}]}]
        self.assertEqual(canary.build_outcomes(jobs)["pass6"]["libical"], "compiled")


class LoadJobsTests(unittest.TestCase):
    STALE = {
        "name": 'pass6 / rebuild1 (["vulkan-loader"]) / build (vulkan-loader)',
        "status": "completed", "conclusion": "success",
        "steps": [{"name": canary.RESTORE_STEP, "conclusion": "success"}],
    }
    COMPLETE = {**STALE, "steps": STALE["steps"] + [
        {"name": canary.HERMETIC_BUILD_STEP, "conclusion": "success"}]}
    ENV = {"REPOSITORY": "owner/repo", "RUN_ID": "42", "RUN_ATTEMPT": "2"}

    def test_unsettled_only_successful_completed_builds_missing_steps(self) -> None:
        self.assertEqual(canary.unsettled_build_jobs([self.STALE]), [self.STALE["name"]])
        self.assertEqual(canary.unsettled_build_jobs([self.COMPLETE]), [])
        self.assertEqual(canary.unsettled_build_jobs([{**self.STALE, "conclusion": "failure"}]), [])

    def test_reloads_and_persists_complete_jobs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "jobs.json"
            path.write_text(json.dumps([self.STALE]))
            with mock.patch.dict(os.environ, self.ENV, clear=True), \
                    mock.patch.object(canary.time, "sleep") as sleep, \
                    mock.patch.object(canary.subprocess, "run",
                                      return_value=mock.Mock(stdout=json.dumps(self.COMPLETE) + "\n")) as run:
                self.assertEqual(canary.load_jobs(path), [self.COMPLETE])
            self.assertEqual(json.loads(path.read_text()), [self.COMPLETE])
            sleep.assert_called_once_with(30.0)
            run.assert_called_once_with(
                ["gh", "api", "--paginate",
                 "repos/owner/repo/actions/runs/42/attempts/2/jobs?per_page=100", "--jq", ".jobs[]"],
                check=True, capture_output=True, text=True)

    def test_missing_run_environment_reads_only_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "jobs.json"
            path.write_text(json.dumps([self.STALE]))
            with mock.patch.dict(os.environ, {"REPOSITORY": "owner/repo", "RUN_ATTEMPT": "2"}, clear=True), \
                    mock.patch.object(canary.subprocess, "run") as run:
                self.assertEqual(canary.load_jobs(path), [self.STALE])
            run.assert_not_called()

    def test_retry_limit_returns_stale_jobs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "jobs.json"
            path.write_text(json.dumps([self.STALE]))
            with mock.patch.dict(os.environ, self.ENV, clear=True), \
                    mock.patch.object(canary.time, "sleep") as sleep, \
                    mock.patch.object(canary.subprocess, "run",
                                      return_value=mock.Mock(stdout=json.dumps(self.STALE))) as run:
                self.assertEqual(canary.load_jobs(path), [self.STALE])
            self.assertEqual(run.call_count, 4)
            self.assertEqual(sleep.call_count, 4)

    def test_verify_built_reloads_before_verdict(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "jobs.json"
            path.write_text(json.dumps([self.STALE]))
            with mock.patch.dict(os.environ, self.ENV, clear=True), \
                    mock.patch.object(canary.time, "sleep"), \
                    mock.patch.object(canary.subprocess, "run",
                                      return_value=mock.Mock(stdout=json.dumps(self.COMPLETE))):
                self.assertEqual(canary.main([
                    "verify-built", str(path), "--pass", "pass6", "--set", '["vulkan-loader"]',
                ]), 0)


class EarlyPublishTests(unittest.TestCase):
    def jobs(self, oci="success", early_end="2026-09-26T02:05:00Z"):
        return [
            {"name": "pass1 / publish0 / publish", "completed_at": early_end,
             "steps": [{"name": "Publish the repository as an OCI image", "conclusion": oci}]},
            {"name": "pass1 / publish / publish", "started_at": "2026-09-26T02:09:00Z", "steps": []},
        ]

    def test_an_early_image_before_the_final_one_passes(self) -> None:
        self.assertEqual(canary.early_publish_problems(self.jobs(), "pass1", 0), [])

    def test_no_image_or_a_late_one_fails(self) -> None:
        self.assertTrue(canary.early_publish_problems(self.jobs(oci="skipped"), "pass1", 0))
        self.assertTrue(canary.early_publish_problems(self.jobs(early_end="2026-09-26T02:10:00Z"), "pass1", 0))
        self.assertTrue(canary.early_publish_problems([], "pass1", 0))


class SettledStepTests(unittest.TestCase):
    """The jobs API reports a finished job before its steps settle (#1397).

    Reading then makes every passing build look `unclear (build None, restore
    None)`, which failed verify-hermetic and verify-lane on unrelated pull
    requests at once. These prove the read waits for the settled shape and
    that only a step GitHub has not concluded is waited on.
    """

    LIBICAL = 'pass1 / rebuild0 (["libical"]) / build (libical)'

    def build_job(self, steps: list[dict], conclusion: str = "success") -> dict:
        return {"name": self.LIBICAL, "conclusion": conclusion, "steps": steps}

    def test_no_steps_yet_is_unsettled(self) -> None:
        self.assertEqual(canary.unsettled_build_jobs([self.build_job([])]), [self.LIBICAL])

    def test_a_step_still_missing_its_conclusion_is_unsettled(self) -> None:
        # The shape seen in run 47250853866: restore concluded, build had not.
        steps = [{"name": canary.RESTORE_STEP, "conclusion": "success"},
                 {"name": canary.BUILD_STEP, "conclusion": None}]
        self.assertEqual(canary.unsettled_build_jobs([self.build_job(steps)]), [self.LIBICAL])

    def test_a_hermetic_lane_still_settling_is_unsettled_not_a_cache_hit(self) -> None:
        # The container lane is skipped as it always is on a hermetic build;
        # the hermetic step is listed but has no conclusion yet. It must not
        # read as skipped, which would turn the job into a settled cache hit.
        steps = [{"name": canary.BUILD_STEP, "conclusion": "skipped"},
                 {"name": canary.HERMETIC_BUILD_STEP, "conclusion": None},
                 {"name": canary.RESTORE_STEP, "conclusion": "success"}]
        self.assertEqual(canary.unsettled_build_jobs([self.build_job(steps)]), [self.LIBICAL])
        outcome = canary.build_outcomes([self.build_job(steps)])["pass1"]["libical"]
        self.assertNotEqual(outcome, "cache hit")
        self.assertTrue(outcome.startswith("unclear"))

    def test_settled_compiled_hermetic_and_cache_hit_jobs_are_not(self) -> None:
        compiled = [{"name": canary.BUILD_STEP, "conclusion": "success"},
                    {"name": canary.RESTORE_STEP, "conclusion": "success"}]
        hermetic = [{"name": canary.BUILD_STEP, "conclusion": "skipped"},
                    {"name": canary.HERMETIC_BUILD_STEP, "conclusion": "success"},
                    {"name": canary.RESTORE_STEP, "conclusion": "success"}]
        cache_hit = [{"name": canary.BUILD_STEP, "conclusion": "skipped"},
                     {"name": canary.RESTORE_STEP, "conclusion": "success"}]
        for steps in (compiled, hermetic, cache_hit):
            with self.subTest(steps=steps):
                self.assertEqual(canary.unsettled_build_jobs([self.build_job(steps)]), [])

    def test_failed_skipped_and_non_build_jobs_are_not_waited_on(self) -> None:
        jobs = [
            self.build_job([], conclusion="failure"),
            self.build_job([], conclusion="skipped"),
            {"name": "pass1 / rebuild3", "conclusion": "success", "steps": []},
            {"name": "verify-lane", "conclusion": "success", "steps": []},
        ]
        self.assertEqual(canary.unsettled_build_jobs(jobs), [])

    def test_a_settled_skipped_build_is_reported_not_waited_on(self) -> None:
        steps = [{"name": canary.BUILD_STEP, "conclusion": "skipped"},
                 {"name": canary.RESTORE_STEP, "conclusion": "skipped"}]
        self.assertEqual(canary.unsettled_build_jobs([self.build_job(steps)]), [])

    def test_reads_again_until_the_steps_settle(self) -> None:
        settled = self.build_job([{"name": canary.RESTORE_STEP, "conclusion": "success"},
                                  {"name": canary.BUILD_STEP, "conclusion": "success"}])
        reads = iter([[self.build_job([])], [self.build_job([])], [settled]])
        times = FakeTime()
        with contextlib.redirect_stderr(io.StringIO()):
            jobs = canary.fetch_jobs(lambda: next(reads), timeout=600, interval=15,
                                     sleep=times.sleep, clock=times.clock)
        self.assertEqual(times.slept, [15, 15])
        self.assertEqual(canary.build_outcomes(jobs), {"pass1": {"libical": "compiled"}})

    def test_gives_up_at_the_timeout_and_reports_what_it_read(self) -> None:
        empty = [self.build_job([])]
        times = FakeTime()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            jobs = canary.fetch_jobs(lambda: empty, timeout=40, interval=15,
                                     sleep=times.sleep, clock=times.clock)
        self.assertEqual(jobs, empty)
        self.assertEqual(times.slept, [15, 15, 10])
        self.assertIn("still reports no step results", err.getvalue())

    def test_gh_run_jobs_flattens_every_page(self) -> None:
        pages = [{"jobs": [{"name": "a"}]}, {"jobs": [{"name": "b"}]}]
        done = subprocess.CompletedProcess([], 0, stdout=json.dumps(pages), stderr="")
        with mock.patch.object(canary.subprocess, "run", return_value=done) as run:
            jobs = canary.gh_run_jobs("o/r", "17", "2")
        self.assertEqual([j["name"] for j in jobs], ["a", "b"])
        self.assertEqual(
            run.call_args.args[0][-1],
            "repos/o/r/actions/runs/17/attempts/2/jobs?per_page=100",
        )


class FakeTime:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


class WorkflowShapeTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls) -> None:
        cls.workflow = yaml.safe_load(CANARY.read_text())
        cls.jobs = cls.workflow["jobs"]

    def test_the_canary_set_spans_two_stages_with_a_reverse_dependency(self) -> None:
        from tools.package_inventory import source_locks

        members = json.loads(self.workflow["env"]["CANARY_SET"])
        self.assertEqual(set(members), SET)
        locks = source_locks(ROOT)
        stages = {name: locks[name].get("stage") or 0 for name in members}
        self.assertGreater(len(set(stages.values())), 1)
        spec = (ROOT / "packages" / "vulkan-loader" / "vulkan-loader.spec").read_text()
        self.assertRegex(spec, r"(?m)^BuildRequires:\s+vulkan-headers = %\{version\}$")
        self.assertLess(stages["vulkan-headers"], stages["vulkan-loader"])

    def test_the_read_only_canary_builds_the_same_set(self) -> None:
        # Both workflows exercise the same staged dependencies.
        read_only = yaml.safe_load((CANARY.parent / "canary-read-only.yml").read_text())
        self.assertEqual(
            json.loads(read_only["env"]["CANARY_SET"]),
            json.loads(self.workflow["env"]["CANARY_SET"]),
        )

    def test_every_verify_step_reads_jobs_through_fetch_jobs(self) -> None:
        # A direct read can catch a finished build before its steps settle and
        # fail the check on a build that passed (#1397).
        for path in (CANARY, CANARY.parent / "canary-read-only.yml"):
            text = path.read_text()
            self.assertNotIn("/jobs?per_page=100", text, path.name)
            self.assertIn("tools/canary.py fetch-jobs", text, path.name)

    def test_every_download_waits_out_a_server_error(self) -> None:
        # One HTTP 503 on a helper script failed a Canary whose image had
        # already been built and published.
        downloads = [
            line.strip()
            for job in self.jobs.values()
            for step in job.get("steps", [])
            for line in step.get("run", "").splitlines()
            if line.strip().startswith("curl ")
        ]
        self.assertTrue(downloads)
        for line in downloads:
            with self.subTest(line=line):
                self.assertRegex(line, r" --retry [1-9]")

    def test_every_canary_source_is_on_the_lookaside(self) -> None:
        from tools.package_inventory import source_locks

        locks = source_locks(ROOT)
        members = json.loads(self.workflow["env"]["CANARY_SET"]) + ["python-typing-inspection"]
        for name in members:
            with self.subTest(name=name):
                self.assertTrue(
                    locks[name]["url"].startswith("https://src.fedoraproject.org/repo/pkgs/"),
                    "a canary must not depend on a flaky upstream host",
                )

    def test_it_runs_on_every_pull_request_and_the_gate_always_reports(self) -> None:
        triggers = self.workflow.get("on", self.workflow.get(True))
        self.assertIn("pull_request", triggers)
        self.assertIsNone(triggers["pull_request"], "paths are filtered in a job, not here")
        gate = self.jobs["canary"]
        self.assertEqual(gate["name"], "Canary")
        self.assertEqual(gate["if"], "always()")
        self.assertEqual(
            set(gate["needs"]),
            {name for name in self.jobs if name != "canary"},
        )

    def test_canary_stays_within_the_rebuild_expansion_budget(self) -> None:
        # A seventh call expands every build stage again and GitHub rejects
        # the workflow before even the required check starts (#1271).
        calls = [j for j in self.jobs.values() if j.get("uses") == "./.github/workflows/rebuild-rpms.yml"]
        self.assertLessEqual(len(calls), 6)

    def test_both_cache_passes_follow_pass1_and_keep_their_verifier_inputs(self) -> None:
        self.assertNotIn("skip_publish", self.jobs["pass1"]["with"])
        self.assertNotIn("skip_publish", self.jobs["pass4"]["with"])
        build = self.jobs["cache-passes"]
        self.assertIn("pass1", build["needs"])
        self.assertIn("cache-passes", self.jobs["verify-cache"]["needs"])
        self.assertTrue(build["with"]["skip_publish"])
        self.assertTrue(build["with"]["full"])
        self.assertTrue(build["with"]["no_factory"])
        # verify-cache identifies each build by its displayed name and
        # each lock by its artifact prefix, not by matrix completion order.
        self.assertEqual(build["name"], "${{ matrix.pass }}")
        for key in ("packages", "perturb", "artifact_prefix"):
            self.assertEqual(build["with"][key], "${{ matrix." + key + " }}")
        self.assertCountEqual(build["strategy"]["matrix"]["include"], [
            {"pass": "pass2", "packages": "${{ needs.changes.outputs.set }}",
             "artifact_prefix": "p2-", "perturb": ""},
            {"pass": "pass3", "packages": "${{ needs.changes.outputs.set_plus }}",
             "artifact_prefix": "p3-", "perturb": '["python-typing-inspection"]'},
        ])

    def test_pass4_fails_one_package_on_purpose_and_is_judged_separately(self) -> None:
        pass4 = self.jobs["pass4"]["with"]
        self.assertEqual(pass4["inject_failure"], '["vulkan-loader"]')
        self.assertEqual(pass4["publish_tag"], "${{ needs.changes.outputs.tag }}")
        verify = self.jobs["verify-failure"]
        self.assertIn("always()", verify["if"])
        script = verify["steps"][-1]["run"]
        self.assertIn("\'[\"vulkan-loader\"]\'", script)
        self.assertIn('test "$DIGEST" != "$PASS1_DIGEST"', script)
        gate = next(s for s in self.jobs["canary"]["steps"] if s.get("name") == "Decide")["run"]
        self.assertIn('.key != "pass4"', gate)

    def test_pass5_is_incremental_against_pass1s_digest(self) -> None:
        pass5 = self.jobs["pass5"]
        self.assertEqual(pass5["needs"], ["changes", "pass1"])
        self.assertNotIn("full", pass5["with"])
        self.assertEqual(pass5["with"]["factory_tag"], "${{ needs.pass1.outputs.digest }}")
        self.assertEqual(pass5["with"]["perturb"], '["vulkan-headers"]')
        self.assertTrue(pass5["with"]["skip_publish"])
        spec = (ROOT / "packages" / "vulkan-loader" / "vulkan-loader.spec").read_text()
        self.assertIn("vulkan-headers", spec)

    def test_every_pass_shares_one_salt_and_its_own_artifact_prefix(self) -> None:
        # recipe-build has its own cache policy, but shares the artifact store.
        passes = [n for n, j in self.jobs.items() if j.get("uses") and n != "recipe-build"]
        prefixes = [
            row["artifact_prefix"]
            for job in self.jobs.values() if job.get("uses")
            for row in job.get("strategy", {}).get("matrix", {}).get("include", [job["with"]])
        ]
        self.assertEqual(len(set(prefixes)), len(prefixes))
        salts = {self.jobs[n]["with"]["cache_salt"] for n in passes}
        self.assertEqual(salts, {"${{ needs.changes.outputs.salt }}"})

    def test_changed_recipes_build_unpublished_and_gate_the_check(self) -> None:
        build = self.jobs["recipe-build"]
        self.assertEqual(build["with"]["factory_tag"], "latest")
        self.assertTrue(build["with"]["skip_publish"])
        self.assertNotIn("publish_tag", build["with"])
        self.assertEqual(build["with"]["cache_salt"], "${{ needs.changes.outputs.recipe_salt }}")
        self.assertEqual(self.jobs["changes"]["outputs"]["recipe_salt"], "${{ steps.name.outputs.recipe_salt }}")
        self.assertIn("changes", build["needs"])
        verify = self.jobs["verify-recipes"]
        self.assertIn("always()", verify["if"])
        self.assertIn("bump_gate.py decide", verify["steps"][-1]["run"])
        gate = next(s for s in self.jobs["canary"]["steps"] if s.get("name") == "Decide")["run"]
        # Judged before the "no pipeline path changed" early pass.
        self.assertLess(gate.index('"$RECIPES" != success'), gate.index('if [ "$FORK" != true ] && [ "$RUN" != true ]'))

    def test_only_same_repository_recipe_changes_use_production_keys(self) -> None:
        step = next(s for s in self.jobs["changes"]["steps"] if s.get("id") == "name")
        for ref, pr, pipeline, fork, production in (
            ("77/merge", "77", "false", "false", True),
            ("77/merge", "77", "false", "true", False),
            ("77/merge", "77", "true", "false", False),
            ("canary/pr-77", "", "true", "false", False),  # normal maintainer dispatch
            ("canary/pr-77", "", "false", "false", False),  # even if no pipeline path changed
        ):
            with self.subTest(ref=ref, pipeline=pipeline, fork=fork), tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp) / "outputs"
                subprocess.run(
                    ["bash", "-c", step["run"]], cwd=ROOT, check=True, capture_output=True,
                    env={"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(output),
                         "CANARY_SET": self.workflow["env"]["CANARY_SET"], "PR": pr,
                         "REF_NAME": ref, "RUN": pipeline, "FORK": fork, "FORCE": "", "LANE_PACKAGES": ""},
                )
                values = dict(line.split("=", 1) for line in output.read_text().splitlines())
                self.assertIn("recipe_salt", values)
                self.assertEqual(values["recipe_salt"] == "", production)

    def test_a_failed_cache_pass_still_blocks_canary(self) -> None:
        decide = next(s for s in self.jobs["canary"]["steps"] if s.get("name") == "Decide")
        for result, expected in (("success", 0), ("failure", 1), ("skipped", 1)):
            with self.subTest(result=result):
                done = subprocess.run(
                    ["bash", "-c", decide["run"]], capture_output=True,
                    env={"PATH": os.environ["PATH"], "EVENT": "pull_request", "RUN": "true",
                         "FORK": "false", "RECIPES": "success",
                         "RESULTS": json.dumps({"cache-passes": {"result": result}})},
                )
                self.assertEqual(done.returncode, expected, done.stderr)

    def test_fork_pipeline_detection_does_not_run_a_changed_classifier(self) -> None:
        step = next(s for s in self.jobs["changes"]["steps"] if s.get("id") == "paths")
        with tempfile.TemporaryDirectory() as tmp:
            git = Path(tmp) / "git"
            git.write_text('#!/bin/sh\ncase "$1" in merge-base) echo base;; diff) exit 1;; *) exit 99;; esac\n')
            git.chmod(0o755)
            python = Path(tmp) / "python3"
            python.write_text("#!/bin/sh\nexit 99\n")
            python.chmod(0o755)
            output = Path(tmp) / "output"
            subprocess.run(
                ["bash", "-c", step["run"]], check=True, capture_output=True,
                env={"PATH": f"{tmp}:{os.environ['PATH']}", "EVENT": "pull_request",
                     "HEAD_REPO": "fork/repo", "REPO": "base/repo", "PR": "77",
                     "PR_BASE_SHA": "base", "PR_HEAD_SHA": "head", "GITHUB_OUTPUT": str(output)},
            )
            self.assertEqual(output.read_text().splitlines(), ["run=true", "fork=true"])

    def test_fork_gate_requires_same_run_recipe_verdict_or_maintainer_proof(self) -> None:
        recipe_build = self.jobs["recipe-build"]
        verify = self.jobs["verify-recipes"]
        for job in (recipe_build, verify):
            self.assertIn("github.event_name == 'pull_request' && needs.changes.outputs.run == 'false'",
                          job["if"])
        self.assertIn("recipe-build", verify["needs"])
        self.assertIn("verify-recipes", self.jobs["canary"]["needs"])
        decide = self.jobs["canary"]["steps"][-1]
        self.assertEqual(decide["env"]["HEAD_SHA"],
                         "${{ github.event.pull_request.head.sha || github.sha }}")
        self.assertEqual(decide["env"]["RECIPES"], "${{ needs.verify-recipes.result }}")
        for pipeline, result, event, expected in (
            ("false", "success", "pull_request", 0),
            ("false", "failure", "pull_request", 1),
            ("false", "skipped", "pull_request", 1),
            ("false", "", "pull_request", 1),
            ("false", "success", "workflow_dispatch", 1),
            ("true", "success", "pull_request", 42),
        ):
            with self.subTest(pipeline=pipeline, result=result, event=event), tempfile.TemporaryDirectory() as tmp:
                gh = Path(tmp) / "gh"
                gh.write_text("#!/bin/sh\nexit 42\n")
                gh.chmod(0o755)
                done = subprocess.run(
                    ["bash", "-c", decide["run"]], cwd=tmp, capture_output=True,
                    env={"PATH": f"{tmp}:{os.environ['PATH']}", "EVENT": event,
                         "RUN": pipeline, "FORK": "true", "RECIPES": result,
                         "REPO": "test/repo", "PR": "77"},
                )
                self.assertEqual(done.returncode, expected, done.stderr)

    def test_recipe_verifier_requires_success_and_complete_package_coverage(self) -> None:
        verify = self.jobs["verify-recipes"]["steps"][-1]["run"]
        for result, build_list, expected in (
            ("success", '["alpha","beta"]', 0),
            ("success", '["alpha"]', 1),
            ("success", "", 1),
            ("failure", '["alpha","beta"]', 1),
            ("skipped", '[]', 1),
        ):
            with self.subTest(result=result, build_list=build_list), tempfile.TemporaryDirectory() as tmp:
                done = subprocess.run(
                    ["bash", "-c", verify], cwd=ROOT, capture_output=True,
                    env={"PATH": os.environ["PATH"], "RUNNER_TEMP": tmp,
                         "PLAN": "success", "PACKAGES": '["alpha","beta"]',
                         "BUILD_LIST": build_list, "FAILED": "[]", "INFRA_FAILED": "[]",
                         "RESULT": result, "SHA": "a" * 40, "RUN_URL": "https://example.com/run"},
                )
                self.assertEqual(done.returncode, expected, done.stdout + done.stderr)

    def test_the_fork_button_copies_recipe_changes(self) -> None:
        # canary-fork-pr.yml skips a fork whose files cannot affect the canary
        # set; a recipe change still needs the maintainer-run build.
        button = yaml.safe_load((CANARY.parent / "canary-fork-pr.yml").read_text())
        check = next(s for j in button["jobs"].values() for s in j["steps"] if s.get("id") == "check")["run"]
        self.assertIn("grep -qE '^(packages/|config/upstream-sources\\.json$)' files.txt", check)
        self.assertLess(check.index("grep -qE"), check.index("action=skip"))


class BuildStageShapeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.workflow = yaml.safe_load(BUILD_STAGE.read_text())
        cls.jobs = cls.workflow["jobs"]

    def test_cache_push_requires_a_nonfork_event(self) -> None:
        publish = next(step for step in self.jobs["build"]["steps"]
                       if step.get("name") == "Publish package RPM cache")
        self.assertIn("github.event_name != 'pull_request' || "
                      "github.event.pull_request.head.repo.full_name == github.repository",
                      publish["if"])

    def test_plan_filters_injected_failures_before_build_matrix(self) -> None:
        self.assertIn("plan", self.jobs)
        plan_outputs = self.jobs["plan"]["outputs"]
        self.assertIn("packages", plan_outputs)
        build = self.jobs["build"]
        self.assertEqual(build.get("needs"), "plan")
        self.assertIn("needs.plan.outputs.packages != '[]'", build.get("if", ""))
        self.assertIn("needs.plan.outputs.packages", build["strategy"]["matrix"]["package"])
        self.assertNotIn("continue-on-error", build)
        for step in build["steps"]:
            self.assertNotIn("Fail this package on purpose for the canary", step.get("name", ""))

    def test_filter_drops_injected_packages(self) -> None:
        import subprocess

        filter_cmd = (
            'jq -c --argjson drop "${INJECT:-[]}" '
            "'map(select(. as $p | $drop | index($p) | not))' <<<\"$PACKAGES\""
        )

        def run_filter(packages: str, inject: str) -> list[str]:
            res = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", filter_cmd],
                env={"PACKAGES": packages, "INJECT": inject},
                capture_output=True,
                text=True,
                check=True,
            )
            return json.loads(res.stdout)

        self.assertEqual(
            run_filter('["libical", "vulkan-headers", "vulkan-loader"]', ""),
            ["libical", "vulkan-headers", "vulkan-loader"],
        )
        self.assertEqual(
            run_filter('["libical", "vulkan-headers", "vulkan-loader"]', '["vulkan-loader"]'),
            ["libical", "vulkan-headers"],
        )
        self.assertEqual(
            run_filter('["vulkan-loader"]', '["vulkan-loader"]'),
            [],
        )


class MainTests(unittest.TestCase):
    """The command line .github/workflows/canary.yml actually gates on.

    Every step in canary.yml reads an exit status from ``canary.py``: zero is a
    pass, non-zero fails the step. The predicates above are proven directly, so
    what is left to prove is the layer between them and the workflow -- that
    each subcommand routes to its predicate with the arguments it was handed,
    that a problem list becomes exit 1 and an empty one exit 0, and that the
    operator sees the ``::error`` annotation or the step summary that explains
    the verdict. Getting any of that wrong leaves the canary green by accident.
    """

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(prefix="canary-main-")
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)

    def run_main(self, argv: list[str], stdin: str = "") -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(stdin)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = canary.main(argv)
        return code, out.getvalue(), err.getvalue()

    def jobs_file(self, jobs: list[dict], name: str = "jobs.json") -> str:
        path = self.work / name
        path.write_text(json.dumps(jobs))
        return str(path)

    # -- touches-pipeline (canary.yml:124) ---------------------------------
    #
    # The workflow branches on the status directly, so an inverted exit would
    # skip the canary on exactly the changes it exists to catch.

    def test_touches_pipeline_exits_zero_for_a_pipeline_change(self) -> None:
        code, _, _ = self.run_main(
            ["touches-pipeline"], "docs/architecture.md\ntools/publish_gate.py\n"
        )
        self.assertEqual(code, 0)

    def test_touches_pipeline_exits_one_for_recipes_and_docs(self) -> None:
        code, _, _ = self.run_main(
            ["touches-pipeline"], "packages/fish/fish.spec\ndocs/architecture.md\n"
        )
        self.assertEqual(code, 1)
        self.assertEqual(self.run_main(["touches-pipeline"], "")[0], 1)

    # -- salt (canary.yml:149) ---------------------------------------------

    def test_salt_prints_the_cache_namespace_on_stdout(self) -> None:
        code, out, _ = self.run_main(["salt"])
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), canary.salt())
        self.assertRegex(out.strip(), r"^canary-[0-9a-f]{16}$")

    # -- verify-image (canary.yml:195, :314) -------------------------------

    def test_verify_image_passes_its_arguments_through_and_reports_success(self) -> None:
        seen = {}

        def stub(image, utah_reader, expected, expect_state=False):
            seen.update(image=image, utah_reader=utah_reader, expected=expected,
                        expect_state=expect_state)
            return []

        with mock.patch.object(canary, "verify_image", stub):
            code, out, err = self.run_main([
                "verify-image", "ghcr.io/x/y@sha256:" + "a" * 64,
                "--utah-reader", "/tmp/reader.py",
                "--expect", json.dumps(sorted(SET)),
                "--expect-state",
            ])
        self.assertEqual(code, 0)
        self.assertEqual(seen["image"], "ghcr.io/x/y@sha256:" + "a" * 64)
        self.assertEqual(seen["utah_reader"], Path("/tmp/reader.py"))
        self.assertEqual(seen["expected"], SET)
        self.assertTrue(seen["expect_state"])
        self.assertIn("carries exactly the canary set", out)
        self.assertEqual(err, "")

    def test_verify_image_annotates_and_fails_on_a_problem(self) -> None:
        with mock.patch.object(canary, "verify_image", lambda *a, **k: ["one layer"]):
            code, _, err = self.run_main([
                "verify-image", "ghcr.io/x/y@sha256:" + "a" * 64,
                "--utah-reader", "/tmp/reader.py", "--expect", "[]",
            ])
        self.assertEqual(code, 1)
        self.assertIn("::error title=canary image::one layer", err)

    # -- fetch-jobs (every verify step) ------------------------------------

    def test_fetch_jobs_prints_the_jobs_once_they_settle(self) -> None:
        settled = [dict(job('pass1 / rebuild0 (["libical"]) / build (libical)',
                            "success", "success"), id=7)]
        seen = {}

        def run(*args):
            seen["args"] = args
            return settled

        with mock.patch.object(canary, "gh_run_jobs", run):
            code, out, err = self.run_main([
                "fetch-jobs", "--repository", "o/r", "--run-id", "17", "--attempt", "2",
            ])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), settled)
        self.assertEqual(seen["args"], ("o/r", "17", "2"))
        self.assertEqual(err, "")

    # -- verify-flaky (canary.yml:312) -------------------------------------

    FLAKY_JOB = 'pass4 / rebuild0 (["libical"]) / build (libical)'

    def flaky_annotations(self) -> list[dict]:
        return [
            {"title": "flaky %check retry",
             "message": "libical failed in %check (exit 1); retrying the build once"},
            {"title": "flaky %check", "message": "libical failed %check once and passed on retry"},
        ]

    def run_flaky(self, jobs: list[dict], annotations: list[dict]) -> tuple[int, str, str, mock.Mock]:
        completed = subprocess.CompletedProcess([], 0, stdout=json.dumps(annotations), stderr="")
        with mock.patch.object(canary.subprocess, "run", return_value=completed) as run, \
                mock.patch.dict(os.environ, {"REPOSITORY": "projectbluefin/utah-packages"}):
            code, out, err = self.run_main([
                "verify-flaky", self.jobs_file(jobs), "--pass", "pass4", "--package", "libical",
            ])
        return code, out, err, run

    def test_verify_flaky_reads_the_annotations_for_the_matching_job(self) -> None:
        jobs = [dict(job(self.FLAKY_JOB, "success", "success"), id=4242)]
        code, out, err, run = self.run_flaky(jobs, self.flaky_annotations())
        self.assertEqual(code, 0)
        self.assertIn("failed %check once, was retried, and built", out)
        self.assertEqual(err, "")
        self.assertIn(
            "repos/projectbluefin/utah-packages/check-runs/4242/annotations",
            run.call_args.args[0],
        )

    def test_verify_flaky_fails_without_the_retry_annotations(self) -> None:
        jobs = [dict(job(self.FLAKY_JOB, "success", "success"), id=4242)]
        code, _, err, _ = self.run_flaky(jobs, [])
        self.assertEqual(code, 1)
        self.assertIn("::error title=canary flaky check::", err)

    def test_verify_flaky_fails_without_calling_gh_when_the_job_is_absent(self) -> None:
        code, _, err, run = self.run_flaky([], self.flaky_annotations())
        self.assertEqual(code, 1)
        self.assertIn("::error title=canary flaky check::", err)
        run.assert_not_called()

    def run_flaky_rerun(self, jobs, responses, attempt="2"):
        def fake(args, **kwargs):
            url = next(a for a in args if a.startswith("repos/"))
            return subprocess.CompletedProcess(args, 0, stdout=responses[url], stderr="")
        env = {"REPOSITORY": "o/r", "RUN_ID": "77", "RUN_ATTEMPT": attempt}
        with mock.patch.object(canary.subprocess, "run", side_effect=fake) as run, \
                mock.patch.dict(os.environ, env):
            code, out, err = self.run_main([
                "verify-flaky", self.jobs_file(jobs), "--pass", "pass4", "--package", "libical",
            ])
        return code, out, err, run

    def test_verify_flaky_reads_annotations_from_the_attempt_that_ran_the_job(self) -> None:
        jobs = [dict(job(self.FLAKY_JOB, "success", "success"), id=5002,
                     started_at="2026-12-02T18:15:35Z")]
        responses = {
            "repos/o/r/check-runs/5002/annotations": "[]",
            "repos/o/r/actions/runs/77/attempts/1/jobs?per_page=100": json.dumps(
                {"id": 5001, "name": self.FLAKY_JOB, "started_at": "2026-12-02T18:15:35Z"}),
            "repos/o/r/check-runs/5001/annotations": json.dumps(self.flaky_annotations()),
        }
        code, _, _, _ = self.run_flaky_rerun(jobs, responses)
        self.assertEqual(code, 0)

    def test_verify_flaky_does_not_borrow_annotations_from_a_job_that_ran_again(self) -> None:
        jobs = [dict(job(self.FLAKY_JOB, "success", "success"), id=5002,
                     started_at="2026-12-02T18:15:35Z")]
        responses = {
            "repos/o/r/check-runs/5002/annotations": "[]",
            "repos/o/r/actions/runs/77/attempts/1/jobs?per_page=100": json.dumps(
                {"id": 5001, "name": self.FLAKY_JOB, "started_at": "2026-12-02T17:00:00Z"}),
            "repos/o/r/check-runs/5001/annotations": json.dumps(self.flaky_annotations()),
        }
        code, _, _, run = self.run_flaky_rerun(jobs, responses)
        self.assertEqual(code, 1)
        for call in run.call_args_list:
            self.assertNotIn("repos/o/r/check-runs/5001/annotations", call.args[0])

    def test_verify_flaky_first_attempt_does_not_look_at_other_attempts(self) -> None:
        jobs = [dict(job(self.FLAKY_JOB, "success", "success"), id=5002,
                     started_at="2026-12-02T18:15:35Z")]
        responses = {"repos/o/r/check-runs/5002/annotations": "[]"}
        code, _, _, run = self.run_flaky_rerun(jobs, responses, attempt="1")
        self.assertEqual(code, 1)
        self.assertEqual(run.call_count, 1)

    # -- verify-incremental (canary.yml:351) -------------------------------

    INCREMENTAL_JOBS = [
        job('pass5 / rebuild0 (["vulkan-headers"]) / build (vulkan-headers)', "success", "success"),
        job('pass5 / rebuild1 (["vulkan-loader"]) / build (vulkan-loader)', "skipped", "success"),
    ]
    INCREMENTAL_EXPECT = json.dumps({"vulkan-headers": 0, "vulkan-loader": 1})

    def test_verify_incremental_accepts_exactly_the_change_and_its_dependent(self) -> None:
        code, out, err = self.run_main([
            "verify-incremental", self.jobs_file(self.INCREMENTAL_JOBS),
            "--build-list", json.dumps(["vulkan-headers", "vulkan-loader"]),
            "--expect", self.INCREMENTAL_EXPECT,
        ])
        self.assertEqual(code, 0)
        self.assertIn("### Canary incremental selection", out)
        self.assertEqual(err, "")

    def test_verify_incremental_fails_when_the_selection_is_too_wide(self) -> None:
        code, _, err = self.run_main([
            "verify-incremental", self.jobs_file(self.INCREMENTAL_JOBS),
            "--build-list", json.dumps(sorted(SET)),
            "--expect", self.INCREMENTAL_EXPECT,
        ])
        self.assertEqual(code, 1)
        self.assertIn("::error title=canary incremental::", err)

    # -- verify-hermetic (canary.yml:379) ----------------------------------

    def hermetic_locks(self, staged: bool = True) -> str:
        directory = self.work / "locks"
        staged_url = "file:///work/prior/result/noarch/vulkan-headers.rpm"
        rpms = {
            "libical": ("gcc", "https://fedora/gcc.rpm"),
            "vulkan-headers": ("cmake", "https://fedora/cmake.rpm"),
            "vulkan-loader": (
                "vulkan-headers",
                staged_url if staged else "https://fedora/vulkan-headers.rpm",
            ),
        }
        for index, package in enumerate(sorted(rpms)):
            name, url = rpms[package]
            path = directory / f"p1-lock-s{index}-{package}" / "lock"
            path.mkdir(parents=True)
            (path / "buildroot_lock.json").write_text(json.dumps({
                "buildroot": {"rpms": [{"name": name, "url": url}]},
                "bootstrap": {"pull_digest": "sha256:" + "a" * 64},
            }))
        return str(directory)

    def hermetic_jobs(self) -> list[dict]:
        return [
            job(f'pass1 / rebuild0 (["{package}"]) / build ({package})', "success", "success")
            for package in sorted(SET)
        ]

    def run_hermetic(self, locks: str) -> tuple[int, str, str]:
        return self.run_main([
            "verify-hermetic", self.jobs_file(self.hermetic_jobs()),
            "--pass", "pass1", "--locks", locks, "--set", json.dumps(sorted(SET)),
            "--stage-dependency", "vulkan-loader=vulkan-headers",
        ])

    def test_verify_hermetic_accepts_locked_offline_builds(self) -> None:
        code, out, err = self.run_hermetic(self.hermetic_locks())
        self.assertEqual(code, 0)
        self.assertIn("### Canary hermetic lane", out)
        self.assertIn("- `vulkan-loader`: compiled, 1 locked packages", out)
        self.assertEqual(err, "")

    def test_verify_hermetic_fails_when_a_stage_provider_came_from_the_network(self) -> None:
        code, _, err = self.run_hermetic(self.hermetic_locks(staged=False))
        self.assertEqual(code, 1)
        self.assertIn("::error title=canary hermetic::", err)

    # -- verify-built (canary.yml:417) -------------------------------------

    def built_jobs(self, conclusion: str = "success") -> list[dict]:
        return [
            job(f'pass6 / rebuild0 (["{package}"]) / build ({package})', conclusion, "success")
            for package in sorted(SET)
        ]

    def test_verify_built_accepts_the_whole_set_and_summarises_it(self) -> None:
        code, out, err = self.run_main([
            "verify-built", self.jobs_file(self.built_jobs()),
            "--pass", "pass6", "--set", json.dumps(sorted(SET)),
        ])
        self.assertEqual(code, 0)
        self.assertIn("### Canary pass6", out)
        for package in SET:
            self.assertIn(f"- `{package}`: compiled", out)
        self.assertEqual(err, "")

    def test_verify_built_fails_when_a_package_did_not_build(self) -> None:
        code, _, err = self.run_main([
            "verify-built", self.jobs_file(self.built_jobs()[:1]),
            "--pass", "pass6", "--set", json.dumps(sorted(SET)),
        ])
        self.assertEqual(code, 1)
        self.assertIn("::error title=canary pass6::", err)

    # -- verify-early (canary.yml:220) -------------------------------------

    def early_jobs(self, oci: str = "success") -> list[dict]:
        return [
            {"name": "pass1 / publish0 / publish", "completed_at": "2026-09-26T02:05:00Z",
             "steps": [{"name": "Publish the repository as an OCI image", "conclusion": oci}]},
            {"name": "pass1 / publish / publish", "started_at": "2026-09-26T02:09:00Z",
             "steps": []},
        ]

    def test_verify_early_accepts_a_wave_published_before_the_final_image(self) -> None:
        code, out, err = self.run_main([
            "verify-early", self.jobs_file(self.early_jobs()), "--pass", "pass1", "--wave", "0",
        ])
        self.assertEqual(code, 0)
        self.assertIn("wave 0 published on its own", out)
        self.assertEqual(err, "")

    def test_verify_early_fails_when_the_wave_pushed_no_image(self) -> None:
        code, _, err = self.run_main([
            "verify-early", self.jobs_file(self.early_jobs(oci="skipped")),
            "--pass", "pass1", "--wave", "0",
        ])
        self.assertEqual(code, 1)
        self.assertIn("::error title=canary early publish::", err)

    # -- verify-cache (canary.yml:435) -------------------------------------

    def run_cache(self, jobs: list[dict]) -> tuple[int, str, str]:
        return self.run_main([
            "verify-cache", self.jobs_file(jobs),
            "--set", json.dumps(sorted(SET)), "--perturbed", "python-typing-inspection",
        ])

    def test_verify_cache_accepts_a_healthy_run_and_prints_the_step_summary(self) -> None:
        code, out, err = self.run_cache(healthy_jobs())
        self.assertEqual(code, 0)
        self.assertIn("| pass2 | `vulkan-headers` | cache hit |", out)
        self.assertIn("pass3 compiled only the perturbed package", out)
        self.assertEqual(err, "")

    def test_verify_cache_fails_when_a_cached_package_was_recompiled(self) -> None:
        jobs = healthy_jobs()
        for entry in jobs:
            if entry["name"].startswith("pass2") and entry["name"].endswith("(vulkan-headers)"):
                entry["steps"][1]["conclusion"] = "success"
        code, out, err = self.run_cache(jobs)
        self.assertEqual(code, 1)
        self.assertIn("**Failed:**", out)
        self.assertIn("::error title=canary cache::pass2: vulkan-headers was compiled", err)

    def recompile_vulkan_headers_in_pass2(self) -> list[dict]:
        jobs = healthy_jobs()
        for entry in jobs:
            if entry["name"].startswith("pass2") and entry["name"].endswith("(vulkan-headers)"):
                entry["steps"][1]["conclusion"] = "success"
        return jobs

    def write_lock(self, artifact: str, release: str) -> None:
        path = self.work / "locks" / artifact
        path.mkdir(parents=True)
        (path / "buildroot_lock.json").write_text(json.dumps({"buildroot": {"rpms": [
            {"name": "gettext", "version": "0.22", "release": release, "arch": "x86_64"}
        ]}}))

    def run_cache_with_locks(self, jobs: list[dict]) -> tuple[int, str, str]:
        return self.run_main([
            "verify-cache", self.jobs_file(jobs),
            "--set", json.dumps(sorted(SET)), "--perturbed", "python-typing-inspection",
            "--locks", str(self.work / "locks"),
        ])

    def test_verify_cache_tolerates_a_recompile_after_a_buildroot_shift(self) -> None:
        self.write_lock("p1-lock-s0-vulkan-headers", "4.hum1")
        self.write_lock("p2-lock-s0-vulkan-headers", "4.1.hum1")
        code, out, err = self.run_cache_with_locks(self.recompile_vulkan_headers_in_pass2())
        self.assertEqual(code, 0)
        self.assertIn("| pass2 | `vulkan-headers` | compiled |", out)
        self.assertIn("**Tolerated compiles**", out)
        self.assertIn("pass2: vulkan-headers recompiled due to buildroot NEVRA changes", out)
        self.assertNotIn("pass2 compiled nothing", out)
        self.assertIn("::notice title=canary cache::pass2: vulkan-headers recompiled", err)
        self.assertNotIn("::error", err)

    def test_verify_cache_fails_a_recompile_when_the_pass2_lock_is_missing(self) -> None:
        self.write_lock("p1-lock-s0-vulkan-headers", "4.hum1")
        code, out, err = self.run_cache_with_locks(self.recompile_vulkan_headers_in_pass2())
        self.assertEqual(code, 1)
        self.assertIn("**Failed:**", out)
        self.assertIn("::error title=canary cache::pass2: vulkan-headers was compiled", err)
        self.assertNotIn("::notice", err)

    # -- the subcommand set itself -----------------------------------------

    def test_every_subcommand_the_workflow_invokes_is_dispatched(self) -> None:
        """A rename in canary.py that canary.yml did not follow fails here."""
        invoked = set(re.findall(
            r"(?<!\w)canary\.py\s+([a-z-]+)", (ROOT / ".github" / "workflows" / "canary.yml").read_text()
        ))
        self.assertTrue(invoked)
        for command in sorted(invoked):
            with self.subTest(command=command):
                with self.assertRaises(SystemExit) as raised:
                    self.run_main([command, "--help"])
                self.assertEqual(raised.exception.code, 0)

    def test_an_unknown_subcommand_is_refused(self) -> None:
        with self.assertRaises(SystemExit) as raised:
            self.run_main(["verify-everything"])
        self.assertNotEqual(raised.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
