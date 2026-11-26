"""Behavior tests for the allocation middleware and supplied scenarios."""

from __future__ import annotations

import json
import stat
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from allocation_middleware import AllocationService
from allocation_middleware.http_server import create_server
from allocation_middleware.scenario import run_file

ROOT = Path(__file__).parent


class ExampleScenarioTests(unittest.TestCase):
    def test_slot_is_not_reused_across_sites(self):
        _svc, outputs = run_file(ROOT / "examples" / "slot-not-reused-across-sites.jsonl")
        by_kind = [(row["kind"], row) for row in outputs]
        arrivals = [row["result"] for kind, row in by_kind if kind == "arrive" and row.get("ok")]

        self.assertEqual([item["assignment"] for item in arrivals], [1, 1, 2])
        self.assertTrue(arrivals[1]["duplicate"])
        self.assertEqual(arrivals[2]["sequence"], "Y")
        self.assertEqual(outputs[-1]["kind"], "inspect")
        self.assertTrue(outputs[-1]["ok"])

    def test_unknown_slot_blocks_reveal_until_late_show_after_restart(self):
        svc, outputs = run_file(ROOT / "examples" / "uncertain-slot-at-close.jsonl")
        reveal_before = next(
            row["result"] for row in outputs if row["kind"] == "reveal" and row.get("at") == 6
        )
        self.assertFalse(reveal_before["final"])
        self.assertEqual(
            reveal_before["missing_terminal_states"], {"definitive_terminal_state": 1}
        )
        self.assertNotIn("1", reveal_before["sequences"])
        self.assertEqual(reveal_before["sequences"].get("2"), "Y")

        reveal_after = [
            row["result"] for row in outputs if row["kind"] == "reveal" and row.get("at") == 9
        ][-1]
        self.assertTrue(reveal_after["final"])
        self.assertEqual(reveal_after["sequences"], {"1": "X", "2": "Y"})

        # Restart really round-tripped through JSON in the in-memory service.
        restart = next(row for row in outputs if row["kind"] == "restart")
        self.assertTrue(restart["ok"])
        self.assertEqual(svc.state["trials"]["t"]["strata"]["first"]["reception_ended"], True)


class AllocationRuleTests(unittest.TestCase):
    def make_plan(self, **overrides):
        svc = AllocationService()
        plan = {
            "trial": "trial-local",
            "stratum": "balanced",
            "sequences": {"alpha": 2, "beta": 2},
            "tie": ["alpha", "beta"],
            "sites": ["east", "west"],
        }
        plan.update(overrides)
        svc.plan(plan)
        return svc

    def test_pending_reservations_affect_balance_and_tie_is_stable(self):
        svc = self.make_plan()
        first = svc.arrive("trial-local", "balanced", "east", "p1", "r1", at=1)
        second = svc.arrive("trial-local", "balanced", "west", "p2", "r2", at=2)
        third = svc.arrive("trial-local", "balanced", "east", "p3", "r3", at=3)

        self.assertEqual((first["assignment"], first["sequence"]), (1, "alpha"))
        self.assertEqual((second["assignment"], second["sequence"]), (2, "beta"))
        # Both loads are one; tie order chooses alpha.
        self.assertEqual((third["assignment"], third["sequence"]), (3, "alpha"))

    def test_retry_returns_same_successful_decision(self):
        svc = self.make_plan()
        first = svc.arrive("trial-local", "balanced", "east", "p1", "same", at=1)
        retry = svc.arrive(
            trial="trial-local",
            stratum="balanced",
            site="east",
            participant="p1",
            request="same",
            at=99,
        )
        self.assertEqual(retry["assignment"], first["assignment"])
        self.assertEqual(retry["presentation_ref"], first["presentation_ref"])
        self.assertTrue(retry["idempotent_replay"])

    def test_retry_keeps_original_quota_failure_after_slot_is_released(self):
        svc = AllocationService()
        svc.plan(
            trial="t",
            stratum="g",
            sequences={"X": 1},
            tie=["X"],
            sites=["e"],
        )
        svc.arrive("t", "g", "e", "p1", "r1")
        with self.assertRaisesRegex(Exception, "名额"):
            svc.arrive("t", "g", "e", "p2", "full-request")
        svc.return_slot("t", 1, "never")
        with self.assertRaises(Exception) as ctx:
            svc.arrive("t", "g", "e", "p2", "full-request")
        self.assertEqual(ctx.exception.code, "stratum_quota_exhausted")

        replacement = svc.arrive("t", "g", "e", "p3", "new-request")
        self.assertEqual(replacement["assignment"], 2)

    def test_missing_site_and_quota_errors_have_distinct_codes(self):
        svc = AllocationService()
        svc.plan(trial="t", stratum="g", sequences={"X": 1}, sites=["east"])

        missing = svc.dispatch("arrive", {"trial": "t", "site": "east", "request": "r"})
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["error"]["code"], "missing_information")
        self.assertIn("participant", missing["error"]["details"]["missing"])

        site = svc.dispatch(
            "arrive",
            {"trial": "t", "stratum": "g", "site": "north", "participant": "p", "request": "r2"},
        )
        self.assertEqual(site["error"]["code"], "site_unavailable")

        svc.arrive("t", "g", "east", "p1", "r3")
        full = svc.dispatch(
            "arrive",
            {"trial": "t", "stratum": "g", "site": "east", "participant": "p2", "request": "r4"},
        )
        self.assertEqual(full["error"]["code"], "stratum_quota_exhausted")

    def test_site_schedule_distinguishes_not_open_and_open(self):
        svc = AllocationService()
        svc.plan(
            trial="t",
            stratum="g",
            sequences={"X": 1},
            sites=[{"id": "east", "available_from": 10, "available_to": 20}],
        )
        early = svc.dispatch(
            "arrive",
            {"trial": "t", "stratum": "g", "site": "east", "participant": "p", "request": "r"},
            at=9,
        )
        self.assertEqual(early["error"]["code"], "site_unavailable")
        self.assertEqual(early["error"]["details"]["site_status"], "not_open_yet")
        ok = svc.arrive("t", "g", "east", "p", "r2", at=10)
        self.assertEqual(ok["decision"], "allocated")

    def test_cross_site_checkin_never_creates_second_active_assignment(self):
        svc = self.make_plan()
        east = svc.arrive("trial-local", "balanced", "east", "p", "east-request")
        west = svc.arrive("trial-local", "balanced", "west", "p", "west-request")
        self.assertEqual(west["assignment"], east["assignment"])
        self.assertTrue(west["duplicate"])
        self.assertEqual(len(svc.inspect_trial("trial-local")["strata"]["balanced"]["readiness"]["pending"]), 1)

        svc.return_slot("trial-local", east["assignment"], "never")
        replacement = svc.arrive("trial-local", "balanced", "west", "p", "after-never")
        self.assertNotEqual(replacement["assignment"], east["assignment"])

    def test_public_references_are_opaque_and_site_scoped(self):
        svc = self.make_plan()
        first = svc.arrive("trial-local", "balanced", "east", "p1", "r1")
        second = svc.arrive("trial-local", "balanced", "west", "p2", "r2")
        self.assertNotRegex(first["presentation_ref"], r"^\d+$")
        self.assertNotEqual(first["presentation_ref"], second["presentation_ref"])

        east_refs = svc.site_references("east")
        self.assertEqual([row["presentation_ref"] for row in east_refs["references"]], [first["presentation_ref"]])
        self.assertNotIn("assignment", east_refs["references"][0])
        self.assertNotIn("sequence", east_refs["references"][0])


