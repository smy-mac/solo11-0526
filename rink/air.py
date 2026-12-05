"""Moisture settlement, measured condensate and surface deposition."""
from fractions import Fraction as F
from .cooling import overlaps
from .ice import observe, opening_cell, surface, surface_change
from .store import integer, name, number, require

TABLES = ('air_zones', 'air_surfaces', 'moisture_intervals', 'dehumidifier_runs', 'frost_deposits',
          'air_receipts', 'heat_batches', 'surface_observations', 'frost_settlements', 'frost_weighings')
ROUTES = {
    'register': {'rule': 'rules', 'zone': 'air_zones', 'surface': 'air_surfaces', 'dehumidify_plan': 'air_zones'},
    'execute': {'settle': 'air_zones', 'overflow': 'air_zones', 'drain': 'air_zones', 'collect': 'air_zones',
                'observe': 'air_surfaces', 'frost_settle': 'air_zones', 'frost_weigh': 'air_zones'},
}
INTERVAL_ACTIONS = ('settle', 'overflow', 'frost_settle')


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


def is_cell_pending(book, cell_id):
    """A cell is frozen out of new surface work while its frost is unattributed."""
    for row in book.rows('frost_settlements'):
        if row['state'] == 'open' and cell_id not in row['fixed']:
            return True
    return False


def solve_bounds(bounds, fixed, caps, taken, total):
    """Feasible closed interval per open cell under the shared sum and per-cell caps.

    Returns ``(spans, feasible)`` where spans maps each open cell to the tightest
    ``[minimum, maximum]`` it can take across every compatible allocation.
    """
    remaining = total - sum(fixed.values(), F(0))
    open_cells = [cell for cell in bounds if cell not in fixed]
    low = {cell: max(bounds[cell][0], taken.get(cell, F(0))) for cell in open_cells}
    high = {cell: min(bounds[cell][1], caps[cell]) for cell in open_cells}
    sum_low, sum_high = sum(low.values(), F(0)), sum(high.values(), F(0))
    if not (sum_low <= remaining <= sum_high):
        return {}, False
    spans = {}
    for cell in open_cells:
        minimum = max(low[cell], remaining - (sum_high - high[cell]))
        maximum = min(high[cell], remaining - (sum_low - low[cell]))
        if minimum > maximum:
            return {}, False
        spans[cell] = (minimum, maximum)
    for cell, mass in fixed.items():
        if mass > caps[cell] or mass < taken.get(cell, F(0)):
            return {}, False
    return spans, True


def current_state(settlement):
    bounds = {cell: (F(item[0]), F(item[1])) for cell, item in settlement['bounds'].items()}
    fixed = {cell: F(mass) for cell, mass in settlement['fixed'].items()}
    caps = {item['cell']: F(item['potential']) for item in settlement['cells']}
    taken = {cell: F(mass) for cell, mass in settlement.get('taken', {}).items()}
    return bounds, fixed, caps, taken, F(settlement['total'])


def guaranteed_pending(book, cell_id):
    """Frost mass that every compatible allocation guarantees still holds for the cell."""
    for settlement in book.rows('frost_settlements'):
        if settlement['state'] != 'open' or cell_id in settlement['fixed']:
            continue
        bounds, fixed, caps, taken, total = current_state(settlement)
        spans, feasible = solve_bounds(bounds, fixed, caps, taken, total)
        if feasible:
            return settlement, spans[cell_id][0] - taken.get(cell_id, F(0))
        return settlement, F(0)
    return None, F(0)


