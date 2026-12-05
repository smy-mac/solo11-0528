from fractions import Fraction

from .store import Rejected, ident, interval, number, require, second

CALIBRATION_ROUTES = ('annulus', 'external')
CALIBRATION_MAX_BIASES = 3
CALIBRATION_MAX_READINGS = 12


def _pivot(tableau, entering, leaving):
    pivot_row = tableau[leaving]
    pivot_value = pivot_row[entering]
    tableau[leaving] = [value / pivot_value for value in pivot_row]
    for row_index, row in enumerate(tableau):
        if row_index != leaving and row[entering] != 0:
            factor = row[entering]
            tableau[row_index] = [value - factor * tableau[leaving][column] for column, value in enumerate(row)]


class _Unbounded(Exception):
    pass


def _linear_program(variables, constraints, objective=None):
    # Exact two-phase simplex over Fractions, expressed as a maximization
    # tableau throughout. Minimizing c*x is computed as maximizing -c*x.
    # A variable with lower bound L is substituted x = x_prime + L with
    # x_prime >= 0, so a*x <= b becomes a*x_prime <= b - a*L.
    #
    # Phase I maximizes minus the artificial sum; a zero optimum RHS proves the
    # region is feasible. A still-basic artificial variable then has value zero
    # and is pivoted out on a non-artificial coefficient, keeping the surviving
    # basis a unit basis before its column is dropped.
    #
    # Phase II maximizes g = -c*x_prime with the standard objective row
    # g + c*x_prime = 0 (variable columns hold +c); a negative row-zero
    # coefficient enters and the RHS is the current g. The minimum of c*x is
    # then -RHS + c*L. Returns None when the feasible region is empty.
    shift = {name: Fraction(bound) for name, bound in variables}
    rows = []
    for terms, bound in constraints:
        coefficient = {name: Fraction(value) for name, value in terms.items()}
        constant = Fraction(bound) - sum(coefficient.get(name, 0) * shift[name] for name in shift)
        rows.append((coefficient, constant))
    names = list(shift)
    structural = len(names)
    slack = len(rows)
    artificial_rows = [index for index, (_, bound) in enumerate(rows) if bound < 0]
    cols = structural + slack + len(artificial_rows) + 1
    tableau = []
    for index, (coefficient, bound) in enumerate(rows):
        row = [Fraction(0)] * cols
        for position, name in enumerate(names):
            row[position] = coefficient.get(name, 0)
        row[structural + index] = Fraction(1)
        if bound < 0:
            row = [-value for value in row]
            row[structural + slack + artificial_rows.index(index)] = Fraction(1)
            bound = -bound
        row[-1] = bound
        tableau.append(row)

    def enter_max(board, width):
        return next((column for column in range(width - 1) if board[0][column] < 0), None)

    def ratio_pivot(board, entering, width):
        leaving, best = None, None
        for row_index in range(1, len(board)):
            if board[row_index][entering] > 0:
                ratio = board[row_index][-1] / board[row_index][entering]
                if best is None or ratio < best:
                    best, leaving = ratio, row_index
        if leaving is None:
            raise _Unbounded
        _pivot(board, entering, leaving)

    # Phase I: row zero is minus the sum of the artificial constraint rows.
    if artificial_rows:
        w_row = [Fraction(0)] * cols
        for index in artificial_rows:
            w_row = [a - b for a, b in zip(w_row, tableau[index])]
        for offset in range(len(artificial_rows)):
            w_row[structural + slack + offset] = Fraction(0)
        tableau.insert(0, w_row)
        while True:
            entering = enter_max(tableau, cols)
            if entering is None:
                break
            ratio_pivot(tableau, entering, cols)
        if tableau[0][-1] != 0:
            return None
        body = tableau[1:]
        # Pivot out any degenerate artificial basic before dropping its column.
        for offset in range(len(artificial_rows)):
            art_column = structural + slack + offset
            host = next((row_index for row_index, row in enumerate(body)
                         if row[art_column] == 1
                         and sum(1 for other in body if other[art_column] != 0) == 1), None)
            if host is None:
                continue
            swap = next((column for column in range(structural + slack)
                         if body[host][column] != 0), None)
            if swap is not None:
                host_row = body[host]
                pivot_value = host_row[swap]
                body[host] = [value / pivot_value for value in host_row]
                for row_index, row in enumerate(body):
                    if row_index != host and row[swap] != 0:
                        factor = row[swap]
                        body[row_index] = [value - factor * body[host][column]
                                           for column, value in enumerate(row)]
        width = structural + slack + 1
        tableau = [[*row[:structural + slack], row[-1]]
                   for row in body if any(row[column] != 0 for column in range(structural + slack))]
    else:
        width = structural + slack + 1
    # Phase II objective row g + c*x_prime = 0, basic columns zeroed.
    z_row = [Fraction(0)] * width
    objective_shift = Fraction(0)
    if objective is not None:
        for position, name in enumerate(names):
            value = Fraction(objective.get(name, 0))
            z_row[position] = value
            objective_shift += value * shift[name]
    for row in tableau:
        basic = next((column for column in range(structural + slack)
                      if row[column] == 1
                      and sum(1 for other in tableau if other[column] != 0) == 1), None)
        if basic is not None and z_row[basic] != 0:
            factor = z_row[basic]
            z_row = [value - factor * row[column] for column, value in enumerate(z_row)]
    tableau.insert(0, z_row)
    while True:
        entering = enter_max(tableau, width)
        if entering is None:
            break
        ratio_pivot(tableau, entering, width)
    return -tableau[0][-1] + objective_shift


