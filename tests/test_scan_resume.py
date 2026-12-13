from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from time import monotonic, sleep
from unittest.mock import patch
import os
import subprocess
import sys

from jobdesk.drafting import Draft
from jobdesk.application_forms import cached_form
from jobdesk.pipeline import Scanner
from jobdesk.sources import Listing, SourceResult
from jobdesk.store import Store
from jobdesk.web import create_app

FIRST = 'greenhouse:fixture'
SECOND = 'ashby:fixture'
FACT = 'I built Python and SQL reports for a course project.'


def listing(slug):
    return Listing(slug, 'Working Student Data ' + slug, 'Fixture', 'Munich, Germany',
                   'Build data reports with Python and SQL.', 'https://example.com/jobs/' + slug)


def worker(workspace, phase):
    store = Store(workspace)
    events = store.directory / 'worker-events'
    num_drafts = 0

    def record(line):
        with events.open('a') as stream:
            print(line, file=stream)

    def collect(board, settings):
        record(f'collect {phase} {board}')
        assert settings['boards'] == [FIRST, SECOND], settings['boards']
        if phase == 'discovery' and board == SECOND:
            sleep(120)
        ids = ('a', 'b') if board == FIRST else ('c', 'd')
        return SourceResult(board, tuple(map(listing, ids)))

    def draft(job, profile, *, language):
        nonlocal num_drafts
        num_drafts += 1
        record(f'draft {phase} {job["external_id"]}')
        if phase == 'drafting' and num_drafts == 2:
            sleep(120)
        return Draft(f'A researched draft for {job["external_id"]}.', 'ollama', (FACT,))

    with patch('jobdesk.activity.prepare', side_effect=draft):
        result = Scanner(store, collect).scan_if_due() if phase == 'drafting' else Scanner(store, collect).scan('cli')
        assert result is not None and result[1], result


def wait_for(proc, condition):
    deadline = monotonic() + 12
    while monotonic() < deadline:
        result = condition()
        if result:
            return result
        assert proc.poll() is None, f'Worker exited early with {proc.returncode}'
        sleep(0.03)
    raise AssertionError('Worker failed to reach the checkpoint in time')


def verify(workspace):
    store = Store(workspace)
    store.save_preference('search', store.settings() | {'boards': [FIRST, SECOND], 'auto_draft': True})
    store.save_preference('profile', {'name': 'Fixture Applicant', 'facts': [FACT]})
    original = store.settings()
    old = store.start_scan('seed')
    store.apply_result(old, SourceResult(FIRST, (listing('stale'),)), original)
    store.finish_scan(old, 'complete')
    stale = next(job for job in store.all_jobs() if job['external_id'] == 'stale')
    store.update_status(stale['id'], 'interview', note='Historical interview')
    app = create_app(store)
    client = app.test_client()
    trace = store.directory / 'worker-events'

    def trace_lines():
        return trace.read_text().splitlines() if trace.is_file() else []

    def launch(phase):
        root = str(Path(__file__).resolve().parent.parent)
        env = os.environ | {'PYTHONPATH': root, 'ADZUNA_APP_ID': '', 'ADZUNA_APP_KEY': ''}
        return subprocess.Popen([sys.executable, __file__, workspace, phase], env=env)

    process = launch('discovery')
    try:
        wait_for(process, lambda: f'collect discovery {SECOND}' in trace_lines())
        first_run = wait_for(process, lambda: next((run for run in store.scan_runs() if run['id'] != old
                              and [row['source'] for row in run['sources']] == [FIRST]), None))
    finally:
        process.kill()
        process.wait(timeout=8)
    scan_id = first_run['id']
    state = client.get('/scans/latest').get_json()
    assert (state['id'], state['status'], state['completed_sources']) == (scan_id, 'interrupted', 1), state
    activity = client.get('/activity/latest').get_json()
    assert activity['scan']['status'] == 'interrupted' and activity['scan']['completed_sources'] == 1
    assert store.get_job(stale['id'])['misses'] == 1
    for route in ('/', '/activity', '/scans'):
        assert b'Resume scan' in client.get(route).data, route

    store.save_preference('search', original | {'boards': [], 'auto_draft': False})
    process = launch('drafting')
    try:
        wait_for(process, lambda: len([line for line in trace_lines() if line.startswith('draft drafting')]) == 2)
        state = client.get('/activity/latest').get_json()
        assert state['scan']['id'] == scan_id and state['scan']['completed_sources'] == 2, state['scan']
        assert state['waiting_review'] == 1 and state['active_drafts'], state
        first_draft = next(job for job in store.all_jobs() if job['has_draft'])
        preserved = store.drafts(first_draft['id'])
    finally:
        process.kill()
        process.wait(timeout=8)
    state = client.get('/activity/latest').get_json()
    assert state['waiting_review'] == 1 and not state['active_drafts'], state
    assert state['scan']['planned_drafts'] == 3 and state['scan']['completed_drafts'] == 1

    process = launch('finish')
    try:
        assert process.wait(timeout=20) == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=8)
    run = store.scan_runs(limit=1)[0]
    assert run['id'] == scan_id and run['started_at'] == first_run['started_at'] and run['status'] == 'complete', run
    assert len(run['sources']) == 2 and 'Prepared 3' in run['detail'] and 'assisted with 3' in run['detail'], run['detail']
    assert store.drafts(first_draft['id']) == preserved
    complete = store.all_jobs()
    assert sum(job['has_draft'] for job in complete) == 3
    assert store.get_job(stale['id'])['misses'] == 1
    assert store.get_job(stale['id'])['status'] == 'interview'
    assert store.events(stale['id'])[0]['note'] == 'Historical interview'
    events = trace_lines()
    fetches = Counter(line.split()[-1] for line in events if line.startswith('collect '))
    assert fetches == {FIRST: 1, SECOND: 2}, fetches
    draft_calls = [line.split()[-1] for line in events if line.startswith('draft ')]
    assert len(draft_calls) == 4 and len(set(draft_calls)) == 3
    assert draft_calls[0] not in draft_calls[1:] and draft_calls[1] == draft_calls[2], draft_calls