def take_guaranteed_frost(book, settlement, cell_id, amount, chip_account):
    """Book an early shave against frost that is guaranteed but not yet attributed."""
    if amount <= 0:
        return
    row = book.get('frost_settlements', settlement['id'])
    taken = dict(row['taken'])
    taken[cell_id] = F(taken.get(cell_id, 0)) + amount
    cells = []
    for item in row['cells']:
        updated = dict(item)
        if item['cell'] == cell_id:
            updated['taken'] = F(item.get('taken', 0)) + amount
        cells.append(updated)
    book.update('frost_settlements', row, taken=taken, cells=cells)
    zone = book.get('air_zones', row['zone'])
    book.update('air_zones', zone, frost_pending=F(zone['frost_pending']) - amount)
    book.move('g', f'pending:frost:{row["id"]}', chip_account, amount)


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
                 spill_account=spill_account, source=source, settled_through=book.time,
                 frost_open=None, frost_pending=F(0))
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
    if action == 'frost_weigh':
        return apply_weigh(book, zone, target, p, actual)
    require(action in INTERVAL_ACTIONS, 'INVALID_INPUT')
    ctx = interval_context(book, zone, target, action, p, actual,
                           stored, spill, capacity, spill_account, tank_account, air_account)
    if action == 'frost_settle':
        return measured_tail(book, ctx, p, actual)
    return classic_tail(book, ctx, actual)


def interval_context(book, zone, target, action, p, actual,
                     stored, spill, capacity, spill_account, tank_account, air_account):
    """Shared validation for every moisture interval, up to the surface placements."""
    start, end = integer(p['start']), integer(p['end'])
    require(start < end == book.time and start >= zone['time'], 'INTERVAL_INVALID')
    require(not overlaps(start, end, book.rows('moisture_intervals')), 'INTERVAL_OVERLAP')
    require(not zone.get('frost_open'), 'FROST_ATTRIBUTION_OPEN', settlement=zone['frost_open'])
    rule = book.rule('air', start)
    pressure = p['pressure']
    observed = integer(pressure['observed'])
    require(start <= observed <= end, 'WITNESS_TIME')
    partial_pressure = number(pressure['value'], 0)
    book.witness(pressure['id'], kind='pressure', source=name(pressure['source']), observed=observed, value=partial_pressure)
    pressure_id = pressure['id']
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
    return dict(zone=zone, target=target, stored=stored, spill=spill, capacity=capacity,
                air_account=air_account, start=start, end=end, rule=rule, pressure_id=pressure_id,
                partial_pressure=partial_pressure, people=people, doors=doors, exhaust=exhaust,
                condensate=condensate, before=before, vapor=vapor, kept=kept, excess=excess,
                cells=cells, points=points)


def classic_tail(book, ctx, actual):
    zone, target = ctx['zone'], ctx['target']
    start, end, rule = ctx['start'], ctx['end'], ctx['rule']
    vapor, air_account = ctx['vapor'], ctx['air_account']
    placements = []
    for table, cell in ctx['cells']:
        require(cell['changed'] <= start, 'SURFACE_CHANGED_IN_INTERVAL', cell=cell['id'], changed=cell['changed'])
        book.evidence.add(cell['change_receipt'])
        obs = surface(book, table, cell, start, end)
        threshold = saturation(ctx['points'], F(obs['temperature'])) if obs else None
        if threshold is None:
            placements.append(dict(cell=cell['id'], code='SURFACE_UNPROVEN', frost=None, heat=None,
                                   observation=obs['id'] if obs else None, generation=cell['generation']))
            continue
        delta = ctx['partial_pressure'] - threshold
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
    book.update('air_zones', zone, vapor=vapor, stored=ctx['stored']+ctx['kept'],
                spill=ctx['spill']+ctx['excess'], settled_through=end)
    quantities = dict(before=ctx['before'], vapor=vapor, people=ctx['people'], doors=ctx['doors'],
                      exhaust=ctx['exhaust'], condensate=ctx['condensate'], stored=ctx['stored']+ctx['kept'],
                      overflow=ctx['excess'], spill=ctx['spill']+ctx['excess'])
    book.new('moisture_intervals', actual, zone=target, start=start, end=end, rule=rule['id'],
             pressure=ctx['pressure_id'], surfaces=placements, **quantities)
    code = 'OVERFLOW_RECORDED' if ctx['excess'] else ('SURFACE_UNPROVEN' if any(
        r['code'] != 'OK' for r in placements) else 'OK')
    return dict(code=code, quantities=quantities, surfaces=placements)


