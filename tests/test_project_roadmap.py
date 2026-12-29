"""Tests for structured project roadmaps (outcomes + steps), combined step+artifact dependency graph, parallel readiness, legacy derivation, unified closure gate, and CLI flags."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
from typing import Any
from unittest.mock import patch
import unittest

from tests.helpers import SwappableServerHarness
from xreview import cli
from xreview.client import RemoteAPIError, ReviewClient
from xreview.store import ReviewStore
from xreview.ui import DASHBOARD_HTML


def _sample_artifacts(*, api_status: str = "in_progress", ext_status: str = "planned") -> list[dict[str, Any]]:
    return [
        {
            "key": "baseline-report",
            "title": "Baseline verification report",
            "status": "ready",
            "summary": "Verified baseline foundation.",
        },
        {
            "key": "api-schema",
            "title": "API schema contract",
            "status": api_status,
            "summary": "OpenAPI and payload contract.",
        },
        {
            "key": "ext-stand-config",
            "title": "External staging stand credentials",
            "status": ext_status,
            "summary": "Provided by external infra team.",
        },
    ]


class ProjectRoadmapStoreAndApiTest(unittest.TestCase):
    def test_schema_bounds_empty_outcome_and_unknown_references(self) -> None:
        """Reject malformed outcomes/steps, empty outcomes, >1 artifact producer, missing value/check/evidence/defer_reason, and unknown fields."""
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)

            base_outcome = {
                "key": "o1",
                "title": "Core contract",
                "result": "API contract works end-to-end",
                "check": "Contract tests pass",
            }
            base_step = {
                "key": "s1",
                "outcome_key": "o1",
                "title": "Write schema",
                "value": "Locks down wire types early",
                "check": "Schema unit tests green",
            }

            # 1. Outcomes without steps (or steps without outcomes) -> 400.
            with self.assertRaises(RemoteAPIError) as err_no_steps:
                client.create_project(
                    title="Missing steps",
                    goal="Test validation",
                    outcomes=[base_outcome],
                )
            self.assertEqual(err_no_steps.exception.status, 400)

            with self.assertRaises(RemoteAPIError) as err_no_outcomes:
                client.create_project(
                    title="Missing outcomes",
                    goal="Test validation",
                    steps=[base_step],
                )
            self.assertEqual(err_no_outcomes.exception.status, 400)

            # 2. >12 outcomes or >80 steps -> 400.
            too_many_outcomes = [
                {
                    "key": f"o{i}",
                    "title": f"Outcome {i}",
                    "result": "Res",
                    "check": "Chk",
                }
                for i in range(13)
            ]
            matching_steps = [
                {
                    "key": f"s{i}",
                    "outcome_key": f"o{i}",
                    "title": f"Step {i}",
                    "value": "Val",
                    "check": "Chk",
                }
                for i in range(13)
            ]
            with self.assertRaises(RemoteAPIError) as err_max_out:
                client.create_project(
                    title="13 outcomes",
                    goal="Bounds",
                    outcomes=too_many_outcomes,
                    steps=matching_steps,
                )
            self.assertEqual(err_max_out.exception.status, 400)
            self.assertIn("maximum of 12", err_max_out.exception.message)

            too_many_steps = [
                {
                    "key": f"s{i}",
                    "outcome_key": "o1",
                    "title": f"Step {i}",
                    "value": "Val",
                    "check": "Chk",
                }
                for i in range(81)
            ]
            with self.assertRaises(RemoteAPIError) as err_max_steps:
                client.create_project(
                    title="81 steps",
                    goal="Bounds",
                    outcomes=[base_outcome],
                    steps=too_many_steps,
                )
            self.assertEqual(err_max_steps.exception.status, 400)
            self.assertIn("maximum of 80", err_max_steps.exception.message)

            # 3. Empty outcome (0 steps pointing to o2) -> 400.
            with self.assertRaises(RemoteAPIError) as err_empty_o:
                client.create_project(
                    title="Empty outcome",
                    goal="Every outcome needs >=1 step",
                    outcomes=[
                        base_outcome,
                        {"key": "o2", "title": "Empty", "result": "R", "check": "C"},
                    ],
                    steps=[base_step],
                )
            self.assertEqual(err_empty_o.exception.status, 400)
            self.assertIn("o2", err_empty_o.exception.message)

            # 4. Unknown artifact reference on outcome or step, >1 producer for same artifact, and overlap on same step -> 400.
            with self.assertRaises(RemoteAPIError) as err_unk_art:
                client.create_project(
                    title="Unknown artifact",
                    goal="Artifact check",
                    outcomes=[{**base_outcome, "artifact_keys": ["missing-art"]}],
                    steps=[base_step],
                )
            self.assertEqual(err_unk_art.exception.status, 400)
            self.assertIn("missing-art", err_unk_art.exception.message)

            with self.assertRaises(RemoteAPIError) as err_two_prod:
                client.create_project(
                    title="Two producers",
                    goal="Single producer rule",
                    artifacts=_sample_artifacts(),
                    outcomes=[base_outcome],
                    steps=[
                        {**base_step, "key": "s1", "produces_artifacts": ["api-schema"]},
                        {**base_step, "key": "s2", "produces_artifacts": ["api-schema"]},
                    ],
                )
            self.assertEqual(err_two_prod.exception.status, 400)
            self.assertIn("multiple producer steps", err_two_prod.exception.message)

            with self.assertRaises(RemoteAPIError) as err_overlap:
                client.create_project(
                    title="Same-step overlap",
                    goal="Overlap check",
                    artifacts=_sample_artifacts(),
                    outcomes=[base_outcome],
                    steps=[
                        {
                            **base_step,
                            "requires_artifacts": ["api-schema"],
                            "produces_artifacts": ["api-schema"],
                        }
                    ],
                )
            self.assertEqual(err_overlap.exception.status, 400)

            # 5. Missing value/check, missing evidence on done, missing defer_reason on deferred, and unknown field typo -> 400.
            for bad_step in (
                {k: v for k, v in base_step.items() if k != "value"},
                {k: v for k, v in base_step.items() if k != "check"},
                {**base_step, "status": "done"},
                {**base_step, "status": "deferred"},
                {**base_step, "depend_on": ["s0"]},
            ):
                with self.assertRaises(RemoteAPIError) as err_bad_s:
                    client.create_project(
                        title="Bad step",
                        goal="Validation",
                        outcomes=[base_outcome],
                        steps=[bad_step, {**base_step, "key": "s-open"}],
                    )
                self.assertEqual(err_bad_s.exception.status, 400)

            # Standalone create_room rejects roadmap fields -> 400.
            with self.assertRaises(RemoteAPIError) as err_room:
                client._request(
                    "POST",
                    "/api/rooms",
                    payload={
                        "title": "Standalone room",
                        "developer_client": "Antigravity",
                        "outcomes": [base_outcome],
                        "steps": [base_step],
                    },
                )
            self.assertEqual(err_room.exception.status, 400)

            # Zero projects or rooms persisted after all rejected calls.
            self.assertEqual(client.list_projects(), [])
            self.assertEqual(client.list_rooms(), [])

    def test_combined_step_and_artifact_dependency_cycle_detection_and_external_inputs(self) -> None:
        """Detect direct cycles and indirect cycles through produced/required artifacts (A -> X -> B -> A), while allowing external input artifacts."""
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)

            outcomes = [
                {
                    "key": "o1",
                    "title": "Outcome 1",
                    "result": "Working pipeline",
                    "check": "Integration test green",
                }
            ]
            step_a = {
                "key": "step-a",
                "outcome_key": "o1",
                "title": "Build schema",
                "value": "Defines API types",
                "check": "Schema validates",
                "depends_on": ["step-b"],
                "produces_artifacts": ["api-schema"],
            }
            step_b = {
                "key": "step-b",
                "outcome_key": "o1",
                "title": "Consume schema",
                "value": "Validates client against schema",
                "check": "Client tests pass",
                "requires_artifacts": ["api-schema"],
            }

            # Both permutations of [step_a, step_b] and [step_b, step_a] fail with 400 cycle error!
            for perm in ([step_a, step_b], [step_b, step_a]):
                with self.assertRaises(RemoteAPIError) as err_cyc:
                    client.create_project(
                        title="Indirect cycle",
                        goal="Must reject A -> X -> B -> A",
                        artifacts=_sample_artifacts(),
                        outcomes=outcomes,
                        steps=perm,
                    )
                self.assertEqual(err_cyc.exception.status, 400)
                self.assertIn("cycle detected in step dependency graph", err_cyc.exception.message)
                self.assertIn("api-schema", err_cyc.exception.message)

            # External input artifact (`ext-stand-config` has 0 producer steps): valid, marked in external_artifact_keys!
            proj = client.create_project(
                project_id="p-ext",
                title="External artifact input",
                goal="Support external project inputs cleanly",
                artifacts=_sample_artifacts(ext_status="planned"),
                outcomes=outcomes,
                steps=[
                    {
                        "key": "s-stand",
                        "outcome_key": "o1",
                        "title": "Run stand smoke test",
                        "value": "Confirms real stand deployment",
                        "check": "Smoke test exits 0",
                        "requires_artifacts": ["ext-stand-config"],
                    }
                ],
            )
            s_view = proj["steps"][0]
            self.assertEqual(s_view["effective_status"], "blocked")
            self.assertEqual(s_view["unmet_artifact_keys"], ["ext-stand-config"])
            self.assertEqual(s_view["external_artifact_keys"], ["ext-stand-config"])
            self.assertEqual(proj["outcomes"][0]["status"], "blocked")

            # Once external artifact becomes 'ready', step automatically flips to 'ready'!
            updated = client.update_project_progress(
                project_id="p-ext",
                actor="author",
                expected_state_version=proj["state_version"],
                artifacts=_sample_artifacts(ext_status="ready"),
            )["project"]
            self.assertEqual(updated["steps"][0]["effective_status"], "ready")
            self.assertEqual(updated["steps"][0]["unmet_artifact_keys"], [])
            self.assertEqual(updated["steps"][0]["external_artifact_keys"], ["ext-stand-config"])
            self.assertEqual(updated["outcomes"][0]["status"], "ready")

    def test_order_independent_atomic_snapshot_transitions_and_rollback(self) -> None:
        """Both permutations of an atomic update (producer done + artifact ready + consumer in_progress) succeed identically; failures leave zero partial writes."""
        for perm_name, reverse_order in (("producer_first", False), ("consumer_first", True)):
            with self.subTest(permutation=perm_name), tempfile.TemporaryDirectory() as tmp_str:
                harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
                self.addCleanup(harness.close)
                client = harness.client(harness.admin_token)

                outcomes = [
                    {
                        "key": "o1",
                        "title": "Contract & Client",
                        "result": "Client runs on ready schema",
                        "check": "End-to-end check",
                    }
                ]
                init_steps = [
                    {
                        "key": "step-a",
                        "outcome_key": "o1",
                        "title": "Produce API schema",
                        "status": "in_progress",
                        "value": "Unblocks client implementation",
                        "check": "api-schema is ready",
                        "produces_artifacts": ["api-schema"],
                    },
                    {
                        "key": "step-b",
                        "outcome_key": "o1",
                        "title": "Implement client on schema",
                        "status": "planned",
                        "value": "Delivers typed HTTP calls",
                        "check": "Client unit tests pass",
                        "depends_on": ["step-a"],
                        "requires_artifacts": ["api-schema"],
                    },
                ]
                proj = client.create_project(
                    project_id="p-perm",
                    title="Order independence",
                    goal="Validate final snapshot rather than JSON array order",
                    artifacts=_sample_artifacts(api_status="in_progress"),
                    outcomes=outcomes,
                    steps=init_steps,
                )
                self.assertEqual(proj["steps"][1]["effective_status"], "blocked")
                self.assertEqual(proj["steps"][0]["unlocks_step_keys"], ["step-b"])

                # Failed update (consumer tries to start while api-schema is still in_progress) must roll back 100%!
                failed_patches = [
                    {"key": "step-a", "status": "done", "evidence": "Drafted"},
                    {"key": "step-b", "status": "in_progress"},
                ]
                if reverse_order:
                    failed_patches = list(reversed(failed_patches))
                with self.assertRaises(RemoteAPIError) as err_fail:
                    client.update_project_progress(
                        project_id="p-perm",
                        actor="author",
                        expected_state_version=proj["state_version"],
                        goal_spec="Should NOT be persisted on 409 rollback",
                        step_updates=failed_patches,
                    )
                self.assertEqual(err_fail.exception.status, 409)
                after_fail = client.get_project("p-perm")
                self.assertEqual(after_fail["state_version"], proj["state_version"])
                self.assertEqual(after_fail["goal_spec"], "")
                self.assertEqual(after_fail["steps"][0]["status"], "in_progress")
                self.assertEqual(after_fail["steps"][1]["status"], "planned")
                self.assertEqual(after_fail["event_seq"], proj["event_seq"])

                # Valid atomic update (artifact api-schema -> ready + step-a -> done + step-b -> in_progress) in EITHER order!
                valid_patches = [
                    {"key": "step-a", "status": "done", "evidence": "Schema reviewed and frozen"},
                    {"key": "step-b", "status": "in_progress"},
                ]
                if reverse_order:
                    valid_patches = list(reversed(valid_patches))
                res = client.update_project_progress(
                    project_id="p-perm",
                    actor="author",
                    expected_state_version=proj["state_version"],
                    artifacts=_sample_artifacts(api_status="ready"),
                    step_updates=valid_patches,
                )["project"]
                by_key = {s["key"]: s for s in res["steps"]}
                self.assertEqual(by_key["step-a"]["status"], "done")
                self.assertEqual(by_key["step-a"]["evidence"], "Schema reviewed and frozen")
                self.assertEqual(by_key["step-b"]["status"], "in_progress")
                self.assertEqual(res["done_items"], ["step-a · Produce API schema"])
                self.assertEqual(res["remaining_items"], ["step-b · Implement client on schema"])
                self.assertEqual(res["outcomes"][0]["progress_pct"], 50)
                self.assertEqual(res["outcomes"][0]["status"], "in_progress")

    def test_sketch_refinement_deferred_blocker_and_artifact_revert_guard(self) -> None:
        """Sketch steps cannot start until refined to detailed; deferred prerequisites block dependents; reverting an artifact in use raises 409 artifact_in_use_by_steps."""
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)

            proj = client.create_project(
                project_id="p-guards",
                title="Guards",
                goal="Enforce sketch, deferred blocker, and artifact revert invariants",
                artifacts=_sample_artifacts(api_status="ready"),
                outcomes=[
                    {"key": "o1", "title": "O1", "result": "R1", "check": "C1"},
                    {"key": "o2", "title": "O2", "result": "R2", "check": "C2"},
                ],
                steps=[
                    {
                        "key": "s1",
                        "outcome_key": "o1",
                        "title": "Producer step",
                        "status": "done",
                        "value": "Produces api-schema",
                        "check": "api-schema ready",
                        "evidence": "Published schema v1",
                        "produces_artifacts": ["api-schema"],
                    },
                    {
                        "key": "s2",
                        "outcome_key": "o1",
                        "title": "Optional adapter",
                        "status": "planned",
                        "value": "Connects optional feed",
                        "check": "Feed test green",
                        "depends_on": ["s1"],
                    },
                    {
                        "key": "s3",
                        "outcome_key": "o1",
                        "title": "Downstream of optional adapter",
                        "status": "planned",
                        "value": "Aggregates optional feed",
                        "check": "Aggregation test green",
                        "depends_on": ["s2"],
                    },
                    {
                        "key": "s4-sketch",
                        "outcome_key": "o2",
                        "title": "Rough rollout sketch",
                        "status": "planned",
                        "detail": "sketch",
                        "value": "Outlines production rollout",
                        "check": "To be refined after O1",
                        "depends_on": ["s1"],
                        "requires_artifacts": ["api-schema"],
                    },
                ],
            )

            # s4-sketch has all dependencies met, so its effective_status is 'sketch' (NOT 'ready') and outcome o2 is 'sketch'!
            by_key = {s["key"]: s for s in proj["steps"]}
            self.assertEqual(by_key["s4-sketch"]["effective_status"], "sketch")
            self.assertEqual(proj["outcomes"][1]["status"], "sketch")
            self.assertEqual(proj["roadmap_summary"]["steps_ready"], 1)  # only s2!
            self.assertEqual(proj["roadmap_summary"]["steps_sketch"], 1)

            # 1. Starting s4-sketch without refining detail -> 400!
            with self.assertRaises(RemoteAPIError) as err_sk:
                client.update_project_progress(
                    project_id="p-guards",
                    actor="author",
                    expected_state_version=proj["state_version"],
                    step_updates=[{"key": "s4-sketch", "status": "in_progress"}],
                )
            self.assertEqual(err_sk.exception.status, 400)
            self.assertIn("sketch", err_sk.exception.message)

            # Refining s4-sketch to 'detailed' and starting it in one update -> succeeds!
            proj = client.update_project_progress(
                project_id="p-guards",
                actor="author",
                expected_state_version=proj["state_version"],
                step_updates=[
                    {
                        "key": "s4-sketch",
                        "detail": "detailed",
                        "check": "Canary deploy passes health probe",
                        "status": "in_progress",
                    }
                ],
            )["project"]
            self.assertEqual(
                {s["key"]: s for s in proj["steps"]}["s4-sketch"]["effective_status"],
                "in_progress",
            )

            # 2. Reverting `api-schema` to `in_progress` while producer `s1` is `done` and consumer `s4-sketch` is `in_progress` -> 409 artifact_in_use_by_steps!
            with self.assertRaises(RemoteAPIError) as err_rev_art:
                client.update_project_progress(
                    project_id="p-guards",
                    actor="author",
                    expected_state_version=proj["state_version"],
                    artifacts=_sample_artifacts(api_status="in_progress"),
                )
            self.assertEqual(err_rev_art.exception.status, 409)
            self.assertEqual(err_rev_art.exception.code, "artifact_in_use_by_steps")

            # Deleting `api-schema` from artifacts while referenced -> 400!
            with self.assertRaises(RemoteAPIError) as err_del_art:
                client.update_project_progress(
                    project_id="p-guards",
                    actor="author",
                    expected_state_version=proj["state_version"],
                    artifacts=[_sample_artifacts()[0]],
                )
            self.assertEqual(err_del_art.exception.status, 400)

            # 2b. Reopening parent `s1` (`done` -> `in_progress`) while consumer `s4-sketch` (`depends_on: ['s1']`) is `in_progress` -> 409 unmet_step_dependencies!
            with self.assertRaises(RemoteAPIError) as err_reopen_parent:
                client.update_project_progress(
                    project_id="p-guards",
                    actor="author",
                    expected_state_version=proj["state_version"],
                    step_updates=[{"key": "s1", "status": "in_progress"}],
                )
            self.assertEqual(err_reopen_parent.exception.status, 409)
            self.assertEqual(err_reopen_parent.exception.code, "unmet_step_dependencies")

            # 3. Deferring `s2` blocks dependent `s3` (s3 cannot start -> 409 unmet_step_dependencies, and deferred_blocker_keys == ['s2'])!
            proj = client.update_project_progress(
                project_id="p-guards",
                actor="author",
                expected_state_version=proj["state_version"],
                step_updates=[
                    {
                        "key": "s2",
                        "status": "deferred",
                        "defer_reason": "Postponed to v2 by operator",
                    }
                ],
            )["project"]
            s3_view = {s["key"]: s for s in proj["steps"]}["s3"]
            self.assertEqual(s3_view["effective_status"], "blocked")
            self.assertEqual(s3_view["unmet_step_keys"], ["s2"])
            self.assertEqual(s3_view["deferred_blocker_keys"], ["s2"])
            self.assertEqual(
                proj["deferred_items"],
                [{"item": "s2 · Optional adapter", "reason": "Postponed to v2 by operator"}],
            )

            with self.assertRaises(RemoteAPIError) as err_def_blk:
                client.update_project_progress(
                    project_id="p-guards",
                    actor="author",
                    expected_state_version=proj["state_version"],
                    step_updates=[{"key": "s3", "status": "in_progress"}],
                )
            self.assertEqual(err_def_blk.exception.status, 409)
            self.assertEqual(err_def_blk.exception.code, "unmet_step_dependencies")

    def test_outcome_formula_awaiting_artifact_all_deferred_and_fourteen_step_reference(self) -> None:
        """Verify 4-outcome / 14-step summary counts (100%, 40%, 0%, 0%), awaiting_artifact -> done on artifact ready, and 0% on all-deferred outcome."""
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)

            artifacts = [
                {"key": "o1-doc", "title": "O1 doc", "status": "in_progress", "summary": "S"},
                {"key": "ext-input", "title": "Ext input", "status": "planned", "summary": "S"},
            ]
            outcomes = [
                {
                    "key": "o1",
                    "title": "Foundation",
                    "result": "Baseline ready",
                    "check": "3 baseline steps done + o1-doc ready",
                    "artifact_keys": ["o1-doc"],
                },
                {
                    "key": "o2",
                    "title": "Core Pipeline",
                    "result": "Pipeline running",
                    "check": "5 pipeline steps done",
                },
                {
                    "key": "o3",
                    "title": "Parallel Integrations",
                    "result": "Adapters wired",
                    "check": "3 integration steps done",
                },
                {
                    "key": "o4",
                    "title": "Stand Acceptance",
                    "result": "Verified on stand",
                    "check": "3 stand sketches refined and done",
                },
            ]
            steps = [
                # Outcome 1: 3 done steps
                {"key": "s01", "outcome_key": "o1", "title": "Step 1", "status": "done", "track": "Core", "value": "V1", "check": "C1", "evidence": "E1"},
                {"key": "s02", "outcome_key": "o1", "title": "Step 2", "status": "done", "track": "Core", "value": "V2", "check": "C2", "evidence": "E2", "depends_on": ["s01"]},
                {"key": "s03", "outcome_key": "o1", "title": "Step 3", "status": "done", "track": "Core", "value": "V3", "check": "C3", "evidence": "E3", "depends_on": ["s02"]},
                # Outcome 2: 2 done, 1 in_progress (#06), 1 ready (#07), 1 blocked (#08 waiting on #06 & #07) -> 2/5 = 40%
                {"key": "s04", "outcome_key": "o2", "title": "Step 4", "status": "done", "track": "Track A", "value": "V4", "check": "C4", "evidence": "E4", "depends_on": ["s03"]},
                {"key": "s05", "outcome_key": "o2", "title": "Step 5", "status": "done", "track": "Track B", "value": "V5", "check": "C5", "evidence": "E5", "depends_on": ["s03"]},
                {"key": "s06", "outcome_key": "o2", "title": "Step 6", "status": "in_progress", "track": "Track A", "value": "V6", "check": "C6", "depends_on": ["s04"]},
                {"key": "s07", "outcome_key": "o2", "title": "Step 7", "status": "planned", "track": "Track B", "value": "V7", "check": "C7", "depends_on": ["s05"]},
                {"key": "s08", "outcome_key": "o2", "title": "Step 8", "status": "planned", "track": "Track A", "value": "V8", "check": "C8", "depends_on": ["s06", "s07"]},
                # Outcome 3: 2 ready (#09, #10), 1 blocked (#11) -> 0/3 = 0%, status 'ready'
                {"key": "s09", "outcome_key": "o3", "title": "Step 9", "status": "planned", "track": "Track C", "value": "V9", "check": "C9", "depends_on": ["s03"]},
                {"key": "s10", "outcome_key": "o3", "title": "Step 10", "status": "planned", "track": "Track D", "value": "V10", "check": "C10", "depends_on": ["s03"]},
                {"key": "s11", "outcome_key": "o3", "title": "Step 11", "status": "planned", "track": "Track C", "value": "V11", "check": "C11", "depends_on": ["s09", "s10"]},
                # Outcome 4: 3 blocked sketch steps (#12..#14) -> 0/3 = 0%, status 'blocked', sketch_total_steps = 3
                {"key": "s12", "outcome_key": "o4", "title": "Step 12", "status": "planned", "detail": "sketch", "track": "Stand", "value": "V12", "check": "C12", "depends_on": ["s08"], "requires_artifacts": ["ext-input"]},
                {"key": "s13", "outcome_key": "o4", "title": "Step 13", "status": "planned", "detail": "sketch", "track": "Stand", "value": "V13", "check": "C13", "depends_on": ["s11", "s12"]},
                {"key": "s14", "outcome_key": "o4", "title": "Step 14", "status": "planned", "detail": "sketch", "track": "Stand", "value": "V14", "check": "C14", "depends_on": ["s13"]},
            ]
            proj = client.create_project(
                project_id="p-14",
                title="14-step Reference Model",
                goal="Match agreed Session 1 counts",
                artifacts=artifacts,
                outcomes=outcomes,
                steps=steps,
            )

            rs = proj["roadmap_summary"]
            self.assertTrue(rs["has_roadmap"])
            self.assertEqual(rs["outcomes_total"], 4)
            self.assertEqual(rs["steps_total"], 14)
            self.assertEqual(rs["steps_done"], 5)
            self.assertEqual(rs["steps_in_progress"], 1)
            self.assertEqual(rs["steps_ready"], 3)  # s07, s09, s10
            self.assertEqual(rs["steps_waiting"], 5)  # s08, s11, s12, s13, s14
            self.assertEqual(rs["parallel_tracks_ready"], 4)  # Track A (s06) + Track B (s07) + Track C (s09) + Track D (s10)

            o_by_key = {o["key"]: o for o in proj["outcomes"]}
            # o1 has 3/3 steps done, but o1-doc is still in_progress -> awaiting_artifact!
            self.assertEqual(o_by_key["o1"]["progress_pct"], 100)
            self.assertEqual(o_by_key["o1"]["status"], "awaiting_artifact")
            self.assertEqual(o_by_key["o1"]["unready_artifact_keys"], ["o1-doc"])
            self.assertEqual(o_by_key["o2"]["progress_pct"], 40)
            self.assertEqual(o_by_key["o2"]["status"], "in_progress")
            self.assertEqual(o_by_key["o3"]["progress_pct"], 0)
            self.assertEqual(o_by_key["o3"]["status"], "ready")
            self.assertEqual(o_by_key["o4"]["progress_pct"], 0)
            self.assertEqual(o_by_key["o4"]["status"], "blocked")
            self.assertEqual(o_by_key["o4"]["sketch_total_steps"], 3)

            # Promote o1-doc to ready -> o1 flips from awaiting_artifact to done!
            proj = client.update_project_progress(
                project_id="p-14",
                actor="author",
                expected_state_version=proj["state_version"],
                artifacts=[
                    {"key": "o1-doc", "title": "O1 doc", "status": "ready", "summary": "S"},
                    {"key": "ext-input", "title": "Ext input", "status": "planned", "summary": "S"},
                ],
            )["project"]
            self.assertEqual({o["key"]: o for o in proj["outcomes"]}["o1"]["status"], "done")

            # Defer all 3 steps of Outcome 4 -> Outcome 4 gets status 'deferred' and progress_pct 0!
            proj = client.update_project_progress(
                project_id="p-14",
                actor="author",
                expected_state_version=proj["state_version"],
                step_updates=[
                    {"key": "s12", "status": "deferred", "defer_reason": "Stand offline"},
                    {"key": "s13", "status": "deferred", "defer_reason": "Stand offline"},
                    {"key": "s14", "status": "deferred", "defer_reason": "Stand offline"},
                ],
            )["project"]
            o4_after = {o["key"]: o for o in proj["outcomes"]}["o4"]
            self.assertEqual(o4_after["status"], "deferred")
            self.assertEqual(o4_after["progress_pct"], 0)

    def test_derived_legacy_lists_old_client_conflict_and_empty_roadmap_reset(self) -> None:
        """Reject manual done_items/remaining_items/deferred_items with 409 structured_plan_active across all write endpoints unless empty_roadmap=True."""
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)

            outcomes = [{"key": "o1", "title": "O1", "result": "R1", "check": "C1"}]
            steps = [
                {
                    "key": "s1",
                    "outcome_key": "o1",
                    "title": "First step",
                    "status": "in_progress",
                    "value": "Val 1",
                    "check": "Chk 1",
                }
            ]

            # 1. Passing manual remaining_items alongside outcomes+steps in create_project -> 409 structured_plan_active!
            with self.assertRaises(RemoteAPIError) as err_create:
                client.create_project(
                    title="Conflict on create",
                    goal="Single source of truth",
                    remaining_items=["Manual item"],
                    outcomes=outcomes,
                    steps=steps,
                )
            self.assertEqual(err_create.exception.status, 409)
            self.assertEqual(err_create.exception.code, "structured_plan_active")

            proj = client.create_project(
                project_id="p-sync",
                title="Single source",
                goal="Prevent stale client clobbering",
                outcomes=outcomes,
                steps=steps,
            )
            self.assertEqual(proj["remaining_items"], ["s1 · First step"])

            # 2. Old client passing remaining_items to update_project_progress -> 409 structured_plan_active!
            with self.assertRaises(RemoteAPIError) as err_prog:
                client.update_project_progress(
                    project_id="p-sync",
                    actor="author",
                    expected_state_version=proj["state_version"],
                    remaining_items=["Manual overwrite"],
                )
            self.assertEqual(err_prog.exception.status, 409)
            self.assertEqual(err_prog.exception.code, "structured_plan_active")

            # 3. Old client passing remaining_items=[] to complete_project -> 409 structured_plan_active!
            with self.assertRaises(RemoteAPIError) as err_comp_old:
                client.complete_project(
                    project_id="p-sync",
                    actor="author",
                    expected_state_version=proj["state_version"],
                    remaining_items=[],
                    summary_primary="Old client trying to wipe remaining_items",
                )
            self.assertEqual(err_comp_old.exception.status, 409)
            self.assertEqual(err_comp_old.exception.code, "structured_plan_active")
            self.assertEqual(client.get_project("p-sync")["status"], "active")

            # 4. Old client passing done_items/remaining_items to start_project_review -> 409 structured_plan_active!
            with self.assertRaises(RemoteAPIError) as err_rev_old:
                client.start_project_review(
                    project_id="p-sync",
                    expected_state_version=proj["state_version"],
                    done_items=[],
                    remaining_items=["Manual"],
                    summary_primary="Sum",
                    summary_next="Next",
                )
            self.assertEqual(err_rev_old.exception.status, 409)
            self.assertEqual(err_rev_old.exception.code, "structured_plan_active")

            # Open Review #1 properly without manual lists, then check room progress & turn conflicts too!
            rev1 = client.start_project_review(
                project_id="p-sync",
                room_id="r-sync-1",
                expected_state_version=proj["state_version"],
                summary_primary="Opened review on structured plan",
                summary_next="Check plan",
            )
            client.send_project_turn(
                project_id="p-sync",
                room_id="r-sync-1",
                actor="reviewer",
                expected_turn_seq=1,
                action="return",
                summary_primary="Returned to author",
                summary_next="Update step",
            )
            p_now = client.get_project("p-sync")
            with self.assertRaises(RemoteAPIError) as err_rprog:
                client.update_progress(
                    room_id="r-sync-1",
                    actor="author",
                    expected_turn_seq=2,
                    expected_state_version=p_now["state_version"],
                    done_items=["Manual"],
                )
            self.assertEqual(err_rprog.exception.status, 409)
            self.assertEqual(err_rprog.exception.code, "structured_plan_active")

            with self.assertRaises(RemoteAPIError) as err_rturn:
                client.send_project_turn(
                    project_id="p-sync",
                    room_id="r-sync-1",
                    actor="author",
                    expected_turn_seq=2,
                    expected_state_version=p_now["state_version"],
                    remaining_items=["Manual"],
                    summary_primary="Sum",
                    summary_next="Next",
                )
            self.assertEqual(err_rturn.exception.status, 409)
            self.assertEqual(err_rturn.exception.code, "structured_plan_active")

            # Close Review #1, then test empty_roadmap=True reset (requires non-empty replacement lists)!
            client.send_project_turn(
                project_id="p-sync",
                room_id="r-sync-1",
                actor="author",
                expected_turn_seq=2,
                action="review",
                summary_primary="Ready",
                summary_next="Close",
            )
            p_after_r1 = client.send_project_turn(
                project_id="p-sync",
                room_id="r-sync-1",
                actor="reviewer",
                expected_turn_seq=3,
                action="done",
                summary_primary="Approved R1",
                summary_next="Continue",
            )["project"]

            with self.assertRaises(RemoteAPIError) as err_empty_no_map:
                client.update_project_progress(
                    project_id="p-sync",
                    actor="author",
                    expected_state_version=p_after_r1["state_version"],
                    empty_roadmap=True,
                )
            self.assertEqual(err_empty_no_map.exception.status, 400)

            reset_proj = client.update_project_progress(
                project_id="p-sync",
                actor="author",
                expected_state_version=p_after_r1["state_version"],
                empty_roadmap=True,
                done_items=["Completed Stage 1"],
                remaining_items=["Legacy Stage 2"],
            )["project"]
            self.assertFalse(reset_proj["roadmap_summary"]["has_roadmap"])
            self.assertEqual(reset_proj["outcomes"], [])
            self.assertEqual(reset_proj["steps"], [])
            self.assertEqual(reset_proj["done_items"], ["Completed Stage 1"])
            self.assertEqual(reset_proj["remaining_items"], ["Legacy Stage 2"])

    def test_unified_closure_gate_across_all_paths_and_pause_resume_completion(self) -> None:
        """Enforce 0 unfinished steps, 0 unfinished artifacts, and >=1 done outcome across all 4 closure paths, including pause -> final done -> resume -> complete_project."""
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "xreview.db")
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)

            proj = client.create_project(
                project_id="p-close",
                title="Closure Gate",
                goal="Deliver at least one real outcome before closing",
                artifacts=[
                    {"key": "rel-pkg", "title": "Release package", "status": "in_progress", "summary": "Pkg"}
                ],
                outcomes=[
                    {"key": "o1", "title": "Core release", "result": "Shipped", "check": "Verified", "artifact_keys": ["rel-pkg"]},
                    {"key": "o2", "title": "Stretch", "result": "Optional", "check": "Optional"},
                ],
                steps=[
                    {"key": "s1", "outcome_key": "o1", "title": "Build package", "status": "in_progress", "value": "V1", "check": "C1", "produces_artifacts": ["rel-pkg"]},
                    {"key": "s2", "outcome_key": "o2", "title": "Optional plugin", "status": "planned", "value": "V2", "check": "C2"},
                ],
            )

            # 1. Cannot open final_review=True or complete_project while steps are planned/in_progress!
            with self.assertRaises(RemoteAPIError) as err_open_unfinished:
                client.start_project_review(
                    project_id="p-close",
                    expected_state_version=proj["state_version"],
                    final_review=True,
                    summary_primary="Premature final",
                    summary_next="Approve",
                )
            self.assertEqual(err_open_unfinished.exception.status, 400)

            with self.assertRaises(RemoteAPIError) as err_comp_unfinished:
                client.complete_project(
                    project_id="p-close",
                    actor="author",
                    expected_state_version=proj["state_version"],
                    summary_primary="Premature complete",
                )
            self.assertEqual(err_comp_unfinished.exception.status, 400)

            # 2. Cannot close project by deferring 100% of steps/outcomes (0 done outcomes)!
            p_all_def = client.update_project_progress(
                project_id="p-close",
                actor="author",
                expected_state_version=proj["state_version"],
                artifacts=[
                    {"key": "rel-pkg", "title": "Release package", "status": "ready", "summary": "Pkg"}
                ],
                step_updates=[
                    {"key": "s1", "status": "deferred", "defer_reason": "Skipped"},
                    {"key": "s2", "status": "deferred", "defer_reason": "Skipped"},
                ],
            )["project"]
            with self.assertRaises(RemoteAPIError) as err_all_def_rev:
                client.start_project_review(
                    project_id="p-close",
                    expected_state_version=p_all_def["state_version"],
                    final_review=True,
                    summary_primary="All deferred final",
                    summary_next="Approve",
                )
            self.assertEqual(err_all_def_rev.exception.status, 400)
            self.assertIn("at least one completed ('done')", err_all_def_rev.exception.message)

            with self.assertRaises(RemoteAPIError) as err_all_def_comp:
                client.complete_project(
                    project_id="p-close",
                    actor="author",
                    expected_state_version=p_all_def["state_version"],
                    summary_primary="All deferred complete",
                )
            self.assertEqual(err_all_def_comp.exception.status, 400)

            # 3. Open non-final review, test setting final_review=True blocked when s1 is still in_progress, then complete s1 (o1 done, o2 deferred)!
            rev_open = client.start_project_review(
                project_id="p-close",
                room_id="r-close-fin",
                expected_state_version=p_all_def["state_version"],
                step_updates=[{"key": "s1", "status": "in_progress"}],
                final_review=False,
                summary_primary="Working on s1",
                summary_next="Check progress",
            )
            client.send_project_turn(
                project_id="p-close",
                room_id="r-close-fin",
                actor="reviewer",
                expected_turn_seq=1,
                action="return",
                summary_primary="Finish s1",
                summary_next="Mark final",
            )
            p_in_rev = client.get_project("p-close")
            with self.assertRaises(RemoteAPIError) as err_prog_fin:
                client.update_progress(
                    room_id="r-close-fin",
                    actor="author",
                    expected_turn_seq=2,
                    expected_state_version=p_in_rev["state_version"],
                    final_review=True,
                )
            self.assertEqual(err_prog_fin.exception.status, 400)

            # Complete s1 with evidence and set final_review=True in author's turn!
            client.send_project_turn(
                project_id="p-close",
                room_id="r-close-fin",
                actor="author",
                expected_turn_seq=2,
                expected_state_version=p_in_rev["state_version"],
                step_updates=[{"key": "s1", "status": "done", "evidence": "Package checksum verified"}],
                final_review=True,
                action="review",
                summary_primary="Completed s1 and Outcome 1; Outcome 2 deferred.",
                summary_next="Approve final review.",
            )

            # 4. Operator pauses project BEFORE reviewer approves final review -> room closes, artifacts become verified, project parks in 'paused'!
            client.pause_project("p-close", reason="Hold release until window")
            paused_done = client.send_project_turn(
                project_id="p-close",
                room_id="r-close-fin",
                actor="reviewer",
                expected_turn_seq=3,
                action="done",
                summary_primary="Final review approved at checkpoint.",
                summary_next="Close after operator resumes.",
            )["project"]
            self.assertEqual(paused_done["status"], "active")
            self.assertEqual(paused_done["phase"], "paused")
            self.assertEqual(paused_done["artifacts"][0]["status"], "verified")

            with self.assertRaises(RemoteAPIError) as err_paused_comp:
                client.complete_project(
                    project_id="p-close",
                    actor="author",
                    expected_state_version=paused_done["state_version"],
                    summary_primary="Try while paused",
                )
            self.assertEqual(err_paused_comp.exception.status, 409)
            self.assertEqual(err_paused_comp.exception.code, "project_paused")

            # Resume -> complete_project (without manual lists!) closes project cleanly, and request_id replay is idempotent!
            resumed = client.resume_project("p-close")["project"]
            comp1 = client.complete_project(
                project_id="p-close",
                actor="author",
                expected_state_version=resumed["state_version"],
                summary_primary="Release window opened; closing project.",
                request_id="req-final-close-1",
            )
            self.assertFalse(comp1["replayed"])
            self.assertEqual(comp1["project"]["status"], "completed")
            self.assertEqual(comp1["project"]["roadmap_summary"]["outcomes_done"], 1)
            self.assertEqual(comp1["project"]["roadmap_summary"]["outcomes_deferred"], 1)

            comp2 = client.complete_project(
                project_id="p-close",
                actor="author",
                expected_state_version=resumed["state_version"],
                summary_primary="Release window opened; closing project.",
                request_id="req-final-close-1",
            )
            self.assertTrue(comp2["replayed"])
            self.assertEqual(comp2["project"]["state_version"], comp1["project"]["state_version"])

    def test_idempotency_stale_version_historical_snapshots_and_legacy_sqlite_migration(self) -> None:
        """Verify request_id replay/mismatch, stale expected_state_version, closed vs open room map_snapshot isolation, and pre-roadmap SQLite migration."""
        with tempfile.TemporaryDirectory() as tmp_str:
            db_path = Path(tmp_str) / "legacy.db"
            # 1. Create a pre-roadmap SQLite projects table WITHOUT outcomes_json or steps_json!
            raw_conn = sqlite3.connect(str(db_path))
            raw_conn.execute(
                """
                CREATE TABLE projects (
                    project_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    goal TEXT NOT NULL DEFAULT '',
                    goal_spec TEXT NOT NULL DEFAULT '',
                    current_stage TEXT NOT NULL DEFAULT '',
                    developer_client TEXT NOT NULL,
                    reviewer_client TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    completed_by TEXT,
                    completion_summary TEXT NOT NULL DEFAULT '',
                    done_items_json TEXT NOT NULL DEFAULT '[]',
                    remaining_items_json TEXT NOT NULL DEFAULT '[]',
                    deferred_items_json TEXT NOT NULL DEFAULT '[]',
                    artifacts_json TEXT NOT NULL DEFAULT '[]',
                    operator_paused INTEGER NOT NULL DEFAULT 0,
                    pause_reason TEXT NOT NULL DEFAULT '',
                    paused_at REAL,
                    review_count INTEGER NOT NULL DEFAULT 0,
                    active_room_id TEXT,
                    state_version INTEGER NOT NULL DEFAULT 1,
                    event_seq INTEGER NOT NULL DEFAULT 0,
                    create_request_id TEXT,
                    create_payload_hash TEXT,
                    complete_request_id TEXT,
                    complete_payload_hash TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    completed_at REAL
                )
                """
            )
            raw_conn.execute(
                """
                INSERT INTO projects (
                    project_id, title, goal, developer_client, done_items_json, remaining_items_json,
                    state_version, created_at, updated_at
                ) VALUES ('p-legacy', 'Legacy Project', 'Upgrade smoothly', 'Codex', '["Old 1"]', '["Old 2", "Old 3"]', 3, 1000.0, 1000.0)
                """
            )
            raw_conn.commit()
            raw_conn.close()

            harness = SwappableServerHarness(db_path)
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)

            p_leg = client.get_project("p-legacy")
            self.assertFalse(p_leg["roadmap_summary"]["has_roadmap"])
            self.assertEqual(p_leg["outcomes"], [])
            self.assertEqual(p_leg["steps"], [])
            self.assertEqual(p_leg["remaining_items"], ["Old 2", "Old 3"])

            # Upgrade p-legacy in-place to a structured roadmap!
            outcomes = [{"key": "o1", "title": "Migrated Outcome", "result": "R1", "check": "C1", "artifact_keys": ["a1"]}]
            steps = [
                {"key": "s1", "outcome_key": "o1", "title": "Baseline", "status": "done", "value": "V1", "check": "C1", "evidence": "Old 1 verified"},
                {"key": "s2", "outcome_key": "o1", "title": "Next milestone", "status": "in_progress", "value": "V2", "check": "C2", "depends_on": ["s1"]},
            ]
            # Stale expected_state_version -> 409 project_version_mismatch!
            with self.assertRaises(RemoteAPIError) as err_stale:
                client.update_project_progress(
                    project_id="p-legacy",
                    actor="author",
                    expected_state_version=1,
                    artifacts=[{"key": "a1", "title": "Art 1", "status": "ready", "summary": "S"}],
                    outcomes=outcomes,
                    steps=steps,
                )
            self.assertEqual(err_stale.exception.status, 409)
            self.assertEqual(err_stale.exception.code, "project_version_mismatch")

            p_upg = client.update_project_progress(
                project_id="p-legacy",
                actor="author",
                expected_state_version=3,
                artifacts=[{"key": "a1", "title": "Art 1", "status": "ready", "summary": "S"}],
                outcomes=outcomes,
                steps=steps,
            )["project"]
            self.assertTrue(p_upg["roadmap_summary"]["has_roadmap"])
            self.assertEqual(p_upg["done_items"], ["s1 · Baseline"])
            self.assertEqual(p_upg["remaining_items"], ["s2 · Next milestone"])

            # Open Review #1 with request_id, test idempotent replay AND mismatch!
            r1_res = client.start_project_review(
                project_id="p-legacy",
                room_id="r-leg-1",
                expected_state_version=p_upg["state_version"],
                summary_primary="Review migrated roadmap",
                summary_next="Verify o1",
                request_id="req-r1-open",
            )
            self.assertFalse(r1_res["replayed"])
            r1_replay = client.start_project_review(
                project_id="p-legacy",
                room_id="r-leg-1",
                expected_state_version=p_upg["state_version"],
                summary_primary="Review migrated roadmap",
                summary_next="Verify o1",
                request_id="req-r1-open",
            )
            self.assertTrue(r1_replay["replayed"])
            with self.assertRaises(RemoteAPIError) as err_mismatch:
                client.start_project_review(
                    project_id="p-legacy",
                    room_id="r-leg-1",
                    expected_state_version=p_upg["state_version"],
                    step_updates=[{"key": "s2", "status": "done", "evidence": "Different"}],
                    summary_primary="Review migrated roadmap",
                    summary_next="Verify o1",
                    request_id="req-r1-open",
                )
            self.assertEqual(err_mismatch.exception.status, 409)
            self.assertEqual(err_mismatch.exception.code, "idempotency_key_mismatch")

            # Close Review #1 (at closure, s2 is still in_progress -> progress_pct = 50).
            p_closed_r1 = client.send_project_turn(
                project_id="p-legacy",
                room_id="r-leg-1",
                actor="reviewer",
                expected_turn_seq=1,
                expected_state_version=r1_res["project"]["state_version"],
                verified_artifact_keys=["a1"],
                action="done",
                summary_primary="Approved R1 and verified a1",
                summary_next="Finish s2",
            )["project"]

            # Advance s2 -> done in Review #2; closed r-leg-1 MUST keep its historical 50% map_snapshot!
            r2_res = client.start_project_review(
                project_id="p-legacy",
                room_id="r-leg-2",
                expected_state_version=p_closed_r1["state_version"],
                step_updates=[{"key": "s2", "status": "done", "evidence": "All tests green"}],
                final_review=True,
                summary_primary="s2 completed",
                summary_next="Final approval",
            )
            r1_arch = client.get_room("r-leg-1")
            r2_open = r2_res["room"]
            self.assertEqual(r1_arch["map_snapshot"]["roadmap_summary"]["progress_pct"], 50)
            self.assertEqual(r1_arch["map_snapshot"]["steps"][1]["status"], "in_progress")
            self.assertEqual(r2_open["map_snapshot"]["roadmap_summary"]["progress_pct"], 100)
            self.assertEqual(r2_open["map_snapshot"]["outcomes"][0]["status"], "done")

    def test_capability_negotiation_and_cli_roadmap_workflow(self) -> None:
        """Verify 501 pre-mutation guard against old servers, post-response journal safety, and CLI --roadmap-file / --step-* flags & source conflicts."""
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp_dir = Path(tmp_str)
            cfg_dir = tmp_dir / "cfg"
            state_dir = tmp_dir / "state"
            harness = SwappableServerHarness(tmp_dir / "xreview.db")
            self.addCleanup(harness.close)

            # 1. Old server lacking `project_roadmap` in X-XReview-Capabilities -> 501 before_mutation!
            mutating_calls: list[str] = []

            def _old_server_transport(
                method: str,
                path: str,
                headers: dict[str, str],
                body: bytes | None,
                timeout: float,
            ) -> tuple[int, bytes]:
                if method != "GET":
                    mutating_calls.append(f"{method} {path}")
                old_cli._capture_response_headers(
                    {"X-XReview-Capabilities": "goal_spec,artifacts,project_pause,site_skill,room_findings,version_binding"}
                )
                return 200, json.dumps({"status": "ok", "version": "old"}).encode("utf-8")

            old_cli = ReviewClient(base_url="http://127.0.0.1:8765", transport=_old_server_transport)
            with self.assertRaises(RemoteAPIError) as err_501:
                old_cli.create_project(
                    title="New roadmap on old server",
                    goal="Fail fast before POST",
                    outcomes=[{"key": "o1", "title": "O1", "result": "R1", "check": "C1"}],
                    steps=[{"key": "s1", "outcome_key": "o1", "title": "S1", "value": "V1", "check": "C1"}],
                )
            self.assertEqual(err_501.exception.status, 501)
            self.assertEqual(err_501.exception.code, "feature_not_supported")
            self.assertTrue(getattr(err_501.exception, "before_mutation", False))
            self.assertEqual(mutating_calls, [])

            # 1b. Proxy omitting headers entirely and returning legacy room/project JSON without roadmap keys -> 501 after_mutation=True!
            def _headerless_legacy_transport(
                method: str,
                path: str,
                headers: dict[str, str],
                body: bytes | None,
                timeout: float,
            ) -> tuple[int, bytes]:
                if path == "/api/health":
                    return 200, json.dumps({"status": "ok"}).encode("utf-8")
                return 200, json.dumps({"room": {"room_id": "r-old", "turn_count": 1}}).encode("utf-8")

            hless_cli = ReviewClient(
                base_url="http://127.0.0.1:8765", transport=_headerless_legacy_transport
            )
            with self.assertRaises(RemoteAPIError) as err_post_501:
                hless_cli.update_progress(
                    room_id="r-old",
                    actor="author",
                    expected_turn_seq=1,
                    expected_state_version=1,
                    step_updates=[{"key": "s1", "status": "in_progress"}],
                )
            self.assertEqual(err_post_501.exception.status, 501)
            self.assertTrue(getattr(err_post_501.exception, "after_mutation", False))

            # 2. End-to-end CLI workflow via `cli.main` with --roadmap-file, --step-status, --step-done, --step-defer, and conflict checks!
            roadmap_path = tmp_dir / "roadmap.json"
            roadmap_doc = {
                "outcomes": [
                    {"key": "o1", "title": "Milestone 1", "result": "Res 1", "check": "Chk 1"},
                    {"key": "o2", "title": "Milestone 2", "result": "Res 2", "check": "Chk 2"},
                ],
                "steps": [
                    {"key": "s1", "outcome_key": "o1", "title": "Step 1", "value": "Val 1", "check": "Chk 1"},
                    {"key": "s2", "outcome_key": "o1", "title": "Step 2", "value": "Val 2", "check": "Chk 2", "depends_on": ["s1"]},
                    {"key": "s3", "outcome_key": "o2", "title": "Step 3", "value": "Val 3", "check": "Chk 3"},
                ],
            }
            roadmap_path.write_text(json.dumps(roadmap_doc, ensure_ascii=False), encoding="utf-8")

            def _make_wired_client(base_url: str = "http://127.0.0.1:8765", token: str | None = None) -> ReviewClient:
                return harness.client(token or harness.admin_token)

            env_patch = {
                "XREVIEW_CONFIG_DIR": str(cfg_dir),
                "XREVIEW_STATE_DIR": str(state_dir),
                "XREVIEW_DISABLE_AUTO_UPDATE": "1",
            }
            with patch.dict(os.environ, env_patch, clear=False), patch.object(
                cli, "ReviewClient", side_effect=_make_wired_client
            ):
                # Source conflict: --roadmap-file twice -> ValueError before network!
                with self.assertRaises(ValueError):
                    cli.main(
                        [
                            "start",
                            "--title",
                            "Dup",
                            "--goal",
                            "G",
                            "--roadmap-file",
                            str(roadmap_path),
                            "--roadmap-file",
                            str(roadmap_path),
                        ]
                    )
                # Source conflict: --roadmap-file + --step-status -> ValueError!
                with self.assertRaises(ValueError):
                    cli.main(
                        [
                            "start",
                            "--title",
                            "Conflict",
                            "--goal",
                            "G",
                            "--roadmap-file",
                            str(roadmap_path),
                            "--step-status",
                            "s1=in_progress",
                        ]
                    )
                # --step-status s1=done hints to use --step-done!
                with self.assertRaises(ValueError) as err_done_flag:
                    cli.main(
                        [
                            "progress",
                            "--project",
                            "http://127.0.0.1:8765/p/p-cli",
                            "--role",
                            "author",
                            "--expected-state-version",
                            "1",
                            "--step-status",
                            "s1=done",
                        ]
                    )
                self.assertIn("--step-done", str(err_done_flag.exception))

                # Create structured project via CLI without --remaining-item!
                buf_start = io.StringIO()
                with patch("sys.stdout", buf_start):
                    rc = cli.main(
                        [
                            "start",
                            "--project-id",
                            "p-cli",
                            "--room-id",
                            "r-cli-1",
                            "--title",
                            "CLI Structured Project",
                            "--goal",
                            "Manage milestones from CLI",
                            "--roadmap-file",
                            str(roadmap_path),
                            "--summary",
                            "Proposed 2 outcomes and 3 steps.",
                            "--next",
                            "Approve plan.",
                        ]
                    )
                self.assertEqual(rc, 0)
                created_out = json.loads(buf_start.getvalue())
                self.assertEqual(created_out["project"]["roadmap_summary"]["steps_ready"], 2)  # s1 and s3!

                # Reviewer closes Review #1 via CLI `send`.
                buf_r1_done = io.StringIO()
                with patch("sys.stdout", buf_r1_done):
                    rc_done = cli.main(
                        [
                            "send",
                            "--project",
                            "http://127.0.0.1:8765/p/p-cli",
                            "--room-id",
                            "r-cli-1",
                            "--role",
                            "reviewer",
                            "--expected-seq",
                            "1",
                            "--action",
                            "done",
                            "--summary",
                            "Plan approved.",
                            "--next",
                            "Execute steps.",
                        ]
                    )
                self.assertEqual(rc_done, 0)
                ver_after_r1 = json.loads(buf_r1_done.getvalue())["state_version"]

                # Author marks s1 done, s2 in_progress, and s3 deferred in ONE `progress` command!
                buf_prog = io.StringIO()
                with patch("sys.stdout", buf_prog):
                    rc_prog = cli.main(
                        [
                            "progress",
                            "--project",
                            "http://127.0.0.1:8765/p/p-cli",
                            "--role",
                            "author",
                            "--expected-state-version",
                            str(ver_after_r1),
                            "--step-done",
                            "s1::Unit tests 12/12 green",
                            "--step-status",
                            "s2=in_progress",
                            "--step-defer",
                            "s3::Moved to next quarter",
                        ]
                    )
                self.assertEqual(rc_prog, 0)
                prog_out = json.loads(buf_prog.getvalue())
                ver_after_prog = prog_out["state_version"]
                self.assertEqual(prog_out["project"]["done_items"], ["s1 · Step 1"])
                self.assertEqual(prog_out["project"]["remaining_items"], ["s2 · Step 2"])
                self.assertEqual(
                    prog_out["project"]["deferred_items"],
                    [{"item": "s3 · Step 3", "reason": "Moved to next quarter"}],
                )

                # `complete_project` rejects `--step-done` cleanly before mutating!
                with self.assertRaises(ValueError):
                    cli.main(
                        [
                            "send",
                            "--project",
                            "http://127.0.0.1:8765/p/p-cli",
                            "--role",
                            "author",
                            "--action",
                            "complete_project",
                            "--expected-state-version",
                            str(ver_after_prog),
                            "--step-done",
                            "s2::Done",
                            "--summary",
                            "Close",
                        ]
                    )

                # Open Final Review #2 via CLI `start --project` with `--step-done s2::...` and NO `--done-item`/`--remaining-item`!
                buf_r2 = io.StringIO()
                with patch("sys.stdout", buf_r2):
                    rc_r2 = cli.main(
                        [
                            "start",
                            "--project",
                            "http://127.0.0.1:8765/p/p-cli",
                            "--room-id",
                            "r-cli-2",
                            "--expected-state-version",
                            str(ver_after_prog),
                            "--step-done",
                            "s2::Integration suite 8/8 green",
                            "--final-review",
                            "--summary",
                            "Outcome 1 complete, Outcome 2 deferred.",
                            "--next",
                            "Final sign-off.",
                        ]
                    )
                self.assertEqual(rc_r2, 0)
                r2_out = json.loads(buf_r2.getvalue())
                self.assertTrue(r2_out["room"]["is_final_review"])
                self.assertEqual(r2_out["project"]["roadmap_summary"]["outcomes_done"], 1)

    def test_empty_operator_project_first_roadmap_requires_open_step(self) -> None:
        """Review #2 `roadmap-first-plan`: operator-created empty project rejects all-done / all-deferred first roadmaps while preserving stage-only init and later completion."""
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "first_plan.sqlite3")
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)

            proj = harness.store.create_project(
                {
                    "created_by": "operator",
                    "project_id": "p-op-empty",
                    "title": "Operator Empty Project",
                    "goal": "Author composes structured roadmap after joining",
                }
            )
            self.assertEqual(proj["state_version"], 1)
            self.assertEqual(proj["review_count"], 0)
            client.join_project("p-op-empty", client_name="Antigravity", role="author")

            # 1. Updating current_stage alone on an empty project remains allowed.
            stg_res = client.update_project_progress(
                "p-op-empty",
                actor="author",
                expected_state_version=1,
                current_stage="Изучаю кодовую базу перед декомпозицией вех",
            )
            self.assertEqual(stg_res["project"]["state_version"], 2)

            outcomes = [{"key": "o1", "title": "Outcome 1", "result": "R1", "check": "C1"}]
            all_done_steps = [
                {
                    "key": "s1",
                    "outcome_key": "o1",
                    "title": "Pre-finished step",
                    "status": "done",
                    "value": "V1",
                    "check": "C1",
                    "evidence": "Already green",
                }
            ]
            all_deferred_steps = [
                {
                    "key": "s1",
                    "outcome_key": "o1",
                    "title": "Postponed step",
                    "status": "deferred",
                    "value": "V1",
                    "check": "C1",
                    "defer_reason": "Postponed",
                }
            ]
            done_and_deferred_steps = [
                all_done_steps[0],
                {
                    "key": "s2",
                    "outcome_key": "o1",
                    "title": "Postponed second step",
                    "status": "deferred",
                    "value": "V2",
                    "check": "C2",
                    "defer_reason": "Out of scope",
                },
            ]

            # 2. Initializing first roadmap with 0 open steps is rejected on both `progress` and `start_project_review`!
            for bad_steps in (all_done_steps, all_deferred_steps, done_and_deferred_steps):
                with self.assertRaises(RemoteAPIError) as err_prog:
                    client.update_project_progress(
                        "p-op-empty",
                        actor="author",
                        expected_state_version=2,
                        outcomes=outcomes,
                        steps=bad_steps,
                    )
                self.assertEqual(err_prog.exception.status, 400)

                with self.assertRaises(RemoteAPIError) as err_rev:
                    client.start_project_review(
                        "p-op-empty",
                        expected_state_version=2,
                        outcomes=outcomes,
                        steps=bad_steps,
                        final_review=(bad_steps is not all_deferred_steps),
                        summary_primary="Attempt to skip initial open plan",
                        summary_next="Close",
                    )
                self.assertEqual(err_rev.exception.status, 400)

            # 3. `complete_project` on still-empty project remains blocked (`review_count` stays 0).
            with self.assertRaises(RemoteAPIError) as err_comp:
                client.complete_project(
                    "p-op-empty",
                    actor="author",
                    expected_state_version=2,
                    summary_primary="Attempt 0-review close",
                )
            self.assertEqual(err_comp.exception.status, 400)
            self.assertEqual(client.get_project("p-op-empty")["review_count"], 0)

            # 4. Initializing first roadmap with >=1 open step succeeds, and finishing that already-started plan later succeeds!
            init_ok = client.update_project_progress(
                "p-op-empty",
                actor="author",
                expected_state_version=2,
                outcomes=outcomes,
                steps=[
                    {
                        "key": "s1",
                        "outcome_key": "o1",
                        "title": "Active step",
                        "status": "in_progress",
                        "value": "V1",
                        "check": "C1",
                    }
                ],
            )["project"]
            self.assertEqual(init_ok["state_version"], 3)
            self.assertEqual(init_ok["remaining_items"], ["s1 · Active step"])

            done_after_init = client.update_project_progress(
                "p-op-empty",
                actor="author",
                expected_state_version=3,
                step_updates=[{"key": "s1", "status": "done", "evidence": "Verified in tests"}],
            )["project"]
            self.assertEqual(done_after_init["state_version"], 4)
            self.assertEqual(done_after_init["remaining_items"], [])

            fin_rev = client.start_project_review(
                "p-op-empty",
                room_id="r-op-fin",
                expected_state_version=4,
                final_review=True,
                summary_primary="Completed initialized plan",
                summary_next="Final review",
            )
            self.assertTrue(fin_rev["room"]["is_final_review"])

    def test_progress_idempotency_replay_across_restart_and_mismatch_both_paths(self) -> None:
        """Review #2 `roadmap-progress-replay`: durable request_id replay across store restart and 409 idempotency_key_mismatch on both /api/projects/<id>/progress and /api/rooms/<id>/progress + CLI."""
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp_dir = Path(tmp_str)
            db_path = tmp_dir / "prog_replay.sqlite3"
            cfg_dir = tmp_dir / "cfg"
            state_dir = tmp_dir / "state"
            harness = SwappableServerHarness(db_path)
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)

            outcomes = [{"key": "o1", "title": "O1", "result": "R1", "check": "C1"}]
            steps = [
                {"key": "a", "outcome_key": "o1", "title": "Step A", "status": "in_progress", "value": "VA", "check": "CA"},
                {"key": "b", "outcome_key": "o1", "title": "Step B", "status": "planned", "value": "VB", "check": "CB", "depends_on": ["a"]},
                {"key": "c", "outcome_key": "o1", "title": "Step C", "status": "planned", "value": "VC", "check": "CC", "depends_on": ["b"]},
            ]
            created = client.create_project(
                project_id="p-replay",
                title="Progress Replay Project",
                goal="Guarantee idempotent roadmap updates",
                outcomes=outcomes,
                steps=steps,
            )
            self.assertEqual(created["state_version"], 1)

            def _count_events() -> int:
                conn = sqlite3.connect(str(db_path))
                try:
                    row = conn.execute(
                        "SELECT COUNT(*) FROM room_events WHERE project_id = 'p-replay'"
                    ).fetchone()
                    return int(row[0]) if row else 0
                finally:
                    conn.close()

            # --- Part A: Between reviews (`/api/projects/<id>/progress`) across store restart ---
            ev_before_a = _count_events()
            patch_ab = [
                {"key": "a", "status": "done", "evidence": "A passed"},
                {"key": "b", "status": "in_progress"},
            ]
            res1 = client.update_project_progress(
                "p-replay",
                actor="author",
                expected_state_version=1,
                step_updates=patch_ab,
                request_id="req-between-1",
            )
            self.assertFalse(res1["replayed"])
            self.assertTrue(res1["changed"])
            self.assertEqual(res1["project"]["state_version"], 2)
            ev_after_a1 = _count_events()
            self.assertEqual(ev_after_a1, ev_before_a + 1)

            # Restart ReviewStore on the same SQLite DB and replay exact same request (with original expected_state_version=1!).
            harness.restart()
            client = harness.client(harness.admin_token)
            rep1 = client.update_project_progress(
                "p-replay",
                actor="author",
                expected_state_version=1,
                step_updates=patch_ab,
                request_id="req-between-1",
            )
            self.assertTrue(rep1["replayed"])
            self.assertTrue(rep1["changed"])
            self.assertEqual(rep1["project"]["state_version"], 2)
            self.assertEqual(_count_events(), ev_after_a1)

            # Reusing `req-between-1` with a DIFFERENT edit of B (even with current expected_state_version=2) -> 409 idempotency_key_mismatch!
            with self.assertRaises(RemoteAPIError) as err_mis_between:
                client.update_project_progress(
                    "p-replay",
                    actor="author",
                    expected_state_version=2,
                    step_updates=[{"key": "b", "status": "done", "evidence": "Different B edit"}],
                    request_id="req-between-1",
                )
            self.assertEqual(err_mis_between.exception.status, 409)
            self.assertEqual(err_mis_between.exception.code, "idempotency_key_mismatch")
            self.assertEqual(client.get_project("p-replay")["state_version"], 2)
            self.assertEqual(_count_events(), ev_after_a1)

            # --- Part B: Inside an open review room after `return`, via BOTH `/api/rooms/<rid>/progress` and `/api/projects/<pid>/progress` ---
            rev_open = client.start_project_review(
                "p-replay",
                room_id="r-rep-1",
                expected_state_version=2,
                summary_primary="Submit A done + B in_progress",
                summary_next="Review",
            )
            self.assertEqual(rev_open["project"]["state_version"], 3)
            # Reviewer returns the ball (`turn_count == 2`, `ball == 'developer'`).
            client.send_project_turn(
                "p-replay",
                room_id="r-rep-1",
                actor="reviewer",
                expected_turn_seq=1,
                action="return",
                summary_primary="Finish B and start C",
                summary_next="Return updated commit",
            )

            # Ordinary `progress` without plan edits and without `request_id` stays stateless & repeatable!
            ord1 = client.update_progress("r-rep-1", actor="author", expected_turn_seq=2, subtask="Subtask 1")
            ord2 = client.update_progress("r-rep-1", actor="author", expected_turn_seq=2, subtask="Subtask 2")
            self.assertFalse(ord1["replayed"])
            self.assertFalse(ord2["replayed"])
            self.assertEqual(ord2["room"]["subtask"], "Subtask 2")

            # Room progress with roadmap edit via `/api/rooms/r-rep-1/progress` + restart + replay + mismatch:
            ev_before_b = _count_events()
            patch_bc = [
                {"key": "b", "status": "done", "evidence": "B passed"},
                {"key": "c", "status": "in_progress"},
            ]
            r_prog1 = client.update_progress(
                "r-rep-1",
                actor="author",
                expected_turn_seq=2,
                expected_state_version=3,
                subtask="Finishing B and starting C",
                step_updates=patch_bc,
                request_id="req-in-room-1",
            )
            self.assertFalse(r_prog1["replayed"])
            self.assertEqual(r_prog1["project"]["state_version"], 4)
            ev_after_b1 = _count_events()
            self.assertEqual(ev_after_b1, ev_before_b + 1)

            harness.restart()
            client = harness.client(harness.admin_token)
            # Exact replay works via BOTH `/api/rooms/r-rep-1/progress` AND `/api/projects/p-replay/progress` (`room_id='r-rep-1'`)!
            r_rep_room = client.update_progress(
                "r-rep-1",
                actor="author",
                expected_turn_seq=2,
                expected_state_version=3,
                subtask="Finishing B and starting C",
                step_updates=patch_bc,
                request_id="req-in-room-1",
            )
            self.assertTrue(r_rep_room["replayed"])
            self.assertEqual(r_rep_room["project"]["state_version"], 4)
            r_rep_proj = client.update_project_progress(
                "p-replay",
                actor="author",
                room_id="r-rep-1",
                expected_turn_seq=2,
                expected_state_version=3,
                subtask="Finishing B and starting C",
                step_updates=patch_bc,
                request_id="req-in-room-1",
            )
            self.assertTrue(r_rep_proj["replayed"])
            self.assertEqual(r_rep_proj["project"]["state_version"], 4)
            self.assertEqual(_count_events(), ev_after_b1)

            with self.assertRaises(RemoteAPIError) as err_mis_room:
                client.update_project_progress(
                    "p-replay",
                    actor="author",
                    room_id="r-rep-1",
                    expected_turn_seq=2,
                    expected_state_version=4,
                    subtask="Different edit with same key",
                    step_updates=[{"key": "c", "status": "done", "evidence": "C done"}],
                    request_id="req-in-room-1",
                )
            self.assertEqual(err_mis_room.exception.status, 409)
            self.assertEqual(err_mis_room.exception.code, "idempotency_key_mismatch")
            self.assertEqual(client.get_project("p-replay")["state_version"], 4)
            self.assertEqual(_count_events(), ev_after_b1)

            # --- Part C: CLI `--payload-file` accepts `request_id` / `fresh_request` and auto-recovers lost response ---
            pf_path = tmp_dir / "cli-progress.json"
            pf_path.write_text(
                json.dumps(
                    {
                        "project": "http://127.0.0.1:8765/p/p-replay",
                        "room_id": "r-rep-1",
                        "role": "author",
                        "expected_seq": 2,
                        "expected_state_version": 4,
                        "subtask": "Completing C via CLI payload",
                        "step_updates": [{"key": "c", "status": "done", "evidence": "CLI green"}],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            drop_first_response = [True]

            def _flaky_client_factory(base_url: str = "http://127.0.0.1:8765", token: str | None = None) -> ReviewClient:
                real = harness.client(token or harness.admin_token)
                orig_transport = real._transport

                def _wrapped_transport(
                    method: str,
                    path: str,
                    headers: dict[str, str],
                    body: bytes | None,
                    timeout: float,
                ) -> tuple[int, bytes]:
                    st, raw = orig_transport(method, path, headers, body, timeout)
                    if method == "POST" and path.endswith("/progress") and drop_first_response[0]:
                        drop_first_response[0] = False
                        raise RemoteAPIError(502, "bad_gateway", "simulated lost response after SQLite commit")
                    return st, raw

                real._transport = _wrapped_transport  # type: ignore[method-assign]
                return real

            env_patch = {
                "XREVIEW_CONFIG_DIR": str(cfg_dir),
                "XREVIEW_STATE_DIR": str(state_dir),
                "XREVIEW_DISABLE_AUTO_UPDATE": "1",
            }
            with patch.dict(os.environ, env_patch, clear=False), patch.object(
                cli, "ReviewClient", side_effect=_flaky_client_factory
            ):
                with self.assertRaises(RemoteAPIError) as err_502:
                    cli.main(["progress", "--payload-file", str(pf_path)])
                self.assertEqual(err_502.exception.status, 502)
                # Server already committed state_version=5!
                self.assertEqual(harness.client(harness.admin_token).get_project("p-replay")["state_version"], 5)

                # Retry exact same `--payload-file` (still `expected_state_version: 4`!) -> reuses journaled `request_id` and succeeds with `replayed=true`!
                buf_retry = io.StringIO()
                with patch("sys.stdout", buf_retry):
                    rc_retry = cli.main(["progress", "--payload-file", str(pf_path)])
                self.assertEqual(rc_retry, 0)
                retry_out = json.loads(buf_retry.getvalue())
                self.assertTrue(retry_out["replayed"])
                self.assertEqual(retry_out["state_version"], 5)

    def test_roadmap_derived_field_limits_and_lossless_roundtrip(self) -> None:
        """Review #2 `roadmap-legacy-limits`: 64-char key + 200-char title (267-char stage) and 300/301/360-char defer_reason round-trip losslessly."""
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "limits.sqlite3")
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)

            k64 = "k" * 64
            t200 = "T" * 200
            expected_stage = f"{k64} · {t200}"
            self.assertEqual(len(expected_stage), 267)

            for idx, reason_len in enumerate((300, 301, 360), start=1):
                pid = f"p-lim-{reason_len}"
                reason_txt = ("R" * (reason_len - 3)) + f"{reason_len}"
                self.assertEqual(len(reason_txt), reason_len)

                created = client.create_project(
                    project_id=pid,
                    room_id=f"r-lim-{idx}",
                    title=f"Limits {reason_len}",
                    goal="Verify lossless roundtrip of max-length roadmap fields",
                    outcomes=[{"key": "o1", "title": "O1", "result": "R1", "check": "C1"}],
                    steps=[
                        {
                            "key": k64,
                            "outcome_key": "o1",
                            "title": t200,
                            "status": "in_progress",
                            "value": "V1",
                            "check": "C1",
                        },
                        {
                            "key": "d" * 64,
                            "outcome_key": "o1",
                            "title": "D" * 200,
                            "status": "deferred",
                            "value": "V2",
                            "check": "C2",
                            "defer_reason": reason_txt,
                        },
                    ],
                    initial_turn={
                        "summary_primary": "Open with 267-char stage and max defer_reason",
                        "summary_next": "Check limits",
                    },
                )
                # Original key and title are preserved untouched on the step!
                self.assertEqual(created["steps"][0]["key"], k64)
                self.assertEqual(created["steps"][0]["title"], t200)
                self.assertEqual(created["current_stage"], expected_stage)
                self.assertEqual(created["active_room"]["subtask"], expected_stage)
                self.assertEqual(created["deferred_items"][0]["reason"], reason_txt)

                # Echoing back 267-char `subtask` in room `progress` also succeeds!
                r_prog = client.update_progress(
                    f"r-lim-{idx}",
                    actor="reviewer",
                    expected_turn_seq=1,
                    subtask=created["active_room"]["subtask"],
                )
                self.assertEqual(r_prog["room"]["subtask"], expected_stage)

                # Close review so we can test `update_project_progress` directly.
                closed = client.send_project_turn(
                    pid,
                    room_id=f"r-lim-{idx}",
                    actor="reviewer",
                    expected_turn_seq=1,
                    action="done",
                    summary_primary="Approved",
                    summary_next="Test progress echo",
                )["project"]

                # 1. Echoing back 267-char `current_stage` in `progress` succeeds!
                echoed = client.update_project_progress(
                    pid,
                    actor="author",
                    expected_state_version=closed["state_version"],
                    current_stage=closed["current_stage"],
                )["project"]
                self.assertEqual(echoed["current_stage"], expected_stage)

                # 2. Passing server's derived lists WITHOUT `empty_roadmap=True` returns `409 structured_plan_active` (NOT `400`)!
                with self.assertRaises(RemoteAPIError) as err_409:
                    client.update_project_progress(
                        pid,
                        actor="author",
                        expected_state_version=echoed["state_version"],
                        done_items=echoed["done_items"],
                        remaining_items=echoed["remaining_items"],
                        deferred_items=echoed["deferred_items"],
                    )
                self.assertEqual(err_409.exception.status, 409)
                self.assertEqual(err_409.exception.code, "structured_plan_active")

                # 3. Passing server's derived lists WITH `empty_roadmap=True` switches back losslessly with full 300/301/360-char reason!
                switched = client.update_project_progress(
                    pid,
                    actor="author",
                    expected_state_version=echoed["state_version"],
                    empty_roadmap=True,
                    done_items=echoed["done_items"],
                    remaining_items=echoed["remaining_items"],
                    deferred_items=echoed["deferred_items"],
                )["project"]
                self.assertFalse(switched["roadmap_summary"]["has_roadmap"])
                self.assertEqual(switched["remaining_items"], [expected_stage])
                self.assertEqual(switched["deferred_items"][0]["reason"], reason_txt)

            # 361-char deferred reason is still rejected with 400!
            with self.assertRaises(RemoteAPIError) as err_361:
                client.update_project_progress(
                    "p-lim-360",
                    actor="author",
                    expected_state_version=client.get_project("p-lim-360")["state_version"],
                    deferred_items=[{"item": "Too long", "reason": "X" * 361}],
                )
            self.assertEqual(err_361.exception.status, 400)

    def test_automatic_current_stage_prefers_active_and_ready_steps_and_preserves_custom_stage(
        self,
    ) -> None:
        """Review #2 `roadmap-default-stage`: auto `current_stage` skips blocked steps for ready/active ones, advances when steps advance, and keeps explicit custom stage."""
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "stage_auto.sqlite3")
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)

            outcomes = [{"key": "o1", "title": "O1", "result": "R1", "check": "C1"}]
            # 1. Step B is listed FIRST and depends on Step A -> auto `current_stage` must pick ready A, not blocked B!
            p_ba = client.create_project(
                project_id="p-stage-ba",
                title="B Waits For A",
                goal="Show ready step instead of blocked step",
                outcomes=outcomes,
                steps=[
                    {"key": "b", "outcome_key": "o1", "title": "Step B", "value": "VB", "check": "CB", "depends_on": ["a"]},
                    {"key": "a", "outcome_key": "o1", "title": "Step A", "value": "VA", "check": "CA"},
                ],
            )
            self.assertEqual(p_ba["current_stage"], "a · Step A")

            # 2. Reverse order `[A, B (depends_on=[A])]`: after A finishes and B starts, auto `current_stage` advances from A to B!
            p_ab = client.create_project(
                project_id="p-stage-ab",
                title="A Then B",
                goal="Advance auto stage as steps progress",
                outcomes=outcomes,
                steps=[
                    {"key": "a", "outcome_key": "o1", "title": "Step A", "status": "in_progress", "value": "VA", "check": "CA"},
                    {"key": "b", "outcome_key": "o1", "title": "Step B", "status": "planned", "value": "VB", "check": "CB", "depends_on": ["a"]},
                ],
            )
            self.assertEqual(p_ab["current_stage"], "a · Step A")

            p_ab_next = client.update_project_progress(
                "p-stage-ab",
                actor="author",
                expected_state_version=1,
                step_updates=[
                    {"key": "a", "status": "done", "evidence": "A green"},
                    {"key": "b", "status": "in_progress"},
                ],
            )["project"]
            self.assertEqual(p_ab_next["current_stage"], "b · Step B")

            # 3. Explicitly set custom author `current_stage` is preserved across step updates and review opening!
            p_custom = client.update_project_progress(
                "p-stage-ba",
                actor="author",
                expected_state_version=1,
                current_stage="Фаза 1: стендовые испытания протокола",
                step_updates=[{"key": "a", "status": "in_progress"}],
            )["project"]
            self.assertEqual(p_custom["current_stage"], "Фаза 1: стендовые испытания протокола")

            p_custom_after = client.update_project_progress(
                "p-stage-ba",
                actor="author",
                expected_state_version=2,
                step_updates=[
                    {"key": "a", "status": "done", "evidence": "A green"},
                    {"key": "b", "status": "in_progress"},
                ],
            )["project"]
            self.assertEqual(p_custom_after["current_stage"], "Фаза 1: стендовые испытания протокола")

            rev_custom = client.start_project_review(
                "p-stage-ba",
                room_id="r-stage-ba",
                expected_state_version=3,
                subtask="Проверяю шаг B на ревью без затирания этапа проекта",
                summary_primary="Check custom stage preservation",
                summary_next="Review",
            )
            self.assertEqual(rev_custom["project"]["current_stage"], "Фаза 1: стендовые испытания протокола")
            self.assertEqual(rev_custom["room"]["subtask"], "Проверяю шаг B на ревью без затирания этапа проекта")

            # Opening a review with `subtask` on an auto-stage project keeps `current_stage` auto-managed across reviews!
            rev_ab = client.start_project_review(
                "p-stage-ab",
                room_id="r-stage-ab",
                expected_state_version=2,
                subtask="Ревью перехода на шаг B",
                summary_primary="Review B",
                summary_next="Approve",
            )
            self.assertEqual(rev_ab["project"]["current_stage"], "b · Step B")
            self.assertEqual(rev_ab["room"]["subtask"], "Ревью перехода на шаг B")

            # 4. Format transitions (`legacy -> structured` and `structured -> legacy` via `empty_roadmap=True`)
            # auto-advance an automatically derived `current_stage` while still preserving a manual custom stage!
            p_fmt = client.create_project(
                project_id="p-stage-fmt",
                title="Format Switch Stage",
                goal="Refresh auto stage across format switches",
                remaining_items=["Explore"],
            )
            self.assertEqual(p_fmt["current_stage"], "Explore")

            p_fmt_struct = client.update_project_progress(
                "p-stage-fmt",
                actor="author",
                expected_state_version=1,
                outcomes=outcomes,
                steps=[
                    {"key": "a", "outcome_key": "o1", "title": "Step A", "status": "in_progress", "value": "VA", "check": "CA"},
                    {"key": "b", "outcome_key": "o1", "title": "Step B", "status": "planned", "value": "VB", "check": "CB", "depends_on": ["a"]},
                ],
            )["project"]
            self.assertEqual(p_fmt_struct["current_stage"], "a · Step A")

            p_fmt_step2 = client.update_project_progress(
                "p-stage-fmt",
                actor="author",
                expected_state_version=2,
                step_updates=[
                    {"key": "a", "status": "done", "evidence": "A ok"},
                    {"key": "b", "status": "in_progress"},
                ],
            )["project"]
            self.assertEqual(p_fmt_step2["current_stage"], "b · Step B")

            p_fmt_back = client.update_project_progress(
                "p-stage-fmt",
                actor="author",
                expected_state_version=3,
                empty_roadmap=True,
                remaining_items=["Another"],
            )["project"]
            self.assertEqual(p_fmt_back["current_stage"], "Another")

    def test_legacy_create_project_empty_current_stage_falls_back_to_subtask_and_replays_idempotently(
        self,
    ) -> None:
        """Review #2 `legacy-create-empty-stage`: ordinary create_project with `current_stage=''` and `subtask` preserves `subtask` as `current_stage` and replays across omitted/empty `current_stage`."""
        with tempfile.TemporaryDirectory() as tmp_str:
            harness = SwappableServerHarness(Path(tmp_str) / "legacy_create.sqlite3")
            self.addCleanup(harness.close)

            payload = {
                "title": "Migration",
                "goal": "Plan",
                "request_id": "retry-create-1",
                "remaining_items": ["Write code"],
                "subtask": "Check list",
                "current_stage": "",
            }
            p1 = harness.store.create_project(payload)
            self.assertEqual(p1["current_stage"], "Check list")

            # Exact replay (including across omitted `current_stage` vs `current_stage=""`, matching 42c98f9 digest!) returns the same project without 409!
            p2 = harness.store.create_project(payload)
            self.assertEqual(p2["project_id"], p1["project_id"])
            self.assertEqual(p2["current_stage"], "Check list")

            payload_omitted_stage = {
                "title": "Migration",
                "goal": "Plan",
                "request_id": "retry-create-1",
                "remaining_items": ["Write code"],
                "subtask": "Check list",
            }
            p3 = harness.store.create_project(payload_omitted_stage)
            self.assertEqual(p3["project_id"], p1["project_id"])
            self.assertEqual(p3["current_stage"], "Check list")

            # Also verify legacy `send` (`add_turn`) with explicit `subtask=""` vs omitted `subtask` (Turn #6 note):
            client = harness.client(harness.admin_token)
            rev = client.start_project_review(
                p1["project_id"],
                room_id="r-clear-sub",
                expected_state_version=p1["state_version"],
                done_items=[],
                remaining_items=["Write code", "Test"],
                subtask="Active subtask",
                summary_primary="Open",
                summary_next="Review",
            )
            self.assertEqual(rev["project"]["current_stage"], "Active subtask")
            client.send_project_turn(
                p1["project_id"],
                room_id="r-clear-sub",
                actor="reviewer",
                expected_turn_seq=1,
                action="return",
                summary_primary="Return",
                summary_next="Update map",
            )
            # Omitted `subtask` preserves `current_stage`:
            omitted_turn = client.send_project_turn(
                p1["project_id"],
                room_id="r-clear-sub",
                actor="author",
                expected_turn_seq=2,
                expected_state_version=rev["project"]["state_version"],
                done_items=["Write code"],
                remaining_items=["Test"],
                summary_primary="Omitted subtask keeps stage",
                summary_next="Return again",
            )
            self.assertEqual(omitted_turn["project"]["current_stage"], "Active subtask")
            self.assertEqual(omitted_turn["room"]["subtask"], "Active subtask")

            client.send_project_turn(
                p1["project_id"],
                room_id="r-clear-sub",
                actor="reviewer",
                expected_turn_seq=3,
                action="return",
                summary_primary="Return 2",
                summary_next="Clear subtask explicitly",
            )
            # Explicit `subtask=""` without `current_stage` clears both `room.subtask` and `project.current_stage`:
            cleared_turn = client.send_project_turn(
                p1["project_id"],
                room_id="r-clear-sub",
                actor="author",
                expected_turn_seq=4,
                expected_state_version=omitted_turn["project"]["state_version"],
                done_items=["Write code"],
                remaining_items=["Test"],
                subtask="",
                summary_primary="Explicit empty subtask clears both",
                summary_next="Review",
            )
            self.assertEqual(cleared_turn["room"]["subtask"], "")
            self.assertEqual(cleared_turn["project"]["current_stage"], "")

    def test_dashboard_ui_renders_structured_roadmap_filters_collapsing_and_sse_updates_in_node_vm(
        self,
    ) -> None:
        """Stage 3: DASHBOARD_HTML renders structured outcomes, parallel lanes, step cards, filters, collapsing, SSE updates, and legacy fallback."""
        node_bin = shutil.which("node")
        if node_bin is None:
            self.skipTest("node is not installed")

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp_dir = Path(tmp_str)
            harness = SwappableServerHarness(tmp_dir / "ui_roadmap.sqlite3")
            self.addCleanup(harness.close)
            client = harness.client(harness.admin_token)

            # 1. Create a structured project exercising all 7 outcome states & 6 effective step states + >1 done + >4 waiting:
            artifacts = [
                {"key": "art-ready", "title": "Ready foundation", "status": "ready", "summary": "Verified spec."},
                {"key": "art-unready", "title": "Pending migration", "status": "in_progress", "summary": "WIP SQL."},
                {"key": "art-ext", "title": "External stand token", "status": "planned", "summary": "External input."},
            ]
            outcomes = [
                {"key": "o-done", "title": "Базовый контракт", "result": "Контракт зафиксирован.", "check": "R1, R2 зелёные.", "artifact_keys": ["art-ready"]},
                {"key": "o-await", "title": "Миграция схемы", "result": "Схема применена.", "check": "R3 готов.", "artifact_keys": ["art-unready"]},
                {"key": "o-work", "title": "Ядро обработчика", "result": "Запросы идемпотентны.", "check": "R4, R5 пройдены."},
                {"key": "o-ready", "title": "Параллельный аудит", "result": "Аудит включён.", "check": "R6 проверен."},
                {"key": "o-sketch", "title": "Наблюдаемость", "result": "Метрики экспортируются.", "check": "R7 на графике."},
                {"key": "o-blocked", "title": "Выкатка на стенд", "result": "Стенд обновлён.", "check": "R8, R9, R10 на стенде."},
                {"key": "o-def", "title": "Экспорт в архив", "result": "Холодный архив.", "check": "R11 во второй волне."},
            ]
            steps = [
                {
                    "key": "s1",
                    "outcome_key": "o-done",
                    "track": "Хранилище",
                    "title": "Спецификация ключей",
                    "status": "done",
                    "value": "Фиксирует формат ключа.",
                    "check": "R1 покрыт.",
                    "evidence": "Согласовано в Сессии № 1 (R1).",
                    "produces_artifacts": ["art-ready"],
                },
                {
                    "key": "s2",
                    "outcome_key": "o-done",
                    "track": "Хранилище",
                    "title": "Индекс уникальности",
                    "status": "done",
                    "depends_on": ["s1"],
                    "value": "Запрещает дубли на уровне SQLite.",
                    "check": "R2 покрыт тестом индекса.",
                    "evidence": "14 тестов индекса OK (R2).",
                },
                {
                    "key": "s3",
                    "outcome_key": "o-await",
                    "track": "Хранилище",
                    "title": "Черновая таблица миграции",
                    "status": "done",
                    "depends_on": ["s2"],
                    "value": "Создаёт таблицу квитанций.",
                    "check": "R3 таблица создана.",
                    "evidence": "DDL выполнен, ждёт перевода артефакта в ready.",
                },
                {
                    "key": "s4",
                    "outcome_key": "o-work",
                    "track": "Хранилище",
                    "title": "Обработчик POST /charge",
                    "status": "in_progress",
                    "depends_on": ["s2"],
                    "requires_artifacts": ["art-ready"],
                    "value": "Исключает двойное списание.",
                    "check": "R4 идемпотентный повтор.",
                },
                {
                    "key": "s5",
                    "outcome_key": "o-work",
                    "track": "API",
                    "title": "Стресс-тест 50 потоков",
                    "status": "planned",
                    "depends_on": ["s2"],
                    "value": "Проверяет отсутствие гонок.",
                    "check": "R5 50 параллельных запросов.",
                },
                {
                    "key": "s6",
                    "outcome_key": "o-ready",
                    "track": "Аудит",
                    "title": "Журнал повторных запросов",
                    "status": "planned",
                    "requires_artifacts": ["art-ready"],
                    "value": "Показывает всплески ретраев.",
                    "check": "R6 запись в audit_log.",
                },
                {
                    "key": "s7",
                    "outcome_key": "o-sketch",
                    "track": "Метрики",
                    "title": "Экспорт счётчика ретраев",
                    "status": "planned",
                    "detail": "sketch",
                    "value": "Даёт видимость в Prometheus.",
                    "check": "Уточнить лейблы метрики R7.",
                },
                {
                    "key": "s8",
                    "outcome_key": "o-blocked",
                    "track": "Стенд",
                    "title": "Подключение внешнего стенда",
                    "status": "planned",
                    "requires_artifacts": ["art-ext"],
                    "value": "Открывает доступ к интеграционному стенду.",
                    "check": "R8 соединение со стендом.",
                },
                {
                    "key": "s9",
                    "outcome_key": "o-blocked",
                    "track": "Стенд",
                    "title": "Прогон дымовых тестов стенда",
                    "status": "planned",
                    "depends_on": ["s4", "s8"],
                    "value": "Подтверждает сквозной сценарий.",
                    "check": "R9 smoke suite.",
                },
                {
                    "key": "s10",
                    "outcome_key": "o-blocked",
                    "track": "Стенд",
                    "title": "Набросок автопереключения трафика",
                    "status": "planned",
                    "detail": "sketch",
                    "depends_on": ["s6"],
                    "value": "Готовит canary-выкатку.",
                    "check": "Уточнить пороги отката R10.",
                },
                {
                    "key": "s11",
                    "outcome_key": "o-blocked",
                    "track": "Стенд",
                    "title": "Проверка отката релиза",
                    "status": "planned",
                    "depends_on": ["s8"],
                    "value": "Гарантирует безопасный возврат.",
                    "check": "R10b тест rollback.",
                },
                {
                    "key": "s12",
                    "outcome_key": "o-def",
                    "track": "Архив",
                    "title": "Выгрузка старых ключей в S3",
                    "status": "deferred",
                    "depends_on": ["s4"],
                    "value": "Снижает размер файла БД через год.",
                    "check": "R11 экспорт старше 90 дней.",
                    "defer_reason": "Перенесено пользователем во вторую очередь после запуска API.",
                },
            ]

            created_struct = client.create_project(
                title="Платёжный шлюз v2",
                goal="Идемпотентные списания",
                goal_spec="## Итог\nНулевые дубли списаний.",
                project_id="p-struct",
                room_id="r-struct-1",
                developer_client="Antigravity",
                artifacts=artifacts,
                outcomes=outcomes,
                steps=steps,
                initial_turn={"summary_primary": "План готов.", "summary_next": "Проверить карту."},
            )
            # Also create:
            # - a ready-only project (`0` in_progress steps),
            # - an `awaiting_artifact` project with 1 done step + 1 planned 64-char `W` artifact (`home-percent` + `key-wrap`),
            # - an interleaved-tracks project (`API`: #01 done, #03 done, #04 in_progress; `UI`: #02 in_progress) (`lane-numbers`),
            # - and a legacy flat-list project:
            client.create_project(
                title="Проект без in_progress",
                goal="Проверить fallback Готов к старту",
                project_id="p-ready-only",
                developer_client="Antigravity",
                outcomes=[{"key": "o1", "title": "Веха 1", "result": "Ок", "check": "Чек"}],
                steps=[{"key": "k1", "outcome_key": "o1", "title": "Первый готовый шаг", "status": "planned", "value": "Старт", "check": "Тест"}],
            )
            long_w_key = "W" * 64
            client.create_project(
                title="Проект ожидания длинного артефакта",
                goal="Проверить процент на главной и перенос длинного ключа",
                project_id="p-await-home",
                developer_client="Antigravity",
                artifacts=[{"key": long_w_key, "title": "Внешний артефакт", "status": "planned", "summary": "64 символа W."}],
                outcomes=[
                    {"key": "oa1", "title": "Веха с внешним артефактом", "result": "Артефакт получен.", "check": "Есть ключ.", "artifact_keys": [long_w_key]},
                    {"key": "oa2", "title": "Следующая веха", "result": "Готово.", "check": "Ок."},
                ],
                steps=[
                    {"key": "sa1", "outcome_key": "oa1", "title": "Подготовка клиента", "status": "done", "value": "Клиент готов.", "check": "Тест клиента.", "evidence": "Клиент проверен."},
                    {"key": "sa2", "outcome_key": "oa2", "title": "Интеграция", "status": "planned", "requires_artifacts": [long_w_key], "value": "Стыковка.", "check": "Интеграционный тест."},
                ],
            )
            client.create_project(
                title="Чередующиеся потоки API и UI",
                goal="Проверить номера дорожек и сворачивание",
                project_id="p-interleaved",
                developer_client="Antigravity",
                outcomes=[{"key": "oi", "title": "Параллельная веха", "result": "API и UI сведены.", "check": "Оба потока готовы."}],
                steps=[
                    {"key": "i1", "outcome_key": "oi", "track": "API", "title": "Схема ответа API", "status": "done", "value": "Контракт.", "check": "Тест 1.", "evidence": "Закрыт вторым по времени."},
                    {"key": "i2", "outcome_key": "oi", "track": "UI", "title": "Экран списка", "status": "in_progress", "value": "Отрисовка.", "check": "Тест 2."},
                    {"key": "i3", "outcome_key": "oi", "track": "API", "title": "Кеш заголовков", "status": "done", "value": "Быстрый ответ.", "check": "Тест 3.", "evidence": "Закрыт первым по времени."},
                    {"key": "i4", "outcome_key": "oi", "track": "API", "title": "Сборка пакета API", "status": "in_progress", "depends_on": ["i1", "i3"], "value": "Финал API.", "check": "Тест 4."},
                ],
            )
            client.create_project(
                title="Короткий плоский проект",
                goal="Два простых шага",
                project_id="p-legacy",
                developer_client="Codex",
                done_items=["Согласовали схему"],
                remaining_items=["Дописать тест"],
            )

            self.assertRegex(
                DASHBOARD_HTML,
                r"\.artifact-key-pill\s*\{[^}]*min-width:\s*0;[^}]*overflow-wrap:\s*anywhere;",
            )
            self.assertRegex(
                DASHBOARD_HTML,
                r"\.outcome-stat-warn\s*\{[^}]*min-width:\s*0;[^}]*overflow-wrap:\s*anywhere;",
            )
            self.assertRegex(
                DASHBOARD_HTML,
                r"\.dep-chip\s*\{[^}]*min-width:\s*0;[^}]*max-width:\s*100%;[^}]*overflow-wrap:\s*anywhere;",
            )

            snap_seq, snap_rooms, snap_projects = harness.store.list_dashboard_snapshot()
            hdrs = {"Accept": "application/json"}
            if harness.admin_token:
                hdrs["Authorization"] = f"Bearer {harness.admin_token}"
            p_struct_wire_before = json.loads(harness.transport("GET", "/api/projects/p-struct", hdrs, None, 5.0)[1])
            p_interleaved_wire = json.loads(harness.transport("GET", "/api/projects/p-interleaved", hdrs, None, 5.0)[1])
            full_struct_project = p_struct_wire_before["project"]

            # Prepare an updated server snapshot after SSE step progress (`s4` -> done, `art-unready` -> ready => `o-await` becomes `done`!):
            client.send_project_turn(
                "p-struct",
                room_id="r-struct-1",
                actor="reviewer",
                client_name="Codex",
                expected_turn_seq=1,
                expected_state_version=full_struct_project["state_version"],
                verified_artifact_keys=["art-ready"],
                action="done",
                summary_primary="Карта согласована.",
                summary_next="В разработку.",
            )
            client.update_project_progress(
                "p-struct",
                actor="author",
                expected_state_version=full_struct_project["state_version"] + 1,
                artifacts=[
                    dict(artifacts[0], status="verified"),
                    dict(artifacts[1], status="ready"),
                    artifacts[2],
                ],
                step_updates=[
                    {"key": "s4", "status": "done", "evidence": "POST /charge прошёл 32 теста (R4)."},
                    {"key": "s5", "status": "in_progress"},
                ],
            )
            p_struct_wire_after = json.loads(harness.transport("GET", "/api/projects/p-struct", hdrs, None, 5.0)[1])

            data_json = json.dumps(
                {
                    "initial_snapshot": {
                        "event_seq": snap_seq,
                        "rooms": snap_rooms,
                        "projects": snap_projects,
                    },
                    "p_struct_wire_before": p_struct_wire_before,
                    "p_struct_wire_after": p_struct_wire_after,
                    "p_interleaved_wire": p_interleaved_wire,
                },
                ensure_ascii=False,
            )

            script_start = DASHBOARD_HTML.index("<script>") + len("<script>")
            script_end = DASHBOARD_HTML.rindex("</script>")
            ui_js = DASHBOARD_HTML[script_start:script_end]

            ui_file = tmp_dir / "dashboard.js"
            data_file = tmp_dir / "fixture.json"
            harness_file = tmp_dir / "run_vm.js"
            ui_file.write_text(ui_js, encoding="utf-8")
            data_file.write_text(data_json, encoding="utf-8")

            harness_file.write_text(
                r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const uiCode = fs.readFileSync(process.argv[2], "utf8");
const fixture = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));

