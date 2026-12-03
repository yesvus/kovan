"""Hermetic tests for tools/kovan/eta.py."""

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from tools.kovan import eta


class KovanEtaTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def write_plan(self, items, name="plan.json"):
        path = self.tmpdir / name
        path.write_text(json.dumps({"items": items}), encoding="utf-8")
        return path

    def run_cli(self, plan_path, *, start, now, slots=None):
        argv = [str(plan_path), "--start", start, "--now", now]
        if slots is not None:
            argv.extend(["--slots", str(slots)])
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            rc = eta.main(argv)
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_single_item(self):
        # code + low: p50 = 8 + 9 + 3 + 5 = 25m, p90 = 15 + 14 + 8 + 8 = 45m
        plan = self.write_plan([
            {"id": "o101", "class": "code", "risk": "low", "depends_on": []},
        ])
        rc, out, err = self.run_cli(
            plan,
            start="2026-12-01T10:00:00Z",
            now="2026-12-01T09:55:00Z",
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(err, "")
        self.assertIn("o101", out)
        self.assertIn("2026-12-01T10:00:00Z", out)
        self.assertIn("2026-12-01T10:25:00Z", out)
        self.assertIn("2026-12-01T10:45:00Z", out)
        self.assertIn("Overall p50 finish: 2026-12-01T10:25:00Z", out)
        self.assertIn("Overall p90 finish: 2026-12-01T10:45:00Z", out)
        self.assertIn("Critical path: o101", out)

    def test_two_independent_items_serialized_with_one_slot(self):
        # mechanical + low: exec 5/8, total 22/38
        # With --slots 1:
        #   o1 starts 10:00 -> slot free 10:05 (p50) / 10:08 (p90), finish 10:22 / 10:38
        #   o2 starts 10:05 (p50) / 10:08 (p90), finish 10:27 / 10:46
        plan = self.write_plan([
            {"id": "o1", "class": "mechanical", "risk": "low", "depends_on": []},
            {"id": "o2", "class": "mechanical", "risk": "low", "depends_on": []},
        ])
        rc, out, err = self.run_cli(
            plan,
            start="2026-12-01T10:00:00Z",
            now="2026-12-01T10:00:00Z",
            slots=1,
        )
        self.assertEqual(rc, 0, err)
        lines = [line for line in out.splitlines() if line.startswith(("o1", "o2"))]
        self.assertEqual(len(lines), 2)
        self.assertEqual(
            lines[0].split(),
            ["o1", "2026-12-01T10:00:00Z", "2026-12-01T10:22:00Z", "2026-12-01T10:38:00Z"],
        )
        self.assertEqual(
            lines[1].split(),
            ["o2", "2026-12-01T10:05:00Z", "2026-12-01T10:27:00Z", "2026-12-01T10:46:00Z"],
        )
        self.assertIn("Overall p50 finish: 2026-12-01T10:27:00Z", out)
        self.assertIn("Overall p90 finish: 2026-12-01T10:46:00Z", out)

    def test_dependency_chain_and_critical_path(self):
        # Chain: o1 (docs/low: 23/40) -> o2 (code/medium: 28/49) -> o3 (mechanical/low: 22/38)
        # Parallel short item: o4 (mechanical/low: 22/38)
        # Chain p50 finishes: o1 10:23, o2 10:51, o3 11:13
        # Chain p90 finishes: o1 10:40, o2 11:29, o3 12:07
        plan = self.write_plan([
            {"id": "o1", "class": "docs", "risk": "low", "depends_on": []},
            {"id": "o4", "class": "mechanical", "risk": "low", "depends_on": []},
            {"id": "o2", "class": "code", "risk": "medium", "depends_on": ["o1"]},
            {"id": "o3", "class": "mechanical", "risk": "low", "depends_on": ["o2"]},
        ])
        rc, out, err = self.run_cli(
            plan,
            start="2026-12-01T10:00:00Z",
            now="2026-12-01T10:00:00Z",
        )
        self.assertEqual(rc, 0, err)
        rows = {
            line.split()[0]: line.split()
            for line in out.splitlines()
            if line.startswith(("o1", "o2", "o3", "o4"))
        }
        self.assertEqual(rows["o1"][2:], ["2026-12-01T10:23:00Z", "2026-12-01T10:40:00Z"])
        self.assertEqual(rows["o2"][1], "2026-12-01T10:23:00Z")
        self.assertEqual(rows["o2"][2:], ["2026-12-01T10:51:00Z", "2026-12-01T11:29:00Z"])
        self.assertEqual(rows["o3"][1], "2026-12-01T10:51:00Z")
        self.assertEqual(rows["o3"][2:], ["2026-12-01T11:13:00Z", "2026-12-01T12:07:00Z"])
        self.assertIn("Overall p50 finish: 2026-12-01T11:13:00Z", out)
        self.assertIn("Overall p90 finish: 2026-12-01T12:07:00Z", out)
        self.assertIn("Critical path: o1, o2, o3", out)

    def test_high_risk_day_shift_boundary(self):
        # docs + high: p50 = 6+9+3+12 = 30m, p90 = 10+14+8+20 = 52m
        # Start 13:20 UTC: p50 finishes at 13:50 UTC (inside 05:00-14:00),
        # while p90 raw finish is 14:12 UTC -> pushed to next day 05:00 UTC.
        plan = self.write_plan([
            {"id": "o_hi_p90", "class": "docs", "risk": "high", "depends_on": []},
        ])
        rc, out, err = self.run_cli(
            plan,
            start="2026-12-01T13:20:00Z",
            now="2026-12-01T13:20:00Z",
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("Overall p50 finish: 2026-12-01T13:50:00Z", out)
        self.assertIn("Overall p90 finish: 2026-12-02T05:00:00Z", out)

        # mechanical + high: exec 5/8, total 29/50
        # Start 13:45 UTC (executor finishes at 13:50 UTC): raw p50 is 14:14 UTC
        # and raw p90 is 14:35 UTC, so both merges move to 05:00 UTC next day.
        plan_after_shift = self.write_plan(
            [{"id": "o_hi_both", "class": "mechanical", "risk": "high", "depends_on": []}],
            name="plan_after.json",
        )
        rc, out, err = self.run_cli(
            plan_after_shift,
            start="2026-12-01T13:45:00Z",
            now="2026-12-01T13:45:00Z",
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("Overall p50 finish: 2026-12-02T05:00:00Z", out)
        self.assertIn("Overall p90 finish: 2026-12-02T05:00:00Z", out)

    def test_critical_before_shift_and_low_after_shift(self):
        # critical before 05:00 UTC moves to 05:00 UTC the same day.
        # low after 14:00 UTC is not pushed.
        plan_early = self.write_plan(
            [{"id": "o_crit", "class": "mechanical", "risk": "critical", "depends_on": []}],
            name="early.json",
        )
        rc, out, err = self.run_cli(
            plan_early,
            start="2026-12-01T03:00:00Z",
            now="2026-12-01T03:00:00Z",
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("Overall p50 finish: 2026-12-01T05:00:00Z", out)
        self.assertIn("Overall p90 finish: 2026-12-01T05:00:00Z", out)

        plan_low = self.write_plan(
            [{"id": "o_low", "class": "mechanical", "risk": "low", "depends_on": []}],
            name="low.json",
        )
        rc, out, err = self.run_cli(
            plan_low,
            start="2026-12-01T13:50:00Z",
            now="2026-12-01T13:50:00Z",
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("Overall p50 finish: 2026-12-01T14:12:00Z", out)
        self.assertIn("Overall p90 finish: 2026-12-01T14:28:00Z", out)

    def test_dependency_cycle_exits_two(self):
        plan = self.write_plan([
            {"id": "o1", "class": "code", "risk": "low", "depends_on": ["o2"]},
            {"id": "o2", "class": "code", "risk": "low", "depends_on": ["o1"]},
        ])
        rc, out, err = self.run_cli(
            plan,
            start="2026-12-01T10:00:00Z",
            now="2026-12-01T10:00:00Z",
        )
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("cycle", err.lower())

    def test_unknown_dependency_exits_two(self):
        plan = self.write_plan([
            {"id": "o1", "class": "code", "risk": "low", "depends_on": ["o999"]},
        ])
        rc, out, err = self.run_cli(
            plan,
            start="2026-12-01T10:00:00Z",
            now="2026-12-01T10:00:00Z",
        )
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("unknown", err.lower())
        self.assertIn("o999", err)

    def test_non_string_class_exits_two(self):
        plan = self.write_plan([
            {"id": "o1", "class": [], "risk": "low", "depends_on": []},
        ])
        rc, out, err = self.run_cli(
            plan,
            start="2026-12-01T10:00:00Z",
            now="2026-12-01T10:00:00Z",
        )
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("o1", err)
        self.assertIn("class", err)
        self.assertNotIn("Traceback", err)

    def test_p90_reuses_p50_dispatch_order(self):
        # Two slots. Ordering p90 by its own durations would move D (mechanical,
        # but high risk, so its finish snaps to the day shift) ahead of the C
        # chain, letting D and the plan finish earlier than p50. Both quantiles
        # must schedule the same sequence, so p90 never undercuts p50.
        items = [
            {"id": "A", "class": "docs", "risk": "medium", "depends_on": []},
            {"id": "B", "class": "code", "risk": "low", "depends_on": []},
        ]
        items.extend(
            {"id": f"C{index}", "class": "judgment", "risk": "low", "depends_on": ["B"]}
            for index in range(1, 9)
        )
        items.append({"id": "D", "class": "mechanical", "risk": "high", "depends_on": ["A"]})
        plan = self.write_plan(items)
        rc, out, err = self.run_cli(
            plan,
            start="2026-12-01T10:00:00Z",
            now="2026-12-01T10:00:00Z",
            slots=2,
        )
        self.assertEqual(rc, 0, err)
        rows = {
            fields[0]: fields
            for fields in (line.split() for line in out.splitlines())
            if len(fields) == 4 and fields[1].endswith("Z")
        }
        self.assertEqual(len(rows), len(items))
        for item_id, row in rows.items():
            self.assertGreaterEqual(
                row[3],
                row[2],
                f"{item_id} p90 finish {row[3]} is earlier than p50 finish {row[2]}",
            )

        overall = {
            line.split(":")[0].split()[-2]: line.split(": ")[1]
            for line in out.splitlines()
            if line.startswith("Overall p")
        }
        self.assertGreaterEqual(overall["p90"], overall["p50"])


if __name__ == "__main__":
    unittest.main()
