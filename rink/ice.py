"""Cell-local structure, liquid batches, frost and heat obligations."""
from fractions import Fraction as F
from .cooling import deliver
from .store import integer, name, number, require

TABLES = ('ice_cells', 'cell_splits', 'water_tanks', 'chip_bins', 'work_orders', 'shave_receipts',
          'water_applications', 'freeze_receipts', 'surface_observations', 'heat_batches',
          'heat_receipts', 'cold_deliveries', 'handovers')
ROUTES = {
    'register': {'rule': 'rules', 'cell': 'ice_cells', 'tank': 'water_tanks', 'bin': 'chip_bins',
                 'work': 'work_orders', 'opening_cold': 'ice_cells', 'shave_plan': 'ice_cells'},
    'execute': {'shave': 'ice_cells', 'water': 'ice_cells', 'freeze': 'ice_cells',
                'heat': 'ice_cells', 'observe': 'ice_cells', 'split': 'ice_cells',
                'cancel': 'work_orders'},
}


def route(verb, action):
    return ROUTES[verb][action], verb == 'execute'


def active(cell):
    """Cells that still participate in field work and settlement; split parents are retired."""
    return cell.get('state', 'active') == 'active'


def rect_of(value):
    return tuple(F(v) for v in value)


def rect_area(rect):
    x1, y1, x2, y2 = rect
    return (x2 - x1) * (y2 - y1)


def rect_overlap_area(a, b):
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    width = max(F(0), min(ax2, bx2) - max(ax1, bx1))
    height = max(F(0), min(ay2, by2) - max(ay1, by1))
    return width * height


def partition_problem(old, children):
    """Exact two-rectangle tiling check. Returns a refusal code reason or None."""
    for rect in children:
        x1, y1, x2, y2 = rect
        ox1, oy1, ox2, oy2 = old
        if not (ox1 <= x1 and x2 <= ox2 and oy1 <= y1 and y2 <= oy2):
            return 'SPLIT_RECT_OUTSIDE'
    if rect_overlap_area(children[0], children[1]) > 0:
        return 'SPLIT_RECT_OVERLAP'
    if sum((rect_area(rect) for rect in children), F(0)) != rect_area(old):
        return 'SPLIT_RECT_GAP'
    return None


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
        if not active(neighbor) or not adjacent(cell, neighbor):
            continue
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


