"""Cell-local structure, liquid batches, frost and heat obligations."""
from fractions import Fraction as F
from .cooling import deliver
from .store import integer, name, number, require

TABLES = ('ice_cells', 'water_tanks', 'chip_bins', 'work_orders', 'shave_receipts',
          'water_applications', 'freeze_receipts', 'surface_observations', 'heat_batches',
          'heat_receipts', 'cold_deliveries', 'thermometer_rounds', 'calibration_records', 'handovers')
ROUTES = {
    'register': {'rule': 'rules', 'cell': 'ice_cells', 'tank': 'water_tanks', 'bin': 'chip_bins',
                 'work': 'work_orders', 'opening_cold': 'ice_cells', 'shave_plan': 'ice_cells',
                 'round': 'thermometer_rounds', 'calibration': 'calibration_records'},
    'execute': {'shave': 'ice_cells', 'water': 'ice_cells', 'freeze': 'ice_cells',
                'heat': 'ice_cells', 'observe': 'ice_cells', 'cancel': 'work_orders',
                'withdraw': 'calibration_records'},
}


def route(verb, action):
    return ROUTES[verb][action], verb == 'execute'


def thickness(cell, structure=None):
    mass = F(cell['structure']) if structure is None else structure
    return 1000 * mass / (F(cell['area']) * F(cell['density']))


def adjacent(first, second):
    if first.get('standalone') or second.get('standalone') or first['id'] == second['id']:
        return False
    x1, y1, x2, y2 = map(F, first['rect'])
    a1, b1, a2, b2 = map(F, second['rect'])
    return (((x2 == a1 or a2 == x1) and max(y1, b1) < min(y2, b2)) or
            ((y2 == b1 or b2 == y1) and max(x1, a1) < min(x2, a2)))


def geometry(book, cell, structure, rule):
    thick = thickness(cell, structure)
    low, high = F(rule['thin']), F(rule['thick'])
    limit = F(rule['neighbor'])
    neighbors = []
    for neighbor in book.rows('ice_cells'):
        if adjacent(cell, neighbor):
            book.evidence.add(neighbor['receipt'])
            diff = abs(thick - thickness(neighbor))
            neighbors.append(dict(cell=neighbor['id'], difference=diff, limit=limit, passed=diff <= limit,
                                  evidence=neighbor['receipt']))
    return dict(thickness=thick, bounds=[low, high], thickness_passed=low <= thick <= high,
                neighbors=neighbors)


def surface_change(book, table, cell, **changes):
    return book.update(table, cell, generation=cell['generation'] + 1,
                       changed=book.time, change_seq=book.seq, change_receipt=book.receipt, **changes)


def observe(book, table, cell, payload, key):
    book.check_time(cell)
    observed = integer(payload.get('observed', book.time))
    until = integer(payload['until'])
    require(observed <= book.time <= until or payload.get('mode') == 'archive', 'OBSERVATION_WINDOW')
    require(observed <= book.time and observed <= until, 'OBSERVATION_WINDOW')
    active = payload.get('mode', 'effective') == 'effective'
    require(payload.get('mode', 'effective') in ('effective', 'archive'), 'INVALID_INPUT')
    generation = integer(payload.get('generation', cell['generation']))
    instrument, round_id = payload.get('instrument'), payload.get('round')
    if instrument is not None or round_id is not None:
        instrument, round_id = name(instrument), name(round_id)
        require(active and book.find('thermometer_rounds', round_id) is not None, 'ROUND_REQUIRED')
    else:
        instrument = round_id = None
    if active:
        require(observed >= cell['changed'] and generation == cell['generation'], 'STALE_SURFACE')
        require(not any(row['observed'] > observed for row in book.rows('surface_observations')
                        if row['cell'] == cell['id'] and row['table'] == table and row['active']), 'STALE_SURFACE')
        require(not any(observed < row['end'] for row in book.rows('moisture_intervals')),
                'STALE_SURFACE')
    book.new('surface_observations', key, cell=cell['id'], table=table, generation=generation,
             observed=observed, until=until, temperature=number(payload['temperature']),
             instrument=instrument, round=round_id, source=name(payload['source']), active=active)
    if active:
        book.update(table, cell, observation=key)
    return dict(code='OK' if active else 'ARCHIVED', evidence=[key, *sorted(book.evidence)])


