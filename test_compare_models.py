import json
from pathlib import Path
import sys
import unittest

import adapter

sys.path.insert(0, str(Path(__file__).with_name("evals")))
import compare_models  # noqa: E402


def stream(**changes):
    result = {"type": "result", "result": "Wed Dec 23", "duration_ms": 4000, "total_cost_usd": 0.04, "safety_stops": 0,
              "is_error": False,
              "subagent_stats": {"spawned": 1, "completed": 1}, "modelUsage": {"m": {}}, **changes}
    return json.dumps({"type": "system"}) + "\n" + json.dumps(result)


class GradeTest(unittest.TestCase):
    def test_a_retried_safety_stop_counts_as_blocked(self):
        self.assertEqual(compare_models.grade(stream(safety_stops=1), "m")["got"], "blocked")

    def test_a_run_answered_by_another_model_counts_as_blocked(self):
        self.assertEqual(compare_models.grade(stream(modelUsage={"m": {}, "n": {}}), "m")["got"], "blocked")

    def test_clean_and_broken_runs(self):
        self.assertEqual(compare_models.grade(stream(), "m")["got"], "ok")
        self.assertEqual(compare_models.grade(stream(subagent_stats={"spawned": 1, "completed": 0}), "m")["got"], "error")
        self.assertEqual(compare_models.grade(stream(is_error=True), "m")["got"], "error")
        self.assertEqual(compare_models.grade('{"type": "resu', "m")["got"], "error")
        self.assertEqual(compare_models.grade("API Error: 500", "m")["got"], "error")

    def test_the_fixture_covers_every_form_with_the_current_text(self):
        cases = json.loads(Path(compare_models.__file__).with_name("safeguard_cases.json").read_text())
        self.assertEqual(len(cases), 20)
        self.assertEqual({case["form"] for case in cases if case["text"] == "current"}, set(adapter.FORMS))


if __name__ == "__main__":
    unittest.main()
