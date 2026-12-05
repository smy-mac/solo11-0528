from .store import ident, interval, number, require, second


def state(config, mass, energy):
    temperature = energy / (mass * config['cv'])
    return {'mass': mass, 'energy': energy, 'temperature': temperature * 1000,
            'pressure': mass * config['R'] * temperature / config['V']}


def register(book, data, at):
    name = ident(data['id'])
    names = ('V', 'R', 'cv', 'pressure_min', 'pressure_max', 'temperature_min',
             'temperature_max', 'inject_rate', 'withdraw_rate', 'pressure_rate')
    config = {key: number(data[key], positive=True) for key in names}
    config.update({key: number(data[key], minimum=0) for key in ('temperature_tolerance', 'pressure_tolerance')})
    mass = number(data['mass'], positive=True)
    temperature = number(data['temperature'], positive=True)
    initial = state(config, mass, mass * config['cv'] * temperature / 1000)
    require(config['pressure_min'] <= initial['pressure'] <= config['pressure_max'], 'initial_pressure')
    require(config['temperature_min'] <= initial['temperature'] <= config['temperature_max'], 'initial_temperature')
    source = ident(data['source'])
    book.identity('opening', source)
    return book.put('caverns', name, book.stamp(**initial, initial=initial, config=config,
                    config_revision=1, source=source, at=at, opened_at=at, opened_seq=book.seq, version=1), new=True)


def inject_step(config, before, mass, temperature):
    """Pure one-second injection projection sharing the gas ledger's physics."""
    added_energy = mass * config['cv'] * temperature / 1000
    after = state(config, before['mass'] + mass, before['energy'] + added_energy)
    checks = {
        'temperature_bounds': config['temperature_min'] <= after['temperature'] <= config['temperature_max'],
        'pressure_bounds': config['pressure_min'] <= after['pressure'] <= config['pressure_max'],
        'mass_rate': mass <= config['inject_rate'],
        'pressure_rate': abs(after['pressure'] - before['pressure']) <= config['pressure_rate'],
    }
    return after, added_energy, [key for key, passed in checks.items() if not passed]


def project(book, cavern, data, action):
    current = book.get('caverns', cavern)
    start, end = interval(data)
    require(start >= current['at'], 'cavern_interval_overlap_or_old_start')
    if 'version' in data:
        require(type(data['version']) is int and data['version'] == current['version'], 'cavern_version')
    mass = number(data['mass'], positive=True)
    config = current['config']
    injecting = action == 'inject'
    temperature = number(data['temperature'], positive=True) if injecting else current['temperature']
    energy = mass * config['cv'] * temperature / 1000
    sign = 1 if injecting else -1
    require(current['mass'] + sign * mass > 0, 'positive_remaining_mass')
    before = {key: current[key] for key in ('mass', 'energy', 'temperature', 'pressure')}
    after = state(config, current['mass'] + sign * mass, current['energy'] + sign * energy)
    duration = end - start
    checks = {
        'temperature_bounds': config['temperature_min'] <= after['temperature'] <= config['temperature_max'],
        'pressure_bounds': config['pressure_min'] <= after['pressure'] <= config['pressure_max'],
        'mass_rate': mass / duration <= config['inject_rate' if injecting else 'withdraw_rate'],
        'pressure_rate': abs(after['pressure'] - before['pressure']) / duration <= config['pressure_rate'],
    }
    return current, book.stamp(cavern=cavern, action=action, start=start, end=end, mass=mass,
                               temperature=temperature, energy=energy, before=before, after=after,
                               version=current['version'] + 1, config_revision=current['config_revision'],
                               violations=[key for key, passed in checks.items() if not passed])


def commit(book, work, current, record):
    book.put('gas_intervals', work, record, new=True)
    book.put('caverns', record['cavern'], dict(current, **record['after'], at=record['end'],
             seq=book.seq, version=record['version']))
    return record


def measurement(book, cavern, data):
    current = book.get('caverns', cavern)
    at = second(data['at'])
    pressure = number(data['pressure'], positive=True)
    temperature = number(data['temperature'], positive=True)
    position = data.get('sample_seq', book.seq - 1)
    if type(position) is not int or not 0 <= position < book.seq:
        raise ValueError('invalid sample commit position')
    anchor = None
    if current['opened_at'] <= at and current['opened_seq'] <= position:
        anchor = (current['opened_at'], 1, current['initial'], current['opened_seq'])
    for row in book.rows('gas_intervals').values():
        if row['cavern'] == cavern and row['end'] <= at and row['seq'] <= position and (anchor is None or row['version'] > anchor[1]):
            anchor = (row['end'], row['version'], row['after'], row['seq'])
    errors, reasons = {}, []
    if anchor is None:
        reasons.append('missing_model_anchor')
    else:
        for key, sample in [('pressure', pressure), ('temperature', temperature)]:
            errors[key] = abs(sample - anchor[2][key])
            if errors[key] > current['config'][key + '_tolerance']:
                reasons.append(key + '_tolerance')
    source = ident(data['source'])
    book.identity('measurement', source)
    return book.put('cavern_measurements', source, book.stamp(cavern=cavern, at=at,
                    pressure=pressure, temperature=temperature, anchor=anchor, sample_seq=position, errors=errors,
                    reasons=reasons, status='pending_review' if reasons else 'matched'), new=True)
