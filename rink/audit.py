"""Recalculate all projections from the committed input journal."""
import json
from fractions import Fraction
from .store import TABLES, connect, init, submit


def differences(table, key, observed, expected, field=''):
    if observed == expected:
        return []
    if isinstance(observed, dict) and isinstance(expected, dict):
        return [item for prop in sorted(observed.keys() | expected.keys())
                for item in differences(table, key, observed.get(prop), expected.get(prop),
                                        f'{field}.{prop}' if field else prop)]
    result = dict(table=table, object=key, field=field, observed=observed, expected=expected)
    if isinstance(observed, str) and isinstance(expected, str):
        try:
            delta = Fraction(observed) - Fraction(expected)
            result['difference'] = f'{delta.numerator}/{delta.denominator}'
        except (ValueError, ZeroDivisionError):
            pass
    return [result]


def audit(db):
    rebuilt = connect(':memory:')
    db.execute('BEGIN')
    mismatches = []
    try:
        init(rebuilt)
        for row in db.execute('SELECT * FROM requests ORDER BY seq'):
            command = json.loads(row['command'])
            result = submit(rebuilt, command.pop('domain'), command.pop('verb'), dict(command, request_id=row['id']))
            mismatches.extend(differences('requests', row['id'], json.loads(row['result']), result))
        for table in (*TABLES, 'actions'):
            def read(connection):
                if table == 'actions':
                    return {row['id']: dict(command=json.loads(row['command']), result=json.loads(row['result']))
                            for row in connection.execute('SELECT * FROM actions')}
                return {row['id']: json.loads(row['data']) for row in connection.execute(f'SELECT * FROM {table}')}
            source, expected = read(db), read(rebuilt)
            for key in sorted(source.keys() | expected.keys()):
                mismatches.extend(differences(table, key, source.get(key), expected.get(key)))
    finally:
        db.rollback()
        rebuilt.close()
    return dict(code='AUDIT_DIFFERENCE' if mismatches else 'OK', status=2 if mismatches else 0,
                differences=mismatches)
