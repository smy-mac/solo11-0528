"""Batch heat-layer promises for linked deliveries (regression cases).

Run with ``python3 -B -m unittest tests.test_delivery``.
"""

import json
import tempfile
import unittest
from contextlib import closing
from fractions import Fraction
from pathlib import Path

from cavernledger import audit, store

ROOT = Path(__file__).resolve().parents[1]
SCENE = 'linked-heat-batch'
A = {'start': 2, 'end': 6, 'mass': 4}
B = {'start': 10, 'end': 18, 'mass': 4}


def opening(temperature_high=300000, temperature_low=295000, minimum='296000'):
    injection = {'machine': 'machine', 'direction': 'inject', 'revision': 'v1', 'at': 0,
                 'ratios': [1, '1.48', 3], 'rates': [0, 1, 2],
                 'cells': [{'ratio_index': i, 'rate_index': j, 'electric': 10, 'heat': 8}
                           for i in (0, 1) for j in (0, 1)]}
    return {
        'mode': 'linked', 'cavern': {
            'id': 'cave', 'source': 'opening-cave', 'V': 100, 'R': '0.25', 'cv': 1,
            'mass': 100, 'temperature': 300000, 'pressure_min': 60, 'pressure_max': 100,
            'temperature_min': 280000, 'temperature_max': 330000,
            'inject_rate': 2, 'withdraw_rate': 2, 'pressure_rate': 1,
            'pressure_tolerance': 1, 'temperature_tolerance': 1000,
        }, 'well': {
            'id': 'well', 'source': 'opening-well', 'tubing': 'tubing', 'outer_region': 'outside',
            'annulus': 'annulus', 'external': 'external', 'unlocated': 'unlocated',
            'drop_limit': '0.1', 'rise_limit': 3,
        }, 'layers': {
            'high': {'id': 'high', 'source': 'opening-high', 'capacity': 10,
                     'temperature': temperature_high, 'minimum': 280000, 'maximum': 320000},
            'low': {'id': 'low', 'source': 'opening-low', 'capacity': 10,
                    'temperature': temperature_low, 'minimum': 255000, 'maximum': 315000},
        }, 'machine': 'machine', 'low_pressure': 50, 'outlet_pressure': 50,
        'curves': [injection, {
            'machine': 'machine', 'direction': 'withdraw', 'revision': 'v1', 'at': 0,
            'ratios': [1, '1.48', 3], 'rates': [0, 1, 2],
            'cells': [
                {'ratio_index': 0, 'rate_index': 0, 'electric': 20, 'heat': 15, 'minimum': '296000'},
                {'ratio_index': 0, 'rate_index': 1, 'electric': 20, 'heat': 15, 'minimum': 288000},
                {'ratio_index': 1, 'rate_index': 0, 'electric': 20, 'heat': 15, 'minimum': 288000},
                {'ratio_index': 1, 'rate_index': 1, 'electric': 20, 'heat': 15, 'minimum': 288000},
            ],
        }],
        'scene': SCENE, 'request_key': 'opening',
    }


def application(key, segments):
    return {'action': 'delivery', 'delivery': key, 'segments': segments,
            'scene': SCENE, 'request_key': key}


def segment(name, window, allow=('high', 'low')):
    return {'name': name, 'window_start': window['start'], 'window_end': window['end'],
            'mass': window['mass'], 'allowed_layers': list(allow), 'destination': 'outlet'}


def accept_well(self):
    for tag in ('inner', 'outer'):
        self.ok('well', 'execute', {'well': 'well', 'source': f'{tag}-closed', 'at': 0,
                                    'generation': 1, 'barrier': tag, 'position': 'closed',
                                    'action': 'position', 'request_key': f'{tag}-closed'})
    for tag, at in (('s', 0), ('e', 1)):
        self.ok('well', 'execute', {'well': 'well', 'source': f'test-{tag}', 'at': at,
                                    'region': 'annulus', 'pressure': 10, 'generation': 1,
                                    'action': 'sample', 'request_key': f'test-{tag}'})
    self.ok('well', 'execute', {'well': 'well', 'source': 'test', 'start': 0, 'end': 1,
                                'region': 'tubing', 'tubing_start': 100, 'tubing_end': 100,
                                'annulus_start': 'test-s', 'annulus_end': 'test-e',
                                'collected': 0, 'action': 'test', 'request_key': 'test'})
    self.ok('well', 'execute', {'well': 'well', 'source': 'approve', 'at': 1, 'generation': 1,
                                'test': 'test', 'action': 'approve', 'request_key': 'approve'})
    for tag in ('inner', 'outer'):
        self.ok('well', 'execute', {'well': 'well', 'source': f'open-{tag}', 'at': 1,
                                    'generation': 1, 'barrier': tag, 'position': 'open',
                                    'action': 'position', 'request_key': f'open-{tag}'})


