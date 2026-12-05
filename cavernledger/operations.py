from fractions import Fraction

from . import gas, thermal, well
from .store import Conflict, Rejected, dump, ident, interval, number, require, second


def pick(data, *names):
    for name in names:
        if name in data:
            return data[name]
    raise KeyError(names[0])


def branch_layer(data, branch, *names):
    for name in names:
        if name in data:
            return ident(data[name])
    aliases = {
        'compression': ('compression', 'compress', 'compressor', 'inject', 'charge'),
        'expansion': ('expansion', 'expand', 'expander', 'withdraw', 'discharge'),
    }[branch]
    for container in ('branches', 'legs', 'layers'):
        node = data.get(container)
        if isinstance(node, dict):
            for key, value in node.items():
                if key == branch or key in aliases:
                    if isinstance(value, dict) and value.get('layer') is not None:
                        return ident(value['layer'])
                    if isinstance(value, str):
                        return ident(value)
    raise KeyError(names[0])


def register(book, subsystem, data):
    at, mode = second(data.get('at', 0)), data['mode']
    if mode not in ('independent', 'linked'):
        raise ValueError('invalid mode')
    current = book.get('scenes', book.scene, False)
    if mode == 'linked':
        require(current is None, 'scene_already_registered')
        require(subsystem == 'gas', 'linked_registration_requires_gas_entry')
        cavern, well_config = data['cavern'], data['well']
        layers = data['layers']
        require(len(layers) == 2 and set(layers) == {'high', 'low'}, 'two_named_layers_required')
        binding = {stratum: ident(layer['id']) for stratum, layer in layers.items()}
        require(binding['high'] != binding['low'], 'distinct_layers_required')
        binding.update(cavern=ident(cavern['id']), well=ident(well_config['id']), machine=ident(data['machine']))
        expansion_machine = (data.get('expansion_machine') or data.get('expansion_machine_id')
                             or data.get('expander') or data.get('expander_machine') or data.get('expansion'))
        nested_machines = data.get('machines')
        if expansion_machine is None and isinstance(nested_machines, dict):
            expansion_machine = (nested_machines.get('expansion') or nested_machines.get('expander')
                                 or nested_machines.get('withdraw'))
        if expansion_machine is not None:
            # Explicit independent expansion branch for signed bidirectional
            # reports; the original `machine` keeps all ordinary one-way binding.
            binding['expansion_machine'] = ident(expansion_machine)
        book.put('scenes', book.scene, {'mode': mode, 'frontier': at, 'binding': binding,
                  'low_pressure': number(data['low_pressure'], positive=True),
                  'outlet_pressure': number(data['outlet_pressure'], positive=True)})
        gas.register(book, cavern, at)
        well.register(book, well_config, at, linked=True)
        for layer in layers.values():
            thermal.register(book, layer, at)
        allowed_machines = {binding['machine']}
        if 'expansion_machine' in binding:
            allowed_machines.add(binding['expansion_machine'])
        for curve in data.get('curves', []):
            require(curve['machine'] in allowed_machines and second(curve['at']) >= at, 'curve_binding_or_time')
            thermal.curve(book, curve)
        return book.scene_data()
    if current is None:
        book.put('scenes', book.scene, {'mode': mode, 'frontier': at, 'subsystem': subsystem})
    else:
        require(current['mode'] == mode and current['subsystem'] == subsystem, 'scene_mode_or_owner')
        book.advance(at)
        table = {'gas': 'caverns', 'thermal': 'heat_layers', 'well': 'well_strings'}[subsystem]
        require(len(book.rows(table)) < (2 if subsystem == 'thermal' else 1), 'scene_object_limit')
    return {'gas': gas.register, 'thermal': thermal.register, 'well': well.register}[subsystem](book, data, at)


