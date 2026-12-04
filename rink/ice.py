"""Cell-local structure, liquid batches, frost and heat obligations."""
from fractions import Fraction as F
from .cooling import deliver
from .store import integer, name, number, require

TABLES = ('ice_cells', 'water_tanks', 'chip_bins', 'work_orders', 'shave_receipts',
          'water_applications', 'freeze_receipts', 'surface_observations', 'heat_batches',
          'heat_receipts', 'cold_deliveries', 'handovers', 'resurfacer_permits')
ROUTES = {
    'register': {'rule': 'rules', 'cell': 'ice_cells', 'tank': 'water_tanks', 'bin': 'chip_bins',
                 'work': 'work_orders', 'opening_cold': 'ice_cells', 'shave_plan': 'ice_cells',
                 'permit': 'resurfacer_permits'},
    'execute': {'shave': 'ice_cells', 'water': 'ice_cells', 'freeze': 'ice_cells',
                'heat': 'ice_cells', 'observe': 'ice_cells', 'cancel': 'work_orders',
                'resurface': 'resurfacer_permits', 'move': 'resurfacer_permits',
                'recheck': 'resurfacer_permits'},
}

PERMIT_POLICIES = ('dock_first', 'complete')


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
    if active:
        require(observed >= cell['changed'] and generation == cell['generation'], 'STALE_SURFACE')
        require(not any(row['observed'] > observed for row in book.rows('surface_observations')
                        if row['cell'] == cell['id'] and row['table'] == table and row['active']), 'STALE_SURFACE')
        require(not any(observed < row['end'] for row in book.rows('moisture_intervals')),
                'STALE_SURFACE')
    book.new('surface_observations', key, cell=cell['id'], table=table, generation=generation,
             observed=observed, until=until, temperature=number(payload['temperature']),
             source=name(payload['source']), active=active)
    if active:
        book.update(table, cell, observation=key)
    return dict(code='OK' if active else 'ARCHIVED', evidence=[key, *sorted(book.evidence)])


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
    if action == 'permit':
        return permit_register(book, target, p)
    if action in ('resurface', 'move', 'recheck'):
        return permit_execute(book, action, target, p, actual)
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
        if action == 'shave_plan':
            after = F(cell['structure']) - structure
            decision = geometry(book, cell, after, rule)
            require(decision['thickness_passed'] and all(r['passed'] for r in decision['neighbors']),
                    'SHAVE_LIMIT', decision=decision)
            return dict(quantities=decision)
        decision = shave_apply(book, cell, work, p['bin'], structure, frost, rule, actual)
        return dict(code='OK' if decision['thickness_passed'] and
                    all(r['passed'] for r in decision['neighbors']) else 'SHAVE_OUT_OF_LIMITS',
                    quantities=decision)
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


def shave_apply(book, cell, work, bin_id, structure, frost, rule, actual):
    """Book one physical shave: chips, surface generation, ledger and receipt."""
    after = F(cell['structure']) - structure
    decision = geometry(book, cell, after, rule)
    chips = book.get('chip_bins', bin_id)
    book.update('chip_bins', chips, structure=F(chips['structure'])+structure, frost=F(chips['frost'])+frost)
    for kind, amount in [('structure', structure), ('frost', frost)]:
        book.move('g', f'{kind}:{cell["id"]}', f'chips:{chips["id"]}:{kind}', amount)
    surface_change(book, 'ice_cells', cell, structure=after, frost=F(cell['frost']) - frost)
    book.new('shave_receipts', actual, cell=cell['id'], work=work['id'], bin=chips['id'], structure=structure,
             frost=frost, rule=rule['id'], decision=decision)
    return decision


def require_ids(values, label):
    require(isinstance(values, list) and values, 'INVALID_INPUT', field=label)
    seen = set()
    for value in values:
        name(value)
        require(value not in seen, 'PERMIT_DUPLICATE_CELL', field=label, cell=value)
        seen.add(value)
    return list(values)


def adjacency_graph(book):
    cells = book.rows('ice_cells')
    graph = {cell['id']: set() for cell in cells}
    for i, first in enumerate(cells):
        for second in cells[i + 1:]:
            if adjacent(first, second):
                graph[first['id']].add(second['id'])
                graph[second['id']].add(first['id'])
    return graph