class Batch(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'ledger.db'
        with closing(store.connect(self.path)) as db:
            store.initialize(db)
        self.ok('gas', 'register', opening())

    def submit(self, subsystem, command, data):
        return store.exact(store.submit(self.path, subsystem, command, data))

    def ok(self, subsystem, command, data):
        data = dict(data, scene=SCENE)
        result = store.submit(self.path, subsystem, command, data)
        self.assertEqual('ok', result['status'], (data, result))
        return store.exact(result)

    def rejected(self, subsystem, command, data):
        data = dict(data, scene=SCENE)
        result = store.submit(self.path, subsystem, command, data)
        self.assertEqual('rejected', result['status'], (data, result))
        return store.exact(result)

    def rows(self, table):
        with closing(store.connect(self.path)) as db:
            return store.Ledger(db, SCENE, 0).rows(table)

    def physical(self):
        return {table: self.rows(table) for table in (
            'caverns', 'gas_intervals', 'heat_layers', 'thermal_transfers', 'electric_receipts',
            'machine_intervals')}

    def usable(self):
        accept_well(self)

    def execute_segment(self, tag, segment_id, delivery_id, layer, start, end, mass):
        return self.ok('gas', 'execute', {
            'cavern': 'cave', 'start': start, 'end': end, 'mass': mass, 'work': f'work-{tag}',
            'source': f'meter-{tag}', 'destination': 'outlet', 'layer': layer,
            'delivery': delivery_id, 'segment': segment_id, 'action': 'withdraw',
            'request_key': f'{tag}', 'scene': SCENE})

    def test_accept_then_rearrange_batch(self):
        self.usable()
        a = self.ok('gas', 'execute', application('order-a', [segment('A', A)]))
        self.assertEqual('low', a['result']['arrangement'][0]['layer'])
        before = self.physical()
        b = self.ok('gas', 'execute', application('order-b', [segment('B', B)]))
        layers = {row['segment']: row['layer'] for row in
                  self.rows('delivery_allocations').values()}
        self.assertEqual({'A': 'low', 'B': 'high'}, layers)
        self.assertEqual(before, self.physical())

    def test_restricted_a_rejects_b(self):
        self.usable()
        self.ok('gas', 'execute', application('order-a', [segment('A', A, ('high',))]))
        before = self.physical()
        b = self.rejected('gas', 'execute', application('order-b', [segment('B', B)]))
        self.assertIn('delivery_batch_infeasible', b['reasons'])
        self.assertEqual('pending', self.rows('delivery_segments')['A']['status'])
        self.assertEqual(before, self.physical())

    def test_delivered_report_without_reference_is_refused(self):
        self.usable()
        self.ok('gas', 'execute', application('order-a', [segment('A', A)]))
        before = self.physical()
        response = self.rejected('gas', 'execute', {
            'cavern': 'cave', 'start': 2, 'end': 3, 'mass': 1, 'work': 'unreferenced',
            'source': 'meter-unreferenced', 'destination': 'outlet', 'layer': 'high',
            'action': 'withdraw', 'request_key': 'unreferenced'})
        self.assertIn('delivery_reference_required', response['reasons'])
        self.assertEqual(before, self.physical())

    def test_default_prefers_colder_sufficient_layer(self):
        # Only A is applied: the default arrangement uses the colder layer that
        # still meets the requirement, preserving the hotter temperature tier.
        self.usable()
        a = self.ok('gas', 'execute', application('order-a', [segment('A', A)]))
        self.assertEqual('low', a['result']['arrangement'][0]['layer'])
        self.assertIn('policy', a['result'])

    def test_preference_never_rejects_a_feasible_delivery(self):
        # The caller may declare the hotter layer.  Since the whole batch still
        # fits, the promise is accepted rather than refused by default taste.
        self.usable()
        a = self.ok('gas', 'execute', application(
            'order-a', [dict(segment('A', A), preferred_layer='high')]))
        self.assertEqual('high', a['result']['arrangement'][0]['layer'])
        executed = self.execute_segment('hot-a', 'A', 'order-a', 'high', A['start'], A['end'], A['mass'])
        self.assertEqual('ok', executed['status'])

    def test_hot_layer_report_strands_later_promise(self):
        # Both applications are accepted (A low, B high).  The A report declares
        # the hot layer; that is fine for A itself but leaves no layer able to
        # meet B's 296000 mK floor after the pressure drop, so it is refused.
        self.usable()
        self.ok('gas', 'execute', application('order-a', [segment('A', A)]))
        self.ok('gas', 'execute', application('order-b', [segment('B', B)]))
        refused = self.rejected('gas', 'execute', {
            'cavern': 'cave', 'start': A['start'], 'end': A['end'], 'mass': A['mass'],
            'work': 'hot-a', 'source': 'meter-hot-a', 'destination': 'outlet', 'layer': 'high',
            'delivery': 'order-a', 'segment': 'A', 'action': 'withdraw', 'request_key': 'hot-a'})
        self.assertEqual('rejected', refused['status'])
        self.assertIn('delivery_batch_infeasible', refused['reasons'])
        for name in ('A', 'B'):
            self.assertEqual('pending', self.rows('delivery_segments')[name]['status'])
        self.assertEqual(100, self.rows('caverns')['cave']['mass'])

    def test_ordinary_entry_cannot_bypass_promises(self):
        self.usable()
        self.ok('gas', 'execute', application('order-a', [segment('A', A)]))
        refused = self.rejected('gas', 'execute', {
            'cavern': 'cave', 'start': 4, 'end': 6, 'mass': 2, 'work': 'ordinary',
            'source': 'meter-ordinary', 'destination': 'outlet', 'layer': 'high',
            'action': 'withdraw', 'request_key': 'ordinary'})
        self.assertIn('delivery_reference_required', refused['reasons'])
        self.assertEqual('pending', self.rows('delivery_segments')['A']['status'])
        self.assertEqual(100, self.rows('caverns')['cave']['mass'])

    def test_abnormal_keeps_real_losses_and_marks_state(self):
        self.usable()
        self.ok('gas', 'execute', application('order-a', [segment('A', A)]))
        self.ok('gas', 'execute', application('order-b', [segment('B', B)]))
        loss = self.ok('gas', 'execute', {
            'cavern': 'cave', 'start': 4, 'end': 8, 'mass': 20, 'work': 'loss',
            'source': 'meter-loss', 'destination': 'outlet', 'action': 'abnormal',
            'direction': 'withdraw', 'request_key': 'loss'})
        self.assertEqual(20, loss['result']['mass'])
        self.assertFalse(loss['result']['violations'] == [])
        statuses = {name: row['status'] for name, row in self.rows('delivery_segments').items()}
        self.assertNotIn('completed', statuses)
        self.assertTrue(set(statuses.values()) <= {'pending', 'invalidated'})

    def test_curve_revision_refreshes_expected_arrangement(self):
        # A curve revision takes effect at its own business second; a later
        # promise whose window starts after it must be re-planned on the new
        # figures.  Here the revised floor leaves no layer able to serve B, so
        # the promise is explicitly invalidated rather than silently stale.
        self.usable()
        self.ok('gas', 'execute', application('order-a', [segment('A', A)]))
        self.ok('gas', 'execute', application('order-b', [segment('B', B)]))
        self.assertEqual('high', self.rows('delivery_allocations')['B']['layer'])
        self.ok('thermal', 'execute', {
            'machine': 'machine', 'direction': 'withdraw', 'revision': 'v2', 'at': 8,
            'ratios': [1, '1.48', 3], 'rates': [0, 1, 2],
            'cells': [{'ratio_index': i, 'rate_index': j, 'electric': 20, 'heat': 15,
                       'minimum': 301000} for i in (0, 1) for j in (0, 1)],
            'action': 'curve', 'request_key': 'curve-v2'})
        b_row = self.rows('delivery_segments')['B']
        self.assertEqual('invalidated', b_row['status'])
        self.assertIn('layer_temperature', b_row['invalidations'][-1]['causes'])
        self.assertEqual('invalidated', self.rows('deliveries')['order-b']['status'])
        a_row = self.rows('delivery_segments')['A']
        self.assertEqual('invalidated', a_row['status'])
        self.assertEqual('curve_revision', a_row['invalidations'][-1]['reason'])
        self.assert_audit()

    def assert_audit(self):
        self.assertEqual({'status': 'ok', 'differences': []}, audit.audit(self.path))


class Completion(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'ledger.db'
        with closing(store.connect(self.path)) as db:
            store.initialize(db)
        self.batch = Batch()
        self.batch.path = self.path
        self.batch.ok('gas', 'register', opening())
        self.clear_well()

    def submit(self, data):
        return store.exact(store.submit(self.path, 'gas', 'execute', dict(data, scene=SCENE)))

    def report(self, key, layer, start=None, end=None, mass=None, segment_id='A'):
        window = A if start is None else {'start': start, 'end': end, 'mass': mass}
        return self.submit({
            'cavern': 'cave', 'start': window['start'], 'end': window['end'],
            'mass': window['mass'], 'work': f'w-{key}', 'source': f'ms-{key}',
            'destination': 'outlet', 'layer': layer, 'action': 'withdraw',
            'delivery': 'order', 'segment': segment_id, 'request_key': key})

    def clear_well(self):
        self.batch.usable()

    def rows(self, table):
        with closing(store.connect(self.path)) as db:
            return store.Ledger(db, SCENE, 0).rows(table)

    def test_wrong_layer_report_leaves_batch_open(self):
        # Both promises are accepted on their expected layers (A low, B high).
        self.clear_well()
        self.batch.ok('gas', 'execute', application('order', [segment('A', A), segment('B', B)]))
        self.assertEqual({'A': 'low', 'B': 'high'}, {
            name: row['layer'] for name, row in self.rows('delivery_allocations').items()})
        before = {table: self.rows(table) for table in
                  ('caverns', 'heat_layers', 'electric_receipts')}
        refused = self.report('a-high', 'high')
        self.assertEqual('rejected', refused['status'])
        self.assertIn('delivery_batch_infeasible', refused['reasons'])
        for table, value in before.items():
            self.assertEqual(value, self.rows(table), table)
        for name in ('A', 'B'):
            self.assertEqual('pending', self.rows('delivery_segments')[name]['status'])
            self.assertIsNone(self.rows('delivery_segments')[name]['completion'])
        self.assertEqual('open', self.rows('deliveries')['order']['status'])

    def test_correct_reports_complete_batch_once(self):
        self.clear_well()
        self.batch.ok('gas', 'execute', application('order', [segment('A', A), segment('B', B)]))
        low = self.report('a-low', 'low')
        self.assertEqual('ok', low['status'])
        self.assertEqual('completed', self.rows('delivery_segments')['A']['status'])
        self.assertEqual('pending', self.rows('delivery_segments')['B']['status'])
        self.assertEqual('open', self.rows('deliveries')['order']['status'])
        replay = self.report('a-low', 'low')
        self.assertEqual(low, replay)
        second = self.report('b-high', 'high', start=B['start'], end=B['end'], mass=B['mass'],
                             segment_id='B')
        self.assertEqual('ok', second['status'])
        self.assertEqual('completed', self.rows('deliveries')['order']['status'])
        cave = self.rows('caverns')['cave']
        self.assertEqual((92, 69), (cave['mass'], cave['pressure']))
        layers = self.rows('heat_layers')
        self.assertEqual((294000, 289000), (layers['high']['temperature'], layers['low']['temperature']))
        power = self.rows('electric_receipts')
        self.assertEqual(160, sum(row['energy'] for row in power.values()))
        resend = self.report('b-high', 'high', start=B['start'], end=B['end'], mass=B['mass'],
                             segment_id='B')
        self.assertEqual(second, resend)
        self.assert_audit()

    def test_wrong_layer_report_replays_as_original_receipt(self):
        self.clear_well()
        self.batch.ok('gas', 'execute', application('order', [segment('A', A), segment('B', B)]))
        refused = self.report('a-high', 'high')
        self.assertEqual('rejected', refused['status'])
        self.assertEqual(refused, self.report('a-high', 'high'))
        self.assertEqual('rejected', self.report_with_low_key('a-high', 'high')['status'])
        self.assertEqual(100, self.rows('caverns')['cave']['mass'])
        self.assert_audit()

    def report_with_low_key(self, key, layer, segment_id='A'):
        return store.exact(store.submit(self.path, 'gas', 'execute', dict(
            self.report_payload(key, layer, segment_id), request_key='a-low-again')))

    def report_payload(self, key, layer, segment_id='A'):
        return {'cavern': 'cave', 'start': A['start'], 'end': A['end'], 'mass': A['mass'],
                'work': f'w-{key}', 'source': f'ms-{key}', 'destination': 'outlet',
                'layer': layer, 'action': 'withdraw', 'delivery': 'order',
                'segment': segment_id, 'request_key': key, 'scene': SCENE}

    def test_corrected_report_after_refusal(self):
        self.clear_well()
        self.batch.ok('gas', 'execute', application('order', [segment('A', A), segment('B', B)]))
        self.report('a-high', 'high')
        corrected = self.report('a-low', 'low')
        self.assertEqual('ok', corrected['status'])
        self.assertEqual('completed', self.rows('delivery_segments')['A']['status'])

    def test_delivery_identity_survives_reopen(self):
        self.clear_well()
        self.batch.ok('gas', 'execute', application('order', [segment('A', A), segment('B', B)]))
        with closing(store.connect(self.path)) as db:
            db.execute('PRAGMA wal_checkpoint(FULL)')
        reopened = Path(tempfile.mkdtemp()) / 'copy.db'
        import shutil
        shutil.copy(self.path, reopened)
        with closing(store.connect(reopened)) as db:
            book = store.Ledger(db, SCENE, 0)
            self.assertEqual({'A': 'low', 'B': 'high'},
                             {name: row['layer'] for name, row in book.rows('delivery_allocations').items()})
            self.assertEqual('open', book.rows('deliveries')['order']['status'])
        self.assert_audit()

    def assert_audit(self):
        self.assertEqual({'status': 'ok', 'differences': []}, audit.audit(self.path))
