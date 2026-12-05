"""SQLite transaction boundary and exact ledger representation."""
import json
import re
import sqlite3
from fractions import Fraction

TABLES = tuple('rules coolant_branches cold_store cooling_intervals cooling_plans cold_deliveries ice_cells water_tanks chip_bins work_orders shave_receipts water_applications freeze_receipts surface_observations heat_batches heat_receipts air_zones air_surfaces moisture_intervals dehumidifier_runs frost_deposits air_receipts evidence thermometer_rounds calibration_records handovers ledger'.split())
MAXIMUM = 10**12


class Refusal(Exception):
    def __init__(self, code, **details):
        self.code = code
        self.details = details


def require(condition, code, **details):
    if not condition:
        raise Refusal(code, **details)


def number(value, minimum=None, *, positive=False, config=False):
    if config and isinstance(value, list) and len(value) == 2:
        require(all(type(x) is int and 0 < x <= MAXIMUM for x in value), 'INVALID_NUMBER')
        result = Fraction(*value)
    else:
        require(type(value) is int or (isinstance(value, str) and
                re.fullmatch(r'-?[0-9]{1,25}(?:\.[0-9]{1,9})?', value)), 'INVALID_NUMBER')
        result = Fraction(value)
    require(abs(result) <= MAXIMUM and (minimum is None or result >= minimum)
            and (not positive or result > 0), 'INVALID_NUMBER')
    return result


def integer(value):
    result = number(value, 0)
    require(result.denominator == 1, 'INVALID_TIME_OR_VERSION')
    return int(result)


def name(value):
    require(isinstance(value, str) and bool(value.strip()), 'INVALID_ID')
    return value


def encode(value):
    def fraction(item):
        if isinstance(item, Fraction):
            return f'{item.numerator}/{item.denominator}'
        raise TypeError(type(item))
    return json.dumps(value, default=fraction, sort_keys=True, ensure_ascii=False, allow_nan=False)


def validate_json(value):
    if isinstance(value, dict):
        for item in value.values():
            validate_json(item)
    elif isinstance(value, list):
        for item in value:
            validate_json(item)
    elif type(value) in (int, float, bool):
        number(value)


