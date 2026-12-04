"""Batch-aware heat-layer promises for linked gas deliveries.

A delivery application is accepted only when one heat-layer arrangement exists for
every outstanding withdrawal segment in the scene.  The default arrangement
principle is ``coldest_sufficient_layer_first``: at each segment, the coldest
layer that can still serve it is chosen, backtracking only when a later segment
would otherwise become impossible.  This preserves the hotter layer for the
segments whose pressure/rate cell demands it, while never rejecting a batch that
has some other complete arrangement.

The module stores three projections:

``deliveries``          one row per accepted application
``delivery_segments``   one row per named withdrawal segment (status, completion)
``delivery_allocations``one row per segment with the latest expected layer

Projection updates are side effects of the enclosing write transaction.  A real
event that must be recorded even though the batch no longer fits (abnormal work,
curve revisions, heat supplements) calls ``refresh``/``recheck(strict=False)``,
which records an explicit invalidated state with causes instead of raising.
"""

from fractions import Fraction

from . import thermal
from .store import Rejected, dump, ident, number, require, second

LIMIT = 8
POLICY = 'coldest_sufficient_layer_first'
POLICY_NOTE = ('coldest layer that satisfies the segment is preferred; layers are '
               'visited by ascending current temperature and the planner backtracks, '
               'so a complete arrangement is used whenever one exists')

APPLICATION_KEYS = ('delivery', 'application', 'delivery_id', 'application_id',
                    'order', 'commitment', 'promise')
SEGMENT_CONTAINERS = ('segments', 'pieces', 'parts', 'fragments', 'legs')
REFERENCE_KEYS = ('delivery', 'application', 'delivery_id', 'application_id',
                  'order', 'commitment')


def _first(data, names):
    for name in names:
        if name in data:
            return data[name]
    return None


def _binding(book):
    return book.scene_data()['binding']


def _names(book):
    binding = _binding(book)
    return {'high': binding['high'], 'low': binding['low']}


def canonical_layer(book, value):
    """Accept either a stratum name or a bound layer identifier."""
    names = _names(book)
    if value in names:
        return value
    for stratum, layer in names.items():
        if value == layer:
            return stratum
    raise Rejected('unknown_heat_layer')


def is_application(data):
    return _first(data, SEGMENT_CONTAINERS) is not None


def reference(data):
    for key in REFERENCE_KEYS:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value, _first(data, ('segment', 'segment_id', 'piece', 'part'))
    return None


def _segments(data):
    raw = _first(data, SEGMENT_CONTAINERS)
    if isinstance(raw, dict):
        items = list(raw.items())
    elif isinstance(raw, list) and raw:
        items = []
        for index, spec in enumerate(raw):
            require(isinstance(spec, dict), 'invalid_delivery_segment')
            name = _first(spec, ('segment', 'name', 'id', 'piece', 'part'))
            require(isinstance(name, str), 'named_delivery_segment_required')
            items.append((name, spec))
    else:
        require(False, 'delivery_segments_required')
    require(len(items) <= LIMIT, 'delivery_segment_limit')
    return items


def _window(spec):
    start = _first(spec, ('start', 'window_start', 'begin'))
    end = _first(spec, ('end', 'window_end', 'finish'))
    if (start is None or end is None) and isinstance(spec.get('window'), (list, tuple)):
        window = spec['window']
        require(len(window) == 2, 'invalid_delivery_window')
        start, end = window
    require(start is not None and end is not None, 'delivery_window_required')
    return second(start), second(end)


def _allowed(book, spec, data):
    value = _first(spec, ('layers', 'allowed_layers', 'allow_layers', 'layer_set', 'allowed', 'heat_layers'))
    if value is None:
        value = _first(data, ('layers', 'allowed_layers', 'allow_layers', 'layer_set', 'allowed', 'heat_layers'))
    require(value is not None, 'delivery_layers_required')
    if isinstance(value, str):
        value = [value]
    require(isinstance(value, list) and value, 'delivery_layers_required')
    allowed = []
    for item in value:
        stratum = canonical_layer(book, ident(item))
        if stratum not in allowed:
            allowed.append(stratum)
    return allowed


