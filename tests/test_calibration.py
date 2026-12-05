import json
import unittest
from contextlib import closing
from fractions import Fraction
from pathlib import Path

from cavernledger import audit, store, well

ROOT = Path(__file__).resolve().parents[1]
SCENE = 'linked-interruption'
PREFIX_KEYS = ('opening', 'initial-inner', 'initial-outer')


def calibration(biases, readings):
    return {'biases': biases, 'readings': readings}


SHARED_BIAS = [{'name': 'b', 'low': -1, 'high': 1}]
READINGS_PLUS = [
    {'route': 'annulus', 'low': 4, 'high': 4, 'terms': [{'bias': 'b', 'coefficient': 1}]},
    {'route': 'external', 'low': 6, 'high': 6, 'terms': [{'bias': 'b', 'coefficient': 1}]},
]
READINGS_MINUS_EXTERNAL = [
    {'route': 'annulus', 'low': 4, 'high': 4, 'terms': [{'bias': 'b', 'coefficient': 1}]},
    {'route': 'external', 'low': 6, 'high': 6, 'terms': [{'bias': 'b', 'coefficient': -1}]},
]


class CalibratedLeak(unittest.TestCase):
    def setUp(self):
        directory = __import__('tempfile').TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'ledger.db'
        with closing(store.connect(self.path)) as db:
            store.initialize(db)
        fixture = json.loads((ROOT / 'fixtures' / 'linked-interruption.json').read_text(encoding='utf8'))
        for step in fixture:
            if step['data'].get('request_key') in PREFIX_KEYS:
                self.submit(step['subsystem'], step['command'], step['data'])

    def submit(self, subsystem, command, data):
        return store.exact(store.submit(self.path, subsystem, command, data))

    def action(self, key, kind, **fields):
        source = fields.pop('source', key)
        response = self.submit('well', 'execute', dict({'scene': SCENE, 'well': 'well', 'request_key': key,
                               'action': kind, 'source': source}, **fields))
        self.assertEqual('ok', response.get('status'), response)
        return response['result']

    def table(self, name):
        with closing(store.connect(self.path)) as db:
            return store.Ledger(db, SCENE, 0).rows(name)

    def account(self, kind):
        row = self.table('gas_accounts')[kind]
        return row['mass'], row['energy']

    def cavern(self):
        row = self.table('caverns')['cave']
        return row['mass'], row['energy']

    def assert_audit(self):
        self.assertEqual({'status': 'ok', 'differences': []}, audit.audit(self.path))

    def declare_test(self, key, readings, start=0, end=10, incident='incident'):
        self.action(key + '-s', 'sample', at=start, region='annulus', pressure=10, generation=1)
        self.action(key + '-e', 'sample', at=end, region='annulus', pressure=14, generation=1)
        return self.action(key, 'test', start=start, end=end, region='tubing',
                           tubing_start=100, tubing_end=98, annulus_start=key + '-s',
                           annulus_end=key + '-e', collected=6, incident=incident,
                           calibration=calibration(SHARED_BIAS, readings))

    def leak(self, key, work, mass, diagnosis='cal-test', start=0, end=10, source=None):
        return self.action(key, 'leak', work=work, incident='incident', start=start, end=end,
                           mass=mass, diagnosis=diagnosis, **({'source': source} if source else {}))

    def test_calibration_math_engine(self):
        model = well.parse_calibration({'calibration': calibration(SHARED_BIAS, READINGS_PLUS)})
        split = well.calibration_split(model, 10)
        self.assertTrue(split['unique'])
        self.assertEqual((Fraction(4), Fraction(4)), (split['ranges']['annulus']['low'],
                                                       split['ranges']['annulus']['high']))
        self.assertEqual((Fraction(6), Fraction(6)), (split['ranges']['external']['low'],
                                                       split['ranges']['external']['high']))
        # A measured total that cannot satisfy the joint evidence is rejected.
        self.assertIsNone(well.calibration_split(model, 2))
        # The coefficient-minus-one handover leaves genuine ranges.
        other = well.parse_calibration({'calibration': calibration(SHARED_BIAS, READINGS_MINUS_EXTERNAL)})
        split = well.calibration_split(other, 10)
        self.assertFalse(split['unique'])
        self.assertEqual((Fraction(3), Fraction(5)), (split['ranges']['annulus']['low'],
                                                       split['ranges']['annulus']['high']))
        self.assertEqual((Fraction(5), Fraction(7)), (split['ranges']['external']['low'],
                                                       split['ranges']['external']['high']))

    def test_inconsistent_readings_reject_without_advancing(self):
        self.action('bad-s', 'sample', at=0, region='annulus', pressure=10, generation=1)
        self.action('bad-e', 'sample', at=10, region='annulus', pressure=14, generation=1)
        contradictory = calibration(SHARED_BIAS, [
            {'route': 'annulus', 'low': 4, 'high': 4, 'terms': [{'bias': 'b', 'coefficient': 1}]},
            {'route': 'annulus', 'low': 5, 'high': 5, 'terms': [{'bias': 'b', 'coefficient': 1}]},
        ])
        response = store.submit(self.path, 'well', 'execute', {'scene': SCENE, 'well': 'well',
                                'request_key': 'bad-test', 'action': 'test', 'source': 'bad-test',
                                'start': 0, 'end': 10, 'region': 'tubing', 'tubing_start': 100,
                                'tubing_end': 98, 'annulus_start': 'bad-s', 'annulus_end': 'bad-e',
                                'collected': 6, 'incident': 'incident', 'calibration': contradictory})
        self.assertEqual('rejected', response['status'])
        self.assertEqual(['calibration_readings_inconsistent'], response['reasons'])
        well_row = self.table('well_strings')['well']
        self.assertEqual(1, well_row['generation'])
        self.assertIsNone(well_row['incident'])
        self.assertEqual({}, self.table('integrity_tests'))
        self.assertEqual(0, self.table('scenes')[SCENE]['frontier'])
        # A sound test is still accepted afterwards, proving no state was poisoned.
        accepted = self.declare_test('cal-test', READINGS_PLUS)
        self.assertEqual('calibrated', accepted['conclusion'])
        self.assert_audit()

    def test_unique_split_books_each_route(self):
        self.declare_test('cal-test', READINGS_PLUS)
        receipt = self.leak('leak-key', 'leak-1', 10)
        allocation = receipt['allocation']
        self.assertEqual('calibration_split_unique', allocation['policy'])
        self.assertEqual(Fraction(0), allocation['unlocated']['mass'])
        routes = {item['route']: item for item in allocation['routes']}
        self.assertEqual((Fraction(4), Fraction(1200)), (routes['annulus']['mass'], routes['annulus']['energy']))
        self.assertEqual((Fraction(6), Fraction(1800)), (routes['external']['mass'], routes['external']['energy']))
        self.assertEqual((Fraction(4), Fraction(1200)), self.account('annulus'))
        self.assertEqual((Fraction(6), Fraction(1800)), self.account('external'))
        self.assertEqual((Fraction(0), Fraction(0)), self.account('unlocated'))
        self.assertEqual((Fraction(90), Fraction(27000)), self.cavern())
        self.assertEqual(Fraction(10), receipt['mass'])
        self.assertEqual(Fraction(3000), receipt['energy'])
        self.assert_audit()

    def test_conflicting_total_is_fully_deducted_to_unlocated(self):
        self.declare_test('cal-test', READINGS_PLUS)
        receipt = self.leak('conflict-key', 'leak-2', 2)
        allocation = receipt['allocation']
        self.assertEqual('conflict', allocation['status'])
        self.assertEqual('calibration_total_conflicts_with_evidence', allocation['reason'])
        self.assertEqual((Fraction(2), Fraction(600)), (allocation['unlocated']['mass'],
                                                         allocation['unlocated']['energy']))
        self.assertEqual([], allocation['routes'])
        self.assertEqual((Fraction(0), Fraction(0)), self.account('annulus'))
        self.assertEqual((Fraction(0), Fraction(0)), self.account('external'))
        self.assertEqual((Fraction(2), Fraction(600)), self.account('unlocated'))
        self.assertEqual((Fraction(98), Fraction(29400)), self.cavern())
        self.assert_audit()

    def test_guaranteed_share_default_never_guesses_split(self):
        self.declare_test('cal-test', READINGS_MINUS_EXTERNAL)
        receipt = self.leak('handover-key', 'leak-3', 10)
        allocation = receipt['allocation']
        # Unified ledger default: book only guaranteed minima, keep the rest unlocated.
        self.assertEqual('guaranteed_share_only', allocation['policy'])
        routes = {item['route']: item for item in allocation['routes']}
        self.assertEqual(Fraction(3), routes['annulus']['mass'])
        self.assertEqual(Fraction(5), routes['external']['mass'])
        self.assertEqual((Fraction(2), Fraction(600)), (allocation['unlocated']['mass'],
                                                         allocation['unlocated']['energy']))
        self.assertEqual((Fraction(3), Fraction(900)), self.account('annulus'))
        self.assertEqual((Fraction(5), Fraction(1500)), self.account('external'))
        self.assertEqual((Fraction(2), Fraction(600)), self.account('unlocated'))
        self.assertEqual((Fraction(90), Fraction(27000)), self.cavern())
        # Per-route mass and energy sum exactly to the leak receipt.
        total_mass = sum(self.account(kind)[0] for kind in ('annulus', 'external', 'unlocated'))
        total_energy = sum(self.account(kind)[1] for kind in ('annulus', 'external', 'unlocated'))
        self.assertEqual(receipt['mass'], total_mass)
        self.assertEqual(receipt['energy'], total_energy)
        self.assert_audit()

    def test_window_mismatch_keeps_new_leak_unlocated_and_replay_is_stable(self):
        self.declare_test('cal-test', READINGS_PLUS)
        first = self.leak('first-key', 'leak-1', 10)
        # Close and reopen the SQLite book; the projection must survive.
        with closing(store.connect(self.path)) as db:
            self.assertTrue(db.execute('SELECT 1').fetchone())
        second = self.leak('second-key', 'leak-2', 2, start=10, end=12)
        allocation = second['allocation']
        self.assertEqual('window_mismatch', allocation['status'])
        self.assertEqual('calibration_window_mismatch', allocation['reason'])
        self.assertEqual((Fraction(2), Fraction(600)), (allocation['unlocated']['mass'],
                                                         allocation['unlocated']['energy']))
        # Re-send the first leak (same work and payload, new request key): original receipt, no double count.
        replayed = self.leak('replay-key', 'leak-1', 10, source='first-key')
        self.assertEqual(first, replayed)
        self.assertEqual((Fraction(4), Fraction(1200)), self.account('annulus'))
        self.assertEqual((Fraction(6), Fraction(1800)), self.account('external'))
        self.assertEqual((Fraction(2), Fraction(600)), self.account('unlocated'))
        self.assertEqual((Fraction(88), Fraction(26400)), self.cavern())
        self.assertEqual({'leak-1', 'leak-2'}, set(self.table('leak_receipts')))
        self.assert_audit()

    def test_calibration_only_attaches_to_mixed_leak_pattern(self):
        # A true hold-pass pattern (flat annulus, no drop, no collected gas) rejects calibration.
        self.action('hold-s', 'sample', at=0, region='annulus', pressure=10, generation=1)
        self.action('hold-e', 'sample', at=10, region='annulus', pressure=10, generation=1)
        response = store.submit(self.path, 'well', 'execute', {'scene': SCENE, 'well': 'well',
                                'request_key': 'hold-calib', 'action': 'test', 'source': 'hold-calib',
                                'start': 0, 'end': 10, 'region': 'tubing', 'tubing_start': 100,
                                'tubing_end': 100, 'annulus_start': 'hold-s', 'annulus_end': 'hold-e',
                                'collected': 0, 'calibration': calibration(SHARED_BIAS, READINGS_PLUS)})
        self.assertEqual('rejected', response['status'])
        self.assertEqual(['calibration_pattern_not_eligible'], response['reasons'])
        self.assertIsNone(self.table('well_strings')['well']['passing_test'])
        # A legacy mixed test without calibration keeps the old unlocated verdict and fields.
        self.action('legacy-s', 'sample', at=0, region='annulus', pressure=10, generation=1)
        self.action('legacy-e', 'sample', at=10, region='annulus', pressure=14, generation=1)
        legacy = self.action('legacy', 'test', start=0, end=10, region='tubing', tubing_start=100,
                             tubing_end=98, annulus_start='legacy-s', annulus_end='legacy-e',
                             collected=6, incident='legacy-incident')
        self.assertEqual('unlocated', legacy['conclusion'])
        self.assertNotIn('calibration', legacy)
        self.assertNotIn('window', legacy)
        self.assert_audit()

    def test_structural_validation_limits(self):
        self.action('v-s', 'sample', at=0, region='annulus', pressure=10, generation=1)
        self.action('v-e', 'sample', at=10, region='annulus', pressure=14, generation=1)
        base = {'scene': SCENE, 'well': 'well', 'action': 'test', 'start': 0, 'end': 10,
                'region': 'tubing', 'tubing_start': 100, 'tubing_end': 98,
                'annulus_start': 'v-s', 'annulus_end': 'v-e', 'collected': 6, 'incident': 'incident'}

        def reject(key, calib, reason):
            response = store.submit(self.path, 'well', 'execute', dict(base, request_key=key,
                                    source=key, calibration=calib))
            self.assertEqual('rejected', response['status'], key)
            self.assertIn(reason, response['reasons'])

        reject('too-many-biases',
               calibration([{'name': f'b{i}', 'low': 0, 'high': 1} for i in range(4)],
                           [{'route': 'annulus', 'low': 1, 'high': 1,
                             'terms': [{'bias': 'b0', 'coefficient': 1}]}]),
               'calibration_bias_count')
        reject('too-many-readings',
               calibration(SHARED_BIAS,
                           [{'route': 'annulus', 'low': i, 'high': i,
                             'terms': [{'bias': 'b', 'coefficient': 1}]} for i in range(13)]),
               'calibration_reading_count')
        reject('unknown-bias', calibration(SHARED_BIAS, [
            {'route': 'annulus', 'low': 1, 'high': 1, 'terms': [{'bias': 'ghost', 'coefficient': 1}]}]),
            'unknown_or_repeated_calibration_bias')
        reject('bad-route', calibration(SHARED_BIAS, [
            {'route': 'nowhere', 'low': 1, 'high': 1, 'terms': [{'bias': 'b', 'coefficient': 1}]}]),
            'invalid_calibration_route')
        reject('reversed-interval', calibration([{'name': 'b', 'low': 1, 'high': 0}], [
            {'route': 'annulus', 'low': 1, 'high': 1, 'terms': [{'bias': 'b', 'coefficient': 1}]}]),
            'invalid_bias_interval')
        reject('repeated-term', calibration(SHARED_BIAS, [
            {'route': 'annulus', 'low': 1, 'high': 1,
             'terms': [{'bias': 'b', 'coefficient': 1}, {'bias': 'b', 'coefficient': 2}]}]),
            'unknown_or_repeated_calibration_bias')
        self.assert_audit()


if __name__ == '__main__':
    unittest.main()
