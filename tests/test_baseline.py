import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from fractions import Fraction
from pathlib import Path
from threading import Barrier

from cavernledger import audit, gas, operations, store, thermal, well

ROOT = Path(__file__).resolve().parents[1]


def fixture(name):
    return json.loads((ROOT / 'fixtures' / f'{name}.json').read_text(encoding='utf8'))


class Baseline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for module in (gas, thermal, well, operations, store, audit):
            print(f'{module.__name__}.__file__ = {module.__file__}', flush=True)
            if not Path(module.__file__).resolve().is_relative_to(ROOT / 'cavernledger'):
                raise AssertionError(f'Loaded business module outside repository: {module.__file__}')

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'ledger.db'
        with closing(store.connect(self.path)) as db:
            store.initialize(db)

    def step(self, step):
        result = store.submit(self.path, step['subsystem'], step['command'], step['data'])
        self.assertEqual(step['expect'], result['status'], (step['data'], result))
        self.assertTrue(set(step.get('reasons', ())) <= set(result.get('reasons', ())), result)
        return store.exact(result)

    def steps(self, steps):
        return [self.step(step) for step in steps]

    def state(self, scene, table):
        with closing(store.connect(self.path)) as db:
            return store.Ledger(db, scene, 0).rows(table)

    def assert_audit(self):
        self.assertEqual({'status': 'ok', 'differences': []}, audit.audit(self.path))

    def test_independent_gas(self):
        self.steps(fixture('gas-normal'))
        before = self.state('gas-bench', 'caverns')
        self.assertEqual((120, 37200, 93), tuple(before['cave'][key] for key in ('mass', 'energy', 'pressure')))
        self.steps(fixture('gas-reject'))
        self.assertEqual(before, self.state('gas-bench', 'caverns'))
        self.steps(fixture('gas-recover'))
        cave = self.state('gas-bench', 'caverns')['cave']
        self.assertEqual((110, 34100, Fraction('85.25')), tuple(cave[key] for key in ('mass', 'energy', 'pressure')))
        measurement = self.state('gas-bench', 'cavern_measurements')['probe']
        self.assertEqual('pending_review', measurement['status'])
        self.assertEqual(Fraction('1.01'), measurement['errors']['pressure'])
        self.assert_audit()

    def test_exact_pressure_rate_and_actual_exception(self):
        opening, charge = fixture('gas-normal')
        self.step(opening)
        early = dict(charge['data'], end=17)
        rejected = store.submit(self.path, 'gas', 'execute', early)
        self.assertEqual(['pressure_rate'], rejected['reasons'])
        self.assertEqual(rejected, store.submit(self.path, 'gas', 'execute', early))
        conflict = store.submit(self.path, 'gas', 'execute', dict(early, end=18))
        self.assertEqual('conflict', conflict['status'])
        exceptional = dict(early, request_key='actual', action='abnormal', direction='inject')
        result = store.submit(self.path, 'gas', 'execute', exceptional)
        self.assertEqual('ok', result['status'])
        self.assertEqual(['pressure_rate'], result['result']['violations'])
        self.assertEqual(Fraction(93), self.state('gas-bench', 'caverns')['cave']['pressure'])
        self.assert_audit()

    def test_independent_thermal(self):
        self.steps(fixture('thermal-normal'))
        before = self.state('thermal-bench', 'thermal_transfers')
        self.assertEqual((50, 110), tuple(before['charge'][key] for key in ('net', 'spilled')))
        self.steps(fixture('thermal-reject'))
        self.assertEqual(before, self.state('thermal-bench', 'thermal_transfers'))
        self.steps(fixture('thermal-recover'))
        machine = self.state('thermal-bench', 'machine_intervals')
        self.assertEqual([1, 1], machine['axis-end']['cell'])
        self.assertEqual([1, 1], machine['axis-joint']['cell'])
        self.assert_audit()

    def test_independent_well(self):
        self.steps(fixture('well-normal'))
        self.assertEqual('tubing_to_annulus', self.state('well-bench', 'integrity_tests')['inner-leak']['conclusion'])
        accounts = self.state('well-bench', 'gas_accounts')
        self.assertEqual((5, 1550), (accounts['annulus']['mass'], accounts['annulus']['energy']))
        self.assertEqual(0, accounts['unlocated']['mass'])
        self.assertEqual(120, sum(row['mass'] for row in accounts.values()))
        self.assertEqual(37200, sum(row['energy'] for row in accounts.values()))
        self.steps(fixture('well-reject'))
        self.assertIsNone(self.state('well-bench', 'well_strings')['well']['approval'])
        self.steps(fixture('well-recover'))
        self.assertEqual('recovery-approve', self.state('well-bench', 'well_strings')['well']['approval'])
        self.assert_audit()

    def test_other_diagnostic_outcomes(self):
        normal = fixture('well-normal')
        prefix = normal[:next(i for i, step in enumerate(normal) if step['data']['request_key'] == 'inner-leak-s')]
        evidence = normal[len(prefix):len(prefix) + 3]
        for scene, rise, collected, expected in [('outside', 0, 1, 'external'), ('conflicting', 5, 1, 'unlocated')]:
            for step in prefix + evidence:
                data = dict(step['data'], scene=scene)
                if data['request_key'] == 'inner-leak-e':
                    data['pressure'] = 10 + rise
                if data['request_key'] == 'inner-leak':
                    data['collected'] = collected
                self.step(dict(step, data=data))
            self.assertEqual(expected, self.state(scene, 'integrity_tests')['inner-leak']['conclusion'])
            self.assertFalse(self.state(scene, 'leak_receipts'))
        self.assert_audit()

    def test_linked_cases(self):
        for name in ('linked-power', 'linked-interruption', 'linked-heat'):
            self.steps(fixture(name))
        cave = self.state('linked-power', 'caverns')['cave']
        self.assertEqual(Fraction('85.25'), cave['pressure'])
        power = self.state('linked-power', 'electric_receipts')
        self.assertEqual({'charge', 'discharge'}, set(power))
        self.assertEqual(200, power['discharge']['energy'])
        jobs = self.state('linked-interruption', 'plans')
        self.assertEqual('completed', jobs['dispatch']['status'])
        self.assertEqual([4, 6], [segment['mass'] for segment in jobs['dispatch']['segments']])
        leaks = self.state('linked-interruption', 'leak_receipts')
        self.assertEqual(['actual-leak'], list(leaks))
        self.assertEqual(1550, leaks['actual-leak']['energy'])
        self.assertEqual('unlocated', leaks['actual-leak']['destination'])
        heat = self.state('linked-heat', 'electric_receipts')
        self.assertEqual({'charge', 'discharge', 'recovered'}, set(heat))
        self.assertEqual(80, heat['recovered']['energy'])
        self.assertEqual('vent-bench', self.state('linked-heat', 'gas_intervals')['non-electric']['account'])
        self.assert_audit()

    def prepare_discharge(self):
        steps = fixture('linked-heat')
        index = next(i for i, step in enumerate(steps) if step['data']['request_key'] == 'discharge')
        self.steps(steps[:index])
        return steps[index]['data']

    def test_real_concurrent_connections(self):
        operation = self.prepare_discharge()
        barrier = Barrier(2)
        real_connect = store.connect
        from unittest.mock import patch

        def synchronized_connect(path):
            connection = real_connect(path)
            barrier.wait(timeout=5)
            return connection

        def execute(i):
            key = f'competing-{i}'
            data = dict(operation, request_key=key, work=key, source=key, version=2)
            return store.submit(self.path, 'gas', 'execute', data)

        with patch.object(store, 'connect', side_effect=synchronized_connect), ThreadPoolExecutor(2) as pool:
            results = list(pool.map(execute, (1, 2)))
        self.assertCountEqual(['ok', 'rejected'], [r['status'] for r in results])
        self.assertEqual(2, len(self.state('linked-heat', 'electric_receipts')))
        self.assertEqual(110, self.state('linked-heat', 'caverns')['cave']['mass'])
        self.assert_audit()

    def test_sqlite_failure_rolls_back_after_gas_write(self):
        operation = self.prepare_discharge()
        with closing(store.connect(self.path)) as db:
            db.execute('''CREATE TRIGGER fail_transfer BEFORE INSERT ON thermal_transfers
                          BEGIN SELECT RAISE(ABORT, 'test transfer failure'); END''')
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'test transfer failure'):
            store.submit(self.path, 'gas', 'execute', operation)
        with closing(store.connect(self.path)) as db:
            self.assertFalse(db.execute("SELECT 1 FROM events WHERE request_key='discharge'").fetchone())
            db.execute('DROP TRIGGER fail_transfer')
        self.assertEqual(120, self.state('linked-heat', 'caverns')['cave']['mass'])
        for table in ('gas_intervals', 'thermal_transfers', 'electric_receipts', 'machine_intervals'):
            self.assertEqual({'charge'}, set(self.state('linked-heat', table)))
        first = store.submit(self.path, 'gas', 'execute', operation)
        self.assertEqual('ok', first['status'])
        self.assertEqual(first, store.submit(self.path, 'gas', 'execute', operation))
        self.assert_audit()
        with closing(store.connect(self.path)) as db:
            db.execute('DELETE FROM electric_receipts WHERE id=?', ('discharge',))
        self.assertEqual('electric_receipts', audit.audit(self.path)['differences'][0]['table'])

    def test_integer_and_json_validation(self):
        for raw in ('{"x":1,"x":2}', '{"x":1.0}', '{"x":NaN}', '{"x":1e2}'):
            with self.assertRaises(ValueError):
                store.parse(raw)
        for raw in (True, 1.0, '1e2', '0.0000000001', '1000000000001'):
            with self.assertRaises(ValueError):
                store.number(raw)

    def test_pending_confirmation_and_late_observation(self):
        opening, charge = fixture('gas-normal')
        self.step(opening)
        self.step(charge)
        claim = dict(cavern='cave', work='off-window', direction='withdraw', start=18, end=23, mass=5)
        base = {'scene': 'gas-bench'}
        pending = store.submit(self.path, 'gas', 'execute', dict(base, action='pending', request_key='pending',
                               evidence='unassigned', claim=claim, reason='missing_destination'))
        self.assertEqual('pending_review', pending['result']['status'])
        self.assertEqual(120, self.state('gas-bench', 'caverns')['cave']['mass'])
        confirmation = store.submit(self.path, 'gas', 'execute', dict(base, action='confirm', request_key='confirm',
                                    evidence='unassigned', source='secondary-meter', destination='off-window-outlet'))
        self.assertEqual('ok', confirmation['status'])
        for key, at, pressure, temperature in [('late', 18, 93, 310000), ('current', 23, '89.125', 310000)]:
            response = store.submit(self.path, 'gas', 'execute', dict(base, action='measure', request_key=key,
                                    cavern='cave', source=key, at=at, pressure=pressure, temperature=temperature))
            self.assertEqual('matched', response['result']['status'])
        self.assertEqual(115, self.state('gas-bench', 'caverns')['cave']['mass'])
        self.assertEqual(35650, self.state('gas-bench', 'caverns')['cave']['energy'])
        self.assert_audit()

    def test_linked_leak_and_relocation_preserve_energy(self):
        steps = fixture('linked-heat')
        end_charge = next(i for i, step in enumerate(steps) if step['data']['request_key'] == 'charge')
        self.steps(steps[:end_charge + 1])
        base = dict(scene='linked-heat', well='well')

        def action(key, kind, **data):
            return store.exact(store.submit(self.path, 'well', 'execute', dict(base, request_key=key,
                               action=kind, source=data.pop('source', key), **data)))

        leak_data = dict(work='leak-5', incident='accident', mass=5, start=19, end=24, source='actual-leak')
        result = action('leak', 'leak', **leak_data)['result']
        self.assertEqual(('unlocated', 5, 1550), (result['destination'], result['mass'], result['energy']))
        self.assertEqual(result, action('leak-retry', 'leak', **leak_data)['result'])
        cave = self.state('linked-heat', 'caverns')['cave']
        self.assertEqual((115, 35650, Fraction('89.125')), (cave['mass'], cave['energy'], cave['pressure']))
        for barrier in ('inner', 'outer'):
            self.assertEqual('ok', action(barrier, 'position', generation=2, at=24, barrier=barrier,
                                          position='closed')['status'])
        for key, at, pressure in [('a0', 24, 10), ('a1', 54, 15)]:
            self.assertEqual('ok', action(key, 'sample', at=at, pressure=pressure, region='annulus')['status'])
        diagnosis = action('diagnosis', 'test', start=24, end=54, region='tubing', tubing_start=100,
                           tubing_end=94, collected=0, annulus_start='a0', annulus_end='a1', incident='accident')
        self.assertEqual('tubing_to_annulus', diagnosis['result']['conclusion'])
        self.assertEqual('ok', action('relocate', 'relocate', at=54, leak='leak-5', diagnosis='diagnosis')['status'])
        self.assertEqual(cave, self.state('linked-heat', 'caverns')['cave'])
        accounts = self.state('linked-heat', 'gas_accounts')
        self.assertEqual((0, 0), (accounts['unlocated']['mass'], accounts['unlocated']['energy']))
        self.assertEqual((5, 1550), (accounts['annulus']['mass'], accounts['annulus']['energy']))
        self.assert_audit()