def connect(path):
    db = sqlite3.connect(path, isolation_level=None, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def init(db):
    db.execute('BEGIN IMMEDIATE')
    try:
        for table in TABLES:
            db.execute(f'CREATE TABLE IF NOT EXISTS {table}(id TEXT PRIMARY KEY, data TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS requests(seq INTEGER PRIMARY KEY, id TEXT UNIQUE, command TEXT, result TEXT)')
        db.execute('CREATE TABLE IF NOT EXISTS actions(id TEXT PRIMARY KEY, command TEXT, result TEXT)')
        db.commit()
    except BaseException:
        db.rollback()
        raise


class Book:
    def __init__(self, db, seq, time, receipt, fault=None):
        self.db, self.seq, self.time, self.receipt = db, seq, time, receipt
        self.fault = fault
        self.evidence = set()
        self.entry = 0

    def find(self, table, key):
        row = self.db.execute(f'SELECT data FROM {table} WHERE id=?', (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def get(self, table, key):
        name(key)
        row = self.find(table, key)
        require(row is not None, 'UNKNOWN_OBJECT', table=table, object=key)
        self.evidence.add(row['receipt'])
        return row

    def rows(self, table):
        return [json.loads(row[0]) for row in self.db.execute(f'SELECT data FROM {table} ORDER BY id')]

    def put(self, relation, key, **data):
        previous = self.find(relation, key)
        data.update(id=key, version=previous['version'] + 1 if previous else 1,
                    time=self.time, seq=self.seq, receipt=self.receipt,
                    origin=previous['origin'] if previous else self.receipt)
        self.db.execute(f'INSERT INTO {relation} VALUES(?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data',
                        (key, encode(data)))
        return data

    def new(self, relation, key, **data):
        name(key)
        require(self.find(relation, key) is None, 'ALREADY_REGISTERED', object=key)
        return self.put(relation, key, **data)

    def update(self, table, row, **changes):
        self.check_time(row)
        data = {k: v for k, v in row.items() if k not in ('id','version','time','seq','receipt','origin')}
        data.update(changes)
        return self.put(table, row['id'], **data)

    def check_time(self, *rows):
        require(all(row['time'] <= self.time for row in rows), 'TIME_ORDER')

    def move(self, unit, source, destination, amount):
        self.entry += 1
        self.new('ledger', f'{self.seq}:{self.entry}', unit=unit, source=source,
                 destination=destination, amount=Fraction(amount))

    def witness(self, key, **data):
        name(key)
        require(self.find('evidence', key) is None, 'EVIDENCE_REUSED', evidence=key)
        self.new('evidence', key, **data)
        self.evidence.add(key)

    def checkpoint(self, point):
        if self.fault:
            self.fault(point)

    def rule(self, domain, at=None):
        at = self.time if at is None else at
        candidates = [row for row in self.rows('rules') if row['domain'] == domain and row['time'] <= at]
        require(candidates, 'RULE_REQUIRED', domain=domain)
        row = max(candidates, key=lambda row: (row['time'], row['seq']))
        self.evidence.add(row['receipt'])
        return row

    def publish(self, domain, key, values):
        versions = [r for r in self.rows('rules') if r['domain'] == domain]
        self.check_time(*versions)
        return self.new('rules', f'{domain}:{key}', domain=domain, **values)


def submit(db, domain, verb, document, *, fault=None):
    """Process a request. Only committed outcomes reserve identity."""
    from . import air, cooling, handover, ice, thermometer
    modules = {'cooling': cooling, 'ice': ice, 'air': air, 'handover': handover,
               'thermometer': thermometer}
    try:
        require(isinstance(document, dict) and document.keys() <= {
            'request_id', 'action', 'target', 'time', 'expected_version', 'payload', 'actual_id'}, 'INVALID_INPUT')
        request = name(document['request_id'])
        action = name(document['action'])
        target = name(document['target'])
        time = integer(document['time'])
        expected = integer(document['expected_version'])
        payload = document['payload']
        require(isinstance(payload, dict), 'INVALID_INPUT')
        actual = document.get('actual_id')
        table, physical = modules[domain].route(verb, action)
        if physical or actual is not None:
            name(actual)
        body = dict(domain=domain, verb=verb, action=action, target=target, time=time,
                    payload=payload, actual_id=actual)
        signature = encode(body)
        command = encode(dict(body, expected_version=expected))
    except (Refusal, KeyError, TypeError, ValueError) as error:
        return {'code': getattr(error, 'code', 'INVALID_INPUT'), 'status': 2}
    try:
        db.execute('BEGIN IMMEDIATE')
        old = db.execute('SELECT command,result FROM requests WHERE id=?', (request,)).fetchone()
        if old:
            db.rollback()
            if old['command'] == command:
                return json.loads(old['result'])
            return dict(code='REQUEST_CONFLICT', status=2, request_id=request, receipt_id=request,
                        object=target, version=json.loads(old['result'])['version'], quantities={}, evidence=[])
        seq = db.execute('SELECT coalesce(max(seq),0)+1 FROM requests').fetchone()[0]
        book = Book(db, seq, time, request, fault)
        key = f'{domain}:{target}' if table == 'rules' else target
        previous = book.find(table, key)
        seen = previous['version'] if previous else 0
        base = dict(request_id=request, receipt_id=request, object=target,
                    seq=seq, version=seen, quantities={}, evidence=[])
        old = db.execute('SELECT command,result FROM actions WHERE id=?', (actual,)).fetchone() if actual else None
        if old and old['command'] == signature:
            result = json.loads(old['result'])
        else:
            db.execute('SAVEPOINT business')
            try:
                require(not old, 'ACTION_CONFLICT')
                validate_json(payload)
                require(seen == expected, 'VERSION_CONFLICT')
                details = modules[domain].apply(book, verb, action, target, payload, actual)
                current = book.find(table, key)
                result = dict(base, status=0, code='OK', evidence=sorted(book.evidence),
                              instance=actual, version=current['version'] if current else seen)
                result.update(details)
            except (Refusal, KeyError, ValueError, TypeError, IndexError) as error:
                db.execute('ROLLBACK TO business')
                result = dict(base, status=2, code=getattr(error, 'code', 'INVALID_INPUT'),
                              details=getattr(error, 'details', {}), evidence=sorted(book.evidence))
            db.execute('RELEASE business')
            if actual and result['status'] == 0:
                db.execute('INSERT INTO actions VALUES(?,?,?)', (actual, signature, encode(result)))
        db.execute('INSERT INTO requests VALUES(?,?,?,?)', (seq, request, command, encode(result)))
        db.commit()
        return json.loads(encode(result))
    except sqlite3.Error:
        db.rollback()
        return dict(code='STORAGE_RETRY', status=3, request_id=request, object=target)
    except BaseException:
        db.rollback()
        raise


def show(db, domain, target=None):
    from . import air, cooling, ice, handover, thermometer
    tables = {'cooling': cooling.TABLES, 'ice': ice.TABLES, 'air': air.TABLES,
              'thermometer': thermometer.TABLES}[domain]
    db.execute('BEGIN')
    try:
        book = Book(db, 0, 0, '')
        data = {table: book.rows(table) for table in (*tables, 'rules')}
        data['rules'] = [r for r in data['rules'] if r['domain'] == domain]
        history = []
        for row in db.execute('SELECT * FROM requests ORDER BY seq'):
            command = json.loads(row['command'])
            history.append(dict(command=command, result=json.loads(row['result'])))
        own_receipts = {r['receipt'] for table in data.values() for r in table}
        own_receipts.update(e for record in history if record['command']['domain'] == domain
                            for e in record['result']['evidence'])
        history = [record for record in history if record['command']['domain'] == domain or
                   record['result']['receipt_id'] in own_receipts]
        data['ledger'] = [r for r in book.rows('ledger') if r['receipt'] in own_receipts or
                          any(r['receipt'] == record['result']['receipt_id'] for record in history)]
        data['availability'] = [handover.availability(book, row)
                                for row in book.rows('handovers')]
        current = None
        if domain == 'ice' and data['ice_cells']:
            latest = max((row['time'] for table in TABLES for row in book.rows(table)
                          if table != 'handovers'), default=0)
            if data['rules']:
                book.time = latest
                data['availability'] = [handover.availability(book, row)
                                        for row in book.rows('handovers')]
                for stored in data.get('handovers', []):
                    stored['historical'] = handover.is_historical(book, stored)
                current = handover.assess(book)
        return dict(code='OK', status=0, object=target, state=data, history=history, current=current)
    finally:
        db.rollback()