class TerminalAndRevealTests(unittest.TestCase):
    def service(self):
        svc = AllocationService()
        svc.plan(trial="t", stratum="g", sequences={"X": 2, "Y": 2}, tie=["X", "Y"], sites=["e"])
        return svc

    def test_only_never_releases_quota(self):
        svc = self.service()
        svc.arrive("t", "g", "e", "p", "r1")
        svc.return_slot("t", 1, "unknown")
        self.assertEqual(
            svc.inspect_stratum("t", "g")["readiness"]["sequence_counts"]["X"]["occupying"], 1
        )
        svc.return_slot("t", 1, "never")
        self.assertEqual(
            svc.inspect_stratum("t", "g")["readiness"]["sequence_counts"]["X"]["occupying"], 0
        )

    def test_shown_participant_is_not_scheduled_again(self):
        svc = self.service()
        first = svc.arrive("t", "g", "e", "p", "r1")
        svc.show("t", first["assignment"])
        svc.exit_participant("t", first["assignment"])
        again = svc.arrive("t", "g", "e", "p", "r2")
        self.assertEqual(again["assignment"], first["assignment"])
        self.assertEqual(again["status"], "shown")

    def test_conflicting_late_terminal_freezes_and_keeps_slot_out_of_remaining(self):
        svc = self.service()
        svc.arrive("t", "g", "e", "p", "r1")
        svc.show("t", 1, at=2)
        frozen = svc.return_slot("t", 1, "never", at=3)
        self.assertEqual(frozen["decision"], "conflict_frozen")
        readiness = svc.inspect_stratum("t", "g")["readiness"]
        self.assertFalse(readiness["final"])
        self.assertEqual(readiness["missing_terminal_states"], {"owner_conflict_resolution": 1})
        self.assertEqual(readiness["sequence_counts"]["X"]["occupying"], 1)

    def test_never_then_late_show_does_not_create_fresh_remaining(self):
        svc = self.service()
        svc.arrive("t", "g", "e", "p", "r1")
        svc.return_slot("t", 1, "never")
        before = svc.inspect_stratum("t", "g")["readiness"]["sequence_counts"]["X"]
        self.assertEqual(before["occupying"], 0)
        frozen = svc.show("t", 1)
        self.assertTrue(frozen["frozen"])
        after = svc.inspect_stratum("t", "g")["readiness"]["sequence_counts"]["X"]
        self.assertEqual(after["occupying"], 1)
        # Other pools continue.
        other = svc.arrive("t", "g", "e2" if False else "e", "p2", "r2")
        self.assertEqual(other["sequence"], "Y")

    def test_pause_stops_new_sequence_but_preserves_shown_history(self):
        svc = AllocationService()
        svc.plan(trial="t", stratum="g", sequences={"X": 2, "Y": 2}, tie=["X", "Y"], sites=["e"])
        svc.arrive("t", "g", "e", "p1", "r1")  # X
        svc.show("t", 1)
        svc.pause_sequence("t", "X")
        second = svc.arrive("t", "g", "e", "p2", "r2")
        self.assertEqual(second["sequence"], "Y")
        snapshot = svc.inspect_stratum("t", "g")
        self.assertTrue(snapshot["sequences"]["X"]["paused"])
        self.assertEqual(snapshot["assignments"][0]["status"], "shown")

    def test_separate_groups_can_reveal_independently(self):
        svc = AllocationService()
        for group in ["ready", "pending"]:
            svc.plan(trial="t", stratum=group, sequences={"X": 1}, tie=["X"], sites=["e"])
            svc.arrive("t", group, "e", f"p-{group}", f"r-{group}")
        svc.show("t", 1)
        svc.return_slot("t", 2, "unknown")
        svc.end_stratum("t", "ready")
        svc.end_stratum("t", "pending")

        trial_view = svc.reveal("t")
        self.assertEqual(trial_view["ready_strata"], ["ready"])
        self.assertIn("pending", trial_view["blocked_strata"])
        self.assertEqual(trial_view["strata"]["ready"]["sequences"], {"1": "X"})
        self.assertFalse(trial_view["strata"]["pending"]["final"])

    def test_analyst_authorization_is_enforced(self):
        svc = AllocationService()
        svc.plan(
            trial="t",
            stratum="g",
            sequences={"X": 1},
            sites=["e"],
            analysts=["analysis-authorized"],
        )
        svc.arrive("t", "g", "e", "p", "r")
        svc.show("t", 1)
        svc.end("t", "g")
        with self.assertRaises(Exception) as ctx:
            svc.reveal("t", "g", analyst="someone-else")
        self.assertEqual(ctx.exception.code, "unauthorized_analyst")
        view = svc.reveal("t", "g", analyst="analysis-authorized")
        self.assertTrue(view["final"])