def _preferred(book, spec, data):
    value = _first(spec, ('preferred_layer', 'prefer', 'preferred'))
    if value is None:
        value = _first(data, ('preferred_layer', 'prefer', 'preferred'))
    return canonical_layer(book, ident(value)) if value is not None else None


def _destination(spec, data=None):
    value = _first(spec, ('destination', 'account', 'target'))
    if value is None and data is not None:
        value = _first(data, ('destination', 'account', 'target'))
    return ident(value) if value is not None else None


def _mass(spec):
    return number(_first(spec, ('mass', 'quantity', 'amount')), positive=True)


def _parse(book, data):
    """Return (application id, [segment dicts]) for a new application."""
    application = _first(data, APPLICATION_KEYS)
    if application is None:
        application = data.get('request_key')
    application = ident(application)
    assert application is not None
    segments = []
    for name, spec in _segments(data):
        name = ident(name)
        start, end = _window(spec)
        require(end > start, 'invalid_delivery_window')
        direction = _first(spec, ('direction', 'kind')) or data.get('direction', 'withdraw')
        require(direction == 'withdraw', 'delivery_withdrawal_only')
        segments.append({'id': name, 'delivery': application, 'direction': 'withdraw',
                         'start': start, 'end': end, 'mass': _mass(spec),
                         'allowed': _allowed(book, spec, data),
                         'preferred': _preferred(book, spec, data),
                         'destination': _destination(spec, data)})
    require(segments, 'delivery_segments_required')
    return application, segments


def _pending(book, include_invalidated=True):
    statuses = ('pending', 'invalidated') if include_invalidated else ('pending',)
    return [row for row in book.rows('delivery_segments').values() if row['status'] in statuses]


def _overlap(left, right):
    return left['start'] < right['end'] and right['start'] < left['end']


def _curve(book, machine, start):
    figures = [row for row in book.rows('curves').values()
               if row['machine'] == machine and row['direction'] == 'withdraw' and row['at'] <= start]
    require(bool(figures), 'missing_curve_revision')
    return max(figures, key=lambda row: (row['at'], row['seq']))


def _state(book):
    binding = _binding(book)
    cavern = book.get('caverns', binding['cavern'])
    layers = {}
    for stratum, layer_id in _names(book).items():
        layers[stratum] = book.get('heat_layers', layer_id)
    return {'mass': cavern['mass'], 'energy': cavern['energy'],
            'temperature': cavern['temperature'], 'config': cavern['config'],
            'frontier': book.scene_data()['frontier'], 'layers': layers}


def _pressure(cave):
    return cave['mass'] * cave['config']['R'] * cave['temperature'] / 1000 / cave['config']['V']


def _cave_failure(cave, segment):
    config = cave['config']
    mass = segment['mass']
    duration = segment['end'] - segment['start']
    if mass / duration > config['withdraw_rate']:
        return 'mass_rate'
    if cave['mass'] - mass <= 0:
        return 'positive_remaining_mass'
    before = _pressure(cave)
    after_mass = cave['mass'] - mass
    after = after_mass * config['R'] * cave['temperature'] / 1000 / config['V']
    if not config['pressure_min'] <= after <= config['pressure_max']:
        return 'pressure_bounds'
    if cave['temperature'] < config['temperature_min'] or cave['temperature'] > config['temperature_max']:
        return 'temperature_bounds'
    if abs(after - before) / duration > config['pressure_rate']:
        return 'pressure_rate'
    return None


def _advance(cave, mass):
    energy = cave['energy'] - mass * cave['config']['cv'] * cave['temperature'] / 1000
    return dict(cave, mass=cave['mass'] - mass, energy=energy)


def _layer_failure(layer, cell, heat):
    if layer['temperature'] < cell['minimum']:
        return 'layer_temperature'
    if layer['available'] < heat:
        return 'layer_heat_balance'
    return None


def _cooled(layer, heat):
    return dict(layer, temperature=layer['temperature'] - 1000 * heat / layer['capacity'],
                available=layer['available'] - heat)