def plan_action(book, data):
    key, at = ident(data['job']), second(data['at'])
    book.advance(at)
    if data['action'] == 'plan':
        start, end = second(data['window_start']), second(data['window_end'])
        require(at <= start < end, 'invalid_plan_window')
        kind = data['direction']
        require(kind in ('inject', 'withdraw', 'bypass'), 'invalid_plan_direction')
        target = number(data['target'], positive=True)
        return book.put('plans', key, book.stamp(target=target, remaining=target, direction=kind,
                        start=start, end=end, at=at, revision=1, status='planned', segments=[]), new=True)
    plan = book.get('plans', key)
    require(plan['status'] == 'blocked', 'job_not_blocked')
    scene = book.scene_data()
    if scene['mode'] == 'linked':
        well.gate(book.get('well_strings', scene['binding']['well']), at)
    require(type(data['revision']) is int and data['revision'] == plan['revision'], 'stale_plan_revision')
    start, end = second(data['window_start']), second(data['window_end'])
    require(at <= start < end, 'invalid_plan_window')
    return book.put('plans', key, dict(plan, start=start, end=end, at=at, seq=book.seq,
                    revision=plan['revision'] + 1, status='partial' if plan['segments'] else 'planned'))


def apply_plan(book, data, action, work, record):
    if 'job' not in data:
        return []
    job = ident(data['job'])
    plan = book.get('plans', job)
    segment = ident(data['segment'])
    require(plan['direction'] == action and record['mass'] <= plan['remaining'], 'wrong_direction_or_plan_remaining')
    book.identity('job_segment', dump([job, segment]))
    reasons = []
    if type(data['revision']) is not int or data['revision'] != plan['revision']:
        reasons.append('stale_plan_revision')
    if not max(plan['start'], plan['at']) <= record['start'] < record['end'] <= plan['end']:
        reasons.append('outside_plan_window')
    if plan['status'] == 'blocked':
        reasons.append('job_blocked')
    remaining = plan['remaining'] - record['mass']
    status = 'completed' if remaining == 0 else ('blocked' if plan['status'] == 'blocked' else 'partial')
    book.put('plans', job, dict(plan, remaining=remaining, status=status, seq=book.seq,
             segments=plan['segments'] + [{'work': work, 'segment': segment, 'mass': record['mass']}]))
    record.update(job=job, segment=segment, plan_revision=data['revision'])
    return reasons


def actual_gas(book, data, scene, work):
    action = data['action']
    abnormal = action == 'abnormal'
    if abnormal:
        action = data['direction']
    require(action in ('inject', 'withdraw', 'bypass'), 'invalid_gas_direction')
    linked = scene['mode'] == 'linked'
    binding = scene.get('binding', {})
    cavern = ident(data['cavern'])
    if linked:
        require(cavern == binding['cavern'], 'cavern_binding')
    start, end = interval(data)
    if action == 'inject':
        account = ident(data['source_account'])
    else:
        account = ident(data['destination'])
    if 'source' not in data:
        require(False, 'missing_actual_source')
    current, record = gas.project(book, cavern, data, action)
    reasons = record['violations']
    if linked:
        record['well'] = binding['well']
        try:
            record['well_gate'] = well.gate(book.get('well_strings', binding['well']), start)
        except Rejected as error:
            reasons.extend(error.reasons)
    reasons.extend(apply_plan(book, data, action, work, record))
    if reasons and not abnormal:
        raise Rejected(*reasons, evidence=record)
    book.advance(end)
    record.update(source=ident(data['source']), account=account, abnormal=abnormal, work=work)
    if action == 'bypass' or abnormal:
        record['electric_energy'] = number(0)
    gas.commit(book, work, current, record)
    if linked and not abnormal and action != 'bypass':
        layer = ident(data['layer'])
        require(layer in (binding['high'], binding['low']), 'layer_binding')
        thermal.settle(book, work, data, action, binding['machine'], layer, record['mass'],
                       record['before']['pressure'], scene['low_pressure' if action == 'inject' else 'outlet_pressure'])
        record['machine_interval'] = work
        book.put('gas_intervals', work, record)
    return record


BIDIRECTIONAL_ACTIONS = {'bidirectional', 'bidirectional_settle', 'bidirectional-report',
                         'dual', 'dual_flow', 'dual-flow', 'dual_settle', 'dual-settle', 'combined',
                         'two-way', 'twoway', 'double_flow', 'joint_flow', 'joint', 'paired',
                         'simultaneous'}


def _affine_root(intercept, slope, target):
    if slope == 0:
        return None
    return (target - intercept) / slope