def shortest_path(graph, passable, start, goals):
    """Shortest route over shared-edge neighbors; a passable goal may be entered."""
    if start in goals:
        return [start]
    queue = [start]
    back = {start: None}
    while queue:
        current = queue.pop(0)
        for neighbor in sorted(graph.get(current, ())):
            if neighbor in back or neighbor not in passable:
                continue
            back[neighbor] = current
            if neighbor in goals:
                path = [neighbor]
                while back[path[-1]] is not None:
                    path.append(back[path[-1]])
                return path[::-1]
            queue.append(neighbor)
    return None


def move_steps(path):
    return [dict(kind='move', **{'from': a}, to=b) for a, b in zip(path, path[1:])]


def cut_step(work_id, cell_id, bin_id, structure, frost, decision=None):
    step = dict(kind='cut', work=work_id, cell=cell_id, bin=bin_id,
                structure=structure, frost=frost)
    if decision is not None:
        step['decision'] = decision
    return step


def permit_register(book, target, p):
    policy = p.get('policy', 'dock_first')
    require(policy in PERMIT_POLICIES, 'INVALID_INPUT', field='policy')
    start = name(p['start'])
    refuges = require_ids(p.get('refuges'), 'refuges')
    blockables = require_ids(p.get('blockables'), 'blockables')
    require(not (set(refuges) & set(blockables)), 'PERMIT_DUPLICATE_CELL',
            field='refuges/blockables', cell=sorted(set(refuges) & set(blockables)))
    cap = number(p['frost_cap'], 0)
    cuts = p.get('cuts')
    require(isinstance(cuts, list) and cuts, 'INVALID_INPUT', field='cuts')
    bin_id = name(p['bin'])
    book.get('chip_bins', bin_id)
    book.get('ice_cells', start)
    for cell_id in (*refuges, *blockables):
        book.get('ice_cells', cell_id)
    require(book.find('resurfacer_permits', target) is None, 'ALREADY_REGISTERED')
    graph = adjacency_graph(book)
    rule = book.rule('ice')
    jobs = []
    work_ids = set()
    for item in cuts:
        work = book.get('work_orders', name(item['work']))
        require(work['id'] not in work_ids, 'PERMIT_DUPLICATE_WORK', work=work['id'])
        work_ids.add(work['id'])
        require(work['state'] == 'open', 'WORK_CLOSED_OR_MISMATCH', work=work['id'])
        structure = number(item['structure'], positive=True)
        frost = number(item.get('frost', 0), 0)
        require(frost <= F(book.get('ice_cells', work['cell'])['frost']),
                'SHAVE_EXCEEDS_STOCK', cell=work['cell'])
        jobs.append(dict(work=work['id'], cell=work['cell'], bin=bin_id,
                         structure=structure, frost=frost))
    initial = {cell['id']: F(cell['structure']) for cell in book.rows('ice_cells')}
    passable = {cell_id for cell_id in graph if F(book.get('ice_cells', cell_id)['frost']) <= cap}
    # Normal plan: every named cut in order, then a route into any refuge.
    normal = []
    projected = dict(initial)
    position = start
    for job in jobs:
        path = shortest_path(graph, passable, position, {job['cell']})
        require(path is not None, 'PERMIT_UNREACHABLE_CELL', cell=job['cell'])
        normal.extend(move_steps(path))
        cell = book.get('ice_cells', job['cell'])
        require(job['structure'] <= projected[job['cell']], 'SHAVE_EXCEEDS_STOCK', cell=job['cell'])
        after = projected[job['cell']] - job['structure']
        decision = geometry(book, cell, after, rule)
        normal.append(cut_step(job['work'], job['cell'], bin_id, job['structure'], job['frost'], decision))
        projected[job['cell']] = after
        position = job['cell']
    retreat = shortest_path(graph, passable, position, set(refuges))
    require(retreat is not None, 'PERMIT_NO_RETREAT')
    normal.extend(move_steps(retreat))
    # Contingency plans: after any cut that has actually run, each allowed closure
    # (a non-current cell) must still leave a route to a refuge. At most one closure
    # happens on a permit, and the closed cell stays impassable afterwards.
    contingencies = {}
    cuts_done = 0
    position = start
    for job in jobs:
        path = shortest_path(graph, passable, position, {job['cell']})
        position = path[-1]
        cuts_done += 1
        state_now = dict(initial)
        for done in jobs[:cuts_done]:
            state_now[done['cell']] -= done['structure']
        prefix = [cut_step(j['work'], j['cell'], bin_id, j['structure'], j['frost']) for j in jobs[:cuts_done]]
        for closed in blockables:
            if closed == position:
                continue
            blocked_passable = passable - {closed}
            escape = shortest_path(graph, blocked_passable, position, set(refuges))
            require(escape is not None, 'PERMIT_NO_RETREAT', after_cut=cuts_done, closed=closed)
            plan = prefix + move_steps(escape)
            if policy == 'complete':
                continuation = permit_continuation(book, graph, blocked_passable, refuges,
                                                    jobs, cuts_done, position, bin_id, rule, state_now)
                if continuation is not None:
                    plan = prefix + continuation
            contingencies[f'{cuts_done}:{closed}'] = plan
        position = job['cell']
    row = book.new('resurfacer_permits', target, policy=policy, start=start, position=start,
                   refuges=refuges, blockables=blockables, frost_cap=cap, bin=bin_id,
                   jobs=jobs, normal_plan=normal, contingencies=contingencies, mode='normal',
                   state='issued', closed=None, cuts_done=0, rechecks=[], remaining=[j['work'] for j in jobs])
    return dict(quantities=permit_view(row))