def measured_tail(book, ctx, p, actual):
    """Settle an interval against a named scale ticket of actually weighed new frost."""
    measure = p.get('frost_measure')
    require(isinstance(measure, dict), 'INVALID_INPUT')
    total = number(measure['mass'], 0)
    observed = integer(measure.get('observed', ctx['end']))
    require(ctx['start'] <= observed <= ctx['end'], 'WITNESS_TIME')
    book.witness(name(measure['id']), kind='frost_measure', source=name(measure['source']),
                 mass=total, observed=observed)
    raw_bounds = p.get('bounds')
    require(isinstance(raw_bounds, list) and raw_bounds, 'INVALID_INPUT')
    start, end, rule = ctx['start'], ctx['end'], ctx['rule']
    bounds, caps, basis, generations = {}, {}, {}, {}
    for table, cell in ctx['cells']:
        require(table == 'ice_cells', 'FROST_STRUCTURE_ONLY', cell=cell['id'])
        require(cell['changed'] <= start, 'SURFACE_CHANGED_IN_INTERVAL',
                cell=cell['id'], changed=cell['changed'])
        book.evidence.add(cell['change_receipt'])
        obs = surface(book, table, cell, start, end)
        threshold = saturation(ctx['points'], F(obs['temperature'])) if obs else None
        require(obs is not None and threshold is not None, 'SURFACE_UNPROVEN', cell=cell['id'])
        delta = ctx['partial_pressure'] - threshold
        potential = F(cell['area']) * F(rule['k']) * max(F(0), delta) * (end - start)
        caps[cell['id']] = potential
        basis[cell['id']] = dict(delta=delta, threshold=threshold, observation=obs['id'])
        generations[cell['id']] = cell['generation']
    seen = set()
    for item in raw_bounds:
        cell_id = name(item['cell'])
        require(cell_id in caps and cell_id not in seen, 'FROST_BOUND_UNKNOWN', cell=cell_id)
        seen.add(cell_id)
        low, high = number(item['low'], 0), number(item['high'], 0)
        require(low <= high, 'INVALID_INPUT', cell=cell_id)
        bounds[cell_id] = (low, high)
    require(seen == set(caps), 'FROST_BOUND_INCOMPLETE',
            missing=sorted(set(caps) - seen), extra=sorted(seen - set(caps)))
    require(total <= ctx['vapor'], 'FROST_EXCEEDS_VAPOR', available=ctx['vapor'], weighed=total)
    spans, feasible = solve_bounds(bounds, {}, caps, {}, total)
    require(feasible, 'FROST_NO_SOLUTION')
    pending_account = f'pending:frost:{actual}'
    book.move('g', ctx['air_account'], pending_account, total)
    vapor_after = ctx['vapor'] - total
    fixed, taken = {}, {}
    cells = []
    determined_total = F(0)
    for cell_id in sorted(caps):
        low, high = bounds[cell_id]
        record = dict(cell=cell_id, code='OK', frost=None, heat=None, delta=basis[cell_id]['delta'],
                      threshold=basis[cell_id]['threshold'], observation=basis[cell_id]['observation'],
                      generation=generations[cell_id], potential=caps[cell_id],
                      bound=[low, high], span=list(spans[cell_id]), taken=F(0))
        if spans[cell_id][0] == spans[cell_id][1]:
            frost = spans[cell_id][0]
            fixed[cell_id] = frost
            determined_total += frost
            record['frost'], record['heat'] = frost, frost * F(rule['latent'])
            key = f'{book.seq}:{len(cells) + 1}'
            deposit_frost(book, cell_id, frost, actual, rule['id'], pending_account, key,
                          basis[cell_id], generations[cell_id])
        cells.append(record)
    pending_mass = total - determined_total
    settlement = dict(zone=ctx['target'], interval=actual, start=start, end=end, rule=rule['id'],
                      measure=measure['id'], total=total, vapor_cap=ctx['vapor'],
                      bounds={cell_id: list(bounds[cell_id]) for cell_id in sorted(bounds)},
                      fixed=fixed, taken=taken, cells=cells, pending=pending_mass,
                      state='closed' if pending_mass == 0 else 'open')
    book.new('frost_settlements', actual, **settlement)
    zone_changes = dict(vapor=vapor_after, stored=ctx['stored']+ctx['kept'],
                        spill=ctx['spill']+ctx['excess'], settled_through=end, frost_pending=pending_mass)
    if pending_mass:
        zone_changes['frost_open'] = actual
    book.update('air_zones', ctx['zone'], **zone_changes)
    quantities = dict(before=ctx['before'], vapor=vapor_after, people=ctx['people'], doors=ctx['doors'],
                      exhaust=ctx['exhaust'], condensate=ctx['condensate'],
                      stored=ctx['stored']+ctx['kept'], overflow=ctx['excess'],
                      spill=ctx['spill']+ctx['excess'], measured=total, pending=pending_mass,
                      determined=determined_total)
    interval_row = dict(zone=ctx['target'], start=start, end=end, rule=rule['id'],
                        pressure=ctx['pressure_id'], surfaces=cells,
                        settlement=actual, measured_total=total, **quantities)
    book.new('moisture_intervals', actual, **interval_row)
    return dict(code='FROST_MEASURED' if pending_mass else 'OK', quantities=quantities,
                surfaces=cells, spans={cell_id: list(span) for cell_id, span in spans.items()},
                settlement=actual)