class Element {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.className = "";
    this._text = "";
    this.children = [];
    this.dataset = {};
    this.style = {};
    this.listeners = {};
    this.open = false;
    this.value = "";
    this.id = "";
    this.disabled = false;
    const self = this;
    this.classList = {
      add(c) {
        const parts = new Set(self.className.split(/\s+/).filter(Boolean));
        parts.add(c);
        self.className = Array.from(parts).join(" ");
      },
      remove(c) {
        self.className = self.className.split(/\s+/).filter(x => x && x !== c).join(" ");
      }
    };
  }
  set textContent(v) {
    this._text = String(v ?? "");
    this.children = [];
  }
  get textContent() {
    if (this.children.length === 0) return this._text;
    return this._text + this.children.map(c => c.textContent).join(" ");
  }
  append(...nodes) { for (const n of nodes) this.children.push(n); }
  appendChild(n) { this.children.push(n); return n; }
  replaceChildren(...nodes) { this.children = [...nodes]; this._text = ""; }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  click() { for (const fn of (this.listeners.click || [])) fn({ preventDefault() {}, stopPropagation() {} }); }
  focus() {}
  setSelectionRange() {}
  select() {}
}

const byId = {
  homeBtn: new Element("button"),
  navProjectsBtn: new Element("button"),
  navSessionsBtn: new Element("button"),
  topCountTag: new Element("span"),
  topRoomRoles: new Element("span"),
  ssePill: new Element("span"),
  sseText: new Element("span"),
  appRoot: new Element("main"),
};