def reading(row):
    """Direct or instrument reading carried by a surface observation."""
    if row.get('instrument'):
        return dict(instrument=row['instrument'], round=row['round'], temperature=F(row['temperature']))
    return dict(instrument=None, round=None, temperature=F(row['temperature']))


def surface(book, table, cell, start, end, age=None):
    candidates = [r for r in book.rows('surface_observations')
                  if r['cell'] == cell['id'] and r['table'] == table and r['active']
                  and r['time'] <= start and r['observed'] <= start
                  and r['seq'] >= cell['change_seq'] and r['generation'] == cell['generation']]
    if not candidates:
        return None
    newest = max(r['observed'] for r in candidates)
    latest = [r for r in candidates if r['observed'] == newest]
    if len({r['temperature'] for r in latest}) > 1:
        return None
    valid = [r for r in latest if r['until'] >= end and (age is None or end - r['observed'] <= age)]
    if not valid:
        return None
    row = max(valid, key=lambda r: r['seq'])
    book.evidence.update((row['id'], row['receipt']))
    return row


def opening_cell(book, table, target, payload, area, **data):
    require(book.find('ice_cells', target) is None and book.find('air_surfaces', target) is None,
            'ALREADY_REGISTERED')
    require(not any(row['end'] > book.time for row in book.rows('moisture_intervals')), 'TIME_ORDER')
    frost = number(payload.get('frost', 0), 0)
    source = name(payload['source'])
    row = book.new(table, target, area=area, frost=frost, generation=0, changed=book.time,
                   change_seq=book.seq, change_receipt=book.receipt, source=source, **data)
    book.move('g', f'opening:{source}', f'frost:{target}', frost)
    return row


def allocations(book, cell, ids):
    require(isinstance(ids, list) and ids, 'COLD_REQUIRED')
    seen = set()
    rows = []
    for key in ids:
        name(key)
        require(key not in seen, 'COLD_DUPLICATE')
        seen.add(key)
        row = book.find('cold_deliveries', key)
        require(row and row['target'] == cell['id'] and not row.get('is_load'), 'COLD_UNPROVEN', delivery=key)
        book.check_time(row)
        book.evidence.update((row['receipt'], row['origin']))
        rows.append(row)
    return rows, sum((F(r['remaining']) for r in rows), F(0))


def spend(book, deliveries, energy, destination):
    used = []
    for row in deliveries:
        take = min(energy, F(row['remaining']))
        if take:
            book.update('cold_deliveries', row, remaining=F(row['remaining']) - take,
                        allocated=F(row['allocated']) + take)
            book.move('kJ', f'cold:{row["id"]}', destination, take)
            used.append(dict(delivery=row['id'], energy=take))
            energy -= take
    return used


def physical_witness(book, cell, p, batch):
    witness = p.get('witness')
    require(isinstance(witness, dict), 'WITNESS_REQUIRED')
    observed = integer(witness['observed'])
    require(witness['cell'] == cell['id'] and witness['batch'] == batch['id'] and
            max(batch['time'], cell['changed']) <= observed == book.time, 'WITNESS_MISMATCH')
    maximum = number(witness['maximum'], positive=True)
    book.witness(witness['id'], observed=observed, source=name(witness['source']),
                 cell=cell['id'], batch=batch['id'], maximum=maximum)
    return maximum