def split_cell(book, cell, p, actual, rule):
    """Measured cell split: exact rectangle partition, mass conservation and fixed cold signing.

    The signing rule is fixed in code and never read from the request: every open delivery
    still booked to the parent is partitioned between the two successors in proportion to
    their rectangle areas. Each grant becomes a named child delivery linked back to the
    original delivery and to this split receipt, so every later write-off traces to one
    unique source batch. Already spent energy stays in the parent's historical receipts and
    is never carried into the split.
    """
    target = cell['id']
    require(active(cell), 'CELL_RETIRED', cell=target, split=cell.get('split'))
    require(not any(book.time < row['end'] for row in book.rows('moisture_intervals')), 'TIME_ORDER')
    raw_children = p.get('children')
    require(isinstance(raw_children, list) and len(raw_children) == 2, 'INVALID_INPUT')
    source = name(p['source'])
    old_rect = rect_of(cell['rect'])
    old_area = rect_area(old_rect)
    density = F(cell['density'])
    old_structure = F(cell['structure'])

    specs = []
    for item in raw_children:
        require(isinstance(item, dict), 'INVALID_INPUT')
        cid = name(item['id'])
        rect = tuple(number(v) for v in item['rect']) if isinstance(item.get('rect'), list) else None
        require(rect is not None and len(rect) == 4, 'INVALID_RECTANGLE')
        require(rect[0] < rect[2] and rect[1] < rect[3], 'INVALID_RECTANGLE', cell=cid)
        mass = number(item['mass'], positive=True)
        witness_id = name(item['witness'])
        observed = integer(item.get('observed', book.time))
        require(cell['changed'] <= observed <= book.time, 'WITNESS_TIME', cell=cid)
        specs.append(dict(id=cid, rect=rect, area=rect_area(rect), mass=mass,
                          witness=witness_id, observed=observed,
                          witness_source=name(item.get('source', source))))

    problem = partition_problem(old_rect, [s['rect'] for s in specs])
    require(problem is None, problem, original=target,
            rectangles=[[f'{v.numerator}/{v.denominator}' for v in s['rect']] for s in specs])
    mass_sum = sum((s['mass'] for s in specs), F(0))
    require(mass_sum == old_structure, 'SPLIT_MASS_MISMATCH', original=target,
            on_book=f'{old_structure.numerator}/{old_structure.denominator}',
            witnessed=f'{mass_sum.numerator}/{mass_sum.denominator}')

    liquid = sum((F(r['remaining']) for r in book.rows('water_applications') if r['cell'] == target), F(0))
    require(liquid == 0, 'SPLIT_LIQUID_REMAINING', remaining=f'{liquid.numerator}/{liquid.denominator}')
    frost = F(cell['frost'])
    require(frost == 0, 'SPLIT_FROST_REMAINING', frost=f'{frost.numerator}/{frost.denominator}')
    open_heat = [r['id'] for r in book.rows('heat_batches')
                 if r['cell'] == target and r['table'] == 'ice_cells' and F(r['remaining']) > 0]
    require(not open_heat, 'SPLIT_HEAT_OPEN', batches=open_heat)

    for spec in specs:
        require(book.find('ice_cells', spec['id']) is None, 'ALREADY_REGISTERED', object=spec['id'])
        book.witness(spec['witness'], kind='cell_split_structure', cell=target, child=spec['id'],
                     observed=spec['observed'], source=spec['witness_source'], mass=spec['mass'])

    children = []
    for spec in specs:
        thickness = 1000 * spec['mass'] / (spec['area'] * density)
        row = book.new('ice_cells', spec['id'], rect=list(spec['rect']), area=spec['area'],
                       density=density, structure=spec['mass'], frost=F(0), generation=0,
                       changed=book.time, change_seq=book.seq, change_receipt=book.receipt,
                       source=source, rule=rule['id'], state='active', parent=target,
                       split=actual, split_witness=spec['witness'], split_thickness=thickness)
        book.move('g', f'structure:{target}', f"structure:{spec['id']}", spec['mass'])
        children.append(dict(spec=spec, row=row, thickness=thickness))

    book.update('ice_cells', cell, state='split', structure=F(0), frost=F(0),
                split=actual, split_receipt=actual, split_children=[s['id'] for s in specs],
                split_source=source)

    signing = []
    for parent in book.rows('cold_deliveries'):
        if parent.get('is_load') or parent['target'] != target:
            continue
        remaining = F(parent['remaining'])
        if remaining <= 0:
            continue
        grants = []
        for child in children:
            spec = child['spec']
            share_ratio = spec['area'] / old_area
            share = remaining * share_ratio
            grant_id = f"{actual}.{parent['id']}.{spec['id']}"
            require(book.find('cold_deliveries', grant_id) is None, 'ALREADY_REGISTERED', object=grant_id)
            book.new('cold_deliveries', grant_id, target=spec['id'], quantity=share, remaining=share,
                     allocated=F(0), source=f'split:{actual}', inherited=True, grant_basis='area',
                     area_share=share_ratio, parent_delivery=parent['id'],
                     root_delivery=parent.get('root_delivery', parent['id']), split=actual)
            book.move('kJ', f"cold:{parent['id']}", f'cold:{grant_id}', share)
            grants.append(dict(cell=spec['id'], delivery=grant_id, energy=share, area_share=share_ratio))
        book.update('cold_deliveries', parent, remaining=F(0), split_out=remaining, split=actual,
                     split_grants=[g['delivery'] for g in grants], state='split-inherited')
        book.evidence.update((parent['receipt'], parent['origin']))
        signing.append(dict(delivery=parent['id'], root=parent.get('root_delivery', parent['id']),
                            remaining=remaining, grants=grants))

    decisions = {}
    for child in children:
        spec, row, thickness = child['spec'], child['row'], child['thickness']
        decisions[spec['id']] = geometry(book, row, spec['mass'], rule)

    order_children = [dict(id=s['id'], rect=list(s['rect']), area=s['area'], mass=s['mass'],
                           thickness=c['thickness'], witness=s['witness'])
                      for s, c in zip(specs, children)]
    book.new('cell_splits', actual, original=target, source=source, rule=rule['id'],
             density=density, original_structure=old_structure, children=order_children,
             signing=signing, geometry=decisions)
    book.evidence.add(actual)
    return dict(quantities=dict(original=target, original_structure=old_structure, density=density,
                                children=order_children, signing=signing, geometry=decisions))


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
        require(active(cell), 'CELL_RETIRED', cell=cell['id'], split=cell.get('split'))
        book.new('work_orders', target, cell=cell['id'], state='open', rule=rule['id'], source=name(p['source']))
        return {}
    if action == 'cancel':
        work = book.get('work_orders', target)
        require(work['state'] == 'open', 'WORK_CLOSED')
        book.update('work_orders', work, state='cancelled')
        return {}
    cell = book.get('ice_cells', target)
    book.check_time(cell)
    if action == 'split':
        return split_cell(book, cell, p, actual, rule)
    require(active(cell), 'CELL_RETIRED', cell=target, split=cell.get('split'))
    if action == 'observe':
        return observe(book, 'ice_cells', cell, p, actual)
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