let activeES = null;
class FakeEventSource {
  constructor(url) { this.url = url; this.handlers = {}; activeES = this; }
  addEventListener(type, fn) { (this.handlers[type] = this.handlers[type] || []).push(fn); }
  emit(type, obj) { for (const fn of (this.handlers[type] || [])) fn({ data: JSON.stringify(obj) }); }
  close() {}
}

const windowObj = {
  location: { pathname: "/", origin: "http://example.test:8765" },
  history: { pushState(_s, _t, url) { windowObj.location.pathname = url; } },
  listeners: {},
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
};

const documentObj = {
  title: "",
  body: new Element("body"),
  activeElement: null,
  createElement(tag) { return new Element(tag); },
  getElementById(id) {
    if (byId[id]) return byId[id];
    const stack = [byId.appRoot];
    while (stack.length > 0) {
      const cur = stack.pop();
      if (cur && cur.id === id) return cur;
      for (const ch of (cur && cur.children || [])) stack.push(ch);
    }
    return null;
  },
  querySelectorAll() { return []; },
  execCommand() {}
};
documentObj.body.removeChild = function() {};

let currentProjWire = fixture.p_struct_wire_before;
const fetchHandler = async (url) => {
  if (url === "/api/auth") {
    return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
  }
  if (url.startsWith("/api/projects/p-struct")) {
    return { ok: true, status: 200, async json() { return currentProjWire; } };
  }
  if (url.startsWith("/api/projects/p-interleaved")) {
    return { ok: true, status: 200, async json() { return fixture.p_interleaved_wire; } };
  }
  throw new Error("unexpected fetch: " + url);
};

