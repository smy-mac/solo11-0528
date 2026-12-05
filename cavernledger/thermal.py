from .store import Rejected, ident, interval, number, require, second


def layer_state(layer, temperature):
    return dict(layer, temperature=temperature,
                available=layer['capacity'] * (temperature - layer['minimum']) / 1000,
                headroom=layer['capacity'] * (layer['maximum'] - temperature) / 1000)


def register(book, data, at):
    name = ident(data['id'])
    capacity, temperature, minimum, maximum = (number(data[key], positive=True) for key in
                                             ('capacity', 'temperature', 'minimum', 'maximum'))
    require(minimum <= temperature <= maximum and minimum < maximum, 'initial_layer_temperature')
    source = ident(data['source'])
    book.identity('opening', source)
    layer = book.stamp(capacity=capacity, minimum=minimum, maximum=maximum, source=source, version=1, at=at)
    return book.put('heat_layers', name, layer_state(layer, temperature), new=True)


def curve(book, data):
    machine, revision = ident(data['machine']), ident(data['revision'])
    action = data['direction']
    require(action in ('inject', 'withdraw'), 'machine_direction')
    at = second(data['at'])
    axes = [[number(value, minimum=minimum) for value in data[key]]
            for key, minimum in [('ratios', 1), ('rates', 0)]]
    for axis in axes:
        require(len(axis) >= 2 and all(a < b for a, b in zip(axis, axis[1:])), 'curve_axis_order')
    cells = {}
    for cell in data['cells']:
        i, j = cell['ratio_index'], cell['rate_index']
        require(type(i) is int and type(j) is int and 0 <= i < len(axes[0]) - 1
                and 0 <= j < len(axes[1]) - 1, 'curve_cell_index')
        key = f'{i},{j}'
        require(key not in cells, 'duplicate_curve_cell')
        cells[key] = {field: number(cell[field], minimum=0) for field in ('electric', 'heat')}
        if action == 'withdraw':
            cells[key]['minimum'] = number(cell['minimum'], positive=True)
    for registered in book.rows('curves').values():
        if registered['machine'] == machine and registered['direction'] == action:
            require(at >= registered['at'], 'curve_revision_time')
    from .store import dump
    return book.put('curves', dump([machine, action, revision]), book.stamp(machine=machine,
                    direction=action, revision=revision, at=at, axes=axes, cells=cells), new=True)


def axis_index(axis, value):
    for index, (left, right) in enumerate(zip(axis, axis[1:])):
        if left <= value < right or index == len(axis) - 2 and value == right:
            return index
    return None


def effective_curve(book, machine, action, start):
    figures = [row for row in book.rows('curves').values() if row['machine'] == machine and
               row['direction'] == action and row['at'] <= start]
    require(bool(figures), 'missing_curve_revision')
    return max(figures, key=lambda row: (row['at'], row['seq']))


def locate_cell(curve, ratio, rate):
    """Return (cell, [ratio_index, rate_index]); indices may be None off-axis."""
    i, j = (axis_index(axis, value) for axis, value in zip(curve['axes'], (ratio, rate)))
    if i is None or j is None:
        return None, [i, j]
    return curve['cells'].get(f'{i},{j}'), [i, j]


def settle(book, work, data, action, machine, layer_id, mass, high, low, gas_link=None):
    start, end = interval(data)
    require(high >= low > 0, 'machine_pressure_ratio')
    layer = book.get('heat_layers', layer_id)
    require(start >= layer['at'], 'layer_interval_overlap_or_old_start')
    if 'layer_version' in data:
        require(type(data['layer_version']) is int and data['layer_version'] == layer['version'], 'layer_version')
    curve = effective_curve(book, machine, action, start)
    require(data.get('curve_revision', curve['revision']) == curve['revision'], 'stale_curve_revision')
    for row in book.rows('machine_intervals').values():
        require(row['machine'] != machine or not (start < row['end'] and row['start'] < end), 'machine_interval_overlap')
    ratio, rate = high / low, mass / (end - start)
    cell, indices = locate_cell(curve, ratio, rate)
    require(cell is not None, 'missing_curve_cell')
    i, j = indices
    heat, electric = mass * cell['heat'], mass * cell['electric']
    spilling = number(0)
    if action == 'inject':
        net = min(heat, layer['headroom'])
        spilling = heat - net
    else:
        reasons = []
        if layer['temperature'] < cell['minimum']:
            reasons.append('layer_temperature')
        if layer['available'] < heat:
            reasons.append('layer_heat_balance')
        if reasons:
            raise Rejected(*reasons, evidence={
                'layer': layer_id, 'version': layer['version'],
                'available': layer['available'], 'required_heat': heat,
                'temperature': layer['temperature'], 'minimum_temperature': cell['minimum'],
                'curve_revision': curve['revision'], 'cell': [i, j],
            })
        net = -heat
    if gas_link is None:
        gas_link = work if book.get('gas_intervals', work, False) else None
    record = book.stamp(machine=machine, layer=layer_id, action=action, mass=mass,
                        start=start, end=end, high=high, low=low, ratio=ratio, rate=rate,
                        curve_revision=curve['revision'], cell=[i, j], source=data['source'],
                        gas_interval=gas_link)
    book.put('machine_intervals', work, record, new=True)
    book.put('electric_receipts', work, book.stamp(machine_interval=work,
             direction='consumed' if action == 'inject' else 'generated', energy=electric, at=end), new=True)
    transfer(book, work, layer_id, layer, net, end, machine_interval=work, gross=heat, spilled=spilling,
             spill_account=ident(data.get('spill_account', 'ambient')) if spilling else None)
    return record


def transfer(book, key, layer_id, layer, net, at, **fields):
    updated = layer_state(layer, layer['temperature'] + 1000 * net / layer['capacity'])
    book.put('heat_layers', layer_id, dict(updated, at=at, version=layer['version'] + 1, seq=book.seq))
    return book.put('thermal_transfers', key, book.stamp(layer=layer_id, net=net, at=at,
                    before_temperature=layer['temperature'], after_temperature=updated['temperature'],
                    **fields), new=True)


def supplement(book, data):
    layer_id, source = ident(data['layer']), ident(data['source'])
    at = second(data['at'])
    layer = book.get('heat_layers', layer_id)
    quantity = number(data['heat'], positive=True)
    require(at >= layer['at'], 'old_layer_event')
    require(quantity <= layer['headroom'], 'external_heat_capacity')
    book.identity('external_heat', source)
    book.advance(at)
    return transfer(book, 'external:' + source, layer_id, layer, quantity, at, source=source)