def plan(book, segments, allow_passed=False, pinned=None):
    """Find one complete arrangement.  Returns (assignments, failures) where
    assignments is None when no arrangement exists."""
    pinned = pinned or {}
    state = _state(book)
    ordered = sorted(segments, key=lambda row: (row['start'], row['id']))
    failures = {}

    def note(segment_id, reason):
        failures.setdefault(segment_id, [])
        if reason not in failures[segment_id]:
            failures[segment_id].append(reason)

    def search(index, cave, layers, assignments):
        if index == len(ordered):
            return assignments
        segment = ordered[index]
        if segment['start'] < state['frontier'] and not allow_passed:
            note(segment['id'], 'delivery_window_passed')
            return None
        cave_reason = _cave_failure(cave, segment)
        if cave_reason:
            note(segment['id'], cave_reason)
            return None
        try:
            curve = _curve(book, _binding(book)['machine'], segment['start'])
        except Rejected as error:
            note(segment['id'], error.reasons[0] if error.reasons else 'missing_curve_revision')
            return None
        before = _pressure(cave)
        ratio = before / book.scene_data()['outlet_pressure']
        rate = segment['mass'] / (segment['end'] - segment['start'])
        i = thermal.axis_index(curve['axes'][0], ratio)
        j = thermal.axis_index(curve['axes'][1], rate)
        cell = curve['cells'].get(f'{i},{j}') if i is not None and j is not None else None
        if cell is None:
            note(segment['id'], 'missing_curve_cell')
            return None
        after_cave = _advance(cave, segment['mass'])
        heat = segment['mass'] * cell['heat']
        forced = pinned.get(segment['id'])
        if forced is not None:
            require(forced in segment['allowed'], 'delivery_layer_not_allowed')
        options = sorted(segment['allowed'],
                         key=lambda stratum: (layers[stratum]['temperature'], stratum))
        preferred = segment.get('preferred')
        if forced is not None:
            options = [forced]
        elif preferred in options:
            # A caller's preference is tried first; backtracking still guarantees
            # that a batch with any complete arrangement is accepted.
            options = [preferred] + [stratum for stratum in options if stratum != preferred]
        for stratum in options:
            layer = layers[stratum]
            layer_reason = _layer_failure(layer, cell, heat)
            if layer_reason:
                note(segment['id'], layer_reason)
                continue
            cooled = dict(layers)
            cooled[stratum] = _cooled(layer, heat)
            allocation = {
                'segment': segment['id'], 'delivery': segment['delivery'], 'layer': stratum,
                'layer_id': _names(book)[stratum], 'at': segment['start'],
                'pressure': before, 'ratio': ratio, 'rate': rate, 'cell': [i, j],
                'curve_revision': curve['revision'], 'temperature': layer['temperature'],
                'available': layer['available'], 'required_heat': heat,
                'after_temperature': cooled[stratum]['temperature'],
                'policy': POLICY, 'reason': POLICY_NOTE,
            }
            found = search(index + 1, after_cave, cooled, assignments + [allocation])
            if found is not None:
                return found
        return None

    result = search(0, {'mass': state['mass'], 'energy': state['energy'],
                        'temperature': state['temperature'], 'config': state['config']},
                    state['layers'], [])
    return result, failures


def _revision(book, record):
    return record.get('revision', 0) + 1


def _arrange(book, assignments, at):
    """Write the expected layer for every segment in an arrangement."""
    for allocation in assignments:
        segment = book.get('delivery_segments', allocation['segment'])
        segment = dict(segment, status='pending', planned_layer=allocation['layer'],
                       planned_layer_id=allocation['layer_id'], revision=_revision(book, segment),
                       arrangement={'layer': allocation['layer'], 'policy': POLICY,
                                    'reason': POLICY_NOTE}, at=at, seq=book.seq)
        book.put('delivery_segments', allocation['segment'], segment)
        book.put('delivery_allocations', allocation['segment'],
                 dict(allocation, seq=book.seq, revision=segment['revision']))
    _refresh(book, at)


