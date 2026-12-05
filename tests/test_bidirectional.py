import argparse
import json
import tempfile
import unittest
from contextlib import closing
from fractions import Fraction
from pathlib import Path

from cavernledger import __main__ as cli
from cavernledger import audit, store

ROOT = Path(__file__).resolve().parents[1]
SCENE = 'linked-bidirectional'
BOOK_B_SCENE = 'linked-bidirectional-second-book'


def fixture_steps(name):
    return json.loads((ROOT / 'fixtures' / f'{name}.json').read_text(encoding='utf8'))


# The first eight steps of fixtures/linked-heat.json are the linked registration's
# well chain: dual actual barriers closed -> annulus evidence -> integrity test ->
# approval -> dual actual open.  The bidirectional segment at [1,11) starts after
# that first dual-barrier release, exactly as the task requires.
WELL_RELEASE_DATA = [step['data'] for step in fixture_steps('linked-heat')][1:9]


def opening_data(scene=SCENE, mass='100', *, low_temperature=298250, low_minimum=290000):
    return {
        'mode': 'linked',
        'cavern': {
            'id': 'cave', 'source': 'opening-cave', 'V': 100, 'R': '0.25', 'cv': 1,
            'mass': mass, 'temperature': 300000,
            'pressure_min': '74.9', 'pressure_max': '75.7',
            'temperature_min': 280000, 'temperature_max': 330000,
            'inject_rate': 2, 'withdraw_rate': 2, 'pressure_rate': 1,
            # Zero tolerances make the sixth-second trajectory observation exact.
            'pressure_tolerance': 0, 'temperature_tolerance': 0,
        },
        'well': {
            'id': 'well', 'source': 'opening-well',
            'tubing': 'tubing', 'outer_region': 'outside', 'annulus': 'annulus',
            'external': 'external', 'unlocated': 'unlocated',
            'drop_limit': '0.1', 'rise_limit': 3,
        },
        'layers': {
            'high': {'id': 'high', 'source': 'opening-high', 'capacity': 10,
                     'temperature': 284000, 'minimum': 280000, 'maximum': 320000},
            'low': {'id': 'low', 'source': 'opening-low', 'capacity': 10,
                    'temperature': low_temperature, 'minimum': low_minimum, 'maximum': 320000},
        },
        'machine': 'machine',
        'expansion_machine': 'expander',
        'low_pressure': 50,
        'outlet_pressure': 50,
        'curves': [
            # Compression branch of the original machine: only the sparse cell
            # covering ratio [1, 1.504) and rate [0.55, 2] exists.
            {'machine': 'machine', 'direction': 'inject', 'revision': 'compress-cell', 'at': 0,
             'ratios': [1, '1.504'], 'rates': ['0.55', 2],
             'cells': [{'ratio_index': 0, 'rate_index': 0, 'electric': 10, 'heat': 8}]},
            # The original machine's ordinary expansion curve follows linked-heat.
            {'machine': 'machine', 'direction': 'withdraw', 'revision': 'machine-withdraw-v1', 'at': 0,
             'ratios': [1, 2, 3], 'rates': [0, 1, 2],
             'cells': [
                 {'ratio_index': 0, 'rate_index': 0, 'electric': 20, 'heat': 15, 'minimum': 290000},
                 {'ratio_index': 0, 'rate_index': 1, 'electric': 20, 'heat': 15, 'minimum': 290000},
                 {'ratio_index': 1, 'rate_index': 1, 'electric': 20, 'heat': 15, 'minimum': 290000}]},
            # The explicitly bound independent expansion branch covers this job.
            {'machine': 'expander', 'direction': 'withdraw', 'revision': 'expand-cell', 'at': 0,
             'ratios': [1, '1.504'], 'rates': ['0.55', 2],
             'cells': [{'ratio_index': 0, 'rate_index': 0, 'electric': 20, 'heat': 15,
                        'minimum': 290000}]},
        ],
        'scene': scene,
        'request_key': 'opening',
    }