class PersistenceTests(unittest.TestCase):
    def test_restart_from_json_file_keeps_refs_and_state(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state" / "middleware.json"
            svc = AllocationService(path)
            svc.plan(trial="t", stratum="g", sequences={"X": 1, "Y": 1}, sites=["east"])
            created = svc.arrive("t", "g", "east", "p", "r1")
            svc.return_slot("t", 1, "unknown")

            restarted = AllocationService(path)
            replay = restarted.arrive("t", "g", "east", "p", "r1", at=99)
            self.assertEqual(replay["assignment"], created["assignment"])
            self.assertTrue(replay["idempotent_replay"])
            refs = restarted.site_references("east")["references"]
            self.assertEqual(refs[0]["presentation_ref"], created["presentation_ref"])
            self.assertEqual(refs[0]["status"], "unknown")
            self.assertTrue(path.exists())
            mode = stat.S_IMODE(path.stat().st_mode)
            self.assertEqual(mode, 0o600)


class HttpSmokeTests(unittest.TestCase):
    def test_http_allocation_and_site_discovery(self):
        server = create_server("127.0.0.1", 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            def call(method, path, body=None):
                data = json.dumps(body).encode() if body is not None else None
                request = urllib.request.Request(
                    base + path,
                    data=data,
                    method=method,
                    headers={"Content-Type": "application/json"},
                )
                try:
                    with urllib.request.urlopen(request, timeout=5) as response:
                        return response.status, json.loads(response.read().decode())
                except urllib.error.HTTPError as exc:
                    return exc.code, json.loads(exc.read().decode())

            status, discovery = call("GET", "/v1")
            self.assertEqual(status, 200)
            self.assertIn("endpoints", discovery)

            call("POST", "/v1/plans", {
                "trial": "t", "stratum": "g", "sequences": {"X": 1}, "sites": ["east"]
            })
            status, allocated = call("POST", "/v1/arrivals", {
                "trial": "t", "stratum": "g", "site": "east", "participant": "p", "request": "r"
            })
            self.assertEqual(status, 200)
            self.assertNotIn("assignment", allocated["result"])
            ref = allocated["result"]["presentation_ref"]

            status, shown = call("POST", "/v1/presentations", {"trial": "t", "presentation_ref": ref})
            self.assertEqual(status, 200)
            self.assertEqual(shown["result"]["status"], "shown")

            status, refs = call("GET", "/v1/sites/east/references")
            self.assertEqual(status, 200)
            self.assertEqual(refs["count"], 1)
            self.assertNotIn("assignment", refs["references"][0])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