def plan_bidirectional(book, data, scene, current, start, end):
    """Find a replayable exact bypass split that passes gas and both machines.

    The bypass `b` is subtracted from both total-meter readings: compression
    mass c = inlet - b enters the cavern at the incoming-gas temperature,
    expansion mass e = outlet - b leaves at the segment-start cavern temperature.
    Every constraint is affine in b except curve-cell lookup (piecewise constant
    at rate-axis edges).  The boundary set therefore contains every axis edge,
    every gas/rate/balance root and every candidate point; endpoints and
    elementary-interval midpoints are evaluated exactly.  This keeps singleton
    feasible ranges (a heat balance pinning the cell to one point) discoverable
    instead of relying on fixed ratios or integer enumeration.
    """
    binding = scene['binding']
    duration = end - start
    inlet = number(pick(data, 'inlet_mass', 'inlet_total', 'inlet_mass_total', 'intake_mass',
                        'intake_total', 'inflow_mass', 'in_mass'), positive=True)
    outlet = number(pick(data, 'outlet_mass', 'outlet_total', 'outlet_mass_total', 'delivery_mass',
                         'delivery_total', 'outflow_mass', 'out_mass'), positive=True)
    inlet_temperature = number(pick(data, 'inlet_temperature', 'feed_temperature', 'inlet_temp',
                                   'incoming_temperature', 'temperature'), positive=True)
    bypass_max = number(pick(data, 'bypass_max', 'direct_max', 'bypass_cap', 'bypass_limit',
                             'max_bypass', 'bypass_upper', 'direct_limit'), minimum=0)
    compression_layer_id = branch_layer(data, 'compression', 'compression_layer', 'compress_layer',
                                       'compressor_layer', 'inject_layer')
    expansion_layer_id = branch_layer(data, 'expansion', 'expansion_layer', 'expand_layer',
                                       'expander_layer', 'withdraw_layer')
    require(compression_layer_id in (binding['high'], binding['low']), 'layer_binding')
    require(expansion_layer_id in (binding['high'], binding['low']), 'layer_binding')
    require(compression_layer_id != expansion_layer_id, 'distinct_branch_layers_required')
    compression_machine = binding['machine']
    expansion_machine = binding.get('expansion_machine')
    require(bool(expansion_machine), 'expansion_machine_not_bound')

    config = current['config']
    before = {key: current[key] for key in ('mass', 'energy', 'temperature', 'pressure')}
    mass0, energy0, pressure0 = before['mass'], before['energy'], before['pressure']
    temperature0_k = before['temperature'] / 1000
    inlet_temperature_k = inlet_temperature / 1000
    cv, gas_r, volume = config['cv'], config['R'], config['V']

    compression_curve = thermal.effective_curve(book, compression_machine, 'inject', start)
    expansion_curve = thermal.effective_curve(book, expansion_machine, 'withdraw', start)
    for machine in (compression_machine, expansion_machine):
        for row in book.rows('machine_intervals').values():
            require(row['machine'] != machine or not (start < row['end'] and row['start'] < end),
                    'machine_interval_overlap')

    # Both machines take the common segment-start cavern pressure as their high side.
    ratio_compression = pressure0 / scene['low_pressure']
    ratio_expansion = pressure0 / scene['outlet_pressure']
    ratio_index_compression = thermal.axis_index(compression_curve['axes'][0], ratio_compression)
    ratio_index_expansion = thermal.axis_index(expansion_curve['axes'][0], ratio_expansion)
    require(ratio_index_compression is not None, 'missing_curve_cell')
    require(ratio_index_expansion is not None, 'missing_curve_cell')

    compression_layer = book.get('heat_layers', compression_layer_id)
    expansion_layer = book.get('heat_layers', expansion_layer_id)
    require(start >= compression_layer['at'] and start >= expansion_layer['at'], 'layer_interval_overlap_or_old_start')
    expansion_available = (expansion_layer['capacity'] *
                            (expansion_layer['temperature'] - expansion_layer['minimum']) / 1000)

    # Combined cavern inventory as affine functions of bypass b.  Mass after is
    # independent of b because b cancels between the two meter deductions.
    mass_after = mass0 + inlet - outlet
    energy_intercept = energy0 + cv * (inlet * inlet_temperature_k - outlet * temperature0_k)
    energy_slope = cv * (temperature0_k - inlet_temperature_k)
    pressure_intercept = gas_r * energy_intercept / (volume * cv)
    pressure_slope = gas_r * energy_slope / (volume * cv)
    if mass_after > 0:
        temperature_intercept = 1000 * energy_intercept / (mass_after * cv)
        temperature_slope = 1000 * energy_slope / (mass_after * cv)
    else:
        temperature_intercept = temperature_slope = None

    points = {Fraction(0), bypass_max, inlet, outlet}
    for target, intercept, slope in (
            (config['pressure_min'], pressure_intercept, pressure_slope),
            (config['pressure_max'], pressure_intercept, pressure_slope),
            (pressure0 - config['pressure_rate'] * duration, pressure_intercept, pressure_slope),
            (pressure0 + config['pressure_rate'] * duration, pressure_intercept, pressure_slope)):
        root = _affine_root(intercept, slope, target)
        if root is not None:
            points.add(root)
    if temperature_intercept is not None:
        for target in (config['temperature_min'], config['temperature_max']):
            root = _affine_root(temperature_intercept, temperature_slope, target)
            if root is not None:
                points.add(root)
    points.add(inlet - duration * config['inject_rate'])
    points.add(outlet - duration * config['withdraw_rate'])
    for edge in compression_curve['axes'][1]:
        points.add(inlet - duration * edge)
    for edge in expansion_curve['axes'][1]:
        points.add(outlet - duration * edge)
    # Thermal balance roots for every expansion cell on the fixed ratio column.
    for key, cell in expansion_curve['cells'].items():
        i, j = (int(part) for part in key.split(','))
        if i != ratio_index_expansion or cell['heat'] == 0:
            continue
        points.add(outlet - expansion_available / cell['heat'])

    ordered = sorted(points)
    candidates = [b for b in ordered if 0 <= b <= bypass_max]
    for left, right in zip(ordered, ordered[1:]):
        middle = (left + right) / 2
        if 0 <= middle <= bypass_max and middle not in candidates:
            candidates.append(middle)
    candidates.sort()

    def evaluate(b):
        reasons = []
        compression_mass = inlet - b
        expansion_mass = outlet - b
        if compression_mass <= 0:
            reasons.append('compression_branch_not_positive')
        if expansion_mass <= 0:
            reasons.append('expansion_branch_not_positive')
        energy_after = energy_intercept + energy_slope * b
        if mass_after <= 0:
            after = None
            reasons.append('positive_remaining_mass')
        else:
            after = gas.state(config, mass_after, energy_after)
        if after is not None:
            if not (config['temperature_min'] <= after['temperature'] <= config['temperature_max']):
                reasons.append('temperature_bounds')
            if not (config['pressure_min'] <= after['pressure'] <= config['pressure_max']):
                reasons.append('pressure_bounds')
            if abs(after['pressure'] - pressure0) / duration > config['pressure_rate']:
                reasons.append('pressure_rate')
        if compression_mass > 0 and compression_mass / duration > config['inject_rate']:
            reasons.append('compression_mass_rate')
        if expansion_mass > 0 and expansion_mass / duration > config['withdraw_rate']:
            reasons.append('expansion_mass_rate')

        compression = None
        c_rate = compression_mass / duration
        c_cell, c_indices = thermal.locate_cell(compression_curve, ratio_compression, c_rate)
        if c_cell is None:
            reasons.append('missing_curve_cell:compression')
        else:
            c_electric = compression_mass * c_cell['electric']
            c_heat = compression_mass * c_cell['heat']
            c_headroom = (compression_layer['capacity'] *
                          (compression_layer['maximum'] - compression_layer['temperature']) / 1000)
            c_net = min(c_heat, c_headroom)
            compression = {
                'machine': compression_machine, 'layer': compression_layer_id, 'action': 'inject',
                'mass': compression_mass, 'rate': c_rate, 'high': pressure0, 'low': scene['low_pressure'],
                'ratio': ratio_compression, 'curve_revision': compression_curve['revision'],
                'cell': c_indices, 'electric_coefficient': c_cell['electric'], 'heat_coefficient': c_cell['heat'],
                'electric': c_electric, 'heat': c_heat, 'heat_net': c_net, 'spilled': c_heat - c_net,
            }

        expansion = None
        e_rate = expansion_mass / duration
        e_cell, e_indices = thermal.locate_cell(expansion_curve, ratio_expansion, e_rate)
        if e_cell is None:
            reasons.append('missing_curve_cell:expansion')
        else:
            e_electric = expansion_mass * e_cell['electric']
            e_heat = expansion_mass * e_cell['heat']
            if expansion_layer['temperature'] < e_cell['minimum']:
                reasons.append('layer_temperature')
            if expansion_available < e_heat:
                reasons.append('layer_heat_balance')
            expansion = {
                'machine': expansion_machine, 'layer': expansion_layer_id, 'action': 'withdraw',
                'mass': expansion_mass, 'rate': e_rate, 'high': pressure0, 'low': scene['outlet_pressure'],
                'ratio': ratio_expansion, 'curve_revision': expansion_curve['revision'],
                'cell': e_indices, 'minimum_temperature': e_cell['minimum'],
                'electric_coefficient': e_cell['electric'], 'heat_coefficient': e_cell['heat'],
                'electric': e_electric, 'heat': e_heat, 'available_heat': expansion_available,
            }
        return reasons, after, compression, expansion

    log, feasible = [], []
    for b in candidates:
        reasons, after, compression, expansion = evaluate(b)
        log.append({'bypass': b, 'reasons': reasons})
        if not reasons and compression is not None and expansion is not None:
            feasible.append({'bypass': b, 'after': after, 'compression': compression, 'expansion': expansion})
    if not feasible:
        raise Rejected('no_feasible_bidirectional_split', evidence={
            'inlet_mass': inlet, 'outlet_mass': outlet, 'bypass_max': bypass_max,
            'start': start, 'end': end, 'candidates': log})
    chosen = min(feasible, key=lambda item: item['bypass'])
    chosen['rule'] = 'smallest_feasible_exact_bypass'
    chosen['candidate_log'] = log
    chosen['before'] = before
    chosen['inputs'] = {'inlet': inlet, 'outlet': outlet, 'inlet_temperature': inlet_temperature,
                        'bypass_max': bypass_max}
    return chosen