def deposit_frost(book, cell_id, frost, interval_id, rule_id, source_account, key, basis, generation):
    """Move attributed frost onto the cell and book its full deposition heat once."""
    rule = book.get('rules', rule_id)
    heat = frost * F(rule['latent'])
    placement = dict(cell=cell_id, code='OK', frost=frost, heat=heat, delta=basis['delta'],
                     threshold=basis['threshold'], observation=basis['observation'], generation=generation)
    book.move('g', source_account, f'frost:{cell_id}', frost)
    book.checkpoint('air_before_heat')
    book.new('frost_deposits', key, interval=interval_id, rule=rule_id, **placement)
    book.new('heat_batches', key, cell=cell_id, table='ice_cells', remaining=heat, heat=heat, deposit=key)
    book.move('kJ-heat', f'deposition:{key}', f'heat:{key}', heat)
    cell = book.get('ice_cells', cell_id)
    surface_change(book, 'ice_cells', cell, frost=F(cell['frost']) + frost)


def apply_weigh(book, zone, target, p, actual):
    """Adopt a later named scale ticket against an open measured settlement."""
    settlement_id = name(p['settlement'])
    settlement = book.find('frost_settlements', settlement_id)
    require(settlement is not None and settlement['zone'] == target, 'UNKNOWN_OBJECT',
            table='frost_settlements', object=settlement_id)
    require(settlement['state'] == 'open', 'FROST_SETTLEMENT_CLOSED', settlement=settlement_id)
    ticket = p.get('frost_weighing')
    require(isinstance(ticket, dict), 'INVALID_INPUT')
    cell_id = name(ticket['cell'])
    mass = number(ticket['mass'], 0)
    observed = integer(ticket['observed'])
    require(settlement['end'] <= observed <= book.time, 'WITNESS_TIME')
    book.witness(name(ticket['id']), kind='frost_weighing', source=name(ticket['source']),
                 mass=mass, observed=observed, cell=cell_id, settlement=settlement_id)
    bounds, fixed, caps, taken, total = current_state(settlement)
    require(cell_id in bounds and cell_id not in fixed, 'FROST_CELL_NOT_OPEN', cell=cell_id)
    low, high = bounds[cell_id]
    require(low <= mass <= high, 'FROST_OUT_OF_BOUNDS', cell=cell_id, bounds=[low, high])
    trial = dict(fixed)
    trial[cell_id] = mass
    spans, feasible = solve_bounds(bounds, trial, caps, taken, total)
    require(feasible, 'FROST_NO_SOLUTION', cell=cell_id)
    adopted = []
    fixed[cell_id] = mass
    pending_account = f'pending:frost:{settlement_id}'
    basis = next(item for item in settlement['cells'] if item['cell'] == cell_id)
    finalize_cell(book, settlement, cell_id, mass, taken.get(cell_id, F(0)),
                  actual, pending_account, basis, adopted)
    # A cell is booked on its own named ticket. The one unavoidable remainder is settled
    # as the last residual; other merely-tightened cells wait for their own scale ticket.
    open_cells = [cell for cell in bounds if cell not in fixed]
    if len(open_cells) == 1:
        last = open_cells[0]
        residual = spans[last][0]
        require(residual == spans[last][1] and residual == total - sum(fixed.values(), F(0)),
                'FROST_NO_SOLUTION')
        fixed[last] = residual
        last_basis = next(item for item in settlement['cells'] if item['cell'] == last)
        finalize_cell(book, settlement, last, residual, taken.get(last, F(0)),
                      f'{actual}:residual', pending_account, last_basis, adopted)
        open_cells = []
    row = book.get('frost_settlements', settlement_id)
    cells = []
    for item in row['cells']:
        updated = dict(item)
        if item['cell'] in fixed and updated['frost'] is None:
            frost = fixed[item['cell']]
            updated['frost'] = frost
            updated['heat'] = frost * F(book.get('rules', row['rule'])['latent'])
        cells.append(updated)
    pending_mass = total - sum(fixed.values(), F(0))
    state = 'closed' if not open_cells else 'open'
    book.update('frost_settlements', row, fixed=fixed, cells=cells, pending=pending_mass, state=state)
    zone_row = book.get('air_zones', target)
    zone_changes = dict(frost_pending=pending_mass)
    if state == 'closed':
        zone_changes['frost_open'] = None
    book.update('air_zones', zone_row, **zone_changes)
    book.new('frost_weighings', actual, settlement=settlement_id, zone=target, cell=cell_id, mass=mass,
             witness=ticket['id'], adopted=adopted, state=state)
    quantities = dict(cell=cell_id, mass=mass, pending=pending_mass,
                      fixed=dict(fixed), spans={cell: list(span) for cell, span in spans.items()})
    return dict(code='FROST_CLOSED' if state == 'closed' else 'FROST_ADOPTED',
                quantities=quantities, adopted=adopted, settlement=settlement_id)