def bidirectional_data(scene=SCENE, *, request_key='dual-report', work='dual-work'):
    return {
        'scene': scene, 'request_key': request_key, 'action': 'bidirectional',
        'cavern': 'cave', 'work': work, 'source': 'station-total-meter',
        'start': 1, 'end': 11,
        'inlet_mass': 10, 'outlet_mass': 10, 'inlet_temperature': 320000,
        'bypass_max': 8, 'destination': 'delivery-out',
        'compression_layer': 'high', 'expansion_layer': 'low',
    }


class BidirectionalLedger(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'ledger.db'
        self.path_b = Path(self.directory.name) / 'ledger-second-book.db'
        for path in (self.path, self.path_b):
            with closing(store.connect(path)) as db:
                store.initialize(db)

    def submit(self, path, subsystem, command, data):
        return store.submit(str(path), subsystem, command, data)

    def ok(self, path, subsystem, command, data):
        response = self.submit(path, subsystem, command, data)
        self.assertEqual('ok', response['status'], (data, response))
        return store.exact(response.get('result'))

    def rows(self, path, scene, table):
        with closing(store.connect(path)) as db:
            return store.Ledger(db, scene, 0).rows(table)

    def assert_audit(self, path):
        self.assertEqual({'status': 'ok', 'differences': []}, audit.audit(str(path)))

    def register_and_release_well(self, path, scene=SCENE, **opening_kwargs):
        self.ok(path, 'gas', 'register', opening_data(scene, **opening_kwargs))
        for data in WELL_RELEASE_DATA:
            step = dict(data)
            step['scene'] = scene
            response = self.submit(path, 'well', 'execute', step)
            self.assertEqual('ok', response['status'], (step['request_key'], response))

    def test_full_joint_settlement_queries_retry_and_late_observations(self):
        self.register_and_release_well(self.path)

        # Either single branch alone pushes the cavern outside the narrowed
        # [74.9, 75.7] band, so the combined simultaneous settlement is required.
        naive_comp = {
            'scene': SCENE, 'request_key': 'naive-compression', 'action': 'inject',
            'cavern': 'cave', 'work': 'naive-compression', 'source': 'naive-comp-meter',
            'start': 1, 'end': 11, 'mass': '5.5', 'temperature': 320000,
            'source_account': 'external-feed', 'layer': 'high'}
        naive_exp = {
            'scene': SCENE, 'request_key': 'naive-expansion', 'action': 'withdraw',
            'cavern': 'cave', 'work': 'naive-expansion', 'source': 'naive-exp-meter',
            'start': 1, 'end': 11, 'mass': '5.5', 'destination': 'outlet', 'layer': 'low'}
        for naive in (naive_comp, naive_exp):
            rejected = self.submit(self.path, 'gas', 'execute', naive)
            self.assertEqual('rejected', rejected['status'], naive)
            self.assertIn('pressure_bounds', rejected['reasons'])
        opening_cave = self.rows(self.path, SCENE, 'caverns')['cave']
        self.assertEqual(1, opening_cave['version'])
        self.assertEqual(Fraction('75'), opening_cave['pressure'])

        # ---- The signed bidirectional actual report -----------------------
        raw = self.submit(self.path, 'gas', 'execute', bidirectional_data())
        self.assertEqual('ok', raw['status'], raw)
        result = store.exact(raw['result'])

        # Exactly 4.5 kg direct pass, 5.5 kg through each machine branch.
        self.assertEqual(Fraction('4.5'), result['bypass_mass'])
        self.assertEqual(Fraction('5.5'), result['compression_mass'])
        self.assertEqual(Fraction('5.5'), result['expansion_mass'])
        self.assertEqual('smallest_feasible_exact_bypass', result['split_rule'])

        # One combined cavern version: 100 kg / 30110 kJ / 75.275 kPa.
        self.assertEqual({'mass': Fraction(100), 'energy': Fraction(30110),
                          'temperature': Fraction(301100), 'pressure': Fraction('75.275')},
                         result['after'])
        cave = self.rows(self.path, SCENE, 'caverns')['cave']
        self.assertEqual(2, cave['version'])
        self.assertEqual((Fraction(100), Fraction(30110), Fraction('75.275')),
                         (cave['mass'], cave['energy'], cave['pressure']))
        self.assertEqual(11, cave['at'])

        # The receipt names the direct handover and both corresponding records.
        self.assertEqual('delivery-out', result['destination'])
        bypass_interval = self.rows(self.path, SCENE, 'gas_intervals')['dual-work:bypass']
        self.assertEqual('bypass', bypass_interval['action'])
        self.assertEqual(Fraction('4.5'), bypass_interval['mass'])
        self.assertEqual('delivery-out', bypass_interval['account'])
        self.assertEqual(None, bypass_interval['temperature'])
        self.assertEqual('dual-work:compression', result['compression']['interval'])
        self.assertEqual('dual-work:expansion', result['expansion']['interval'])
        self.assertEqual(Fraction(55), result['compression']['electric'])
        self.assertEqual(Fraction(44), result['compression']['heat_net'])
        self.assertEqual(Fraction(110), result['expansion']['electric'])
        self.assertEqual(Fraction('82.5'), result['expansion']['heat'])
        self.assertEqual({'key': 'dual-work:compression', 'energy': Fraction(55)},
                         result['electric']['consumed'])
        self.assertEqual({'key': 'dual-work:expansion', 'energy': Fraction(110)},
                         result['electric']['generated'])

        # ---- Query projection: gas intervals, trajectory and power/heat ----
        query = cli.query(self.path, argparse.Namespace(
            scene=SCENE, subsystem='gas', object=None, start=0, end=10**9))
        self.assertEqual('ok', query['status'])
        projection = query['projection']
        self.assertIn('dual-work', projection['cavern_trajectories'])
        self.assertIn('dual-work', projection['gas_intervals'])
        self.assertIn('dual-work:bypass', projection['gas_intervals'])
        receipts = projection['electric_receipts']
        self.assertEqual(Fraction(55), receipts['dual-work:compression']['energy'])
        self.assertEqual('consumed', receipts['dual-work:compression']['direction'])
        self.assertEqual(Fraction(110), receipts['dual-work:expansion']['energy'])
        self.assertEqual('generated', receipts['dual-work:expansion']['direction'])
        transfers = projection['thermal_transfers']
        self.assertEqual('high', transfers['dual-work:compression']['layer'])
        self.assertEqual(Fraction(44), transfers['dual-work:compression']['net'])
        self.assertEqual(Fraction(44), transfers['dual-work:compression']['gross'])
        self.assertEqual(Fraction(0), transfers['dual-work:compression']['spilled'])
        self.assertEqual('low', transfers['dual-work:expansion']['layer'])
        self.assertEqual(Fraction('-82.5'), transfers['dual-work:expansion']['net'])
        self.assertEqual(Fraction('82.5'), transfers['dual-work:expansion']['gross'])
        layers = projection['heat_layers']
        self.assertEqual(Fraction(288400), layers['high']['temperature'])
        self.assertEqual(Fraction(290000), layers['low']['temperature'])
        self.assertEqual(Fraction(0), layers['low']['available'])
        machines = projection['machine_intervals']
        self.assertEqual([0, 0], machines['dual-work:compression']['cell'])
        self.assertEqual(Fraction('1.5'), machines['dual-work:compression']['ratio'])
        self.assertEqual(Fraction('0.55'), machines['dual-work:compression']['rate'])
        self.assertEqual('expander', machines['dual-work:expansion']['machine'])
        self.assertEqual([0, 0], machines['dual-work:expansion']['cell'])

        trajectory = projection['cavern_trajectories']['dual-work']
        self.assertEqual('bidirectional_uniform', trajectory['kind'])
        self.assertEqual((1, 11), (trajectory['start'], trajectory['end']))
        self.assertEqual(Fraction(11), trajectory['energy_rate'])  # +11 kJ/s net

        # Exactly one cavern version transition from the joint job.
        self.assertEqual(2, cave['version'])

        # ---- Ordinary original inlet, 0.2 kg low-layer support from t=11 --
        support = {
            'scene': SCENE, 'request_key': 'low-support-02', 'action': 'withdraw',
            'cavern': 'cave', 'work': 'low-support-02', 'source': 'meter-low-support',
            'start': 11, 'end': 12, 'mass': '0.2', 'destination': 'outlet', 'layer': 'low',
        }
        rejected = self.submit(self.path, 'gas', 'execute', support)
        self.assertEqual('rejected', rejected['status'])
        self.assertIn('layer_heat_balance', rejected['reasons'])
        self.assertNotIn('layer_temperature', rejected['reasons'])  # 290000 meets minimum exactly

        # The settled joint fact, cavern version and both power receipts survive.
        cave_after_reject = self.rows(self.path, SCENE, 'caverns')['cave']
        self.assertEqual(cave, cave_after_reject)
        self.assertEqual({'dual-work:compression', 'dual-work:expansion'},
                         set(self.rows(self.path, SCENE, 'electric_receipts')))
        self.assertIn('dual-work', self.rows(self.path, SCENE, 'gas_intervals'))
        self.assertIn('dual-work', self.rows(self.path, SCENE, 'cavern_trajectories'))

        # ---- Same bidirectional work + same content under a new request key --
        retry = self.submit(self.path, 'gas', 'execute',
                             bidirectional_data(request_key='dual-report-retry'))
        self.assertEqual('ok', retry['status'], retry)
        self.assertEqual(result, store.exact(retry['result']))
        self.assertEqual(1, len(self.rows(self.path, SCENE, 'cavern_trajectories')))
        self.assertEqual(2, len(self.rows(self.path, SCENE, 'electric_receipts')))

        # ---- Late temperature/pressure observation at second 6, zero tolerance
        # With the trajectory visible at the current commit position it matches
        # the uniform segment path exactly: 75.1375 kPa / 300550 mK.
        measure = {'scene': SCENE, 'request_key': 'probe-at-6', 'action': 'measure',
                   'cavern': 'cave', 'source': 'probe-6', 'at': 6,
                   'pressure': '75.1375', 'temperature': 300550}
        measure_response = self.submit(self.path, 'gas', 'execute', measure)
        self.assertEqual('ok', measure_response['status'], measure_response)
        probe = self.rows(self.path, SCENE, 'cavern_measurements')['probe-6']
        self.assertEqual('matched', probe['status'])
        self.assertEqual({'pressure': Fraction(0), 'temperature': Fraction(0)}, probe['errors'])
        self.assertEqual('trajectory', probe['anchor_source'])
        self.assertEqual('dual-work', probe['trajectory'])
        self.assertEqual('trajectory', probe['anchor'][4])
        self.assertEqual('dual-work', probe['anchor'][5])
        self.assertEqual(Fraction('75.1375'), probe['anchor'][2]['pressure'])
        self.assertEqual(Fraction(300550), probe['anchor'][2]['temperature'])
        # Original readings are preserved verbatim as exact quantities.
        self.assertEqual(Fraction('75.1375'), probe['pressure'])
        self.assertEqual(300550, probe['temperature'])

        # The same observation replayed against a commit position before the
        # bidirectional record existed cannot use the trajectory: pending review
        # with an explicit missing/invisible in-segment anchor reason.
        old_position = raw['seq'] - 1
        old_measure = dict(measure, request_key='probe-at-6-old', source='probe-6-old',
                           sample_seq=old_position)
        old_response = self.submit(self.path, 'gas', 'execute', old_measure)
        self.assertEqual('ok', old_response['status'], old_response)
        old_probe = self.rows(self.path, SCENE, 'cavern_measurements')['probe-6-old']
        self.assertEqual('pending_review', old_probe['status'])
        self.assertIn('internal_trajectory_not_visible', old_probe['reasons'])
        self.assertIn('pressure_tolerance', old_probe['reasons'])
        self.assertIn('temperature_tolerance', old_probe['reasons'])
        self.assertEqual(Fraction('75.1375'), old_probe['pressure'])
        self.assertEqual(300550, old_probe['temperature'])
        self.assertEqual('boundary', old_probe['anchor_source'])

        # Observations never write back physical inventory.
        self.assertEqual((Fraction(100), Fraction(30110), Fraction('75.275')),
                         tuple(self.rows(self.path, SCENE, 'caverns')['cave'][k]
                               for k in ('mass', 'energy', 'pressure')))

        # Audit rebuilds the joint performance from the original request records.
        self.assert_audit(self.path)

    def test_second_book_100_5kg_pushes_compressor_into_missing_cell(self):
        self.register_and_release_well(self.path_b, scene=BOOK_B_SCENE, mass='100.5')
        data = bidirectional_data(scene=BOOK_B_SCENE, request_key='dual-report-b', work='dual-work-b')
        response = self.submit(self.path_b, 'gas', 'execute', data)
        self.assertEqual('rejected', response['status'])
        self.assertIn('missing_curve_cell', response['reasons'])

        # Gas side itself would pass at 5.5 kg (combined end pressure 75.65),
        # but the segment-start pressure 75.375 gives ratio 1.5075, outside the
        # compression cell [1, 1.504): the whole job is refused atomically.
        cave = self.rows(self.path_b, BOOK_B_SCENE, 'caverns')['cave']
        self.assertEqual(1, cave['version'])
        self.assertEqual((Fraction('100.5'), Fraction(30150), Fraction('75.375')),
                         (cave['mass'], cave['energy'], cave['pressure']))
        for table in ('gas_intervals', 'cavern_trajectories', 'machine_intervals',
                      'electric_receipts', 'thermal_transfers'):
            self.assertEqual({}, self.rows(self.path_b, BOOK_B_SCENE, table), table)
        for layer_id, temperature in (('high', 284000), ('low', 298250)):
            self.assertEqual(Fraction(temperature),
                             self.rows(self.path_b, BOOK_B_SCENE, 'heat_layers')[layer_id]['temperature'])
        self.assert_audit(self.path_b)

    def test_zero_bypass_is_a_feasible_replayable_choice(self):
        # Wide low-layer heat balance leaves b=0 feasible; the deterministic
        # smallest-feasible rule must select exactly zero bypass and reproduce
        # the same receipt on an independent ledger replay.
        scene = 'linked-bidirectional-zero'
        self.register_and_release_well(self.path, scene=scene, low_temperature=305000)
        data = bidirectional_data(scene=scene, request_key='dual-zero', work='dual-zero-work')
        result = self.ok(self.path, 'gas', 'execute', data)
        self.assertEqual(Fraction(0), result['bypass_mass'])
        self.assertEqual(Fraction(10), result['compression_mass'])
        self.assertEqual(Fraction(10), result['expansion_mass'])
        self.assertEqual(Fraction(150), result['expansion']['heat'])
        self.assertEqual(Fraction(150), result['expansion']['available_heat'])
        self.assert_audit(self.path)

        second = Path(self.directory.name) / 'ledger-zero-replay.db'
        with closing(store.connect(second)) as db:
            store.initialize(db)
        self.register_and_release_well(second, scene=scene, low_temperature=305000)
        replay_result = self.ok(second, 'gas', 'execute',
                                bidirectional_data(scene=scene, request_key='dual-zero', work='dual-zero-work'))
        # Same request key on a different ledger is just a fresh replay; compare
        # the posted facts (seq-independent projection).
        self.assertEqual(result['bypass_mass'], replay_result['bypass_mass'])
        self.assertEqual(result['after'], replay_result['after'])
        self.assert_audit(second)


if __name__ == '__main__':
    unittest.main()