class ScanResumeTest(unittest.TestCase):
    def test_process_interruption_preserves_discovery_and_draft_progress(self):
        with TemporaryDirectory(prefix='jobdesk-isolated-resume-') as workspace:
            with patch.dict(os.environ, {'ADZUNA_APP_ID': '', 'ADZUNA_APP_KEY': ''}):
                verify(workspace)

    def test_unexpected_source_error_retains_other_checks_for_retry(self):
        with TemporaryDirectory() as workspace, patch.dict(os.environ, {'ADZUNA_APP_ID': '', 'ADZUNA_APP_KEY': ''}):
            store = Store(workspace)
            store.save_preference('search', store.settings() | {'boards': [FIRST, SECOND]})

            def collect(source, settings):
                if source == FIRST:
                    raise RuntimeError('Unexpected source failure')
                return SourceResult(source, (listing('a'),))

            with self.assertLogs('jobdesk.pipeline', level='ERROR'):
                scan_id, started = Scanner(store, collect).scan('cli')
            self.assertTrue(started)
            self.assertEqual(store.scan_checkpoint(scan_id)['checked_sources'], {SECOND: 'complete'})
            self.assertEqual(create_app(store).test_client().get('/scans/latest').json['status'], 'interrupted')

            def retry(source, settings):
                self.assertEqual(source, FIRST)
                return SourceResult(source, (listing('b'),))

            self.assertEqual(Scanner(store, retry).scan('cli'), (scan_id, True))
            self.assertEqual(store.scan_runs(limit=1)[0]['status'], 'complete')

    def test_resume_preserves_manual_edit_after_draft_plan_was_saved(self):
        with TemporaryDirectory() as workspace:
            store = Store(workspace)
            settings = store.settings() | {'boards': [FIRST], 'auto_draft': True}
            store.save_preference('search', settings)
            store.save_preference('profile', {'name': 'Fixture Applicant', 'facts': [FACT]})
            run = store.start_scan('test', settings=settings, sources=[FIRST])
            result = SourceResult(FIRST, tuple(map(listing, ('a', 'b'))))
            store.apply_result(run, result, settings)
            jobs = sorted(store.all_jobs(), key=lambda job: job['id'])
            store.save_scan_plan(run, [job['id'] for job in jobs])
            store.save_draft(jobs[0]['id'], 'An edited letter.', 'edited')
            store.update_status(jobs[1]['id'], 'applied', note='Submitted manually.')
            with patch('jobdesk.activity.prepare') as prepare:
                self.assertEqual(Scanner(store, lambda *_: self.fail('Repeated a source')).scan('manual'), (run, True))
                prepare.assert_not_called()
            self.assertEqual([entry['outcome'] for entry in store.scan_checkpoint(run)['drafts']],
                             ['unchanged', 'unchanged'])
            self.assertEqual([row['body'] for row in store.drafts(jobs[0]['id'])], ['An edited letter.'])
            self.assertEqual(store.events(jobs[1]['id'])[0]['note'], 'Submitted manually.')

    def test_cli_reports_interrupted_then_finishes_the_same_run(self):
        with TemporaryDirectory() as workspace:
            store = Store(workspace)
            settings = store.settings() | {'boards': [FIRST], 'auto_draft': True}
            scan_id = store.start_scan('test', settings=settings, sources=[FIRST])
            store.apply_result(scan_id, SourceResult(FIRST, (listing('a'),)), settings)
            store.save_scan_plan(scan_id, [store.all_jobs()[0]['id']])
            store.save_preference('profile', {'name': 'Fixture Applicant', 'facts': [FACT]})
            with store.connection(write=True) as db:
                db.execute("""
                    CREATE TRIGGER block_draft BEFORE UPDATE ON scan_drafts
                    BEGIN SELECT RAISE(ABORT, 'fixture blocked draft'); END
                """)
            cmd = [sys.executable, '-m', 'jobdesk', 'scan']
            env = os.environ | {'JOBDESK_DATA_DIR': workspace, 'OLLAMA_MODEL': ''}
            result = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn(f'Scan {scan_id}: interrupted', result.stdout)
            with store.connection(write=True) as db:
                db.execute('DROP TRIGGER block_draft')
            result = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f'Scan {scan_id}: complete', result.stdout)

    def test_resume_checks_forms_for_drafts_already_saved_by_the_scan(self):
        with TemporaryDirectory() as workspace:
            store = Store(workspace)
            source = 'personio:fixture'
            settings = store.settings() | {'boards': [source], 'auto_draft': True}
            store.save_preference('search', settings)
            store.save_preference('profile', {'name': 'Fixture Applicant', 'facts': [FACT]})
            scan_id = store.start_scan('test', settings=settings, sources=[source])
            item = Listing('123', 'Working Student Data', 'Fixture', 'Munich, Germany',
                           'Build data reports with Python and SQL.', 'https://fixture.jobs.personio.de/job/123')
            store.apply_result(scan_id, SourceResult(source, (item,)), settings)
            job = store.all_jobs()[0]
            store.save_scan_plan(scan_id, [job['id']])
            html = '<h1>Working Student Data</h1><form id="apply"><label>CV <input type="file" required></label></form>'

            with patch('jobdesk.activity.prepare', return_value=Draft('Saved draft.', 'ollama', (FACT,))) as prepare:
                with patch('jobdesk.application_forms._request_posting', side_effect=RuntimeError('Interrupted request')):
                    with self.assertLogs('jobdesk.pipeline', level='ERROR'):
                        Scanner(store, lambda *_: self.fail('Repeated a source')).scan('manual')
                with patch('jobdesk.application_forms._request_posting', return_value=(200, html)) as fetch:
                    self.assertEqual(Scanner(store, lambda *_: self.fail('Repeated a source')).scan('manual'),
                                     (scan_id, True))
                    fetch.assert_called_once()
                prepare.assert_called_once()
            with store.connection() as db:
                self.assertEqual(cached_form(db, job)['fields'], [
                    {'label': 'CV', 'status': 'required', 'kind': 'cv'},
                ])
            self.assertEqual(len(store.drafts(job['id'])), 1)
            self.assertEqual(store.scan_runs(limit=1)[0]['status'], 'complete')

    def test_older_interrupted_scan_retains_history_when_replaced(self):
        with TemporaryDirectory() as workspace, patch.dict(os.environ, {'ADZUNA_APP_ID': '', 'ADZUNA_APP_KEY': ''}):
            store = Store(workspace)
            settings = store.settings() | {'boards': [FIRST]}
            store.save_preference('search', settings)
            old_id = store.start_scan('legacy', source_count=1)
            store.apply_result(old_id, SourceResult(FIRST, (listing('a'),)), settings)
            with store.connection(write=True) as db:
                for table in ('scan_drafts', 'scan_matches', 'scan_checkpoints'):
                    db.execute(f'DROP TABLE {table}')
            reopened = Store(workspace)
            scanner = Scanner(reopened, lambda source, _: SourceResult(source, (listing('a'),)))
            client = create_app(reopened, scanner).test_client()
            self.assertIn(b'Scan now', client.get('/activity').data)
            new_id, _ = scanner.scan('manual')
            self.assertNotEqual(old_id, new_id)
            current, previous = reopened.scan_runs()
            self.assertEqual((current['status'], previous['status']), ('complete', 'interrupted'))
            self.assertEqual(previous['sources'][0]['returned'], 1)


if __name__ == '__main__':
    if len(sys.argv) == 3:
        worker(*sys.argv[1:])
    else:
        unittest.main()