def actual_bidirectional(book, data, scene, work):
    require(scene['mode'] == 'linked', 'bidirectional_requires_linked_scene')
    binding = scene['binding']
    cavern = ident(data['cavern'])
    require(cavern == binding['cavern'], 'cavern_binding')
    start, end = interval(data)
    well_row = book.get('well_strings', binding['well'])
    try:
        well_gate = well.gate(well_row, start)
    except Rejected as error:
        raise Rejected(*error.reasons)
    current = book.get('caverns', cavern)
    require(start >= current['at'], 'cavern_interval_overlap_or_old_start')
    if 'version' in data:
        require(type(data['version']) is int and data['version'] == current['version'], 'cavern_version')
    plan = plan_bidirectional(book, data, scene, current, start, end)
    source = ident(data['source'])
    destination = ident(data['destination'])
    book.advance(end)

    bypass_mass = plan['bypass']
    compression_mass = plan['compression']['mass']
    expansion_mass = plan['expansion']['mass']
    inputs = plan['inputs']
    after = plan['after']
    version = current['version'] + 1
    record = book.stamp(
        cavern=cavern, action='bidirectional', start=start, end=end,
        inlet_mass=inputs['inlet'], outlet_mass=inputs['outlet'],
        inlet_temperature=inputs['inlet_temperature'], bypass_max=inputs['bypass_max'],
        bypass_mass=bypass_mass, compression_mass=compression_mass, expansion_mass=expansion_mass,
        destination=destination, before=plan['before'], after=after, version=version,
        config_revision=current['config_revision'], violations=[], split_rule=plan['rule'],
        split={'bypass': bypass_mass, 'compression': compression_mass, 'expansion': expansion_mass},
        candidate_log=plan['candidate_log'], compression=plan['compression'], expansion=plan['expansion'],
        well_gate=well_gate, source=source, work=work, electric_energy=number(0))
    book.put('gas_intervals', work, record, new=True)

    # The direct pass is the same gas deducted from both total meters: it is only
    # handed over to its destination and never touches cavern, heat layers or power.
    bypass_record = book.stamp(
        cavern=cavern, action='bypass', start=start, end=end, mass=bypass_mass, energy=number(0),
        temperature=None, account=destination, source=source, work=f'{work}:bypass',
        combined_work=work, handover=destination, bypass_only=True,
        before=plan['before'], after=after, version=version,
        config_revision=current['config_revision'], violations=[], electric_energy=number(0))
    book.put('gas_intervals', f'{work}:bypass', bypass_record, new=True)

    # Exactly one new cavern version for the signed simultaneous settlement.
    book.put('caverns', cavern, dict(current, **after, at=end, seq=book.seq, version=version))
    trajectory = book.stamp(
        cavern=cavern, work=work, kind='bidirectional_uniform', start=start, end=end,
        duration=end - start, start_state=plan['before'], end_state=after, version=version,
        mass_rate=(after['mass'] - plan['before']['mass']) / (end - start),
        energy_rate=(after['energy'] - plan['before']['energy']) / (end - start),
        bypass_mass=bypass_mass, compression_mass=compression_mass, expansion_mass=expansion_mass,
        source=source)
    book.put('cavern_trajectories', work, trajectory, new=True)

    compression_key = f'{work}:compression'
    compression_branch = {'start': start, 'end': end, 'source': source}
    if data.get('spill_account') is not None:
        compression_branch['spill_account'] = ident(data['spill_account'])
    compression_receipt = thermal.settle(
        book, compression_key, compression_branch, 'inject',
        plan['compression']['machine'], plan['compression']['layer'], compression_mass,
        plan['compression']['high'], scene['low_pressure'], gas_link=work)

    expansion_key = f'{work}:expansion'
    expansion_branch = {'start': start, 'end': end, 'source': source}
    expansion_receipt = thermal.settle(
        book, expansion_key, expansion_branch, 'withdraw',
        plan['expansion']['machine'], plan['expansion']['layer'], expansion_mass,
        plan['expansion']['high'], scene['outlet_pressure'], gas_link=work)

    record['compression'].update(interval=compression_key, machine_interval=compression_key,
                                 electric_receipt=compression_key, thermal_transfer=compression_key,
                                 receipt_curve_revision=compression_receipt['curve_revision'],
                                 electric_energy=plan['compression']['electric'], heat_net=plan['compression']['heat_net'])
    record['expansion'].update(interval=expansion_key, machine_interval=expansion_key,
                               electric_receipt=expansion_key, thermal_transfer=expansion_key,
                               receipt_curve_revision=expansion_receipt['curve_revision'],
                               electric_energy=plan['expansion']['electric'], heat_taken=plan['expansion']['heat'])
    record['electric'] = {
        'consumed': {'key': compression_key, 'energy': plan['compression']['electric']},
        'generated': {'key': expansion_key, 'energy': plan['expansion']['electric']}}
    book.put('gas_intervals', work, record)
    return record


