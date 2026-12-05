"""Moisture settlement, measured condensate and surface deposition."""
from fractions import Fraction as F
from .cooling import overlaps
from .ice import observe, opening_cell, surface, surface_change
from .store import integer, name, number, require

TABLES = ('air_zones', 'air_surfaces', 'moisture_intervals', 'dehumidifier_runs', 'frost_deposits',
          'air_receipts', 'heat_batches', 'surface_observations')
ROUTES = {
    'register': {'rule': 'rules', 'zone': 'air_zones', 'surface': 'air_surfaces', 'dehumidify_plan': 'air_zones'},
    'execute': {'settle': 'air_zones', 'overflow': 'air_zones', 'drain': 'air_zones',
                'collect': 'air_zones', 'observe': 'air_surfaces'},
}


def route(verb, action):
    return ROUTES[verb][action], verb == 'execute'


def saturation(points, temperature):
    for (left, low), (right, high) in zip(points, points[1:]):
        if left <= temperature <= right:
            return low + (high - low) * (temperature - left) / (right - left)
    return None


def readings(book, events, kind, start, end):
    require(isinstance(events, list), 'INVALID_INPUT')
    mass = F(0)
    for event in events:
        amount = number(event['mass'], 0)
        observed = integer(event['observed'])
        require(start <= observed <= end, 'WITNESS_TIME')
        book.witness(event['id'], kind=kind, source=name(event['source']), mass=amount, observed=observed)
        mass += amount
    return mass