def _refresh(book, at):
    for key, row in book.rows('deliveries').items():
        segments = [book.get('delivery_segments', name) for name in row['segments']]
        if all(segment['status'] == 'completed' for segment in segments):
            status = 'completed'
        elif any(segment['status'] == 'invalidated' for segment in segments):
            status = 'invalidated'
        else:
            status = 'open'
        reason = None
        if status == 'invalidated':
            reason = next((segment['invalidations'][-1].get('reason') for segment in segments
                           if segment.get('invalidations')), None)
        allocations = [book.get('delivery_allocations', name, False) for name in row['segments']]
        book.put('deliveries', key, dict(row, status=status, reason=reason, at=at,
                                          seq=book.seq,
                                          arrangement=[allocation for allocation in allocations
                                                       if allocation is not None]))


def invalidate(book, segments, reason, at, failures=None):
    for segment in segments:
        if segment['status'] == 'completed':
            continue
        history = list(segment.get('invalidations', []))
        detail = (failures or {}).get(segment['id'])
        history.append({'at': at, 'seq': book.seq, 'reason': reason,
                        'causes': detail if detail is not None else ['delivery_batch_infeasible']})
        row = dict(segment, status='invalidated', invalidations=history, at=at, seq=book.seq,
                   revision=_revision(book, segment))
        book.put('delivery_segments', segment['id'], row)
        allocation = book.get('delivery_allocations', segment['id'], False)
        if allocation is not None:
            book.put('delivery_allocations', segment['id'],
                     dict(allocation, feasible=False, reason=reason, at=at, seq=book.seq))
    _refresh(book, at)


def recheck(book, strict=True, reason='state_change', at=None, pinned=None):
    """Revalidate every outstanding promise against currently visible state.

    With strict=False a real event has already happened, so an impossible batch is
    recorded as an explicit invalidated state instead of raising.
    """
    if book.scene_data()['mode'] != 'linked':
        return True
    at = book.scene_data()['frontier'] if at is None else at
    pending = _pending(book, include_invalidated=False)
    if not pending:
        return True
    assignments, failures = plan(book, pending, allow_passed=True, pinned=pinned)
    if assignments is not None:
        _arrange(book, assignments, at)
        return True
    evidence = {'failures': failures, 'reason': reason}
    if strict and pending:
        raise Rejected('delivery_batch_infeasible', evidence=evidence)
    invalidate(book, pending, reason, at, failures)
    return False


def replan(book, strict=False, reason='state_change', at=None):
    """Legacy alias retained for explicit callers."""
    return recheck(book, strict=strict, reason=reason, at=at)


def refresh(book, reason='state_change', at=None):
    """Bring expected layers in line with newly visible state without failing.

    Used after curve revisions, heat supplements or accidental physical reports:
    the real event is already recorded, so an impossible batch is marked as
    explicitly invalidated rather than rejected.
    """
    return recheck(book, strict=False, reason=reason, at=at)


def submit(book, data):
    scene = book.scene_data()
    require(scene['mode'] == 'linked', 'linked_delivery_requires_linked_scene')
    binding = _binding(book)
    application, parsed = _parse(book, data)
    frontier = scene['frontier']
    for segment in parsed:
        require(segment['start'] >= frontier, 'delivery_window_in_past')
    existing = book.rows('delivery_segments')
    total = [row for row in existing.values() if row['status'] != 'completed']
    require(len(total) + len(parsed) <= LIMIT, 'delivery_segment_limit')
    require(all(not _overlap(left, right) for index, left in enumerate(parsed)
                for right in parsed[index + 1:]), 'delivery_segment_overlap')
    require(all(not _overlap(segment, row) for segment in parsed for row in total),
            'delivery_segment_overlap')
    require(all(name not in existing for name in (segment['id'] for segment in parsed)),
            'duplicate_delivery_segment')
    combined = total + parsed
    assignments, failures = plan(book, combined)
    if assignments is None:
        raise Rejected('delivery_batch_infeasible',
                       evidence={'failures': failures, 'policy': POLICY})
    # Acceptance changes no physical books and does not advance business time.
    book.put('deliveries', application, {
        'id': application, 'status': 'open', 'segments': [segment['id'] for segment in parsed],
        'request': dump(parsed), 'policy': POLICY, 'policy_note': POLICY_NOTE,
        'revision': 0, 'at': frontier, 'seq': book.seq,
    }, new=True)
    for segment in parsed:
        book.put('delivery_segments', segment['id'], dict(
            segment, status='pending', planned_layer=None, planned_layer_id=None, completion=None,
            invalidations=[], revision=0, at=frontier, seq=book.seq), new=True)
    _arrange(book, assignments, frontier)
    record = book.get('deliveries', application)
    return dict(record, remaining=sum(book.get('delivery_segments', name)['mass']
                                      for name in record['segments']
                                      if book.get('delivery_segments', name)['status'] == 'pending'))