def leak(book, data, scene, work):
    name, incident = ident(data['well']), ident(data['incident'])
    row = book.get('well_strings', name)
    start, end = interval(data)
    mass = number(data['mass'], positive=True)
    previous = [item for item in book.rows('leak_receipts').values() if item['well'] == name]
    require(all(not (start < item['end'] and item['start'] < end) for item in previous), 'leak_interval_overlap')
    destination = row['accounts'][well.verified_destination(book, name, incident, data)]
    source = ident(data['source'])
    book.advance(end)
    gas_ref = None
    if scene['mode'] == 'linked':
        require(name == scene['binding']['well'], 'well_binding')
        cavern = scene['binding']['cavern']
        current, record = gas.project(book, cavern, data, 'leak')
        energy = record['energy']
        gas_ref = work
        gas.commit(book, work, current, dict(record, well=name, leak=work, account=destination, source=source))
    else:
        account = book.get('gas_accounts', row['source_account'])
        require(account['mass'] > mass, 'positive_remaining_mass')
        energy = mass * account['energy'] / account['mass']
        well.credit(book, row['source_account'], -mass, -energy)
    well.credit(book, destination, mass, energy)
    well.fault(book, name, row, incident, end, source)
    return book.put('leak_receipts', work, book.stamp(well=name, incident=incident, source=source,
                    start=start, end=end, mass=mass, energy=energy, destination=destination,
                    original_destination=destination, gas_interval=gas_ref, diagnosis=data.get('diagnosis')), new=True)


