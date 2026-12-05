"""Cross-scene gas transfer tickets.

A ticket moves gas between linked scenes.  Segments are laid head to tail
inside the ticket window.  The order written by the applicant is only a
list of jobs; the ledger selects one feasible permutation and posts the
whole ticket atomically.

Energy accounting is a direct hand-over: the energy removed from the
sending cavern is exactly the energy added to the receiving cavern.  It is
never recomputed from the receiving cavern's heat capacity.
"""

from itertools import permutations

from . import gas, well
from .store import Conflict, Rejected, dump, ident, number, require, second, validate_json

POLICY = 'max_terminal_energy'
POLICIES = ('max_terminal_energy', 'earliest_delivery')


def _field(data, *names):
    for name in names:
        if name in data:
            return data[name]
    raise ValueError('missing field: ' + names[0])


def _segment_field(segment, *names):
    return _field(segment, *names)


def _parse_ticket(book, data):
    ticket = ident(_field(data, 'ticket', 'ticket_id', 'id'))
    validate_json(data)
    signature = dump({key: value for key, value in data.items() if key != 'request_key'})
    previous = book.get('transfer_tickets', ticket, False)
    if previous is not None:
        if previous['signature'] != signature:
            raise Conflict('transfer_ticket_reused')
        return ticket, signature, previous['result'], None

    start = second(_field(data, 'start', 'window_start'))
    end = second(_field(data, 'end', 'window_end'))
    require(end > start, 'invalid_interval')

    raw_scenes = _field(data, 'scenes', 'participants', 'scene_ids')
    if not isinstance(raw_scenes, list):
        raise ValueError('scenes must be an array')
    scenes = []
    for item in raw_scenes:
        scenes.append(ident(item['id'] if isinstance(item, dict) else item))
    require(2 <= len(scenes) <= 3, 'two_or_three_scenes_required')
    require(len(set(scenes)) == len(scenes), 'distinct_scenes_required')

    raw_segments = _field(data, 'segments', 'transfers', 'legs', 'items')
    if not isinstance(raw_segments, list):
        raise ValueError('segments must be an array')
    require(1 <= len(raw_segments) <= 4, 'one_to_four_segments_required')
    segments = []
    names = set()
    for item in raw_segments:
        if not isinstance(item, dict):
            raise ValueError('segment must be an object')
        name = ident(_segment_field(item, 'segment', 'name', 'id'))
        require(name not in names, 'duplicate_segment')
        names.add(name)
        source = ident(_segment_field(item, 'source', 'from', 'source_scene', 'from_scene'))
        destination = ident(_segment_field(item, 'destination', 'to', 'destination_scene', 'to_scene'))
        mass = number(item['mass'], positive=True)
        duration = _segment_field(item, 'duration', 'seconds', 'duration_seconds', 'length')
        require(type(duration) is int and 0 < duration <= 10**9, 'invalid_segment_duration')
        segments.append({'segment': name, 'source_ref': source, 'destination_ref': destination,
                         'mass': mass, 'duration': duration})

    total = sum(segment['duration'] for segment in segments)
    require(total <= end - start, 'segments_outside_ticket_window')

    ledgers = {scene: (book if scene == book.scene else type(book)(book.db, scene, book.seq))
               for scene in scenes}
    rows, bindings, states, configs, wells = {}, {}, {}, {}, {}
    for scene in scenes:
        ledger = ledgers[scene]
        row = ledger.get('scenes', scene)
        require(row['mode'] == 'linked', 'transfer_requires_linked_scenes')
        require(start >= row['frontier'], 'scene_time_regression')
        binding = row['binding']
        cavern, well_id = binding['cavern'], binding['well']
        current = ledger.get('caverns', cavern)
        rows[scene], bindings[scene] = row, binding
        configs[scene] = current['config']
        states[scene] = {key: current[key] for key in ('mass', 'energy', 'temperature', 'pressure')}
        wells[scene] = ledger.get('well_strings', well_id)

    def resolve(reference, field):
        if reference in scenes:
            return reference
        for scene in scenes:
            if bindings[scene]['cavern'] == reference:
                return scene
        raise Rejected('segment_scene_binding')

    for segment in segments:
        segment['source'] = resolve(segment['source_ref'], 'source')
        segment['destination'] = resolve(segment['destination_ref'], 'destination')
        require(segment['source'] != segment['destination'], 'segment_scene_binding')
    return ticket, signature, None, {
        'start': start, 'end': end, 'scenes': scenes, 'segments': segments,
        'signature': signature, 'ledgers': ledgers, 'rows': rows,
        'bindings': bindings, 'states': states, 'configs': configs, 'wells': wells,
    }