def prepare(book, data, action, eager=True):
    """Validate a referenced actual segment before the physical books change."""
    ref = reference(data)
    if ref is None:
        if eager:
            raise Rejected('delivery_reference_required')
        return None
    application, segment_id = ref
    require(isinstance(segment_id, str) and segment_id.strip(), 'delivery_segment_required')
    delivery = book.get('deliveries', application)
    segment = book.get('delivery_segments', segment_id)
    require(segment['delivery'] == application, 'delivery_segment_binding')
    require(action == 'withdraw', 'delivery_withdrawal_only')
    start, end = second(data['start']), second(data['end'])
    require(start == segment['start'] and end == segment['end'], 'delivery_window_fixed')
    require(number(data['mass'], positive=True) == segment['mass'], 'delivery_mass_fixed')
    stratum = canonical_layer(book, ident(data['layer'])) if 'layer' in data else None
    require(stratum is not None, 'delivery_layer_required')
    require(stratum in segment['allowed'], 'delivery_layer_not_allowed')
    others = [row for row in _pending(book, include_invalidated=False) if row['id'] != segment_id]
    require(all(not (row['start'] <= start and start < row['end']) for row in others),
            'delivery_window_overlap')
    destination = _destination(data)
    if destination is None:
        destination = segment.get('destination')
    require(destination is not None, 'delivery_destination_required')
    return {'delivery': delivery, 'segment': segment, 'layer': stratum,
            'layer_id': _names(book)[stratum], 'destination': destination}


def prepare_layer(book, prepared, data):
    """Declared layer of a referenced segment, bindable by stratum or layer id."""
    return canonical_layer(book, ident(data['layer']))


def checked(book, data, action):
    """Return ordering facts for an ordinary interval, or None if no promise."""
    pending = _pending(book, include_invalidated=False)
    if not pending:
        return None
    start, end = second(data['start']), second(data['end'])
    earliest = min(row['start'] for row in pending)
    overlapping = [row['id'] for row in pending if start < row['end'] and row['start'] < end]
    return {'pending': pending, 'earliest': earliest, 'overlapping': overlapping,
            'precedes': end <= earliest}


def complete(book, prepared, work, record, electric, at, strict=True):
    segment = prepared['segment']
    completion = {'work': work, 'segment': segment['id'], 'delivery': segment['delivery'],
                  'layer': prepared['layer'], 'layer_id': prepared['layer_id'],
                  'mass': record['mass'], 'electric_energy': electric,
                  'start': record['start'], 'end': record['end'], 'at': at, 'seq': book.seq}
    row = dict(segment, status='completed', completion=completion,
               revision=_revision(book, segment), at=at, seq=book.seq)
    book.put('delivery_segments', segment['id'], row)
    allocation = book.get('delivery_allocations', segment['id'], False)
    if allocation is not None:
        book.put('delivery_allocations', segment['id'],
                 dict(allocation, completed=True, completion=completion, at=at, seq=book.seq))
    _refresh(book, at)
    if strict:
        # The completion must not leave another still-pending promise unreachable.
        recheck(book, strict=True, reason='supervening_change', at=at)
    return completion
