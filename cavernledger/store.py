import json
import re
import sqlite3
from fractions import Fraction
from contextlib import closing

ORIGIN = '2000-01-01T00:00:00Z'
TABLES = '''scenes caverns gas_intervals cavern_measurements heat_layers curves
machine_intervals thermal_transfers electric_receipts well_strings barrier_states
annulus_samples integrity_tests leak_receipts gas_accounts repairs incidents
relocations plans pending_evidence confirmations identities
transfer_tickets transfer_segments'''.split()


class Rejected(Exception):
    def __init__(self, *reasons, evidence=None):
        self.reasons = reasons
        self.evidence = evidence


class Conflict(Rejected):
    pass


def require(condition, reason):
    if not condition:
        raise Rejected(reason)


def ident(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 180:
        raise ValueError('invalid identifier')
    return value


def number(value, minimum=None, positive=False):
    if type(value) is not int and not (type(value) is str and re.fullmatch(r'-?[0-9]{1,13}(\.[0-9]{1,9})?', value)):
        raise ValueError('invalid decimal')
    result = Fraction(value)
    if abs(result) > 10**12 or (minimum is not None and result < minimum) or (positive and result <= 0):
        raise ValueError('quantity outside input bounds')
    return result


def second(value):
    if type(value) is not int or not 0 <= value <= 10**9:
        raise ValueError('invalid business second')
    return value


def interval(data):
    start, end = second(data['start']), second(data['end'])
    require(end > start, 'invalid_interval')
    return start, end


def dump(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'),
                      default=lambda x: {'n': x.numerator, 'd': x.denominator} if isinstance(x, Fraction) else unsupported(x))


def unsupported(value):
    raise TypeError(type(value).__name__)


def parse(text):
    def object_pairs(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError('duplicate JSON key')
        return obj

    def invalid(value):
        raise ValueError('JSON floating point or nonfinite value')

    return json.loads(text, object_pairs_hook=object_pairs, parse_float=invalid, parse_constant=invalid)


def validate_json(value):
    if value is None or type(value) in (str, bool):
        return
    if type(value) is int and abs(value) <= 10**12:
        return
    if type(value) is list:
        for item in value:
            validate_json(item)
        return
    if type(value) is dict and all(type(key) is str for key in value):
        for item in value.values():
            validate_json(item)
        return
    raise ValueError('invalid JSON value or integer outside input bounds')


def exact(value):
    if isinstance(value, dict):
        if set(value) == {'n', 'd'} and type(value['n']) is int and type(value['d']) is int:
            return Fraction(value['n'], value['d'])
        return {k: exact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [exact(v) for v in value]
    return value


def connect(path):
    db = sqlite3.connect(path, isolation_level=None, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def initialize(db):
    db.execute('BEGIN IMMEDIATE')
    try:
        version = db.execute('PRAGMA user_version').fetchone()[0]
        if version not in (0, 1, 2, 3):
            raise sqlite3.DatabaseError('unsupported schema version')
        if version == 0:
            for table in TABLES:
                db.execute(f'CREATE TABLE {table}(scene TEXT, id TEXT, data TEXT NOT NULL, PRIMARY KEY(scene,id))')
            db.execute('''CREATE TABLE events(seq INTEGER PRIMARY KEY, scene TEXT NOT NULL,
                request_key TEXT NOT NULL, payload TEXT NOT NULL, result TEXT NOT NULL,
                UNIQUE(scene,request_key))''')
        if version < 2:
            db.execute('CREATE INDEX IF NOT EXISTS events_scene_seq ON events(scene,seq)')
        if version < 3:
            # Transfer tickets were added after the initial schema.  Older
            # databases get the two new tables without touching any data.
            for table in ('transfer_tickets', 'transfer_segments'):
                db.execute(f'CREATE TABLE IF NOT EXISTS {table}(scene TEXT, id TEXT, data TEXT NOT NULL, PRIMARY KEY(scene,id))')
            db.execute('PRAGMA user_version=3')
        db.commit()
    except BaseException:
        db.rollback()
        raise


class Ledger:
    def __init__(self, db, scene, seq):
        self.db, self.scene, self.seq = db, scene, seq

    def get(self, table, key, required=True):
        row = self.db.execute(f'SELECT data FROM {table} WHERE scene=? AND id=?', (self.scene, key)).fetchone()
        if required:
            require(row is not None, f'missing_{table}:{key}')
        return exact(json.loads(row[0])) if row else None

    def rows(self, table):
        return {row['id']: exact(json.loads(row['data'])) for row in self.db.execute(
            f'SELECT id,data FROM {table} WHERE scene=? ORDER BY id', (self.scene,))}

    def put(self, table, key, data, new=False):
        if new:
            require(self.get(table, key, False) is None, f'duplicate_{table}:{key}')
        self.db.execute(f'''INSERT INTO {table}(scene,id,data) VALUES(?,?,?)
            ON CONFLICT(scene,id) DO UPDATE SET data=excluded.data''', (self.scene, key, dump(data)))
        return data

    def identity(self, kind, key):
        self.put('identities', dump([kind, ident(key)]), {'seq': self.seq}, new=True)

    def stamp(self, **fields):
        return dict(fields, seq=self.seq)

    def scene_data(self):
        return self.get('scenes', self.scene)

    def advance(self, at):
        scene = self.scene_data()
        require(at >= scene['frontier'], 'scene_time_regression')
        scene['frontier'] = at
        self.put('scenes', self.scene, scene)


def submit(path, subsystem, command, data):
    from .operations import dispatch

    if not isinstance(data, dict):
        raise ValueError('request must be an object')
    validate_json(data)
    scene, key = ident(data['scene']), ident(data['request_key'])
    payload = dump({'subsystem': subsystem, 'command': command, 'data': data})
    with closing(connect(path)) as db:
        db.execute('BEGIN IMMEDIATE')
        try:
            prior = db.execute('SELECT payload,result FROM events WHERE scene=? AND request_key=?', (scene, key)).fetchone()
            if prior:
                db.commit()
                return json.loads(prior['result']) if prior['payload'] == payload else {'status': 'conflict', 'reasons': ['request_key_reused']}
            seq = db.execute('SELECT COALESCE(MAX(seq),0)+1 FROM events').fetchone()[0]
            ledger = Ledger(db, scene, seq)
            db.execute('SAVEPOINT operation')
            try:
                result = dispatch(ledger, subsystem, command, data)
                response = {'status': 'ok', 'seq': seq, 'result': result}
            except Rejected as error:
                db.execute('ROLLBACK TO operation')
                response = {'status': 'conflict' if isinstance(error, Conflict) else 'rejected',
                            'seq': seq, 'reasons': error.reasons}
                if error.evidence is not None:
                    response['evidence'] = error.evidence
            db.execute('RELEASE operation')
            encoded = dump(response)
            db.execute('INSERT INTO events VALUES(?,?,?,?,?)', (seq, scene, key, payload, encoded))
            db.commit()
            return json.loads(encoded)
        except BaseException:
            db.rollback()
            raise