def permit_continuation(book, graph, passable, refuges, jobs, cuts_done, position, bin_id, rule, state_now):
    """Under complete policy: finish every remaining cut when still feasible, then dock."""
    plan = []
    current = position
    state = dict(state_now)
    for job in jobs[cuts_done:]:
        path = shortest_path(graph, passable, current, {job['cell']})
        if path is None:
            return None
        cell = book.get('ice_cells', job['cell'])
        if job['structure'] > state[job['cell']]:
            return None
        plan.extend(move_steps(path))
        after = state[job['cell']] - job['structure']
        decision = geometry(book, cell, after, rule)
        plan.append(cut_step(job['work'], job['cell'], bin_id, job['structure'], job['frost'], decision))
        state[job['cell']] = after
        current = job['cell']
    retreat = shortest_path(graph, passable, current, set(refuges))
    if retreat is None:
        return None
    plan.extend(move_steps(retreat))
    return plan


def permit_execute(book, action, target, p, actual):
    permit = book.get('resurfacer_permits', target)
    book.check_time(permit)
    require(permit['state'] in ('issued', 'awaiting_recheck'), 'PERMIT_CLOSED')
    if action == 'resurface':
        require(permit['state'] == 'issued', 'PERMIT_RECHECK_PENDING')
        return permit_cut(book, permit, p, actual)
    if action == 'move':
        require(permit['state'] == 'issued', 'PERMIT_RECHECK_PENDING')
        return permit_move(book, permit, p)
    return permit_recheck(book, permit, p)


def permit_active_plan(permit):
    if permit['mode'] == 'normal':
        return permit['normal_plan']
    return permit['contingencies'][f'{permit["cuts_done"]}:{permit["closed"]}']


def permit_view(permit):
    return dict(permit=permit['id'], state=permit['state'], mode=permit['mode'], policy=permit['policy'],
                position=permit['position'], cuts_done=permit['cuts_done'], closed=permit['closed'],
                refuges=permit['refuges'], remaining=permit['remaining'], rechecks=permit['rechecks'],
                active_plan=permit_active_plan(permit))


def permit_cut(book, permit, p, actual):
    plan = permit_active_plan(permit)
    cuts_done = permit['cuts_done']
    cut_steps = [step for step in plan if step['kind'] == 'cut']
    require(cuts_done < len(cut_steps), 'PERMIT_STEP_MISMATCH')
    expected = cut_steps[cuts_done]
    require(p.get('work') == expected['work'], 'PERMIT_STEP_MISMATCH')
    work = book.get('work_orders', expected['work'])
    require(work['cell'] == expected['cell'] and work['state'] == 'open', 'WORK_CLOSED_OR_MISMATCH')
    require(permit['position'] == expected['cell'], 'PERMIT_STEP_MISMATCH')
    rule = book.rule('ice')
    book.update('work_orders', work, rule=rule['id'])
    cell = book.get('ice_cells', expected['cell'])
    book.check_time(cell)
    require(not any(book.time < row['end'] for row in book.rows('moisture_intervals')), 'TIME_ORDER')
    require(F(expected['structure']) <= F(cell['structure']) and
            F(expected['frost']) <= F(cell['frost']), 'SHAVE_EXCEEDS_STOCK', cell=cell['id'])
    decision = shave_apply(book, cell, work, expected['bin'], F(expected['structure']),
                           F(expected['frost']), rule, actual)
    remaining = list(permit['remaining'])
    remaining.remove(work['id'])
    updated = book.update('resurfacer_permits', permit, cuts_done=cuts_done + 1, remaining=remaining,
                          state='awaiting_recheck')
    return dict(code='OK' if decision['thickness_passed'] and
                all(r['passed'] for r in decision['neighbors']) else 'SHAVE_OUT_OF_LIMITS',
                quantities=permit_view(updated))