def apply(book, verb, action, target, p, actual):
    if verb == 'register' and action in ('round', 'calibration'):
        from .thermometer import apply as calibrate
        return calibrate(book, verb, action, target, p, actual)
    if verb == 'execute' and action == 'withdraw':
        from .thermometer import apply as calibrate
        return calibrate(book, verb, action, target, p, actual)
    if action == 'rule':
        values = {k: number(p[k], positive=True, config=True) for k in ('density','cpwater','latent')}
        values.update({k: number(p[k], 0) for k in ('thin','thick','neighbor','frost_limit')})
        values.update({k: number(p[k]) for k in ('temp_min','temp_max')})
        values['max_age'] = integer(p['max_age'])
        require(values['thin'] <= values['thick'] and values['temp_min'] <= values['temp_max'], 'LIMIT_ORDER')
        book.publish('ice', target, values)
        return {}
    if action in ('tank', 'bin'):
        source = name(p['source'])
        if action == 'tank':
            mass = number(p['mass'], 0)
            book.new('water_tanks', target, mass=mass, source=source)
            book.move('g', f'opening:{source}', f'tank:{target}', mass)
        else:
            book.new('chip_bins', target, structure=F(0), frost=F(0), source=source)
        return {}
    rule = book.rule('ice')
    if action == 'cell':
        require(isinstance(p['rect'], list) and len(p['rect']) == 4, 'INVALID_RECTANGLE')
        x, y, right, top = rect = list(map(number, p['rect']))
        require(x < right and y < top, 'INVALID_RECTANGLE')
        for cell in book.rows('ice_cells'):
            a, b, c, d = map(F, cell['rect'])
            require(not (max(x, a) < min(right, c) and max(y, b) < min(top, d)), 'LAYOUT_OVERLAP')
        area = (right - x) * (top - y)
        density = F(rule['density'])
        mass = area * number(p['thickness'], 0) * density / 1000
        opening_cell(book, 'ice_cells', target, p, area, rect=rect, density=density, structure=mass, rule=rule['id'])
        book.move('g', f'opening:{p["source"]}', f'structure:{target}', mass)
        return {}
    if action == 'work':
        cell = book.get('ice_cells', p['cell'])
        book.check_time(cell)
        book.new('work_orders', target, cell=cell['id'], state='open', rule=rule['id'], source=name(p['source']))
        return {}
    if action == 'cancel':
        work = book.get('work_orders', target)
        require(work['state'] == 'open', 'WORK_CLOSED')
        book.update('work_orders', work, state='cancelled')
        return {}
    cell = book.get('ice_cells', target)
    if action == 'observe':
        return observe(book, 'ice_cells', cell, p, actual)
    book.check_time(cell)
    require(not any(book.time < row['end'] for row in book.rows('moisture_intervals')), 'TIME_ORDER')
    if action == 'opening_cold':
        require(not cell.get('opening_cold') and cell['generation'] == 0 and book.time == cell['changed'] and
                not any(r['target'] == target for r in book.rows('cold_deliveries')) and
                not any(r['cell'] == target for r in book.rows('work_orders')), 'OPENING_CLOSED')
        source = name(p['source'])
        purpose = name(p['purpose'])
        amount = number(p['energy'], positive=True)
        deliver(book, p['delivery'], target, amount, f'opening:{source}', purpose)
        book.update('ice_cells', cell, opening_cold=p['delivery'])
        return dict(quantities=dict(energy=amount))
    if action in ('shave', 'water', 'freeze', 'shave_plan'):
        work = book.get('work_orders', p['work'])
        book.check_time(work)
        require(work['cell'] == target and work['state'] == 'open', 'WORK_CLOSED_OR_MISMATCH')
        if action != 'shave_plan':
            book.update('work_orders', work, rule=rule['id'])
    if action in ('shave', 'shave_plan'):
        structure, frost = (number(p[k], 0) for k in ('structure', 'frost'))
        require(structure <= F(cell['structure']) and frost <= F(cell['frost']), 'SHAVE_EXCEEDS_STOCK')
        after = F(cell['structure']) - structure
        decision = geometry(book, cell, after, rule)
        passed = decision['thickness_passed'] and all(r['passed'] for r in decision['neighbors'])
        if action == 'shave_plan':
            require(passed, 'SHAVE_LIMIT', decision=decision)
            return dict(quantities=decision)
        chips = book.get('chip_bins', p['bin'])
        book.update('chip_bins', chips, structure=F(chips['structure'])+structure, frost=F(chips['frost'])+frost)
        for kind, amount in [('structure', structure), ('frost', frost)]:
            book.move('g', f'{kind}:{target}', f'chips:{chips["id"]}:{kind}', amount)
        surface_change(book, 'ice_cells', cell, structure=after, frost=F(cell['frost']) - frost)
        book.new('shave_receipts', actual, cell=target, work=work['id'], bin=chips['id'], structure=structure,
                 frost=frost, rule=rule['id'], decision=decision)
        return dict(code='OK' if passed else 'SHAVE_OUT_OF_LIMITS', quantities=decision)
    if action == 'water':
        tank = book.get('water_tanks', p['tank'])
        amount, temp = number(p['mass'], positive=True), number(p['temperature'], 0)
        require(amount <= F(tank['mass']), 'WATER_INSUFFICIENT')
        cost = F(rule['cpwater']) * temp / 1000 + F(rule['latent'])
        book.update('water_tanks', tank, mass=F(tank['mass']) - amount)
        book.new('water_applications', actual, cell=target, work=work['id'], tank=tank['id'],
                 remaining=amount, mass=amount, temperature=temp, cost=cost, rule=rule['id'])
        book.move('g', f'tank:{tank["id"]}', f'liquid:{actual}', amount)
        surface_change(book, 'ice_cells', cell)
        return dict(quantities=dict(mass=amount, unit_cost=cost))
    if action == 'freeze':
        batch = book.get('water_applications', p['batch'])
        book.check_time(batch)
        require(batch['cell'] == target, 'BATCH_MISMATCH')
        remaining, cost = F(batch['remaining']), F(batch['cost'])
        requested = remaining if p['mass'] == 'remaining' else number(p['mass'], positive=True)
        require(0 < requested <= remaining, 'LIQUID_INSUFFICIENT')
        cold, available = allocations(book, cell, p.get('deliveries'))
        maximum = physical_witness(book, cell, p, batch)
        mass = min(requested, maximum, available / cost)
        require(mass > 0, 'COLD_INSUFFICIENT')
        used = spend(book, cold, mass * cost, f'freeze:{actual}')
        book.checkpoint('freeze_after_cold')
        book.update('water_applications', batch, remaining=remaining - mass)
        surface_change(book, 'ice_cells', cell, structure=F(cell['structure']) + mass)
        book.move('g', f'liquid:{batch["id"]}', f'structure:{target}', mass)
        quantities = dict(frozen=mass, remaining=remaining-mass, shortfall=requested-mass, energy=mass*cost)
        book.new('freeze_receipts', actual, cell=target, work=work['id'], batch=batch['id'], witness=p['witness']['id'],
                 allocations=used, rule=batch['rule'], work_rule=rule['id'], **quantities)
        return dict(code='PARTIAL_FREEZE' if mass < requested else 'OK', quantities=quantities)
    cold, available = allocations(book, cell, p.get('deliveries'))
    batches = sorted((r for r in book.rows('heat_batches') if r['cell'] == target and
                      r['table'] == 'ice_cells' and F(r['remaining']) > 0), key=lambda r: r['seq'])
    require(batches, 'HEAT_NOT_DUE')
    book.check_time(*batches)
    require(p.get('witness', {}).get('batch') == batches[0]['id'], 'HEAT_ORDER')
    measured = physical_witness(book, cell, p, batches[0])
    removed = min(measured, available, sum(F(r['remaining']) for r in batches))
    require(removed > 0, 'COLD_INSUFFICIENT')
    used = spend(book, cold, removed, f'heat-removal:{actual}')
    left = removed
    settled = []
    for batch in batches:
        take = min(left, F(batch['remaining']))
        if take:
            book.evidence.add(batch['origin'])
            book.update('heat_batches', batch, remaining=F(batch['remaining'])-take)
            book.move('kJ-heat', f'heat:{batch["id"]}', f'heat-removal:{actual}', take)
            settled.append(dict(batch=batch['id'], energy=take))
            left -= take
    surface_change(book, 'ice_cells', cell)
    book.new('heat_receipts', actual, cell=target, witness=p['witness']['id'], allocations=used,
             settled=settled, removed=removed, rule=rule['id'])
    return dict(quantities=dict(removed=removed))