def apply(book, verb, action, target, p, actual):
    if action == 'rule':
        require(isinstance(p['saturation'], list) and all(isinstance(pair, list) and len(pair) == 2
                for pair in p['saturation']), 'INVALID_SATURATION_TABLE')
        points = [(number(t), number(pressure, 0)) for t, pressure in p['saturation']]
        require(len(points) >= 2 and all(a[0] < b[0] for a, b in zip(points, points[1:])), 'INVALID_SATURATION_TABLE')
        values = {k: number(p[k], positive=True, config=True) for k in ('human','k','latent')}
        book.publish('air', target, dict(values, saturation=points))
        return {}
    if action == 'zone':
        require(not book.rows('air_zones'), 'ZONE_ALREADY_OPEN')
        book.rule('air')
        vapor, capacity = number(p['vapor'], 0), number(p['capacity'], 0)
        stored = number(p.get('stored', 0), 0)
        require(stored <= capacity, 'TANK_CAPACITY')
        source, spill_account = name(p['source']), name(p['spill_account'])
        book.new('air_zones', target, vapor=vapor, capacity=capacity, stored=stored, spill=F(0),
                 spill_account=spill_account, source=source, settled_through=book.time)
        book.move('g', f'opening:{source}', f'air:{target}', vapor)
        book.move('g', f'opening:{source}', f'condensate:{target}', stored)
        return {}
    if action == 'surface':
        require(not book.rows('moisture_intervals'), 'OPENING_CLOSED')
        area = number(p['area'], positive=True)
        cell = opening_cell(book, 'air_surfaces', target, p, area, standalone=True)
        if 'observation' in p:
            obs = p['observation']
            observe(book, 'air_surfaces', cell, obs, obs['id'])
        return {}
    if action == 'observe':
        return observe(book, 'air_surfaces', book.get('air_surfaces', target), p, actual)
    zone = book.get('air_zones', target)
    book.check_time(zone)
    stored, spill, capacity = (F(zone[k]) for k in ('stored','spill','capacity'))
    spill_account = f'spill:{zone["spill_account"]}'
    tank_account = f'condensate:{target}'
    air_account = f'air:{target}'
    if action == 'dehumidify_plan':
        estimate = number(p['estimate'], 0)
        require(estimate <= capacity - stored, 'TANK_CAPACITY', free=capacity-stored)
        book.new('air_receipts', book.receipt, kind=action, zone=target, estimate=estimate, free=capacity-stored)
        return dict(quantities=dict(estimate=estimate, free=capacity-stored))
    if action in ('drain', 'collect'):
        amount = number(p['mass'], positive=True)
        field, account = ('stored', tank_account) if action == 'drain' else ('spill', spill_account)
        require(amount <= F(zone[field]), 'RECOVERY_EXCEEDS_STOCK')
        destination = name(p['destination'])
        book.witness(p['witness'], source=name(p['source']), mass=amount, kind=action)
        book.move('g', account, f'recovery:{destination}', amount)
        book.update('air_zones', zone, **{field: F(zone[field]) - amount})
        book.new('air_receipts', actual, kind=action, zone=target, mass=amount, destination=destination)
        return dict(quantities=dict(mass=amount, remaining=F(zone[field])-amount))
    start, end = integer(p['start']), integer(p['end'])
    require(start < end == book.time and start >= zone['time'], 'INTERVAL_INVALID')
    require(not overlaps(start, end, book.rows('moisture_intervals')), 'INTERVAL_OVERLAP')
    rule = book.rule('air', start)
    pressure = p['pressure']
    observed = integer(pressure['observed'])
    require(start <= observed <= end, 'WITNESS_TIME')
    partial_pressure = number(pressure['value'], 0)
    book.witness(pressure['id'], kind='pressure', source=name(pressure['source']), observed=observed, value=partial_pressure)
    people = number(p['person_seconds'], 0) * F(rule['human'])
    doors = readings(book, p['doors'], 'door', start, end)
    exhaust = readings(book, p['exhaust'], 'exhaust', start, end)
    condensate = readings(book, p['condensate'], 'condensate', start, end)
    before = F(zone['vapor'])
    vapor = before + people + doors
    require(exhaust <= vapor and condensate <= vapor-exhaust, 'VAPOR_INSUFFICIENT')
    vapor -= exhaust + condensate
    kept = min(capacity - stored, condensate)
    excess = condensate - kept
    require(not excess or action == 'overflow', 'OVERFLOW_RECEIPT_REQUIRED', excess=excess)
    require(action != 'overflow' or excess > 0, 'NO_OVERFLOW')
    for source, dest, amount in [('occupants', air_account, people), ('doors', air_account, doors),
                                 (air_account, 'exhaust', exhaust), (air_account, tank_account, kept),
                                 (air_account, spill_account, excess)]:
        book.move('g', source, dest, amount)
    book.new('dehumidifier_runs', actual, zone=target, condensate=condensate, stored=kept, overflow=excess,
             sources=[event['id'] for event in p['condensate']], rule=rule['id'])
    cells = sorted(((table, cell) for table in ('ice_cells','air_surfaces') for cell in book.rows(table)),
                   key=lambda item: item[1]['id'])
    points = [tuple(map(F, point)) for point in rule['saturation']]
    placements = []
    for table, cell in cells:
        require(cell['changed'] <= start, 'SURFACE_CHANGED_IN_INTERVAL', cell=cell['id'], changed=cell['changed'])
        book.evidence.add(cell['change_receipt'])
        obs = surface(book, table, cell, start, end)
        # Instrument readings carry only a raw indication; they are for
        # delivery acceptance, never an absolute surface temperature here.
        if obs is not None and obs.get('instrument'):
            threshold = None
        else:
            threshold = saturation(points, F(obs['temperature'])) if obs else None
        if threshold is None:
            placements.append(dict(cell=cell['id'], code='SURFACE_UNPROVEN', frost=None, heat=None,
                                   observation=obs['id'] if obs else None, generation=cell['generation']))
            continue
        delta = partial_pressure - threshold
        frost = min(vapor, F(cell['area']) * F(rule['k']) * max(F(0), delta) * (end-start))
        heat = frost * F(rule['latent'])
        placement = dict(cell=cell['id'], code='OK', frost=frost, heat=heat, delta=delta, threshold=threshold,
                         observation=obs['id'], generation=cell['generation'])
        placements.append(placement)
        if frost:
            key = f'{book.seq}:{len(placements)}'
            vapor -= frost
            book.move('g', air_account, f'frost:{cell["id"]}', frost)
            book.new('frost_deposits', key, interval=actual, rule=rule['id'], **placement)
            book.checkpoint('air_before_heat')
            book.new('heat_batches', key, cell=cell['id'], table=table, remaining=heat, heat=heat, deposit=key)
            book.move('kJ-heat', f'deposition:{key}', f'heat:{key}', heat)
            surface_change(book, table, cell, frost=F(cell['frost'])+frost)
    book.update('air_zones', zone, vapor=vapor, stored=stored+kept, spill=spill+excess, settled_through=end)
    quantities = dict(before=before, vapor=vapor, people=people, doors=doors, exhaust=exhaust,
                      condensate=condensate, stored=stored+kept, overflow=excess, spill=spill+excess)
    book.new('moisture_intervals', actual, zone=target, start=start, end=end, rule=rule['id'],
             pressure=pressure['id'], surfaces=placements, **quantities)
    code = 'OVERFLOW_RECORDED' if excess else ('SURFACE_UNPROVEN' if any(
        r['code'] != 'OK' for r in placements) else 'OK')
    return dict(code=code, quantities=quantities, surfaces=placements)
