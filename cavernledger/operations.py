from . import gas, thermal, well
from .store import Conflict, Rejected, dump, ident, interval, number, require, second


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
        book.put('scenes', book.scene, {'mode': mode, 'frontier': at, 'binding': binding,
                  'low_pressure': number(data['low_pressure'], positive=True),
                  'outlet_pressure': number(data['outlet_pressure'], positive=True)})
        gas.register(book, cavern, at)
        well.register(book, well_config, at, linked=True)
        for layer in layers.values():
            thermal.register(book, layer, at)
        for curve in data.get('curves', []):
            require(curve['machine'] == binding['machine'] and second(curve['at']) >= at, 'curve_binding_or_time')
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


def dispatch_inject(book, data, scene):
    """Curtailment-window injection: enumerate per-second rate trajectories, keep
    only physically and commercially feasible ones, book the deterministic choice."""
    require(scene['mode'] == 'linked', 'dispatch_inject_requires_linked_scene')
    binding = scene['binding']
    cavern_name = ident(data['cavern'])
    require(cavern_name == binding['cavern'], 'cavern_binding')
    layer_id = ident(data['layer'])
    require(layer_id in (binding['high'], binding['low']), 'layer_binding')
    machine = binding['machine']
    start, end = interval(data)
    window = end - start
    require(1 <= window <= 12, 'dispatch_window_limit')
    target = number(data['target'], positive=True)
    supply_temperature = number(data['temperature'], positive=True)
    supply_temperature_input = data['temperature']
    account = ident(data['source_account'])
    total_power_limit = number(data['total_power_limit'], minimum=0)
    min_layer_heat = number(data['min_layer_heat'], minimum=0)
    options = data['rates']
    if not isinstance(options, list) or len(options) != window:
        raise ValueError('rates must list one candidate group per window second')
    second_limits = data['power_limits']
    if not isinstance(second_limits, list) or len(second_limits) != window:
        raise ValueError('power_limits must list one cap per window second')
    candidates, raw_candidates, caps = [], [], []
    for group, limit in zip(options, second_limits):
        if not isinstance(group, list) or not group or len(group) > 4:
            raise ValueError('each second allows one to four candidate rates')
        parsed = sorted(number(rate, minimum=0) for rate in group)
        if any(left == right for left, right in zip(parsed, parsed[1:])):
            raise ValueError('duplicate candidate rate')
        raw_by_value = {number(rate, minimum=0): rate for rate in group}
        cap = number(limit, minimum=0)
        if any(rate > target for rate in parsed):
            raise ValueError('candidate rate exceeds target mass')
        candidates.append(parsed)
        raw_candidates.append(raw_by_value)
        caps.append(cap)

    current = book.get('caverns', cavern_name)
    require(start >= current['at'], 'cavern_interval_overlap_or_old_start')
    book.advance(start)
    well.gate(book.get('well_strings', binding['well']), start)
    low_pressure = scene['low_pressure']

    feasible, failure_counts = [], {}

    def remember_failure(kind):
        failure_counts[kind] = failure_counts.get(kind, 0) + 1

    def search(index, state_before, headroom, injected, power_used, heat_used, seconds, chosen):
        if injected == target:
            feasible.append({
                'rates': tuple(chosen), 'finish_offset': index,
                'seconds': [dict(detail, parts=list(detail['parts'])) for detail in seconds],
                'power': power_used, 'heat': heat_used, 'headroom': headroom,
            })
            return
        if index == window:
            remember_failure('target_not_reached')
            return
        at = start + index
        curve = thermal.active_curve(book, machine, 'inject', at)
        if curve is None:
            remember_failure('missing_curve_revision')
            return
        for rate in candidates[index]:
            if rate == 0:
                chosen.append(0)
                search(index + 1, state_before, headroom, injected, power_used, heat_used,
                       seconds, chosen)
                chosen.pop()
                continue
            remaining = target - injected
            mass = min(rate, remaining)
            after, _added_energy, violations = gas.inject_step(
                current['config'], state_before, mass, supply_temperature)
            if violations:
                remember_failure(','.join(violations))
                continue
            parts = thermal.cell_parts(curve, mass, rate, state_before['pressure'],
                                       after['pressure'], low_pressure)
            if parts is None:
                remember_failure('missing_curve_cell')
                continue
            electric = sum(part['mass'] * curve['cells'][f'{part["cell"][0]},{part["cell"][1]}']['electric']
                           for part in parts)
            heat = sum(part['mass'] * curve['cells'][f'{part["cell"][0]},{part["cell"][1]}']['heat']
                       for part in parts)
            if electric > caps[index] or power_used + electric > total_power_limit:
                remember_failure('power_limit_exceeded')
                continue
            net = min(heat, headroom)
            if heat_used + net < min_layer_heat and injected + mass == target:
                remember_failure('min_layer_heat')
                continue
            chosen.append(rate)
            seconds.append({'offset': index, 'start': at, 'end': at + 1, 'rate': rate,
                            'mass': mass, 'curve_revision': curve['revision'], 'parts': parts,
                            'electric': electric, 'heat': heat})
            search(index + 1, after, headroom - net, injected + mass, power_used + electric,
                   heat_used + net, seconds, chosen)
            seconds.pop()
            chosen.pop()

    opening = {key: current[key] for key in ('mass', 'energy', 'temperature', 'pressure')}
    layer = book.get('heat_layers', layer_id)
    search(0, opening, layer['headroom'], number(0), number(0), number(0), [], [])
    if not feasible:
        raise Rejected('no_feasible_dispatch_trajectory', evidence={
            'target': target, 'window': [start, end], 'failures': failure_counts})
    chosen_trajectory = min(feasible, key=lambda item: (item['power'], item['finish_offset'],
                                                        item['rates']))

    # Commit: each flowing second reuses the existing gas and thermal ledgers.
    per_second, total_electric, total_heat, total_net, total_spill = [], number(0), number(0), number(0), number(0)
    state_row = current
    source = ident(data['source'])
    for detail in chosen_trajectory['seconds']:
        sec_start, sec_end = detail['start'], detail['end']
        work = f'{ident(data["work"])}:{detail["offset"]:02d}'
        sec_source = f'{source}:{detail["offset"]:02d}'
        book.identity('actual_source', sec_source)
        rate_input = raw_candidates[detail['offset']][detail['rate']]
        operation = dict(data, start=sec_start, end=sec_end, mass=rate_input,
                         temperature=supply_temperature_input, source=sec_source, work=work)
        state_row, record = gas.project(book, cavern_name, operation, 'inject')
        reasons = record['violations']
        if reasons:
            raise Rejected(*reasons, evidence=record)
        record.update(well=binding['well'], well_gate=well.gate(
            book.get('well_strings', binding['well']), sec_start),
            source=sec_source, account=account, abnormal=False, work=work,
            dispatch_inject=ident(data['request_key']))
        gas.commit(book, work, state_row, record)
        curve = thermal.active_curve(book, machine, 'inject', sec_start)
        machine_record, electric, heat, net, spilling = thermal.dispatch_settle(
            book, work, data, machine, layer_id, sec_start, sec_end, detail['rate'],
            record['before']['pressure'], record['after']['pressure'], low_pressure,
            curve, detail['parts'])
        record['machine_interval'] = work
        book.put('gas_intervals', work, record)
        total_electric += electric
        total_heat += heat
        total_net += net
        total_spill += spilling
        per_second.append({
            'second': sec_start, 'start': sec_start, 'end': sec_end,
            'rate': detail['rate'], 'mass': detail['mass'], 'electric': electric,
            'heat_gross': heat, 'heat_layer': net, 'heat_spilled': spilling,
            'curve_revision': detail['curve_revision'],
            'crossed_cells': [part['cell'] for part in detail['parts']],
            'cell_mass': [{'cell': part['cell'], 'mass': part['mass']} for part in detail['parts']],
            'pressure_before': record['before']['pressure'],
            'pressure_after': record['after']['pressure'],
            'gas_interval': work, 'machine_interval': work, 'source': sec_source,
        })

    finish = start + chosen_trajectory['finish_offset']
    book.advance(finish)
    final_cavern = book.get('caverns', cavern_name)
    final_layer = book.get('heat_layers', layer_id)
    return book.stamp(
        action='dispatch_inject', cavern=cavern_name, layer=layer_id, machine=machine,
        work=ident(data['work']), source=source, window_start=start, window_end=end,
        finished_at=finish, target=target, injected=target, supply_temperature=supply_temperature,
        source_account=account, rates=list(chosen_trajectory['rates']),
        per_second=per_second, total_electric=total_electric,
        total_heat_gross=total_heat, total_heat_layer=total_net, total_heat_spilled=total_spill,
        power_limits=caps, total_power_limit=total_power_limit, min_layer_heat=min_layer_heat,
        cavern_after={key: final_cavern[key] for key in ('mass', 'energy', 'temperature', 'pressure')},
        layer_after={'temperature': final_layer['temperature'], 'available': final_layer['available'],
                     'headroom': final_layer['headroom'], 'version': final_layer['version']},
        policy=['minimum_total_electric', 'earliest_finish', 'rate_lexicographic'])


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
    require(scene['mode'] == 'linked' or scene['subsystem'] == subsystem, 'independent_scene_owner')
    if subsystem == 'gas':
        if action == 'measure':
            cavern = ident(data['cavern'])
            return gas.measurement(book, cavern, data)
        if action == 'dispatch_inject':
            return dispatch_inject(book, data, scene)
        if action in ('plan', 'resume'):
            return plan_action(book, data)
        if action == 'pending':
            evidence = ident(data['evidence'])
            claim = data['claim']
            if not isinstance(claim, dict):
                raise ValueError('claim must be an object')
            interval(claim)
            number(claim['mass'], positive=True)
            return book.put('pending_evidence', evidence, book.stamp(claim=claim,
                            reason=ident(data['reason']), status='pending_review'), new=True)
        if action == 'confirm':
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
        if action in ('inject', 'withdraw', 'bypass', 'abnormal'):
            return physical(book, subsystem, data, scene)
    elif subsystem == 'thermal':
        if action == 'curve':
            if scene['mode'] == 'linked':
                require(data['machine'] == scene['binding']['machine'], 'machine_binding')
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
