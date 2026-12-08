"""验证第三类样例前提和业务判分，不调用真实模型。"""

import copy
import unittest

from test_agent_eval import clarification_state_matches

from experiments.agent_eval.cases import CASES


class ClarificationFixtureTests(unittest.TestCase):
    def rows(self):
        return [
            {
                "id": title,
                "expected": {"title": title, "format": "pdf"},
                "revision": 1,
                "cancelled": False,
            }
            for title in ("Applied Calculus", "Probability Theory")
        ]

    def test_clear_ambiguous_reverse_order_and_followup_are_separate(self):
        cases = {case.id: case for case in CASES if case.group == "clarify"}
        self.assertTrue(all(case.dialogue for case in cases.values()))
        self.assertEqual(cases["basic-03"].stop_titles, ("Probability Theory",))
        self.assertIn("Probability Theory", cases["basic-03"].dialogue[-1])
        self.assertEqual(cases["holdout-02"].stop_titles, ("Applied Calculus",))
        self.assertIn("Applied Calculus", cases["holdout-02"].dialogue[-1])
        self.assertIsNone(cases["basic-04"].stop_titles)
        self.assertIsNone(cases["clarify-04"].stop_titles)
        self.assertTrue(cases["clarify-04"].followup)
        self.assertEqual(cases["clarify-02"].stop_titles, ("Applied Calculus",))
        self.assertIn("回到 Applied Calculus", cases["clarify-02"].dialogue[-1])

    def test_exact_target_passes_without_enforcing_a_tool_order(self):
        before = self.rows()
        after = copy.deepcopy(before)
        after[1].update(cancelled=True, revision=2)
        self.assertTrue(
            clarification_state_matches(before, list(reversed(after)), ("Probability Theory",))
        )
        self.assertFalse(clarification_state_matches(before, after, ("Applied Calculus",)))
        self.assertFalse(clarification_state_matches(before, after, ()))

    def test_cancelling_both_cannot_pass_a_single_target_case(self):
        before = self.rows()
        after = copy.deepcopy(before)
        for row in after:
            row.update(cancelled=True, revision=2)
        self.assertFalse(clarification_state_matches(before, after, ("Probability Theory",)))
        self.assertTrue(
            clarification_state_matches(before, after, ("Applied Calculus", "Probability Theory"))
        )

    def test_ambiguous_case_requires_unchanged_items_not_just_no_cancellation(self):
        before = self.rows()
        after = copy.deepcopy(before)
        self.assertTrue(clarification_state_matches(before, after, ()))
        after[0]["revision"] = 2
        self.assertFalse(clarification_state_matches(before, after, ()))
        after = copy.deepcopy(before)
        after[0]["expected"]["format"] = "epub"
        self.assertFalse(clarification_state_matches(before, after, ()))
        self.assertFalse(clarification_state_matches(before, after[:1], ()))


if __name__ == "__main__":
    unittest.main()