vm.runInNewContext(uiCode, {
  window: windowObj,
  document: documentObj,
  navigator: { clipboard: { async writeText() {} } },
  EventSource: FakeEventSource,
  fetch: (u, o) => fetchHandler(u, o),
  setInterval: () => 1,
  clearInterval: () => {},
  setTimeout: (fn) => { fn(); return 1; },
  clearTimeout: () => {},
  encodeURIComponent,
  decodeURIComponent,
  Date,
  Math,
  JSON,
  Map,
  Set,
  Array,
  Object,
  String,
  Number,
  Boolean,
  Promise,
  RegExp,
  Error,
});

function collectIds(prefix) {
  const found = [];
  const stack = [byId.appRoot];
  while (stack.length > 0) {
    const cur = stack.pop();
    if (cur && typeof cur.id === "string" && cur.id.startsWith(prefix)) found.push(cur.id);
    for (const ch of (cur && cur.children || [])) stack.push(ch);
  }
  return found.sort();
}

(async () => {
  for (let i = 0; i < 12; i++) await Promise.resolve();
  assert(activeES, "EventSource must connect to /api/events");
  activeES.emit("snapshot", fixture.initial_snapshot);
  for (let i = 0; i < 12; i++) await Promise.resolve();

  // A. Verify `/` overview screen renders segmented outcomes for structured projects AND classic summary for legacy projects:
  const rmBoxStruct = documentObj.getElementById("overviewRoadmapBox_p-struct");
  assert(rmBoxStruct, "structured project must render overviewRoadmapBox_p-struct");
  assert.strictEqual(rmBoxStruct.children[0].children[0].textContent, "Цели по результатам: 1 из 7 достигнуто");
  assert.strictEqual(rmBoxStruct.children[0].children[1].textContent, "Шагов готово: 3 из 11 (27%) · отложено: 1");
  const structTxt = rmBoxStruct.textContent;
  assert(structTxt.includes("✓ 1. Базовый контракт"), structTxt);
  assert(structTxt.includes("⏳ 2. Миграция схемы"), structTxt);
  assert(structTxt.includes("▶ 3. Ядро обработчика"), structTxt);
  assert(structTxt.includes("⇉ 4. Параллельный аудит"), structTxt);
  assert(structTxt.includes("✎ 5. Наблюдаемость"), structTxt);
  assert(structTxt.includes("— 7. Экспорт в архив"), structTxt);
  assert(structTxt.includes("Сейчас в работе:"), structTxt);
  assert(structTxt.includes("#04 Обработчик POST /charge"), structTxt);
  assert(structTxt.includes("⇉ Параллельно доступно: 2"), structTxt);

  // `home-percent`: awaiting_artifact outcome (`0 из 2 достигнуто`) keeps step percentage strictly on the steps counter (`1 из 2 (50%)`):
  const rmBoxAwait = documentObj.getElementById("overviewRoadmapBox_p-await-home");
  assert(rmBoxAwait, "p-await-home must render overviewRoadmapBox");
  assert.strictEqual(rmBoxAwait.children[0].children[0].textContent, "Цели по результатам: 0 из 2 достигнуто");
  assert.strictEqual(rmBoxAwait.children[0].children[1].textContent, "Шагов готово: 1 из 2 (50%)");

  // Ready-only structured project (`0` in_progress steps) shows `Готов к старту:` instead of claiming nothing is active:
  const rmBoxReady = documentObj.getElementById("overviewRoadmapBox_p-ready-only");
  assert(rmBoxReady, "ready-only structured project must render overviewRoadmapBox");
  assert(rmBoxReady.textContent.includes("Готов к старту:"), rmBoxReady.textContent);
  assert(rmBoxReady.textContent.includes("#01 Первый готовый шаг"), rmBoxReady.textContent);

  // Legacy project (`p-legacy`) keeps classic 2-column checklist summary without `overviewRoadmapBox`:
  assert.strictEqual(documentObj.getElementById("overviewRoadmapBox_p-legacy"), null);
  const legacyCard = documentObj.getElementById("projectCard_p-legacy");
  assert(legacyCard && legacyCard.textContent.includes("Сделано по проекту (1 из 2)"), legacyCard && legacyCard.textContent);

  // B. Navigate to `/p/p-struct` and verify Outcomes ribbon, Parallel Lanes, and Step Cards:
  documentObj.getElementById("projectCard_p-struct").click();
  for (let i = 0; i < 15; i++) await Promise.resolve();

  const outGrid = documentObj.getElementById("projectOutcomesGrid");
  assert(outGrid, "projectOutcomesGrid must render on /p/p-struct");
  assert(documentObj.getElementById("outcomeCard_p-struct_o-done").textContent.includes("✓ Достигнута"));
  assert(documentObj.getElementById("outcomeCard_p-struct_o-await").textContent.includes("⏳ Ждёт артефакта"));
  assert(documentObj.getElementById("outcomeCard_p-struct_o-await").textContent.includes("art-unready"));
  assert(documentObj.getElementById("outcomeCard_p-struct_o-work").textContent.includes("⇉ +1 параллельно"));
  assert(documentObj.getElementById("outcomeCard_p-struct_o-ready").textContent.includes("⇉ Параллельно"));
  assert(documentObj.getElementById("outcomeCard_p-struct_o-sketch").textContent.includes("✎ Набросок (1)"));
  // Blocked outcome with a sketch step (`o-blocked`) shows both `⏳ Ждёт условий` and `набросков: 1`:
  const blockedOutTxt = documentObj.getElementById("outcomeCard_p-struct_o-blocked").textContent;
  assert(blockedOutTxt.includes("⏳ Ждёт условий") && blockedOutTxt.includes("набросков: 1"), blockedOutTxt);
  // All-deferred outcome (`o-def`) shows `0 активных (все отложены)` rather than 100% done:
  const defOutTxt = documentObj.getElementById("outcomeCard_p-struct_o-def").textContent;
  assert(defOutTxt.includes("Отложена") && defOutTxt.includes("0 активных (все отложены)"), defOutTxt);

  // Parallel lanes: leading 3 done steps in `Хранилище` collapse into `#01–#03` (`✓ Готово (3)`), and external artifact is tagged `(внешний)`:
  const streamsTxt = documentObj.getElementById("projectStreamsBox").textContent;
  assert(streamsTxt.includes("#01–#03") && streamsTxt.includes("✓ Готово (3)"), streamsTxt);
  assert(streamsTxt.includes("Внешний вход: 📄 art-ext") && streamsTxt.includes("(внешний)"), streamsTxt);

  // Default `overview` filter collapses early done steps (showing only latest done `s3` out of `s1,s2,s3`) and waiting steps beyond 4 (`s7..s11` -> 4 shown, 1 hidden):
  let renderedStepIds = collectIds("stepCard_p-struct_");
  assert(!renderedStepIds.includes("stepCard_p-struct_s1") && !renderedStepIds.includes("stepCard_p-struct_s2"), renderedStepIds.join(","));
  assert(renderedStepIds.includes("stepCard_p-struct_s3"), "latest done step s3 must remain visible");
  assert(!renderedStepIds.includes("stepCard_p-struct_s11"), "5th waiting step s11 must start collapsed");
  assert(renderedStepIds.includes("stepCard_p-struct_s12"), "deferred step s12 with reason is visible");

  // Check mandatory `value`, `evidence` (on done), `check` (on active/ready), `defer_reason` (on deferred), and `dependency-caption`:
  assert(documentObj.getElementById("stepCard_p-struct_s3").textContent.includes("Фактический результат проверки"));
  const s4Txt = documentObj.getElementById("stepCard_p-struct_s4").textContent;
  assert(s4Txt.includes("Ценность для проекта (зачем делаем)"), s4Txt);
  assert(s4Txt.includes("условие для #12 s12") && !s4Txt.includes("разблокирует #12"), s4Txt);
  assert(documentObj.getElementById("stepCard_p-struct_s5").textContent.includes("⇉ Можно параллельно сейчас"));
  const s6Txt = documentObj.getElementById("stepCard_p-struct_s6").textContent;
  assert(s6Txt.includes("условие для #10 s10") && !s6Txt.includes("разблокирует #10"), s6Txt);
  const s8Txt = documentObj.getElementById("stepCard_p-struct_s8").textContent;
  assert(s8Txt.includes("art-ext · внешний") && s8Txt.includes("разблокирует #11 s11"), s8Txt);
  assert(documentObj.getElementById("stepCard_p-struct_s12").textContent.includes("Причина переноса шага"));

  // Expand early done steps and waiting steps:
  documentObj.getElementById("toggleDoneStepsBtn_p-struct").click();
  documentObj.getElementById("toggleWaitingStepsBtn_p-struct").click();
  renderedStepIds = collectIds("stepCard_p-struct_");
  assert.strictEqual(renderedStepIds.length, 12, "all 12 steps must be visible when both collapsed groups are expanded");

  // Test filter chips (`ready`, `done`, `deferred`, and click-on-outcome `outcome:o-work` + clear button):
  documentObj.getElementById("roadmapFilterBtn_ready").click();
  assert.deepStrictEqual(collectIds("stepCard_p-struct_"), ["stepCard_p-struct_s5", "stepCard_p-struct_s6"]);

  documentObj.getElementById("roadmapFilterBtn_deferred").click();
  assert.deepStrictEqual(collectIds("stepCard_p-struct_"), ["stepCard_p-struct_s12"]);

  documentObj.getElementById("outcomeCard_p-struct_o-work").click();
  assert.deepStrictEqual(collectIds("stepCard_p-struct_"), ["stepCard_p-struct_s4", "stepCard_p-struct_s5"]);
  const clearOutcomeBtn = documentObj.getElementById("roadmapFilterBtn_clearOutcome");
  assert(clearOutcomeBtn, "outcome filter clear chip must appear");
  clearOutcomeBtn.click();
  assert.strictEqual(documentObj.getElementById("roadmapFilterBtn_clearOutcome"), null);

  // C. Live SSE update (`art-unready` -> ready, `s4` -> done, `s5` -> in_progress) promotes `o-await` to `✓ Достигнута`:
  currentProjWire = fixture.p_struct_wire_after;
  activeES.emit("room_update", {
    event_seq: fixture.p_struct_wire_after.project.event_seq,
    event_type: "project_progress_updated",
    project: fixture.p_struct_wire_after.project
  });
  for (let i = 0; i < 15; i++) await Promise.resolve();
  assert(documentObj.getElementById("outcomeCard_p-struct_o-await").textContent.includes("✓ Достигнута"));
  assert(documentObj.getElementById("stepCard_p-struct_s4").textContent.includes("POST /charge прошёл 32 теста (R4)."));

  // D. `lane-numbers`: navigate back to `/` -> `/p/p-interleaved` (`API` has #01 done, #03 done, #04 in_progress; `UI` has #02 in_progress):
  byId.homeBtn.click();
  for (let i = 0; i < 10; i++) await Promise.resolve();
  documentObj.getElementById("projectCard_p-interleaved").click();
  for (let i = 0; i < 15; i++) await Promise.resolve();
  const interStreamsTxt = documentObj.getElementById("projectStreamsBox").textContent;
  assert(interStreamsTxt.includes("#01, #03") && !interStreamsTxt.includes("#01–#03"), interStreamsTxt);
  const interDoneBarTxt = documentObj.getElementById("toggleDoneStepsBtn_p-interleaved").textContent;
  assert(interDoneBarTxt.includes("ниже показан шаг #03") && !interDoneBarTxt.includes("последний закрытый"), interDoneBarTxt);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
""",
                encoding="utf-8",
            )

            proc = subprocess.run(
                [node_bin, str(harness_file), str(ui_file), str(data_file)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"Node VM roadmap UI test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")


if __name__ == "__main__":
    unittest.main()