def physical(book, subsystem, data, scene):
    work, source = ident(data['work']), ident(data['source'])
    signature = dump({'subsystem': subsystem, 'data': {k: v for k, v in data.items() if k != 'request_key'}})
    identity = book.get('identities', dump(['work', work]), False)
    if identity:
        if identity['signature'] != signature:
            raise Conflict('actual_work_reused')
        return identity['result']
    source_key = dump(['actual_source', source])
    if book.get('identities', source_key, False):
        raise Conflict('actual_source_reused')
    if subsystem == 'gas':
        if data['action'] in BIDIRECTIONAL_ACTIONS:
            result = actual_bidirectional(book, data, scene, work)
        else:
            result = actual_gas(book, data, scene, work)
    elif subsystem == 'well':
        result = leak(book, data, scene, work)
    else:
        require(scene['mode'] == 'independent', 'linked_machine_requires_gas_entry')
        action = data['action']
        _, end = interval(data)
        book.advance(end)
        result = thermal.settle(book, work, data, action, ident(data['machine']), ident(data['layer']),
                                number(data['mass'], positive=True), number(data['high_pressure'], positive=True),
                                number(data['low_pressure'], positive=True))
    book.put('identities', dump(['work', work]), {'signature': signature, 'result': result}, new=True)
    book.put('identities', source_key, {'work': work, 'seq': book.seq}, new=True)
    return result