def _violations(config, before, after, mass, duration, rate_key):
    reasons = []
    if not (config['temperature_min'] <= after['temperature'] <= config['temperature_max']):
        reasons.append('temperature_bounds')
    if not (config['pressure_min'] <= after['pressure'] <= config['pressure_max']):
        reasons.append('pressure_bounds')
    if mass / duration > config[rate_key]:
        reasons.append('mass_rate')
    if abs(after['pressure'] - before['pressure']) / duration > config['pressure_rate']:
        reasons.append('pressure_rate')
    return reasons


def _simulate(case, order):
    states = {scene: dict(state) for scene, state in case['states'].items()}
    versions = {scene: case['ledgers'][scene].get(
        'caverns', case['bindings'][scene]['cavern'])['version'] for scene in case['scenes']}
    cursor = case['start']
    trace = []
    for index, segment in enumerate(order):
        source, destination = segment['source'], segment['destination']
        start, end = cursor, cursor + segment['duration']
        gates = {}
        for scene in (source, destination):
            try:
                gates[scene] = well.gate(case['wells'][scene], start)
            except Rejected as error:
                return None, {'segment': segment['segment'], 'scene': scene, 'reasons': list(error.reasons)}
        source_before, destination_before = states[source], states[destination]
        energy = segment['mass'] * case['configs'][source]['cv'] \
            * source_before['temperature'] / 1000
        if source_before['mass'] - segment['mass'] <= 0:
            return None, {'segment': segment['segment'], 'reasons': ['positive_remaining_mass']}
        source_after = gas.state(case['configs'][source], source_before['mass'] - segment['mass'],
                                 source_before['energy'] - energy)
        destination_after = gas.state(case['configs'][destination],
                                      destination_before['mass'] + segment['mass'],
                                      destination_before['energy'] + energy)
        reasons = _violations(case['configs'][source], source_before, source_after,
                              segment['mass'], segment['duration'], 'withdraw_rate')
        reasons += _violations(case['configs'][destination], destination_before, destination_after,
                               segment['mass'], segment['duration'], 'inject_rate')
        if source_before['pressure'] < destination_before['pressure'] or \
                source_after['pressure'] < destination_after['pressure']:
            reasons.append('pressure_differential')
        if reasons:
            return None, {'segment': segment['segment'], 'reasons': reasons}
        source_version, destination_version = versions[source], versions[destination]
        trace.append({
            'segment': segment['segment'], 'order': index,
            'source_scene': source, 'destination_scene': destination,
            'source_cavern': case['bindings'][source]['cavern'],
            'destination_cavern': case['bindings'][destination]['cavern'],
            'start': start, 'end': end, 'mass': segment['mass'], 'energy': energy,
            'source_before': source_before, 'source_after': source_after,
            'destination_before': destination_before, 'destination_after': destination_after,
            'source_key': dump([case['ticket'], segment['segment'], 'out']),
            'destination_key': dump([case['ticket'], segment['segment'], 'in']),
            'source_before_version': source_version, 'source_after_version': source_version + 1,
            'destination_before_version': destination_version,
            'destination_after_version': destination_version + 1,
            'well_gate': gates,
        })
        states[source], states[destination] = source_after, destination_after
        versions[source] += 1
        versions[destination] += 1
        cursor = end
    return {'order': [segment['segment'] for segment in order], 'trace': trace,
            'states': states, 'versions': versions, 'end': cursor}, None


def _terminal_scenes(case):
    sources = {segment['source'] for segment in case['segments']}
    terminals = set(case['scenes']) - sources
    return terminals or set(case['scenes'])


def _terminal_energy(case, candidate):
    terminals = _terminal_scenes(case)
    return sum((row['energy'] for row in candidate['trace']
                if row['destination_scene'] in terminals), start=number(0))


def _select(case, policy=POLICY):
    feasible, attempts = [], []
    terminals = _terminal_scenes(case)
    for order in permutations(case['segments']):
        candidate, failure = _simulate(case, order)
        if candidate is None:
            attempts.append({'order': [segment['segment'] for segment in order], **failure})
            continue
        candidate['terminal_energy'] = _terminal_energy(case, candidate)
        candidate['first_terminal'] = min((row['start'] for row in candidate['trace']
                                           if row['destination_scene'] in terminals), default=case['end'])
        feasible.append(candidate)
    if not feasible:
        raise Rejected('transfer_no_feasible_order',
                       evidence={'ticket': case.get('ticket'), 'attempts': attempts})
    # The default is repeatable: the most energy into the caverns that never
    # send during the ticket wins.  Ties go to the earliest terminal delivery,
    # then to the lexicographic segment names.  "earliest_delivery" is the
    # documented alternative when the operator wants speed over heat.
    if policy == 'earliest_delivery':
        key = lambda candidate: (candidate['first_terminal'], -candidate['terminal_energy'],
                                 tuple(candidate['order']))
    else:
        key = lambda candidate: (-candidate['terminal_energy'], candidate['first_terminal'],
                                 tuple(candidate['order']))
    return min(feasible, key=key), feasible


