import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from fractions import Fraction
from pathlib import Path

from cavernledger import audit, store

ROOT = Path(__file__).resolve().parents[1]


def curtail_curves():
    return [
        {'machine': 'machine', 'direction': 'inject', 'revision': 'v1', 'at': 0,
         'ratios': [1, '1.53', 2], 'rates': [0, 1, 2, 3],
         'cells': [
             {'ratio_index': 0, 'rate_index': 1, 'electric': 2, 'heat': 5},
             {'ratio_index': 1, 'rate_index': 1, 'electric': 6, 'heat': 5},
             {'ratio_index': 0, 'rate_index': 2, 'electric': 3, 'heat': 1},
             {'ratio_index': 1, 'rate_index': 2, 'electric': 1, 'heat': 1}]},
        {'machine': 'machine', 'direction': 'withdraw', 'revision': 'v1', 'at': 0,
         'ratios': [1, 2, 3], 'rates': [0, 1, 2, 3],
         'cells': [
             {'ratio_index': 0, 'rate_index': 1, 'electric': 1, 'heat': 1, 'minimum': 285000},
             {'ratio_index': 0, 'rate_index': 2, 'electric': 1, 'heat': 1, 'minimum': 285000}]},
    ]


def opening(scene, *, layer_max=320000, pressure_rate=2, curves=None, ratio_top=2):
    curves = curves if curves is not None else curtail_curves()
    return {
        'mode': 'linked',
        'cavern': {'id': 'cave', 'source': 'opening-cave', 'V': 100, 'R': '0.25', 'cv': 1,
                   'mass': 100, 'temperature': 300000, 'pressure_min': 60, 'pressure_max': 100,
                   'temperature_min': 280000, 'temperature_max': 330000, 'inject_rate': 2,
                   'withdraw_rate': 2, 'pressure_rate': pressure_rate, 'pressure_tolerance': 1,
                   'temperature_tolerance': 1000},
        'well': {'id': 'well', 'source': 'opening-well', 'tubing': 'tubing',
                 'outer_region': 'outside', 'annulus': 'annulus', 'external': 'external',
                 'unlocated': 'unlocated', 'drop_limit': '0.1', 'rise_limit': 3},
        'layers': {'high': {'id': 'high', 'source': 'opening-high', 'capacity': 10,
                            'temperature': 284000, 'minimum': 280000, 'maximum': layer_max},
                   'low': {'id': 'low', 'source': 'opening-low', 'capacity': 10,
                           'temperature': 275000, 'minimum': 255000, 'maximum': 315000}},
        'machine': 'machine', 'low_pressure': 50, 'outlet_pressure': 50, 'curves': curves,
        'scene': scene, 'request_key': 'opening',
    }


WELL_KEYS = ['w-inner', 'w-outer', 'w-ts', 'w-te', 'w-test', 'w-approve', 'w-open-inner', 'w-open-outer']


def well_startup(scene):
    return [
        {'well': 'well', 'source': 'w-inner', 'at': 0, 'generation': 1, 'barrier': 'inner',
         'position': 'closed', 'action': 'position', 'scene': scene, 'request_key': 'w-inner'},
        {'well': 'well', 'source': 'w-outer', 'at': 0, 'generation': 1, 'barrier': 'outer',
         'position': 'closed', 'action': 'position', 'scene': scene, 'request_key': 'w-outer'},
        {'well': 'well', 'source': 'w-ts', 'at': 0, 'region': 'annulus', 'pressure': 10,
         'generation': 1, 'action': 'sample', 'scene': scene, 'request_key': 'w-ts'},
        {'well': 'well', 'source': 'w-te', 'at': 1, 'region': 'annulus', 'pressure': 10,
         'generation': 1, 'action': 'sample', 'scene': scene, 'request_key': 'w-te'},
        {'well': 'well', 'source': 'w-test', 'start': 0, 'end': 1, 'region': 'tubing',
         'tubing_start': 100, 'tubing_end': 100, 'annulus_start': 'w-ts', 'annulus_end': 'w-te',
         'collected': 0, 'action': 'test', 'scene': scene, 'request_key': 'w-test'},
        {'well': 'well', 'source': 'w-approve', 'at': 1, 'generation': 1, 'test': 'w-test',
         'action': 'approve', 'scene': scene, 'request_key': 'w-approve'},
        {'well': 'well', 'source': 'w-open-inner', 'at': 1, 'generation': 1, 'barrier': 'inner',
         'position': 'open', 'action': 'position', 'scene': scene, 'request_key': 'w-open-inner'},
        {'well': 'well', 'source': 'w-open-outer', 'at': 1, 'generation': 1, 'barrier': 'outer',
         'position': 'open', 'action': 'position', 'scene': scene, 'request_key': 'w-open-outer'},
    ]