def dispatch(book, subsystem, command, data):
    if command == 'register':
        return register(book, subsystem, data)
    scene = book.scene_data()
    action = data['action']
    if not isinstance(action, str):
        raise ValueError('invalid action')
    canonical_action = 'bidirectional' if action in BIDIRECTIONAL_ACTIONS else action
    require(scene['mode'] == 'linked' or scene['subsystem'] == subsystem, 'independent_scene_owner')
    if subsystem == 'gas':
        if canonical_action == 'measure':
            cavern = ident(data['cavern'])
            return gas.measurement(book, cavern, data)
        if canonical_action in ('plan', 'resume'):
            return plan_action(book, data)
        if canonical_action == 'pending':
            evidence = ident(data['evidence'])
            claim = data['claim']
            if not isinstance(claim, dict):
                raise ValueError('claim must be an object')
            interval(claim)
            number(claim['mass'], positive=True)
            return book.put('pending_evidence', evidence, book.stamp(claim=claim,
                            reason=ident(data['reason']), status='pending_review'), new=True)
        if canonical_action == 'confirm':
            evidence, proof = ident(data['evidence']), ident(data['source'])
            claim = book.get('pending_evidence', evidence)
            require(claim['status'] == 'pending_review', 'evidence_already_confirmed')
            operation = dict(claim['claim'], scene=book.scene, action='abnormal', source=proof)
            for key in ('source_account', 'destination'):
                if key in data:
                    operation[key] = ident(data[key])
            result = physical(book, 'gas', operation, scene)
            book.put('pending_evidence', evidence, dict(claim, status='confirmed', confirmation=proof))
            book.put('confirmations', proof, book.stamp(evidence=evidence, gas_interval=result['work']), new=True)
            return result
        if canonical_action in ('inject', 'withdraw', 'bypass', 'abnormal') or canonical_action == 'bidirectional':
            return physical(book, subsystem, data, scene)
    elif subsystem == 'thermal':
        if action == 'curve':
            if scene['mode'] == 'linked':
                allowed = {scene['binding']['machine']}
                if scene['binding'].get('expansion_machine'):
                    allowed.add(scene['binding']['expansion_machine'])
                require(data['machine'] in allowed, 'machine_binding')
            book.advance(second(data['at']))
            return thermal.curve(book, data)
        if action == 'supplement':
            return thermal.supplement(book, data)
        if action in ('inject', 'withdraw'):
            return physical(book, subsystem, data, scene)
    elif subsystem == 'well':
        if scene['mode'] == 'linked':
            require(data['well'] == scene['binding']['well'], 'well_binding')
        if action == 'leak':
            return physical(book, subsystem, data, scene)
        if action == 'relocate':
            return well.relocate(book, data)
        return well.execute(book, data)
    raise ValueError('unknown action')