def _calibration_system(calibration):
    biases = calibration['biases']
    bounds = {name: (Fraction(item['low']), Fraction(item['high'])) for name, item in biases.items()}
    variables = [(f'b:{name}', low) for name, (low, high) in bounds.items()]
    variables += [(f'm:{route}', 0) for route in CALIBRATION_ROUTES]
    constraints = []
    for name, (low, high) in bounds.items():
        tag = f'b:{name}'
        constraints.append(({tag: 1}, high))
        constraints.append(({tag: -1}, -low))
    for reading in calibration['readings']:
        route = reading['route']
        mass = f'm:{route}'
        terms = {mass: 1}
        for term in reading['terms']:
            terms[f'b:{term["bias"]}'] = Fraction(term['coefficient'])
        constraints.append((dict(terms), Fraction(reading['high'])))
        constraints.append(({name: -value for name, value in terms.items()}, -Fraction(reading['low'])))
    return variables, constraints


def calibration_feasible(calibration):
    variables, constraints = _calibration_system(calibration)
    return _linear_program(variables, constraints) is not None


def calibration_total_feasible(calibration, total):
    variables, constraints = _calibration_system(calibration)
    total = Fraction(total)
    constraints.append(({f'm:{item}': 1 for item in CALIBRATION_ROUTES}, total))
    constraints.append(({f'm:{item}': -1 for item in CALIBRATION_ROUTES}, -total))
    return _linear_program(variables, constraints) is not None


def calibration_route_range(calibration, route, total):
    variables, constraints = _calibration_system(calibration)
    mass = f'm:{route}'
    total = Fraction(total)
    constraints.append(({f'm:{item}': 1 for item in CALIBRATION_ROUTES}, total))
    constraints.append(({f'm:{item}': -1 for item in CALIBRATION_ROUTES}, -total))
    low = _linear_program(variables, constraints, {mass: 1})
    high = -_linear_program(variables, constraints, {mass: -1})
    return low, high


def parse_calibration(data):
    raw = data.get('calibration')
    if raw is None:
        return None
    require(isinstance(raw, dict), 'invalid_calibration')
    biases_raw = raw.get('biases')
    readings_raw = raw.get('readings')
    require(isinstance(biases_raw, list) and isinstance(readings_raw, list), 'invalid_calibration')
    require(1 <= len(biases_raw) <= CALIBRATION_MAX_BIASES, 'calibration_bias_count')
    require(1 <= len(readings_raw) <= CALIBRATION_MAX_READINGS, 'calibration_reading_count')
    biases = {}
    for item in biases_raw:
        require(isinstance(item, dict), 'invalid_calibration')
        name = ident(item['name'])
        require(name not in biases, 'duplicate_calibration_bias')
        low, high = number(item['low']), number(item['high'])
        require(low <= high, 'invalid_bias_interval')
        biases[name] = {'name': name, 'low': low, 'high': high}
    readings = []
    for item in readings_raw:
        require(isinstance(item, dict), 'invalid_calibration')
        route = item['route']
        require(route in CALIBRATION_ROUTES, 'invalid_calibration_route')
        low, high = number(item['low']), number(item['high'])
        require(low <= high, 'invalid_reading_interval')
        terms_raw = item.get('terms', [])
        require(isinstance(terms_raw, list) and terms_raw, 'invalid_calibration_terms')
        terms = []
        seen = set()
        for term in terms_raw:
            require(isinstance(term, dict), 'invalid_calibration')
            name = ident(term['bias'])
            require(name in biases and name not in seen, 'unknown_or_repeated_calibration_bias')
            seen.add(name)
            terms.append({'bias': name, 'coefficient': number(term['coefficient'])})
        readings.append({'route': route, 'low': low, 'high': high, 'terms': terms})
    calibration = {'biases': biases, 'readings': readings}
    require(calibration_feasible(calibration), 'calibration_readings_inconsistent')
    return calibration


