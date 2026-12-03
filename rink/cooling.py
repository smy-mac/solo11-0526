"""Measured coolant intervals and allocation of verified cold energy."""
from fractions import Fraction as F
from .store import integer, name, number, require

TABLES = ('coolant_branches', 'cold_store', 'cooling_plans', 'cooling_intervals', 'cold_deliveries')
ROUTES = {
    'register': {'rule': 'rules', 'store': 'cold_store', 'branch': 'coolant_branches', 'plan': 'coolant_branches', 'load': 'cold_deliveries'},
    'execute': {'interval': 'coolant_branches', 'interrupt': 'coolant_branches', 'repair': 'coolant_branches'},
}


def route(verb, action):
    return ROUTES[verb][action], verb == 'execute'


def deliver(book, key, target, quantity, source, origin):
    book.new('cold_deliveries', key, target=target, quantity=quantity, remaining=quantity,
             allocated=F(0), source=origin)
    book.move('kJ', source, f'cold:{key}', quantity)


def overlaps(a, b, intervals):
    return any(a < row['end'] and row['start'] < b and row['start'] < row['end'] for row in intervals)


def apply(book, verb, action, target, p, actual):
    if action == 'rule':
        book.publish('cooling', target, {k: number(p[k], positive=True, config=True) for k in ('cp', 'cop')})
        return {}
    if action == 'store':
        capacity = number(p['capacity'], 0)
        balance = number(p['balance'], 0)
        require(balance <= capacity, 'STORE_CAPACITY')
        require(not book.rows('cold_store'), 'STORE_ALREADY_OPEN')
        source = name(p['source'])
        book.new('cold_store', target, capacity=capacity, balance=balance, opening=balance,
                 opened=book.time, source=source)
        book.move('kJ', f'opening:{source}', f'store:{target}', balance)
        return {}
    if action == 'load':
        book.new('cold_deliveries', target, target=target, quantity=F(0), remaining=F(0), allocated=F(0),
                 source=name(p['source']), purpose=name(p['purpose']), is_load=True)
        return {}
    if action == 'branch':
        store = book.get('cold_store', p['store'])
        book.check_time(store)
        book.rule('cooling')
        book.new('coolant_branches', target, store=store['id'], state='available', source=name(p['source']))
        return {}
    branch = book.get('coolant_branches', target)
    book.check_time(branch)
    if action == 'repair':
        require(branch['state'] == 'locked', 'NO_ACTIVE_INCIDENT')
        require(integer(p['observed']) >= branch['time'] and integer(p['observed']) <= book.time,
                'STALE_REPAIR')
        require(p['incident'] == branch['incident'], 'STALE_REPAIR')
        book.evidence.add(branch['incident'])
        book.witness(p['witness'], source=name(p['source']), incident=p['incident'], observed=integer(p['observed']))
        book.update('coolant_branches', branch, state='available', repaired=integer(p['observed']))
        return {}
    start = integer(p['start'])
    end = integer(p['end'])
    if action == 'plan':
        require(book.time <= start < end, 'INTERVAL_INVALID')
        book.new('cooling_plans', p['plan'], branch=target, start=start, end=end,
                 destination=name(p['destination']), rule=book.rule('cooling')['id'])
        return {}
    require(branch['state'] == 'available', 'BRANCH_LOCKED')
    require(book.time == end and branch['time'] <= start and
            (start < end or (start == end and action == 'interrupt')), 'INTERVAL_INVALID')
    segment = name(p['segment'])
    require(book.find('cooling_intervals', segment) is None, 'SEGMENT_CLOSED')
    destination = name(p['destination'])
    if 'plan' in p:
        plan = book.get('cooling_plans', p['plan'])
        require(plan['branch'] == target and plan['destination'] == destination and
                plan['start'] <= start <= end <= plan['end'], 'PLAN_MISMATCH')
    cell = book.find('ice_cells', destination)
    load = book.find('cold_deliveries', destination)
    require(cell or (load and load.get('is_load')), 'UNKNOWN_DESTINATION')
    book.check_time(cell or load)
    book.evidence.add((cell or load)['origin'])
    store = book.get('cold_store', branch['store'])
    intervals = [r for r in book.rows('cooling_intervals') if r['store'] == store['id']]
    require(start >= store['opened'], 'TIME_ORDER')
    rule = book.rule('cooling', start)
    q = number(p['q'], positive=True)
    supply, return_temp = number(p['supply']), number(p['return'])
    require(return_temp >= supply, 'TEMPERATURE_ORDER')
    electrical, pump, draw, charge = (number(p[k], 0) for k in ('electricity','pump','draw','charge'))
    require(not (draw and charge), 'SIMULTANEOUS_TRANSFER')
    require(start < end or not any((electrical, pump, draw, charge)), 'ZERO_INTERVAL_ACTIVITY')
    before = F(store['balance'])
    at_start = F(store['opening']) + sum(F(r['charge']) - F(r['draw']) for r in intervals if r['end'] <= start)
    require(draw <= min(before, at_start), 'STORE_INSUFFICIENT', available=min(before, at_start))
    require(not overlaps(start, end, intervals), 'INTERVAL_OVERLAP')
    book.check_time(store)
    after = before - draw + charge
    require(after <= F(store['capacity']), 'STORE_CAPACITY')
    cooling = q * F(rule['cp']) * (return_temp - supply) * (end - start) / 1000
    generated = electrical * F(rule['cop'])
    excess = generated + draw - cooling - charge
    require(excess >= 0, 'SUPPLY_INSUFFICIENT', required=cooling + charge, available=generated + draw)
    reason = None
    if action == 'interrupt':
        reason = p['reason']
        require(reason in ('PUMP_STOP', 'PIPE_FROZEN'), 'INVALID_INTERRUPTION')
    interval_account = f'interval:{segment}'
    for unit, source, dest, quantity in (
        ('kJ-electric', 'meter:plant', interval_account, electrical),
        ('kJ-electric', 'meter:pump', interval_account, pump),
        ('kJ', 'plant', interval_account, generated),
        ('kJ', f'store:{store["id"]}', interval_account, draw),
        ('kJ', interval_account, f'store:{store["id"]}', charge),
        ('kJ', interval_account, 'unused', excess),
    ):
        book.move(unit, source, dest, quantity)
    deliver(book, actual, destination, cooling, interval_account, segment)
    quantities = dict(cooling=cooling, generated=generated, electricity=electrical, pump=pump,
                      draw=draw, charge=charge, unused=excess, before=before, after=after)
    book.new('cooling_intervals', segment, store=store['id'], branch=target, start=start, end=end,
             delivery=actual, destination=destination, q=q, supply=supply, return_temp=return_temp,
             rule=rule['id'], reason=reason, **quantities)
    book.update('cold_store', store, balance=after)
    book.update('coolant_branches', branch, state='locked' if reason else 'available',
                incident=actual if reason else None)
    return dict(quantities=quantities, code=reason or 'OK')
