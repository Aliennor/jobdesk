from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from jobdesk.geography import europe_location
from jobdesk.matching import DEFAULT_LOCATIONS, german_language_review, match
from jobdesk.pipeline import Scanner
from jobdesk.sources import Listing, SourceResult
from jobdesk.store import Store
from jobdesk.web import create_app

BOARD = 'greenhouse:example'


def listing(key, title, location, description='Build Python applications.'):
    return Listing(key, title, 'Example', location, description, f'https://example.org/jobs/{key}')


class EuropeDiscoveryTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(directory.name)
        self.settings = self.store.settings() | {'locations': DEFAULT_LOCATIONS, 'internship_region': 'europe', 'boards': [BOARD]}
        self.store.save_preference('search', self.settings)

    def test_internships_accept_explicit_europe_and_working_students_stay_local(self):
        for location in ('Paris, FR', 'London, United Kingdom', 'Zürich, Switzerland', 'Remote — Europe', 'Valletta',
                         'São Paulo, Brazil; Madrid, Spain', 'Garching', 'Paris / Dublin', 'Boston, Massachusetts, Paris, France',
                         'Saint-Ouen, fr', 'Remote (UK only)', 'Remote (Canada, Europe)'):
            with self.subTest(location=location):
                self.assertEqual(match(vars(listing('1', 'Software Engineering Intern', location)), self.settings)['role'], 'internship')
        for location in ('London, Ontario, Canada', 'Paris, Texas, USA', 'Munich, North Dakota', 'Remote', 'Worldwide', 'EMEA', 'Tokyo, Japan',
                         'Long Island', 'Berlin, New Jersey', 'Saint Petersburg, Florida', 'London, Kentucky', 'Barcelona, Venezuela',
                         'Remote outside Europe', 'Remote (Europe time zones)', 'Remote (EMEA, excluding Europe)'):
            with self.subTest(location=location):
                self.assertIsNone(match(vars(listing('2', 'Software Engineering Intern', location)), self.settings))
        self.assertIsNotNone(match(vars(listing('3', 'Werkstudent Programmentwicklung', 'Garching bei München')), self.settings))
        self.assertIsNone(match(vars(listing('4', 'Working Student Software', 'Berlin, Germany')), self.settings))
        self.assertIsNone(match(vars(listing('5', 'Working Student Software', 'Munich, North Dakota, US')), self.settings))
        self.assertIsNone(match(vars(listing('5', 'Working Student Software', 'Munich, North Dakota, US')), self.settings | {'locations': ['munich']}))
        self.assertIsNotNone(match(vars(listing('6', 'Software Intern', 'Munich, Germany')), self.settings | {'internship_region': 'local'}))
        self.assertIsNone(match(vars(listing('7', 'Software Intern', 'Paris, France')), self.settings | {'internship_region': 'local'}))
        self.assertIsNone(match(vars(listing('8', 'Software Intern', 'Toronto')), self.settings | {'locations': ['Toronto']}))
        self.assertIsNotNone(match(vars(listing('9', 'Working Student Software', 'Toronto, Canada')), self.settings | {'locations': ['Toronto']}))

    def test_european_titles_and_german_requirement_sections(self):
        for title, location in (('Stage – Développement logiciel', 'Paris'), ('Prácticas de Ingeniería de Software', 'Madrid'),
                                ('Tirocinio sviluppo software', 'Milan'), ('Staż Data Engineering', 'Warsaw'),
                                ('Estágio em Engenharia de Software', 'Lisbon'), ('Stagiair softwareontwikkeling', 'Amsterdam')):
            with self.subTest(title=title):
                self.assertEqual(match(vars(listing('1', title, location)), self.settings)['role'], 'internship')
        self.assertIsNone(match(vars(listing('2', 'Stage Lighting Engineer', 'London')), self.settings))
        self.assertIsNone(match(vars(listing('2', 'Stage - Lighting Technician', 'London')), self.settings))
        self.assertIsNone(match(vars(listing('2', 'Analista de Buenas Prácticas de Manufactura', 'Madrid')), self.settings))
        self.assertIsNotNone(match(vars(listing('2', 'Stage 6 mois - Ingénierie logicielle', 'Lyon')), self.settings))
        self.assertIsNotNone(match(vars(listing('2', 'Stage Data Scientist H/F', 'Paris')), self.settings))
        notes = german_language_review('Basic Qualifications\nGerman C1\nPreferred Qualifications\nFrench B2', 'A2')
        self.assertTrue(any(note['shortfall'] and 'C1' in note['label'] for note in notes))
        self.assertEqual(europe_location('Remote (EU/EEA)'), 'EU/EEA')

    def test_scan_checkpoint_and_inbox_use_split_scope(self):
        records = (listing('eu', 'Software Intern', 'Amsterdam, NL'), listing('outside', 'Software Intern', 'Seattle, USA'),
                   listing('local', 'Werkstudent Data', 'Munich, Germany'),
                   listing('far', 'Werkstudent Software', 'Hamburg, Germany'))
        with patch.dict('os.environ', {'ADZUNA_APP_ID': '', 'ADZUNA_APP_KEY': ''}):
            scan_id, started = Scanner(self.store, lambda source, _: SourceResult(source, records)).scan('test')
        self.assertTrue(started)
        self.assertEqual(self.store.scan_checkpoint(scan_id)['settings']['internship_region'], 'europe')
        self.assertEqual(self.store.scan_runs(scan_id=scan_id)[0]['sources'][0]['eligible'], 2)
        self.assertEqual({job['external_id'] for job in self.store.inbox(self.settings, ())}, {'eu', 'local'})

    def test_preferences_and_linkedin_presets_save_scope(self):
        client = create_app(self.store).test_client()
        client.get('/preferences')
        with client.session_transaction() as session:
            fields = {'csrf_token': session['csrf'], 'boards': BOARD, 'locations': 'Munich', 'scan_hours': '6',
                      'roles': ['working-student', 'internship']}
        for submitted in ({}, {'internship_region': 'invalid'}):
            self.assertEqual(client.post('/preferences/search', data=fields | submitted).status_code, 303)
            self.assertEqual(self.store.settings()['internship_region'], 'europe')
        for region, destination in (('local', 'location=Munich'), ('europe', 'location=Europe')):
            self.assertEqual(client.post('/preferences/search', data=fields | {'internship_region': region}).status_code, 303)
            self.assertEqual(self.store.settings()['internship_region'], region)
            self.assertIn(destination, client.get('/sources').get_data(as_text=True))
        page = client.get('/sources').get_data(as_text=True)
        self.assertIn('Internship · Europe', page)
        self.assertIn('location=Europe', page)
        self.assertIn('keywords=Werkstudent+Software+Engineering', page)
        self.assertIn('Search company career sites', page)
