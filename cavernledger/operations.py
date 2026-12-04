from . import delivery, gas, thermal, well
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
    preparable = linked and not abnormal and action in ('inject', 'withdraw')
    if preparable:
        ref = delivery.reference(data)
        stratum = delivery.canonical_layer(book, ident(data['layer'])) if 'layer' in data else None
        if stratum is not None and ref is not None:
            # A declared segment layer is part of the arrangement under review.
            delivery.recheck(book, strict=True, reason='state_change', at=second(data['start']),
                             pinned={ident(ref[1]): stratum})
        order = delivery.checked(book, data, action)
        if order is not None and order['overlapping'] and ref is None:
            raise Rejected('delivery_reference_required')
    start, end = interval(data)
    if action == 'inject':
        account = ident(data['source_account'])
    else:
        account = ident(data['destination'])
    if 'source' not in data:
        require(False, 'missing_actual_source')
    prepared = None
    if action == 'withdraw' and preparable:
        prepared = delivery.prepare(book, data, action, eager=False)
        if prepared is not None:
            require(prepared['segment']['status'] == 'pending', 'delivery_segment_not_open')
        physics = 'withdraw'
    else:
        physics = action
    current, record = gas.project(book, cavern, data, physics)
    reasons = list(record['violations'])
    if linked:
        record['well'] = binding['well']
        try:
            record['well_gate'] = well.gate(book.get('well_strings', binding['well']), start)
        except Rejected as error:
            reasons.extend(error.reasons)
        if prepared is None and action == 'withdraw':
            order = delivery.checked(book, data, action)
            if order is not None and order['overlapping']:
                reasons.append('delivery_segment_overlap')
    reasons.extend(apply_plan(book, data, action, work, record))
    if reasons and not abnormal:
        raise Rejected(*reasons, evidence=record)
    book.advance(end)
    record.update(source=ident(data['source']), account=account, abnormal=abnormal, work=work)
    if action == 'bypass' or abnormal:
        record['electric_energy'] = number(0)
    gas.commit(book, work, current, record)
    if prepared is None and preparable:
        # An ordinary report must not silently strand an outstanding promise: its
        # post-event state is revalidated against the whole remaining batch.
        delivery.recheck(book, strict=True, reason='supervening_change', at=end)
    if abnormal and linked:
        # Real exceptional volumes stay booked as measured, but promises that can
        # no longer be honoured are left explicitly unreachable.
        delivery.refresh(book, reason='abnormal_actual', at=end)
    if prepared is not None:
        require(delivery.prepare_layer(book, prepared, data) in prepared['segment']['allowed'],
                'delivery_layer_not_allowed')
        settled = thermal.settle(book, work, dict(data, source=ident(data['source'])), 'withdraw',
                                 binding['machine'], prepared['layer_id'], record['mass'],
                                 record['before']['pressure'], scene['outlet_pressure'])
        record['machine_interval'] = work
        record['electric_energy'] = settled['electric_energy']
        record['layer'] = prepared['layer']
        record['delivery'] = prepared['segment']['delivery']
        record['delivery_segment'] = prepared['segment']['id']
        account = prepared['destination']
        record['account'] = account
        book.put('gas_intervals', work, record)
        delivery.complete(book, prepared, work, record, settled['electric_energy'], end)
    elif linked and not abnormal and action != 'bypass':
        layer = ident(data['layer'])
        require(layer in (binding['high'], binding['low']), 'layer_binding')
        thermal.settle(book, work, data, action, binding['machine'], layer, record['mass'],
                       record['before']['pressure'], scene['low_pressure' if action == 'inject' else 'outlet_pressure'])
        record['machine_interval'] = work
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
    receipt = book.put('leak_receipts', work, book.stamp(well=name, incident=incident, source=source,
                         start=start, end=end, mass=mass, energy=energy, destination=destination,
                         original_destination=destination, gas_interval=gas_ref,
                         diagnosis=data.get('diagnosis')), new=True)
    if scene['mode'] == 'linked':
        delivery.refresh(book, reason='leak_actual', at=end)
    return receipt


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
        if action in ('delivery', 'commit', 'allocate') and delivery.is_application(data):
            return delivery.submit(book, data)
    elif subsystem == 'thermal':
        if action == 'curve':
            if scene['mode'] == 'linked':
                require(data['machine'] == scene['binding']['machine'], 'machine_binding')
            book.advance(second(data['at']))
            result = thermal.curve(book, data)
            if scene['mode'] == 'linked':
                delivery.refresh(book, reason='curve_revision', at=second(data['at']))
            return result
        if action == 'supplement':
            result = thermal.supplement(book, data)
            if scene['mode'] == 'linked':
                delivery.refresh(book, reason='heat_supplement', at=second(data['at']))
            return result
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