def dispatch_order(scene, key, **overrides):
    data = {
        'scene': scene, 'request_key': key, 'action': 'dispatch_inject', 'cavern': 'cave',
        'layer': 'high', 'work': f'work-{key}', 'source': f'meter-{key}',
        'source_account': 'external-feed', 'temperature': 300000, 'target': 4,
        'start': 10, 'end': 13, 'rates': [[0, 1, 2], [0, 1, 2], [0, 1, 2]],
        'power_limits': [6, 6, 6], 'total_power_limit': 8, 'min_layer_heat': 0,
    }
    data.update(overrides)
    return data


class CurtailWindow(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'ledger.db'
        with closing(store.connect(self.path)) as db:
            store.initialize(db)

    def submit(self, subsystem, command, data):
        return store.exact(store.submit(self.path, subsystem, command, data))

    def open_scene(self, scene, **kwargs):
        result = self.submit('gas', 'register', opening(scene, **kwargs))
        self.assertEqual('ok', result['status'])
        for step in well_startup(scene):
            self.assertEqual('ok', self.submit('well', 'execute', step)['status'], step)

    def rows(self, scene, table):
        with closing(store.connect(self.path)) as db:
            return store.Ledger(db, scene, 0).rows(table)

    def assert_audit(self):
        self.assertEqual({'status': 'ok', 'differences': []}, audit.audit(self.path))

    def test_cross_cell_order_settles_per_crossed_cell(self):
        scene = 'curtail-cross'
        self.open_scene(scene)
        order = dispatch_order(scene, 'cross', rates=[[1], [2], [1]],
                               power_limits=[2, 4, 6], total_power_limit=12)
        response = self.submit('gas', 'execute', order)
        self.assertEqual('ok', response['status'], response)
        result = response['result']
        self.assertEqual([Fraction(1), Fraction(2), Fraction(1)], result['rates'])
        seconds = result['per_second']
        self.assertEqual([Fraction(2), Fraction(4), Fraction(6)],
                         [sec['electric'] for sec in seconds])
        self.assertEqual([[{'cell': [0, 1], 'mass': Fraction(1)}]],
                         [seconds[0]['cell_mass']])
        self.assertEqual([{'cell': [0, 2], 'mass': Fraction(1)},
                          {'cell': [1, 2], 'mass': Fraction(1)}], seconds[1]['cell_mass'])
        self.assertEqual([[{'cell': [1, 1], 'mass': Fraction(1)}]],
                         [seconds[2]['cell_mass']])
        self.assertEqual(Fraction(12), result['total_electric'])
        self.assertEqual(Fraction(12), result['total_heat_gross'])
        self.assertEqual(Fraction(0), result['total_heat_spilled'])
        self.assertEqual(Fraction(104), result['cavern_after']['mass'])
        self.assertEqual(Fraction(78), result['cavern_after']['pressure'])
        # Each flowing second is a normal gas interval plus a multi-cell machine interval.
        gas_intervals = self.rows(scene, 'gas_intervals')
        machine_intervals = self.rows(scene, 'machine_intervals')
        electric = self.rows(scene, 'electric_receipts')
        self.assertEqual(['work-cross:00', 'work-cross:01', 'work-cross:02'], sorted(gas_intervals))
        self.assertEqual(sorted(gas_intervals), sorted(machine_intervals))
        self.assertEqual([Fraction(2), Fraction(4), Fraction(6)],
                         [electric[key]['energy'] for key in sorted(electric)])
        cave = self.rows(scene, 'caverns')['cave']
        self.assertEqual((Fraction(104), Fraction(78)), (cave['mass'], cave['pressure']))
        # The whole-second legacy settlement would have charged 6 kJ on second two.
        legacy_curve = machine_intervals['work-cross:01']
        self.assertEqual([[0, 2], [1, 2]], legacy_curve['cells'])
        # Re-sending the identical request only returns the original receipt.
        again = self.submit('gas', 'execute', order)
        self.assertEqual(response, again)
        self.assertEqual(3, len(self.rows(scene, 'gas_intervals')))
        self.assertEqual(3, len(self.rows(scene, 'electric_receipts')))
        self.assert_audit()

    def test_tight_second_cap_rejects_whole_order_without_effects(self):
        scene = 'curtail-reject'
        self.open_scene(scene)
        order = dispatch_order(scene, 'tight', rates=[[1], [2], [1]],
                               power_limits=[2, 3, 6], total_power_limit=20)
        response = self.submit('gas', 'execute', order)
        self.assertEqual('rejected', response['status'])
        self.assertEqual(['no_feasible_dispatch_trajectory'], response['reasons'])
        self.assertIn('power_limit_exceeded', response['evidence']['failures'])
        for table in ('gas_intervals', 'machine_intervals', 'electric_receipts', 'thermal_transfers'):
            self.assertEqual({}, self.rows(scene, table))
        cave = self.rows(scene, 'caverns')['cave']
        self.assertEqual((Fraction(100), Fraction(75)), (cave['mass'], cave['pressure']))
        layer = self.rows(scene, 'heat_layers')['high']
        self.assertEqual(Fraction(284000), layer['temperature'])
        # The rejected request remains queryable as a handover record.
        with closing(store.connect(self.path)) as db:
            events = db.execute("SELECT result FROM events WHERE scene=? AND request_key='tight'",
                                (scene,)).fetchall()
        self.assertEqual(1, len(events))
        self.assertEqual('rejected', json.loads(events[0][0])['status'])
        self.assert_audit()

    def test_default_policy_preserves_recoverable_heat(self):
        scene = 'curtail-policy'
        self.open_scene(scene)
        response = self.submit('gas', 'execute', dispatch_order(scene, 'policy'))
        self.assertEqual('ok', response['status'], response)
        result = response['result']
        # The early-release path (2,2,0) uses 8 kJ / 4 kJ heat; the heat-preserving
        # path (1,1,2) uses 6 kJ / 12 kJ heat. Minimum electricity is the primary rule.
        self.assertEqual([Fraction(1), Fraction(1), Fraction(2)], result['rates'])
        self.assertEqual(Fraction(6), result['total_electric'])
        self.assertEqual(Fraction(12), result['total_heat_gross'])
        self.assertEqual(Fraction(12), result['total_heat_layer'])
        self.assertEqual(13, result['finished_at'])
        self.assertEqual(Fraction(104), result['cavern_after']['mass'])
        layer = self.rows(scene, 'heat_layers')['high']
        self.assertEqual(Fraction(285200), layer['temperature'])
        self.assertEqual(3, len(self.rows(scene, 'electric_receipts')))
        self.assert_audit()

    def test_per_second_cap_distinguishes_cross_cell_from_whole_cell_power(self):
        # At the last second the rate-1 path stays fully in the high cell (6 kJ)
        # while rate 2 crosses back across the boundary (4 kJ); a 4 kJ per-second
        # cap is feasible only with the cross-cell split.
        scene = 'curtail-rank'
        self.open_scene(scene)
        order = dispatch_order(scene, 'rank', rates=[[1], [2], [1, 2]],
                               power_limits=[6, 6, 4], total_power_limit=20)
        response = self.submit('gas', 'execute', order)
        self.assertEqual('ok', response['status'], response)
        self.assertEqual([Fraction(1), Fraction(2), Fraction(2)],
                         [Fraction(value) for value in response['result']['rates']])
        self.assertEqual(13, response['result']['finished_at'])
        self.assertEqual(Fraction(7), response['result']['total_electric'])
        self.assert_audit()

    def test_layer_headroom_caps_delivered_heat_and_spills_rest(self):
        scene = 'curtail-spill'
        self.open_scene(scene, layer_max=285000)
        order = dispatch_order(scene, 'spill', min_layer_heat=10)
        response = self.submit('gas', 'execute', order)
        self.assertEqual('ok', response['status'], response)
        result = response['result']
        self.assertEqual(Fraction(12), result['total_heat_gross'])
        self.assertEqual(Fraction(10), result['total_heat_layer'])
        self.assertEqual(Fraction(2), result['total_heat_spilled'])
        layer = self.rows(scene, 'heat_layers')['high']
        self.assertEqual(Fraction(285000), layer['temperature'])
        transfers = self.rows(scene, 'thermal_transfers')
        self.assertEqual(Fraction(2), sum(row['spilled'] for row in transfers.values()))
        self.assertTrue(all(row['spill_account'] == 'ambient'
                            for row in transfers.values() if row['spilled']))
        self.assert_audit()

    def test_insufficient_headroom_against_minimum_heat_rejects(self):
        scene = 'curtail-headroom'
        self.open_scene(scene, layer_max=284900)
        order = dispatch_order(scene, 'headroom', min_layer_heat=10)
        response = self.submit('gas', 'execute', order)
        self.assertEqual('rejected', response['status'])
        self.assertEqual(['no_feasible_dispatch_trajectory'], response['reasons'])
        self.assertIn('min_layer_heat', response['evidence']['failures'])
        self.assertEqual({}, self.rows(scene, 'thermal_transfers'))
        cave = self.rows(scene, 'caverns')['cave']
        self.assertEqual(Fraction(100), cave['mass'])
        self.assert_audit()

    def test_missing_curve_cell_drops_only_the_offending_trajectory(self):
        curves = curtail_curves()
        # Remove the rate-2 high-ratio cell and make rate 2 cheap elsewhere: the
        # early (2,2,0) path would save power but crosses 1.53 at 2 kg/s into the
        # missing cell, so it is discarded while rate-1 trajectories remain valid.
        curves[0]['cells'] = [
            dict(cell, electric=1) if cell['rate_index'] == 2 else cell
            for cell in curves[0]['cells']
            if not (cell['ratio_index'] == 1 and cell['rate_index'] == 2)]
        scene = 'curtail-missing-cell'
        self.open_scene(scene, curves=curves)
        # The rate-2 high cell is missing: any second that crosses 1.53 at 2 kg/s
        # is unusable, but trajectories crossing at 1 kg/s stay bookable. The
        # selected path starts with rate 2, then crosses at rate 1.
        order = dispatch_order(scene, 'missing', rates=[[0, 2], [1, 2], [1, 2]],
                               power_limits=[6, 6, 6], total_power_limit=20)
        response = self.submit('gas', 'execute', order)
        self.assertEqual('ok', response['status'], response)
        self.assertEqual([Fraction(2), Fraction(1), Fraction(1)],
                         [Fraction(value) for value in response['result']['rates']])
        intervals = self.rows(scene, 'machine_intervals')
        self.assertTrue(all(max(cell[0] for cell in row['cells']) <= 1 for row in intervals.values()))
        self.assertTrue(all(1 not in cell or cell[1] != 2
                            for row in intervals.values() for cell in row['cells']))
        self.assert_audit()

    def test_reopen_then_withdraw_uses_preserved_heat_grade(self):
        scene = 'curtail-reopen'
        self.open_scene(scene)
        injected = self.submit('gas', 'execute', dispatch_order(scene, 'reopen'))
        self.assertEqual('ok', injected['status'])
        self.assertEqual(Fraction(285200), injected['result']['layer_after']['temperature'])
        original_power = sum(row['energy'] for row in self.rows(scene, 'electric_receipts').values())
        self.assertEqual(Fraction(6), original_power)
        # Close and reopen the ledger: all projections must come from persisted rows.
        with closing(store.connect(self.path)) as db:
            reopened = store.Ledger(db, scene, 0)
            self.assertEqual(Fraction(104), reopened.rows('caverns')['cave']['mass'])
            self.assertEqual(Fraction(285200), reopened.rows('heat_layers')['high']['temperature'])
        withdraw = {
            'scene': scene, 'request_key': 'take-back', 'action': 'withdraw', 'cavern': 'cave',
            'work': 'work-take-back', 'source': 'meter-take-back', 'destination': 'outlet',
            'layer': 'high', 'start': 13, 'end': 14, 'mass': 1,
        }
        response = self.submit('gas', 'execute', withdraw)
        self.assertEqual('ok', response['status'], response)
        cave = self.rows(scene, 'caverns')['cave']
        self.assertEqual(Fraction(103), cave['mass'])
        layer = self.rows(scene, 'heat_layers')['high']
        self.assertEqual(Fraction(285100), layer['temperature'])
        # Compression receipts from the dispatch stay untouched.
        electric = self.rows(scene, 'electric_receipts')
        self.assertEqual(Fraction(6), sum(
            row['energy'] for key, row in electric.items() if key.startswith('work-reopen:')))
        self.assertIn('work-take-back', electric)
        self.assert_audit()

    def test_early_finishing_path_would_fail_the_heat_grade_withdrawal(self):
        # The (2,2,0) trajectory leaves the layer at 284400 mK, below the 285000 mK
        # withdrawal minimum; force that path via tight limits and assert the
        # subsequent ordinary withdrawal is rejected while gas balances stay intact.
        scene = 'curtail-grade'
        self.open_scene(scene)
        order = dispatch_order(scene, 'grade', rates=[[2], [2], [0]],
                               power_limits=[6, 6, 6], total_power_limit=20)
        injected = self.submit('gas', 'execute', order)
        self.assertEqual('ok', injected['status'])
        self.assertEqual(Fraction(284400), injected['result']['layer_after']['temperature'])
        withdraw = {
            'scene': scene, 'request_key': 'take-back', 'action': 'withdraw', 'cavern': 'cave',
            'work': 'work-take-back', 'source': 'meter-take-back', 'destination': 'outlet',
            'layer': 'high', 'start': 12, 'end': 13, 'mass': 1,
        }
        response = self.submit('gas', 'execute', withdraw)
        self.assertEqual('rejected', response['status'])
        self.assertIn('layer_temperature', response['reasons'])
        self.assertEqual(Fraction(104), self.rows(scene, 'caverns')['cave']['mass'])
        self.assertEqual(Fraction(284400), self.rows(scene, 'heat_layers')['high']['temperature'])
        self.assertNotIn('work-take-back', self.rows(scene, 'electric_receipts'))
        self.assert_audit()

    def test_zero_rate_second_is_an_idle_window_without_entries(self):
        scene = 'curtail-idle'
        self.open_scene(scene)
        # A 1 kJ cap on the first second forbids every flowing rate there; only
        # the explicitly listed zero rate is allowed, so injection stands idle and
        # continues in the remaining two seconds.
        order = dispatch_order(scene, 'idle', rates=[[0, 1], [0, 1, 2], [0, 1, 2]],
                               power_limits=[1, 6, 6], total_power_limit=20)
        response = self.submit('gas', 'execute', order)
        self.assertEqual('ok', response['status'], response)
        result = response['result']
        self.assertEqual([Fraction(0), Fraction(2), Fraction(2)],
                         [Fraction(value) for value in result['rates']])
        self.assertEqual([11, 12], [sec['second'] for sec in result['per_second']])
        self.assertEqual(2, len(self.rows(scene, 'gas_intervals')))
        self.assertEqual(2, len(self.rows(scene, 'machine_intervals')))
        self.assert_audit()

    def test_boundary_endpoint_contact_has_no_zero_mass_charge(self):
        # Ending a second exactly on ratio 1.53 must charge the low cell only;
        # the high cell is a zero-mass contact and is not billed.
        scene = 'curtail-boundary'
        self.open_scene(scene)
        # At 2 kg/s the first second ends at mass 102, pressure 76.5 = 1.53 * 50,
        # exactly on the boundary while the whole second stays below it.
        order = dispatch_order(scene, 'boundary', rates=[[2], [1], [1]],
                               power_limits=[6, 6, 6], total_power_limit=20)
        response = self.submit('gas', 'execute', order)
        self.assertEqual('ok', response['status'], response)
        boundary_second = response['result']['per_second'][0]
        self.assertEqual(Fraction('76.5'), boundary_second['pressure_after'])
        self.assertEqual([{'cell': [0, 2], 'mass': Fraction(2)}],
                         boundary_second['cell_mass'])
        self.assertEqual(Fraction(6), boundary_second['electric'])
        self.assert_audit()

    def test_curve_revision_is_taken_at_each_second_start(self):
        scene = 'curtail-revision'
        self.open_scene(scene)
        first = dispatch_order(scene, 'revision-one', start=2, end=4,
                               rates=[[1], [1]], power_limits=[20, 20],
                               total_power_limit=100, target=2)
        response_one = self.submit('gas', 'execute', first)
        self.assertEqual('ok', response_one['status'], response_one)
        self.assertEqual(['v1', 'v1'],
                         [sec['curve_revision'] for sec in response_one['result']['per_second']])
        revision_two = {
            'machine': 'machine', 'direction': 'inject', 'revision': 'v2', 'at': 4,
            'ratios': [1, '1.53', 2], 'rates': [0, 1, 2, 3],
            'cells': [
                {'ratio_index': 0, 'rate_index': 1, 'electric': 9, 'heat': 5},
                {'ratio_index': 1, 'rate_index': 1, 'electric': 9, 'heat': 5},
                {'ratio_index': 0, 'rate_index': 2, 'electric': 9, 'heat': 1},
                {'ratio_index': 1, 'rate_index': 2, 'electric': 9, 'heat': 1}],
            'action': 'curve', 'scene': scene, 'request_key': 'curve-v2',
        }
        self.assertEqual('ok', self.submit('thermal', 'execute', revision_two)['status'])
        second = dispatch_order(scene, 'revision-two', start=4, end=6,
                                rates=[[1], [1]], power_limits=[20, 20],
                                total_power_limit=100, target=2)
        response_two = self.submit('gas', 'execute', second)
        self.assertEqual('ok', response_two['status'], response_two)
        seconds = response_two['result']['per_second']
        self.assertEqual(['v2', 'v2'], [sec['curve_revision'] for sec in seconds])
        self.assertEqual(Fraction(9), seconds[0]['electric'])
        self.assertEqual(Fraction(9), seconds[1]['electric'])
        self.assert_audit()

    def test_legacy_injection_still_settles_one_whole_interval_cell(self):
        scene = 'curtail-legacy'
        self.open_scene(scene)
        inject = {
            'scene': scene, 'request_key': 'plain', 'action': 'inject', 'cavern': 'cave',
            'work': 'work-plain', 'source': 'meter-plain', 'source_account': 'external-feed',
            'layer': 'high', 'start': 10, 'end': 11, 'mass': 1, 'temperature': 300000,
        }
        response = self.submit('gas', 'execute', inject)
        self.assertEqual('ok', response['status'], response)
        machine = self.rows(scene, 'machine_intervals')['work-plain']
        self.assertEqual([0, 1], machine['cell'])
        self.assertNotIn('cell_parts', machine)
        self.assert_audit()

    def test_cli_query_and_audit_expose_dispatch_receipt(self):
        import subprocess

        scene = 'curtail-cli'
        self.open_scene(scene)
        self.assertEqual('ok', self.submit('gas', 'execute', dispatch_order(scene, 'cli'))['status'])
        query = subprocess.run([sys.executable, '-B', '-m', 'cavernledger', '--db', str(self.path),
                                'gas', 'query', '--scene', scene, '--object', 'cave',
                                '--start', '0', '--end', '100'],
                               cwd=ROOT, capture_output=True, text=True, check=True)
        payload = json.loads(query.stdout)
        self.assertEqual('ok', payload['status'])
        requests = [event['request']['data']['request_key'] for event in payload['events']]
        self.assertIn('cli', requests)
        dispatch_event = next(event for event in payload['events']
                              if event['request']['data']['request_key'] == 'cli')
        self.assertEqual('ok', dispatch_event['response']['status'])
        self.assertEqual(Fraction(6), store.exact(
            dispatch_event['response']['result'])['total_electric'])
        self.assertIn('work-cli:00', payload['projection']['gas_intervals'])
        audit_run = subprocess.run([sys.executable, '-B', '-m', 'cavernledger',
                                    '--db', str(self.path), 'audit'],
                                   cwd=ROOT, capture_output=True, text=True, check=True)
        self.assertEqual('ok', json.loads(audit_run.stdout)['status'])


if __name__ == '__main__':
    unittest.main()