def finalize_cell(book, settlement, cell_id, frost, already_taken, actual, pending_account, basis, adopted):
    """Attribute one cell's full deposition mass, net of frost physically removed early."""
    cell = book.get('ice_cells', cell_id)
    onto_cell = frost - already_taken
    if onto_cell > 0:
        book.move('g', pending_account, f'frost:{cell_id}', onto_cell)
    heat = frost * F(book.get('rules', settlement['rule'])['latent'])
    key = actual
    book.checkpoint('air_before_heat')
    book.new('frost_deposits', key, interval=settlement['interval'], rule=settlement['rule'],
             cell=cell_id, table='ice_cells', code='OK', frost=frost, heat=heat,
             delta=basis['delta'], threshold=basis['threshold'],
             observation=basis['observation'], generation=basis['generation'],
             weighing=actual.split(':residual')[0], taken=already_taken)
    book.new('heat_batches', key, cell=cell_id, table='ice_cells', remaining=heat, heat=heat, deposit=key)
    book.move('kJ-heat', f'deposition:{key}', f'heat:{key}', heat)
    surface_change(book, 'ice_cells', cell, frost=F(cell['frost']) + onto_cell)
    adopted.append(dict(cell=cell_id, frost=frost, heat=heat, taken=already_taken,
                        onto_cell=onto_cell, deposit=key))
