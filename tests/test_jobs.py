import json
import unittest

from backend.jobs import job_for_reel


class JobDetailsTests(unittest.TestCase):
    def test_existing_caption(self):
        self.assertEqual(job_for_reel({"caption": "Hiring: Software Engineer at Acme. Remote"}),
                         {"company": "Acme", "role": "Software Engineer", "work_mode": "Remote"})

    def test_labeled_opening_without_hiring_keyword(self):
        row = {"on_screen_text": "Company: Acme | Role: Analyst\nLocation: Pune\nDeadline: 12 June"}
        self.assertEqual(job_for_reel(row), {"company": "Acme", "role": "Analyst",
                                             "location": "Pune", "deadline": "12 June"})

    def test_explicit_classification_overrides_keyword(self):
        self.assertIsNone(job_for_reel({"caption": "Hiring trends explained", "job_data": "null"}))
        self.assertEqual(job_for_reel({"job_data": json.dumps({"work_mode": "onsite"})}),
                         {"work_mode": "On-site"})

    def test_unrelated_promotion(self):
        self.assertIsNone(job_for_reel({"caption": "Apply now for a travel credit card."}))
