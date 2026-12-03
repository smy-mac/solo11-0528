import json
from contextlib import closing

from .store import TABLES, connect, initialize, submit


def audit(path):
    # Reuse the write transaction and validation path on an empty projection.
    from pathlib import Path
    from tempfile import TemporaryDirectory

    differences = []
    with TemporaryDirectory(prefix='cavernledger-audit-') as scratch, closing(connect(path)) as actual:
        target = Path(scratch) / 'replay.sqlite'
        actual.execute('BEGIN')
        with closing(connect(target)) as replay:
            initialize(replay)
            for event in actual.execute('SELECT * FROM events ORDER BY seq'):
                try:
                    data = json.loads(event['payload'])
                    request = data['data']
                    if request['scene'] != event['scene'] or request['request_key'] != event['request_key']:
                        differences.append({'table': 'events', 'seq': event['seq'], 'field': 'event_identity'})
                    result = submit(target, data['subsystem'], data['command'], request)
                    observed_result = json.loads(event['result'])
                    if result != observed_result:
                        differences.append({'table': 'events', 'seq': event['seq'], 'expected': result,
                                            'actual': observed_result})
                except (ValueError, TypeError, KeyError) as error:
                    differences.append({'table': 'events', 'seq': event['seq'], 'error': str(error)})
            for table in TABLES:
                def rows(db):
                    records = {}
                    for row in db.execute(f'SELECT * FROM {table}'):
                        try:
                            records[row['scene'], row['id']] = json.loads(row['data'])
                        except ValueError:
                            differences.append({'table': table, 'scene': row['scene'], 'id': row['id'],
                                                'error': 'invalid_projection_json'})
                    return records

                expected, observed = rows(replay), rows(actual)
                for scene, key in sorted(expected.keys() | observed.keys()):
                    left, right = expected.get((scene, key)), observed.get((scene, key))
                    if left != right:
                        differences.append({'table': table, 'scene': scene, 'id': key,
                                            'expected': left, 'actual': right})
    return {'status': 'audit_failed' if differences else 'ok', 'differences': differences}