def calibration_split(calibration, total):
    # Joint evidence plus the measured leak total. The shared default books
    # only the share that every feasible explanation guarantees; the rest
    # stays unlocated and no split is ever guessed.
    if not calibration_total_feasible(calibration, total):
        return None
    ranges = {}
    for route in CALIBRATION_ROUTES:
        low, high = calibration_route_range(calibration, route, total)
        if low is None or high is None:
            return None
        ranges[route] = {'low': low, 'high': high}
    shares = {route: bounds['low'] for route, bounds in ranges.items()}
    if sum(shares.values()) > total or any(value < 0 for value in shares.values()):
        return None
    unique = all(bounds['low'] == bounds['high'] for bounds in ranges.values())
    residual = Fraction(total) - sum(shares.values())
    return {'ranges': ranges, 'shares': shares, 'residual': residual, 'unique': unique}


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
    calibration = parse_calibration(data)
    if not reasons:
        mixed_leak = drop > row['drop_limit'] and rise > row['rise_limit'] and collected > 0
        if calibration is not None and not mixed_leak:
            # Synthetic calibration is only admissible on the mixed real-leak
            # pattern: both limits exceeded, annulus rose, external end collected.
            # Reject before any write so the well generation, barriers and the
            # business clock do not advance.
            raise Rejected('calibration_pattern_not_eligible')
        if drop > row['drop_limit'] and rise > row['rise_limit'] and collected == 0:
            conclusion = 'tubing_to_annulus'
        elif drop > row['drop_limit'] and rise <= 0 and collected > 0:
            conclusion = 'external'
        elif 0 <= drop <= row['drop_limit'] and 0 <= rise <= row['rise_limit'] and collected == 0:
            conclusion = 'hold_pass'
        elif mixed_leak and calibration is not None:
            conclusion = 'calibrated'
        else:
            reasons.append('inconsistent_diagnostic_pattern')
    elif calibration is not None:
        raise Rejected('calibration_pattern_not_eligible')
    source = ident(data['source'])
    book.identity('well_evidence', source)
    book.advance(end)
    record_fields = book.stamp(well=name, start=start, end=end,
                      generation=row['generation'], barriers=refs, samples=sample_keys,
                      tubing_start=initial, tubing_end=final, drop=drop, rise=rise, collected=collected,
                      drop_limit=row['drop_limit'], rise_limit=row['rise_limit'], repair=row['repair'],
                      conclusion=conclusion, reasons=reasons)
    if calibration is not None:
        record_fields['calibration'] = calibration
        record_fields['window'] = [start, end]
    record = book.put('integrity_tests', source, record_fields, new=True)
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


def calibrated_split_plan(book, name, incident, window_start, window_end, total, diagnosis_key):
    # Resolve a real leak against a stored calibration test. Returns None when
    # the request carries no diagnosis, leaving the legacy single-route path
    # untouched. A plan is only produced when the same well, incident and exact
    # test window match; otherwise the whole leak stays unlocated with a reason.
    if diagnosis_key is None:
        return None
    test = book.get('integrity_tests', ident(diagnosis_key))
    require(test['well'] == name and test.get('incident') == incident, 'diagnosis_wrong_incident')
    calibration = test.get('calibration')
    if calibration is None:
        return None
    window = test['window']
    if window[0] != window_start or window[1] != window_end:
        return {'status': 'window_mismatch', 'test': diagnosis_key, 'test_window': window,
                'reason': 'calibration_window_mismatch'}
    split = calibration_split(calibration, total)
    if split is None:
        return {'status': 'conflict', 'test': diagnosis_key, 'test_window': window,
                'reason': 'calibration_total_conflicts_with_evidence'}
    return {'status': 'split', 'test': diagnosis_key, 'test_window': window, **split}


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
