"""Evidence-based room release decisions and immutable snapshots."""
from fractions import Fraction as F
from .air import is_cell_pending
from .ice import geometry, surface
from .store import require


def route(verb, action):
    require(verb == 'execute' and action == 'assess', 'INVALID_ACTION')
    return 'handovers', False


def is_historical(book, snapshot):
    return any(row['seq'] > snapshot['seq'] for table in ('ice_cells', 'moisture_intervals', 'rules')
               for row in book.rows(table) if table != 'rules' or row['domain'] == 'ice')


def condition(value, passed, evidence, **fields):
    status = 'unproven' if passed is None else ('pass' if passed else 'fail')
    return dict(value=value, status=status, evidence=sorted(set(evidence)), **fields)


def assess(book):
    cells = book.rows('ice_cells')
    require(cells, 'NO_ICE_CELLS')
    book.check_time(*cells)
    rule = book.rule('ice')
    intervals = book.rows('moisture_intervals')
    book.check_time(*intervals)
    latest = max(intervals, key=lambda row: row['seq'], default=None)
    rows = []
    for cell in cells:
        liquid_batches = [r for r in book.rows('water_applications') if r['cell'] == cell['id']]
        heat_batches = [r for r in book.rows('heat_batches') if r['cell'] == cell['id'] and r['table'] == 'ice_cells']
        liquid = sum((F(r['remaining']) for r in liquid_batches), F(0))
        heat = sum((F(r['remaining']) for r in heat_batches), F(0))
        frost = F(cell['frost'])
        frost_limit = F(rule['frost_limit'])
        pending = is_cell_pending(book, cell['id'])
        shape = geometry(book, cell, F(cell['structure']), rule)
        refs = [cell['origin'], cell['change_receipt']]
        obs = surface(book, 'ice_cells', cell, book.time, book.time, rule['max_age'])
        temp = F(obs['temperature']) if obs else None
        low, high = F(rule['temp_min']), F(rule['temp_max'])
        temperature = None if temp is None else low <= temp <= high
        wet_refs = []
        wet = True
        if latest:
            wet_refs.append(latest['receipt'])
            basis = next((r for r in latest['surfaces'] if r['cell'] == cell['id']), None)
            if basis and basis['observation']:
                wet_refs.append(basis['observation'])
            wet = bool(basis and basis['code'] == 'OK')
        if pending:
            wet = False
            wet_refs.append(latest['receipt'] if latest else '')
            wet_refs = [ref for ref in wet_refs if ref]
        conditions = dict(
            liquid=condition(liquid, not liquid, refs + [r['receipt'] for r in liquid_batches], limit=F(0)),
            thickness=condition(shape['thickness'], shape['thickness_passed'], refs + [rule['receipt']], bounds=shape['bounds']),
            neighbors=condition(shape['neighbors'], all(r['passed'] for r in shape['neighbors']),
                                refs + [rule['receipt']] + [r['evidence'] for r in shape['neighbors']], limit=F(rule['neighbor'])),
            frost=condition(frost, frost <= frost_limit, refs + wet_refs, limit=frost_limit),
            heat=condition(heat, not heat, refs + [r['receipt'] for r in heat_batches], limit=F(0)),
            temperature=condition(temp, temperature, refs + ([obs['id'], obs['receipt']] if obs else []), bounds=[low, high]),
            moisture_basis=condition(wet if wet else None, True if wet else None, refs + wet_refs),
        )
        blockers = [key for key, value in conditions.items() if value['status'] != 'pass']
        for value in conditions.values():
            book.evidence.update(value['evidence'])
        rows.append(dict(cell=cell['id'], generation=cell['generation'], structure=F(cell['structure']),
                         total_ice=F(cell['structure'])+frost, conditions=conditions, blockers=blockers))
    return dict(ready=all(not row['blockers'] for row in rows), cells=rows, rule=rule['id'], at=book.time)


def apply(book, verb, action, target, payload, actual):
    decision = assess(book)
    book.new('handovers', target, decision=decision, evidence=sorted(book.evidence))
    return dict(code='READY' if decision['ready'] else 'HANDOVER_BLOCKED', quantities=decision)