def _state(row):
    return {key: row[key] for key in ('mass', 'energy', 'temperature', 'pressure')}


def execute(book, data):
    parsed = _parse_ticket(book, data)
    ticket, signature, previous, case = parsed
    if previous is not None:
        return previous
    case['ticket'] = ticket
    policy = _field(data, 'policy', 'order_policy') if ('policy' in data or 'order_policy' in data) else POLICY
    require(isinstance(policy, str) and policy in POLICIES, 'unknown_transfer_policy')
    chosen, feasible = _select(case, policy)
    scenes, ledgers = case['scenes'], case['ledgers']

    for row in chosen['trace']:
        for role, scene, cavern, before, after, before_version, after_version in (
                ('out', row['source_scene'], row['source_cavern'], row['source_before'],
                 row['source_after'], row['source_before_version'], row['source_after_version']),
                ('in', row['destination_scene'], row['destination_cavern'], row['destination_before'],
                 row['destination_after'], row['destination_before_version'],
                 row['destination_after_version'])):
            ledger = ledgers[scene]
            segment_key = dump([ticket, row['segment'], role])
            entry = {
                'ticket': ticket, 'segment': row['segment'], 'role': role,
                'key': segment_key,
                'cavern': cavern, 'source_scene': row['source_scene'], 'destination_scene': row['destination_scene'],
                'counterpart': row['destination_scene'] if role == 'out' else row['source_scene'],
                'order': row['order'], 'policy': policy,
                'start': row['start'], 'end': row['end'],
                'mass': row['mass'], 'energy': row['energy'],
                'delta_mass': -row['mass'] if role == 'out' else row['mass'],
                'delta_energy': -row['energy'] if role == 'out' else row['energy'],
                'before': before, 'after': after,
                'before_version': before_version, 'after_version': after_version,
            }
            ledger.put('gas_intervals', entry['key'], book.stamp(**entry), new=True)
            current = ledger.get('caverns', cavern)
            current.update(_state(after), at=row['end'], seq=book.seq, version=after_version)
            ledger.put('caverns', cavern, current)
        book.put('transfer_segments', dump([ticket, row['segment']]), book.stamp(**{
            'ticket': ticket, 'segment': row['segment'], 'order': row['order'],
            'source_scene': row['source_scene'], 'destination_scene': row['destination_scene'],
            'source_cavern': row['source_cavern'], 'destination_cavern': row['destination_cavern'],
            'start': row['start'], 'end': row['end'], 'mass': row['mass'], 'energy': row['energy'],
            'source_before': row['source_before'], 'source_after': row['source_after'],
            'destination_before': row['destination_before'], 'destination_after': row['destination_after'],
            'source_key': dump([ticket, row['segment'], 'out']),
            'destination_key': dump([ticket, row['segment'], 'in']),
            'policy': policy,
        }), new=True)

    receipt = {
        'ticket': ticket, 'scenes': list(scenes), 'start': case['start'], 'end': case['end'],
        'policy': policy, 'order': chosen['order'],
        'terminal_energy': chosen['terminal_energy'],
        'segments': [{key: row[key] for key in (
            'segment', 'order', 'source_scene', 'destination_scene', 'source_cavern', 'destination_cavern',
            'start', 'end', 'mass', 'energy', 'source_before', 'source_after',
            'destination_before', 'destination_after', 'well_gate')} for row in chosen['trace']],
        'final': {scene: {**dict(chosen['states'][scene]), 'version': chosen['versions'][scene]}
                  for scene in scenes},
        'considered': [{'order': candidate['order'],
                        'terminal_energy': candidate['terminal_energy']} for candidate in feasible],
    }
    book.put('transfer_tickets', ticket, {'signature': signature, 'result': receipt,
                                          'policy': policy, 'order': chosen['order'], 'seq': book.seq}, new=True)
    if book.scene not in scenes:
        book.advance(case['end'])
    for scene in scenes:
        ledgers[scene].advance(case['end'])
    return receipt