def permit_move(book, permit, p):
    destination = name(p['to'])
    # Frost gate first: a cell over the vehicle cap can never be entered, whether or
    # not it appears on the currently approved route.
    cell = book.get('ice_cells', destination)
    book.check_time(cell)
    require(permit['mode'] != 'blocked' or destination != permit['closed'],
            'FROST_CAP_BLOCKED', cell=destination)
    require(F(cell['frost']) <= F(permit['frost_cap']), 'FROST_CAP_BLOCKED', cell=destination,
            frost=F(cell['frost']), cap=F(permit['frost_cap']))
    plan = permit_active_plan(permit)
    # The suffix begins right after the last cut actually performed.
    suffix = 0
    cuts_seen = 0
    for index, step in enumerate(plan):
        if step['kind'] == 'cut':
            cuts_seen += 1
            if cuts_seen == permit['cuts_done']:
                suffix = index + 1
                break
    next_moves = []
    for index, step in enumerate(plan[suffix:], start=suffix):
        if step['kind'] != 'move':
            break
        next_moves.append((index, step))
    require(next_moves, 'PERMIT_STEP_MISMATCH')
    expected_index, expected = next(((index, step) for index, step in next_moves
                                     if step['from'] == permit['position']), (None, None))
    require(expected is not None and expected['to'] == destination, 'PERMIT_STEP_MISMATCH')
    final_step = expected_index == len(plan) - 1
    docked = final_step and destination in permit['refuges']
    state = 'docked' if docked else permit['state']
    updated = book.update('resurfacer_permits', permit, position=destination, state=state)
    return dict(code='DOCKED' if docked else 'OK', quantities=permit_view(updated))


def permit_recheck(book, permit, p):
    require(permit['cuts_done'] > 0, 'PERMIT_RECHECK_BEFORE_CUT')
    require(permit['state'] == 'awaiting_recheck', 'PERMIT_RECHECK_PENDING')
    outcome = p.get('outcome')
    require(outcome in ('normal', 'blocked'), 'INVALID_INPUT', field='outcome')
    cap = F(permit['frost_cap'])
    over = [cell_id for cell_id in permit['blockables']
            if F(book.get('ice_cells', cell_id)['frost']) > cap]
    if outcome == 'normal':
        # Once a closure is recorded, later normal rechecks only certify that no
        # additional listed cell crossed the limit; the closed cell stays closed.
        require(not [cell_id for cell_id in over if permit['mode'] != 'blocked'
                     or cell_id != permit['closed']],
                'PERMIT_RECHECK_CONTRADICTS_FROST', cells=over)
        rechecks = permit['rechecks'] + [dict(at=book.time, outcome='normal')]
        updated = book.update('resurfacer_permits', permit, state='issued', rechecks=rechecks)
        return dict(code='OK', quantities=permit_view(updated))
    require(permit['mode'] != 'blocked', 'PERMIT_ALREADY_BLOCKED')
    closed = name(p['closed'])
    require(closed in permit['blockables'], 'PERMIT_CELL_NOT_LISTED', cell=closed)
    cell = book.get('ice_cells', closed)
    require(F(cell['frost']) > cap, 'FROST_CAP_NOT_EXCEEDED', cell=closed)
    require(closed != permit['position'], 'PERMIT_CURRENT_CELL_BLOCKED', cell=closed)
    key = f'{permit["cuts_done"]}:{closed}'
    require(key in permit['contingencies'], 'PERMIT_NO_RETREAT', closed=closed)
    rechecks = permit['rechecks'] + [dict(at=book.time, outcome='blocked', closed=closed)]
    updated = book.update('resurfacer_permits', permit, mode='blocked', state='issued',
                          closed=closed, rechecks=rechecks)
    return dict(code='BLOCKED', quantities=permit_view(updated))
