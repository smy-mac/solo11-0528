from .store import ident, interval, number, require, second


def register(book, data, at, linked=False):
    name, source = ident(data['id']), ident(data['source'])
    accounts = {kind: ident(data[kind]) for kind in ('annulus', 'external', 'unlocated')}
    require(len(set(accounts.values())) == 3, 'duplicate_well_account')
    book.identity('opening', source)
    for kind, account in accounts.items():
        book.put('gas_accounts', account, {'well': name, 'kind': kind, 'mass': number(0), 'energy': number(0)}, new=True)
    row = book.stamp(source=source, accounts=accounts, tubing=ident(data['tubing']),
                    outer_region=ident(data['outer_region']), generation=1, at=at, incident=None,
                    repair=None, approval=None, passing_test=None,
                    positions={'inner': 'unknown', 'outer': 'unknown'}, position_sources={},
                    drop_limit=number(data['drop_limit'], minimum=0), rise_limit=number(data['rise_limit'], minimum=0))
    if not linked:
        mass, temp, cv = (number(data[field], positive=True) for field in ('mass', 'temperature', 'cv'))
        account = ident(data['source_account'])
        book.put('gas_accounts', account, {'well': name, 'kind': 'bench', 'mass': mass,
                 'energy': mass * cv * temp / 1000, 'cv': cv}, new=True)
        row['source_account'] = account
    return book.put('well_strings', name, row, new=True)


def gate(row, start):
    require(row['at'] <= start and row['approval'] is not None and
            all(value == 'open' for value in row['positions'].values()), 'well_not_released_in_running_position')
    return {'generation': row['generation'], 'approval': row['approval'],
            'test': row['passing_test'], 'positions': dict(row['position_sources'])}


def fault(book, name, row, accident, at, source, *, confirmed=False, sample=None):
    accident = ident(accident)
    prior = book.get('incidents', accident, False)
    if prior:
        require(prior['well'] == name and row['incident'] == accident, 'inactive_incident')
        if confirmed or row['approval'] is not None or row['repair'] is not None:
            invalidate(book, name, row, accident, at)
        return prior
    row['generation'] += 1
    invalidate(book, name, row, accident, at)
    return book.put('incidents', accident, book.stamp(well=name, generation=row['generation'],
                    at=at, source=source, sample=sample), new=True)


def invalidate(book, name, row, accident, at):
    row.update(incident=accident, repair=None, approval=None,
               passing_test=None, positions={'inner': 'unknown', 'outer': 'unknown'}, position_sources={}, at=at, seq=book.seq)
    book.put('well_strings', name, row)
    for key, plan in book.rows('plans').items():
        if plan['remaining'] > 0:
            book.put('plans', key, dict(plan, status='blocked', revision=plan['revision'] + 1, incident=accident))


def diagnosis(book, name, row, data):
    start, end = interval(data)
    require(start >= row['at'] and all(p == 'closed' for p in row['positions'].values()), 'dual_actual_closed_required')
    refs = {}
    for barrier in ('inner', 'outer'):
        evidence = [r for r in book.rows('barrier_states').values() if r['well'] == name and
                    r['barrier'] == barrier and r['generation'] == row['generation'] and r['actual']]
        last = max(evidence, key=lambda r: (r['at'], r['seq']), default=None)
        require(last is not None and last['position'] == 'closed' and last['at'] <= start, 'missing_current_closed_evidence')
        refs[barrier] = last['source']
    sample_keys = [data.get('annulus_start'), data.get('annulus_end')]
    samples = [book.get('annulus_samples', ident(key), False) if key is not None else None for key in sample_keys]
    reasons = []
    rise = None
    if all(sample and sample['well'] == name and sample['at'] == at and
           sample['generation'] == row['generation'] for sample, at in zip(samples, (start, end))):
        rise = samples[1]['pressure'] - samples[0]['pressure']
    else:
        reasons.append('missing_or_inconsistent_annulus_endpoints')
    drop, collected = None, None
    initial = number(data['tubing_start'], positive=True) if 'tubing_start' in data else None
    final = number(data['tubing_end'], positive=True) if 'tubing_end' in data else None
    if initial is not None and final is not None and data.get('region') == row['tubing']:
        drop = (initial - final) / (end - start)
    else:
        reasons.append('missing_or_inconsistent_tubing_evidence')
    if 'collected' in data:
        collected = number(data['collected'], minimum=0)
    else:
        reasons.append('missing_collected_mass')
    conclusion = 'unlocated'
    if not reasons:
        if drop > row['drop_limit'] and rise > row['rise_limit'] and collected == 0:
            conclusion = 'tubing_to_annulus'
        elif drop > row['drop_limit'] and rise <= 0 and collected > 0:
            conclusion = 'external'
        elif 0 <= drop <= row['drop_limit'] and 0 <= rise <= row['rise_limit'] and collected == 0:
            conclusion = 'hold_pass'
        else:
            reasons.append('inconsistent_diagnostic_pattern')
    source = ident(data['source'])
    book.identity('well_evidence', source)
    book.advance(end)
    record = book.put('integrity_tests', source, book.stamp(well=name, start=start, end=end,
                      generation=row['generation'], barriers=refs, samples=sample_keys,
                      tubing_start=initial, tubing_end=final, drop=drop, rise=rise, collected=collected,
                      drop_limit=row['drop_limit'], rise_limit=row['rise_limit'], repair=row['repair'],
                      conclusion=conclusion, reasons=reasons), new=True)
    if conclusion == 'hold_pass':
        row.update(passing_test=source, at=end, seq=book.seq)
        book.put('well_strings', name, row)
    else:
        accident = data.get('incident', f'test:{source}')
        fault(book, name, row, accident, end, source, confirmed=True)
        record['incident'] = accident
        book.put('integrity_tests', source, record)
    return record


