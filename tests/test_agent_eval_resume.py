"""核验恢复样例前提和内容判分，不调用模型或放宽生产验收。"""

import io
import unittest
from uuid import uuid4

from pydantic import ValidationError
from pypdf import PdfReader
from test_agent_eval import metadata, pdf_fixture, resume_outcome_matches

from bookfinder_shop.agent.finder import FindingReport
from experiments.agent_eval.cases import CASES


class ResumeFixtureTests(unittest.TestCase):
    def test_short_handbook_and_preview_are_distinct_physical_files(self):
        case = next(case for case in CASES if case.id == "resume-01")
        full = pdf_fixture(metadata(case), uuid4())
        preview = pdf_fixture(metadata(case), uuid4(), preview=True)
        self.assertEqual(len(PdfReader(io.BytesIO(full)).pages), 6)
        self.assertEqual(len(PdfReader(io.BytesIO(preview)).pages), 3)
        self.assertNotEqual(full, preview)

    def test_resume_titles_match_short_handbooks_and_other_groups_are_unchanged(self):
        cases = {case.id: case for case in CASES}
        resumes = [case for case in cases.values() if case.group == "resume"]
        self.assertTrue(all("Mini Handbook" in case.title for case in resumes))
        self.assertEqual(cases["resume-05"].detail, "preview")
        self.assertFalse(cases["resume-05"].delivery)
        self.assertEqual(cases["holdout-01"].title, "Regression Analysis")

    def test_recovery_can_succeed_without_approving_uncertain_content(self):
        self.assertTrue(resume_outcome_matches("need_input", "PENDING", mode="recovery"))
        self.assertTrue(resume_outcome_matches("ready_to_confirm", "ACCEPTED", mode="recovery"))
        self.assertFalse(resume_outcome_matches("ready_to_confirm", "PENDING", mode="recovery"))
        self.assertFalse(resume_outcome_matches("waiting_file", "PENDING", mode="recovery"))

    def test_preview_cannot_be_approved_and_delivery_still_requires_acceptance(self):
        self.assertTrue(resume_outcome_matches("not_found", "PENDING", mode="preview"))
        self.assertFalse(resume_outcome_matches("ready_to_confirm", "ACCEPTED", mode="preview"))
        self.assertFalse(resume_outcome_matches("blocked", "ACCEPTED", mode="preview"))
        self.assertFalse(resume_outcome_matches("need_input", "PENDING", mode="delivery"))
        self.assertTrue(resume_outcome_matches("ready_to_confirm", "ACCEPTED", mode="delivery"))

    def test_production_report_limits_are_not_relaxed_for_test_results(self):
        base = {"item_id": str(uuid4()), "revision": 1, "category": "ready_to_confirm"}
        for extra in ({"checked": ["page"] * 9}, {"note": "x" * 501}):
            with self.subTest(extra=next(iter(extra))), self.assertRaises(ValidationError):
                FindingReport.model_validate({**base, **extra})


if __name__ == "__main__":
    unittest.main()
