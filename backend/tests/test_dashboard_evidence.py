"""Current report statistics must use the sources the physician confirmed."""
from copy import deepcopy
from datetime import date
from types import SimpleNamespace
import unittest

from app.modules.patients.dashboard import (
    current_chain, detection_view, report_ready, report_sources_current, summarize,
)
from app.modules.analysis.workflow import stage_states


class DashboardEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.jobs = []
        for number, phase in enumerate(['segmentation', 'alignment', 'prediction'], 1):
            self.jobs.append(SimpleNamespace(id=number, examination_id=1, status='succeeded',
                input_snapshot={'phase': phase, 'workflow_revision': 0, 'parent_job_id': number - 1 or None},
                result={'review_status': 'confirmed'}))
        self.exam = SimpleNamespace(id=1, patient_id=1, exam_date=date(2026, 11, 17), workflow={
            'hotspots': {'source_job_id': 2, 'status': 'succeeded', 'confirmed_at': '2026-11-17',
                         'review_revision': 'review-one'},
            'detection': {'outcome': 'positive', 'prediction_job_id': 3, 'report_id': 4,
                          'report_revision': 1, 'workflow_revision': 0}})
        self.report = SimpleNamespace(id=4, job_id=None, examination_id=1, status='confirmed',
            revision=1, risk_level='high', document={'analysis_evidence': {
                'alignment_job_id': 2, 'hotspot_revision': 'review-one', 'prediction_job_id': 3}})

    def stats(self):
        return summarize([self.exam], self.jobs, [self.report], 1)

    def test_changed_hotspot_review_removes_report_and_detection_from_statistics(self):
        self.assertEqual(self.stats()['counts']['confirmed_reports'], 1)
        self.assertEqual(self.stats()['counts']['detection_positive'], 1)
        self.exam.workflow['hotspots']['review_revision'] = 'review-two'
        result = self.stats()
        self.assertEqual(result['counts']['completed'], 1)  # Model completion is unchanged.
        self.assertEqual(result['counts']['confirmed_reports'], 0)
        self.assertEqual(result['counts']['detection_positive'], 0)
        self.assertEqual(result['counts']['detection_unknown'], 1)
        self.assertEqual(result['risk_denominator'], 0)

    def test_alignment_revision_and_prediction_rerun_each_invalidate_report(self):
        for phase, original in [('alignment', self.jobs[1]), ('prediction', self.jobs[2])]:
            with self.subTest(phase=phase):
                replacement = deepcopy(original)
                replacement.id = 10
                chain = current_chain(self.exam, [replacement, *reversed(self.jobs)])
                self.assertFalse(report_ready(self.report, chain, workflow=self.exam.workflow))

    def test_successful_prediction_completes_analysis_without_confirmation(self):
        prediction = self.jobs[2]
        self.report.job_id = prediction.id
        for review_status in ('pending', 'not_required'):
            with self.subTest(review_status=review_status):
                prediction.result['review_status'] = review_status
                chain = current_chain(self.exam, list(reversed(self.jobs)))
                self.assertEqual(stage_states(chain, self.jobs)['prediction']['status'], 'succeeded')
                self.assertTrue(report_ready(self.report, chain, workflow=self.exam.workflow))
                counts = self.stats()['counts']
                self.assertEqual(counts['completed'], 1)
                self.assertEqual(counts['confirmed_reports'], 1)
                self.assertEqual(counts['detection_positive'], 1)

        prediction.status = 'failed'
        chain = current_chain(self.exam, list(reversed(self.jobs)))
        self.assertEqual(stage_states(chain, self.jobs)['prediction']['status'], 'failed')
        self.assertFalse(report_ready(self.report, chain, workflow=self.exam.workflow))
        self.assertEqual(self.stats()['counts']['completed'], 0)

    def test_stale_evidence_hides_old_detection_and_disables_registration(self):
        self.exam.workflow['hotspots']['status'] = 'running'
        chain = current_chain(self.exam, list(reversed(self.jobs)))
        current = report_sources_current(self.report, chain, self.exam.workflow)
        self.assertFalse(current)
        self.assertFalse(report_ready(self.report, chain, workflow=self.exam.workflow))
        view = detection_view(self.exam, self.jobs[2], self.report, False, current)
        self.assertEqual(view['outcome'], 'unknown')
        self.assertTrue(view['stale'])
        self.assertFalse(view['editable'])

    def test_manual_report_without_analysis_dependencies_keeps_existing_semantics(self):
        self.report.document = {}
        self.jobs = []
        result = self.stats()
        self.assertEqual(result['counts']['confirmed_reports'], 1)
        self.assertEqual(result['risk_denominator'], 1)


if __name__ == '__main__':
    unittest.main()
