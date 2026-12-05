import json
import tempfile
import unittest
from contextlib import closing
from fractions import Fraction
from pathlib import Path

from cavernledger import audit, store
from cavernledger.transfer import POLICY

ROOT = Path(__file__).resolve().parents[1]
BASE = 'transfer-base'


def fixture(name):
    return json.loads((ROOT / 'fixtures' / f'{name}.json').read_text(encoding='utf8'))


def adjusted(steps, changes):
    """Copy the base fixture, changing opening registrations per cavern."""
    result = []
    for step in steps:
        step = json.loads(json.dumps(step))
        if step['command'] == 'register':
            name = step['data']['cavern']['id']
            for key, value in changes.get(name, {}).items():
                if key in step['data']['cavern']:
                    step['data']['cavern'][key] = value
                else:
                    step['data']['cavern'][key] = value
        result.append(step)
    return result


def original_segments():
    return [{'segment': 'ab', 'source': 'A', 'destination': 'B', 'mass': 4, 'duration': 4},
            {'segment': 'bc', 'source': 'B', 'destination': 'C', 'mass': 4, 'duration': 4}]


def ticket(scene='A', key='T', ticket_id='ticket-1', start=2, end=10, segments=None, **extra):
    data = {'scene': scene, 'request_key': key, 'ticket': ticket_id, 'start': start, 'end': end,
            'scenes': ['A', 'B', 'C'], 'segments': segments or original_segments()}
    data.update(extra)
    return data