def execute(book, data):
    name, action = ident(data['well']), data['action']
    row = book.get('well_strings', name)
    if action == 'test':
        return diagnosis(book, name, row, data)
    at, source = second(data['at']), ident(data['source'])
    book.identity('well_evidence', source)
    if action == 'sample':
        require(data['region'] == row['accounts']['annulus'], 'annulus_region')
        generation = data.get('generation', row['generation'])
        if type(generation) is not int or not 1 <= generation <= row['generation']:
            raise ValueError('invalid sample generation')
        return book.put('annulus_samples', source, book.stamp(well=name, at=at,
                        pressure=number(data['pressure'], positive=True), region=data['region'], generation=generation), new=True)
    require(at >= row['at'], 'old_well_event')
    book.advance(at)
    if action == 'fault':
        sample = data.get('sample')
        if sample is not None:
            observation = book.get('annulus_samples', ident(sample))
            require(observation['well'] == name and observation['generation'] == row['generation']
                    and observation['at'] <= at, 'incompatible_fault_sample')
        return fault(book, name, row, data['incident'], at, source, confirmed=True, sample=sample)
    require(type(data['generation']) is int and data['generation'] == row['generation'], 'stale_well_generation')
    if action in ('position', 'close_intent'):
        barrier = data['barrier']
        require(barrier in ('inner', 'outer'), 'invalid_barrier')
        position = 'closed' if action == 'close_intent' else data['position']
        require(position in ('open', 'closed', 'unknown'), 'invalid_position')
        if action == 'position':
            row['positions'][barrier] = position
            row['position_sources'][barrier] = source
            if position == 'unknown':
                row.update(approval=None, passing_test=None)
            if position == 'open' and row['approval'] is None:
                row['passing_test'] = None
        book.put('barrier_states', source, book.stamp(well=name, barrier=barrier, position=position,
                 source=source, actual=action == 'position', at=at, generation=row['generation']), new=True)
    elif action == 'repair':
        require(row['incident'] is not None and data['incident'] == row['incident'], 'wrong_repair_incident')
        row.update(repair=source, passing_test=None, approval=None,
                   positions={'inner': 'unknown', 'outer': 'unknown'}, position_sources={})
        book.put('repairs', source, book.stamp(well=name, at=at, generation=row['generation'], incident=row['incident']), new=True)
    elif action == 'approve':
        require(row['passing_test'] is not None and data['test'] == row['passing_test'], 'missing_current_passing_test')
        require(all(p == 'closed' for p in row['positions'].values()), 'dual_actual_closed_required')
        test = book.get('integrity_tests', data['test'])
        if row['incident'] is not None:
            require(row['repair'] is not None and test['repair'] == row['repair'], 'repair_before_test_required')
        row['approval'] = source
    else:
        raise ValueError('unknown well action')
    return book.put('well_strings', name, dict(row, at=at, seq=book.seq))


def credit(book, account, mass, energy):
    row = book.get('gas_accounts', account)
    require(row['mass'] + mass >= 0 and row['energy'] + energy >= 0, 'destination_balance')
    book.put('gas_accounts', account, dict(row, mass=row['mass'] + mass, energy=row['energy'] + energy))


def verified_destination(book, name, incident, data):
    proof = data.get('diagnosis')
    if proof is None:
        return 'unlocated'
    test = book.get('integrity_tests', ident(proof))
    require(test['well'] == name and test.get('incident') == incident, 'diagnosis_wrong_incident')
    return {'tubing_to_annulus': 'annulus', 'external': 'external'}.get(test['conclusion'], 'unlocated')


def relocate(book, data):
    source, work = ident(data['source']), ident(data['leak'])
    leak = book.get('leak_receipts', work)
    require(leak['well'] == data['well'], 'wrong_leak_well')
    row = book.get('well_strings', leak['well'])
    at = second(data['at'])
    require(at >= leak['end'], 'relocation_before_leak')
    require(leak['destination'] == row['accounts']['unlocated'], 'leak_already_located')
    destination = verified_destination(book, leak['well'], leak['incident'], data)
    require(destination != 'unlocated', 'missing_location_evidence')
    target = row['accounts'][destination]
    book.identity('location', source)
    book.advance(at)
    credit(book, leak['destination'], -leak['mass'], -leak['energy'])
    credit(book, target, leak['mass'], leak['energy'])
    event = book.stamp(leak=work, at=at, origin=leak['destination'], destination=target,
                       mass=leak['mass'], energy=leak['energy'], diagnosis=data['diagnosis'])
    book.put('leak_receipts', work, dict(leak, destination=target, relocation=source))
    return book.put('relocations', source, event, new=True)
