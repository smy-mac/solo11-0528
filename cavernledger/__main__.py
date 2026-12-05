import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from .audit import audit
from .store import ORIGIN, Ledger, connect, dump, exact, initialize, parse, second, submit

GROUPS = {
    'gas': ('caverns', 'gas_intervals', 'cavern_measurements', 'plans', 'pending_evidence', 'confirmations',
            'transfer_tickets', 'transfer_segments'),
    'thermal': ('heat_layers', 'curves', 'machine_intervals', 'thermal_transfers', 'electric_receipts'),
    'well': ('well_strings', 'barrier_states', 'annulus_samples', 'integrity_tests', 'leak_receipts',
             'gas_accounts', 'incidents', 'repairs', 'relocations'),
}
EXIT = {'ok': 0, 'rejected': 3, 'conflict': 4, 'input_error': 2, 'storage_error': 5, 'audit_failed': 6}


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def projection(book):
    return {table: book.rows(table) for tables in GROUPS.values() for table in tables}


def query(path, args):
    start, end = second(args.start), second(args.end)
    if start > end:
        raise ValueError('query range reversed')
    with closing(connect(path)) as db:
        db.execute('BEGIN')
        book = Ledger(db, args.scene, 0)
        scene = book.get('scenes', args.scene, False)
        if scene is None:
            return {'status': 'rejected', 'reasons': ['missing_scene']}
        rows = projection(book)
        events = []
        for row in db.execute('SELECT * FROM events WHERE scene=? ORDER BY seq', (args.scene,)):
            payload = json.loads(row['payload'])
            fields = payload['data']
            at = fields.get('end', fields.get('at', 0))
            begins = fields.get('start', at)
            if type(at) is int and type(begins) is int and start <= at and begins <= end:
                events.append({'seq': row['seq'], 'at': at, 'request': payload, 'response': json.loads(row['result'])})
        if args.object:
            names = {args.object}
            references = {'cavern', 'well', 'job', 'layer', 'machine', 'gas_interval', 'machine_interval',
                          'account', 'destination', 'origin', 'leak', 'incident', 'source', 'evidence', 'ticket'}

            def related(key, record):
                return key in names or any(isinstance(record.get(ref), str) and record[ref] in names for ref in references)

            names.update({key for values in rows.values() for key, record in values.items() if related(key, record)})
            rows = {table: {key: record for key, record in values.items() if related(key, record)}
                    for table, values in rows.items()}
            def contains_reference(value):
                if isinstance(value, str):
                    return value in names
                if isinstance(value, dict):
                    return any(contains_reference(item) for item in value.values())
                if isinstance(value, list):
                    return any(contains_reference(item) for item in value)
                return False

            events = [event for event in events if contains_reference(event['request']['data'])]
        return {'status': 'ok', 'origin': ORIGIN, 'scene': scene, 'subsystem': args.subsystem,
                'projection': rows, 'events': events}


def matches_result(actual, expected):
    from fractions import Fraction

    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            key in actual and matches_result(actual[key], value) for key, value in expected.items()
        )
    if isinstance(actual, Fraction):
        return actual == Fraction(expected)
    return actual == expected


def run_demo(path):
    with closing(connect(path)) as db:
        initialize(db)
    fixture_root = Path(__file__).resolve().parent.parent / 'fixtures'
    cases = []
    for name in ('linked-power', 'linked-interruption', 'linked-heat'):
        case = parse((fixture_root / f'{name}.json').read_text(encoding='utf8'))
        receipts = []
        for step in case:
            response = submit(path, step['subsystem'], step['command'], step['data'])
            receipts.append({'key': step['data']['request_key'], **response})
            reasons_match = set(step.get('reasons', ())) <= set(response.get('reasons', ()))
            facts_match = matches_result(exact(response.get('result', {})), step.get('result_checks', {}))
            if response['status'] != step['expect'] or not reasons_match or not facts_match:
                return {'status': 'rejected', 'case': name, 'receipts': receipts}
        scene = case[0]['data']['scene']
        with closing(connect(path)) as db:
            snapshot = projection(Ledger(db, scene, 0))
        cases.append({'case': name, 'receipts': receipts, 'projection': snapshot})
    return {'status': 'ok', 'origin': ORIGIN, 'cases': cases}


def main(argv=None):
    parser = Parser(description='离线合成盐穴注采、热管理与井筒账')
    parser.add_argument('--db', required=True, help='SQLite 库路径')
    root = parser.add_subparsers(dest='subsystem', required=True)
    for name in ('init', 'demo', 'audit'):
        root.add_parser(name)
    for name in GROUPS:
        actions = root.add_parser(name).add_subparsers(dest='command', required=True)
        for action in ('register', 'execute'):
            actions.add_parser(action).add_argument('--input', required=True, type=Path)
        if name == 'gas':
            actions.add_parser('transfer').add_argument('--input', required=True, type=Path)
        reader = actions.add_parser('query')
        reader.add_argument('--scene', required=True)
        reader.add_argument('--object')
        reader.add_argument('--start', default=0, type=int)
        reader.add_argument('--end', default=10**9, type=int)
    try:
        args = parser.parse_args(argv)
        if args.subsystem == 'init':
            with closing(connect(args.db)) as db:
                initialize(db)
            response = {'status': 'ok', 'schema_version': 3, 'origin': ORIGIN}
        elif args.subsystem == 'demo':
            response = run_demo(args.db)
        elif args.subsystem == 'audit':
            response = audit(args.db)
        elif args.command == 'query':
            response = query(args.db, args)
        else:
            response = submit(args.db, args.subsystem, args.command, parse(args.input.read_text(encoding='utf8')))
    except sqlite3.Error as error:
        response = {'status': 'storage_error', 'message': str(error)}
    except (OSError, ValueError, TypeError, KeyError, OverflowError) as error:
        response = {'status': 'input_error', 'message': str(error)}
    print(dump(response))
    return EXIT[response['status']]


if __name__ == '__main__':
    raise SystemExit(main())