class Transfer(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'ledger.db'
        with closing(store.connect(self.path)) as db:
            store.initialize(db)

    def steps(self, steps):
        for step in steps:
            data = step['data']
            result = store.submit(self.path, step['subsystem'], step['command'], data)
            self.assertEqual(step['expect'], result['status'], (data, result))
        return self

    def prepare(self, steps=None):
        return self.steps(steps or fixture(BASE))

    def transfer(self, data):
        return store.exact(store.submit(self.path, 'gas', 'transfer', data))

    def caverns(self, scene, name):
        with closing(store.connect(self.path)) as db:
            return store.Ledger(db, scene, 0).get('caverns', name)

    def rows(self, scene, table):
        with closing(store.connect(self.path)) as db:
            return store.Ledger(db, scene, 0).rows(table)

    def assert_audit(self):
        self.assertEqual({'status': 'ok', 'differences': []}, audit.audit(self.path))

    def test_default_order_maximizes_terminal_energy(self):
        self.prepare()
        response = self.transfer(ticket())
        self.assertEqual('ok', response['status'])
        receipt = response['result']
        self.assertEqual(POLICY, receipt['policy'])
        self.assertEqual(['ab', 'bc'], receipt['order'])
        self.assertEqual(Fraction(15640, 13), receipt['terminal_energy'])
        self.assertEqual({('ab', 'bc'): Fraction(15640, 13),
                          ('bc', 'ab'): Fraction(1200)}, {
            tuple(item['order']): item['terminal_energy'] for item in receipt['considered']})
        cave = self.caverns('C', 'C')
        self.assertEqual((Fraction(104), Fraction(369240, 13), Fraction(9231, 130),
                          Fraction(46155000, 169)),
                         (cave['mass'], cave['energy'], cave['pressure'], cave['temperature']))
        self.assertEqual(2, cave['version'])
        self.assert_audit()

    def test_entries_are_visible_on_both_ends_under_the_ticket(self):
        self.prepare()
        receipt = self.transfer(ticket())['result']
        expected = {('A', 'ab', 'out'), ('B', 'ab', 'in'), ('B', 'bc', 'out'), ('C', 'bc', 'in')}
        found = set()
        for scene in ('A', 'B', 'C'):
            for key, entry in self.rows(scene, 'gas_intervals').items():
                found.add((scene, entry['segment'], entry['role']))
                self.assertEqual(receipt['ticket'], entry['ticket'])
                self.assertEqual(receipt['policy'], entry['policy'])
                self.assertEqual(entry['key'], key)
                self.assertEqual(entry['mass'], 4)
                self.assertEqual(entry['before_version'], entry['after_version'] - 1)
        self.assertEqual(expected, found)
        segments = self.rows('A', 'transfer_segments')
        self.assertEqual({store.dump(['ticket-1', 'ab']), store.dump(['ticket-1', 'bc'])},
                         set(segments))
        self.assertEqual(['ab', 'bc'], [segments[key]['segment'] for key in sorted(segments)])
        for record in segments.values():
            self.assertEqual(receipt['policy'], record['policy'])

    def test_energy_handover_is_exact_across_different_heat_capacities(self):
        self.prepare(adjusted(fixture(BASE), {'C': {'cv': 2}}))
        response = self.transfer(ticket(scene='B', key='bc-only', ticket_id='cv-two',
                                        start=2, end=6, segments=[{'segment': 'bc', 'source': 'B',
                                                                   'destination': 'C', 'mass': 4, 'duration': 4}]))
        self.assertEqual('ok', response['status'])
        segment = self.rows('B', 'transfer_segments')[store.dump(['cv-two', 'bc'])]
        self.assertEqual(1200, segment['energy'])
        self.assertEqual(Fraction(28800), self.caverns('B', 'B')['energy'])
        cave = self.caverns('C', 'C')
        self.assertEqual((Fraction(55600), 2, Fraction(139, 2)),
                         (cave['energy'], cave['config']['cv'], cave['pressure']))
        self.assert_audit()

    def test_earliest_delivery_policy_is_repeatable_and_feeds_the_next_business(self):
        self.prepare()
        response = self.transfer(ticket(policy='earliest_delivery'))
        self.assertEqual(['bc', 'ab'], response['result']['order'])
        self.assertEqual('earliest_delivery', response['result']['policy'])
        self.assertEqual(Fraction(71), self.caverns('C', 'C')['pressure'])
        injection = dict(cavern='C', start=10, end=14, mass=4, temperature=300000, work='post',
                         source='meter-post', source_account='feed', layer='high', action='inject',
                         scene='C', request_key='post')
        accepted = store.submit(self.path, 'gas', 'execute', injection)
        self.assertEqual('ok', accepted['status'])
        self.assertEqual(Fraction(74), store.exact(accepted)['result']['after']['pressure'])
        self.assert_audit()

    def test_default_order_makes_the_same_injection_exceed_pressure(self):
        self.prepare()
        self.transfer(ticket())
        injection = dict(cavern='C', start=10, end=14, mass=4, temperature=300000, work='post',
                         source='meter-post', source_account='feed', layer='high', action='inject',
                         scene='C', request_key='post')
        rejected = store.submit(self.path, 'gas', 'execute', injection)
        self.assertEqual('rejected', rejected['status'])
        self.assertIn('pressure_bounds', rejected['reasons'])
        self.assertEqual(Fraction(9231, 130), self.caverns('C', 'C')['pressure'])
        self.assert_audit()

    def test_only_the_reverse_order_is_feasible_when_a_starts_lighter(self):
        self.prepare(adjusted(fixture(BASE), {'A': {'mass': 100}}))
        response = self.transfer(ticket())
        self.assertEqual('ok', response['status'])
        self.assertEqual(['bc', 'ab'], response['result']['order'])
        self.assert_audit()

    def test_only_the_forward_order_is_feasible_with_a_hot_opening_at_c(self):
        self.prepare(adjusted(fixture(BASE), {'C': {'temperature': 286000, 'pressure_max': 100}}))
        response = self.transfer(ticket())
        self.assertEqual('ok', response['status'])
        self.assertEqual(['ab', 'bc'], response['result']['order'])
        self.assert_audit()

    def test_rejected_ticket_leaves_everything_untouched(self):
        self.prepare()
        before = {scene: self.rows(scene, 'gas_intervals') for scene in ('A', 'B', 'C')}
        balances = {scene: self.caverns(scene, scene) for scene in ('A', 'B', 'C')}
        broken = ticket(key='broken', ticket_id='broken',
                        segments=[{'segment': 'ab', 'source': 'A', 'destination': 'B', 'mass': 4, 'duration': 4},
                                  {'segment': 'bc', 'source': 'B', 'destination': 'C', 'mass': 8, 'duration': 4}])
        response = self.transfer(broken)
        self.assertEqual('rejected', response['status'])
        self.assertIn('transfer_no_feasible_order', response['reasons'])
        for scene in ('A', 'B', 'C'):
            self.assertEqual(before[scene], self.rows(scene, 'gas_intervals'))
            self.assertEqual(balances[scene], self.caverns(scene, scene))
        self.assertEqual({}, self.rows('A', 'transfer_tickets'))
        self.assert_audit()

    def test_resend_and_conflict(self):
        self.prepare()
        first = self.transfer(ticket(key='original'))
        again = self.transfer(ticket(key='another-key'))
        self.assertEqual(first['result'], again['result'])
        self.assertEqual(Fraction(104), self.caverns('C', 'C')['mass'])
        conflicting = self.transfer(ticket(key='changed', segments=[dict(segment='ab', source='A',
                                    destination='B', mass=5, duration=4),
                                    {'segment': 'bc', 'source': 'B', 'destination': 'C',
                                     'mass': 4, 'duration': 4}]))
        self.assertEqual('conflict', conflicting['status'])
        self.assertIn('transfer_ticket_reused', conflicting['reasons'])
        self.assertEqual(first['result'], self.transfer(ticket(key='original'))['result'])
        self.assert_audit()

    def test_fault_at_receiver_blocks_the_later_ticket_atomically(self):
        self.prepare()
        self.transfer(ticket(ticket_id='old-ticket', key='old-ticket'))
        kept = {scene: (self.caverns(scene, scene), self.rows(scene, 'gas_intervals'),
                        self.rows(scene, 'transfer_segments')) for scene in ('A', 'B', 'C')}
        fault = dict(scene='C', request_key='fault', action='fault', well='wellC', source='fault-source',
                     at=10, incident='receiver-fault')
        self.assertEqual('ok', store.submit(self.path, 'well', 'execute', fault)['status'])
        later = ticket(key='later', ticket_id='later-ticket', start=11, end=19)
        response = self.transfer(later)
        self.assertEqual('rejected', response['status'])
        self.assertIn('transfer_no_feasible_order', response['reasons'])
        for scene in ('A', 'B', 'C'):
            self.assertEqual(kept[scene], (self.caverns(scene, scene), self.rows(scene, 'gas_intervals'),
                                           self.rows(scene, 'transfer_segments')))
        self.assertNotIn(store.dump(['later-ticket', 'ab']),
                         {key for scene in ('A', 'B') for key in self.rows(scene, 'gas_intervals')})
        self.assert_audit()

    def test_ticket_result_survives_reopening_the_database(self):
        self.prepare()
        first = self.transfer(ticket(ticket_id='persist', key='persist'))
        with closing(store.connect(self.path)) as db:
            self.assertEqual('ok', db.execute('PRAGMA integrity_check').fetchone()[0])
        again = self.transfer(ticket(ticket_id='persist', key='persist-resend'))
        self.assertEqual(first['result'], again['result'])
        self.assertEqual(Fraction(104), self.caverns('C', 'C')['mass'])
        self.assert_audit()


if __name__ == '__main__':
    unittest.main()
