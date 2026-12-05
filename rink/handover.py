"""Evidence-based room release decisions and immutable snapshots.

Temperature acceptance uses exact bias intervals.  A raw reading without an
instrument is taken at face value (the original direct path).  An instrument
reading is only accepted when its round's effective calibration records link
it to the standard meter; the whole closed true-temperature interval must sit
inside the ice rule window.  Issued snapshots freeze the approved basis and,
when one exists, an independent alternative basis so later queries can say
why a receipt still works or has to be reissued.
"""
from fractions import Fraction as F
from .ice import geometry, reading, surface
from .store import require
from .thermometer import first_basis, true_bounds


def route(verb, action):
    require(verb == 'execute' and action == 'assess', 'INVALID_ACTION')
    return 'handovers', False


def is_historical(book, snapshot):
    return any(row['seq'] > snapshot['seq'] for table in ('ice_cells', 'moisture_intervals', 'rules')
                for row in book.rows(table) if table != 'rules' or row['domain'] == 'ice')


def condition(value, passed, evidence, **fields):
    status = 'unproven' if passed is None else ('pass' if passed else 'fail')
    return dict(value=value, status=status, evidence=sorted(set(evidence)), **fields)


def within(bounds, limits):
    if bounds is None:
        return None
    low, high = F(limits[0]), F(limits[1])
    left, right = bounds
    if low <= left and right <= high:
        return True
    if right < low or left > high:
        return False
    return None


def temperature(book, cell, obs, rule):
    low, high = F(rule['temp_min']), F(rule['temp_max'])
    refs = [cell['origin'], cell['change_receipt']]
    if obs is None:
        return condition(None, None, refs, bounds=[low, high], state='NO_OBSERVATION',
                         reading=dict(instrument=None, round=None, temperature=None))
    refs += [obs['id'], obs['receipt']]
    measured = reading(obs)
    raw = measured['temperature']
    if not measured['instrument']:
        passed = low <= raw <= high
        return condition(raw, passed, refs, bounds=[low, high], state='DIRECT', reading=measured)
    records = [r for r in book.rows('calibration_records')
               if r['round'] == measured['round'] and r['active']]
    bounds = true_bounds(records, measured['round'], measured['instrument'], raw)
    verdict = within(bounds, [low, high])
    state = ('UNPROVEN' if bounds is None else
             'WITHIN' if verdict else 'OUTSIDE' if verdict is False else 'BOUNDARY')
    return condition(bounds, verdict, refs, bounds=[low, high], measured=bounds,
                     state=state, reading=measured)


def basis_for(book, rule, readings):
    """Primary basis, plus the alternative frozen when one exists.

    A frozen alternative is retained when it is a different record set that
    also proves every reading and does not rely on any standard record in the
    primary basis.  Shared comparison records may stay in both; standards
    are the independent anchors the two bases must not share.
    """
    primary = first_basis(book, rule, readings)
    if primary is None:
        return None, None
    standards = {r['id']: (r['seq'], r['id']) for r in primary if r['kind'] == 'standard'}
    alternative = first_basis(book, rule, readings,
                              skip={frozenset(r['id'] for r in primary)},
                              skip_standards=set(standards))
    return [r['id'] for r in primary], (None if alternative is None else [r['id'] for r in alternative])


def assess(book):
    cells = book.rows('ice_cells')
    require(cells, 'NO_ICE_CELLS')
    book.check_time(*cells)
    rule = book.rule('ice')
    intervals = book.rows('moisture_intervals')
    book.check_time(*intervals)
    latest = max(intervals, key=lambda row: row['seq'], default=None)
    rows = []
    readings = []
    for cell in cells:
        liquid_batches = [r for r in book.rows('water_applications') if r['cell'] == cell['id']]
        heat_batches = [r for r in book.rows('heat_batches') if r['cell'] == cell['id'] and r['table'] == 'ice_cells']
        liquid = sum((F(r['remaining']) for r in liquid_batches), F(0))
        heat = sum((F(r['remaining']) for r in heat_batches), F(0))
        frost = F(cell['frost'])
        frost_limit = F(rule['frost_limit'])
        shape = geometry(book, cell, F(cell['structure']), rule)
        refs = [cell['origin'], cell['change_receipt']]
        obs = surface(book, 'ice_cells', cell, book.time, book.time, rule['max_age'])
        temp = temperature(book, cell, obs, rule)
        readings.append(temp['reading'])
        wet_refs = []
        wet = True
        if latest:
            wet_refs.append(latest['receipt'])
            basis = next((r for r in latest['surfaces'] if r['cell'] == cell['id']), None)
            if basis and basis['observation']:
                wet_refs.append(basis['observation'])
            wet = bool(basis and basis['code'] == 'OK')
        conditions = dict(
            liquid=condition(liquid, not liquid, refs + [r['receipt'] for r in liquid_batches], limit=F(0)),
            thickness=condition(shape['thickness'], shape['thickness_passed'], refs + [rule['receipt']], bounds=shape['bounds']),
            neighbors=condition(shape['neighbors'], all(r['passed'] for r in shape['neighbors']),
                                refs + [rule['receipt']] + [r['evidence'] for r in shape['neighbors']], limit=F(rule['neighbor'])),
            frost=condition(frost, frost <= frost_limit, refs + wet_refs, limit=frost_limit),
            heat=condition(heat, not heat, refs + [r['receipt'] for r in heat_batches], limit=F(0)),
            temperature=temp,
            moisture_basis=condition(wet if wet else None, True if wet else None, refs + wet_refs),
        )
        blockers = [key for key, value in conditions.items() if value['status'] != 'pass']
        for value in conditions.values():
            book.evidence.update(value['evidence'])
        rows.append(dict(cell=cell['id'], generation=cell['generation'], structure=F(cell['structure']),
                         total_ice=F(cell['structure'])+frost, observation=obs['id'] if obs else None,
                         reading=temp['reading'], conditions=conditions, blockers=blockers))
    decision = dict(ready=all(not row['blockers'] for row in rows), cells=rows, rule=rule['id'],
                    at=book.time, limits=[F(rule['temp_min']), F(rule['temp_max'])])
    return decision


def basis_state(book, ids, decision):
    """Whether an approved record set is still active and sufficient."""
    report = dict(records=list(ids or []), active=[], withdrawn=[], sufficient=False)
    if ids is None:
        return report
    records = []
    for key in ids:
        row = book.find('calibration_records', key)
        if row is not None and row['active']:
            records.append(row)
            report['active'].append(key)
        else:
            report['withdrawn'].append(key)
    if len(records) != len(ids):
        return report
    limits = decision['limits']
    for cell in decision['cells']:
        value = cell.get('reading')
        if value is None or value['temperature'] is None:
            return report
        if value['instrument']:
            bounds = true_bounds(records, value['round'], value['instrument'], F(value['temperature']))
        else:
            temp = F(value['temperature'])
            bounds = (temp, temp)
        if within(bounds, limits) is not True:
            return report
    report['sufficient'] = True
    return report


def availability(book, snapshot):
    """Explain whether an issued receipt still supports the current delivery."""
    decision = snapshot['decision']
    changed = []
    for cell in decision['cells']:
        current = book.find('ice_cells', cell['cell'])
        source = book.find('surface_observations', cell['observation']) if cell.get('observation') else None
        if (current is None or current['generation'] != cell['generation'] or
                source is None or not source['active'] or source['generation'] != cell['generation']):
            changed.append(cell['cell'])
    primary = basis_state(book, decision.get('basis'), decision)
    alternative = basis_state(book, decision.get('alternative'), decision)
    result = dict(target=snapshot['id'], state='reissue', usable=False,
                  basis=primary, alternative=alternative, changed_cells=sorted(changed),
                  approved_basis=decision.get('basis'), approved_alternative=decision.get('alternative'))
    if changed:
        result['reason'] = 'SURFACE_CHANGED'
        result['explanation'] = '表面代次已变，原测温不再证明当前表面，需按当前代次补测后重签。'
    elif primary['sufficient']:
        result.update(state='usable', usable=True, reason='BASIS_ACTIVE',
                      explanation='签发时核定的依据仍然有效且足以证明全部测点。')
    elif alternative['sufficient']:
        result.update(state='fallback', usable=True, reason='ALTERNATIVE_BASIS_ACTIVE',
                      explanation='原签发依据已失效，签发时冻结的独立替代依据仍能证明全部测点。')
    else:
        shared = sorted(set(primary['withdrawn']) & set(alternative['withdrawn']))
        result['reason'] = 'BASIS_INSUFFICIENT'
        result['explanation'] = ('两套冻结依据都依赖已撤回记录，需按当前有效记录重新核定。'
                                 if shared else '冻结依据已撤回或不足以证明全部测点，需重新核定。')
        result['shared_withdrawn'] = shared
    return result


def apply(book, verb, action, target, payload, actual):
    decision = assess(book)
    readings = [cell['reading'] for cell in decision['cells']]
    basis, alternative = basis_for(book, book.rule('ice'), readings)
    decision['basis'] = basis
    decision['alternative'] = alternative
    decision['mode'] = 'FROZEN_ALTERNATIVE'
    for key in (basis or []) + (alternative or []):
        record = book.find('calibration_records', key)
        if record:
            book.evidence.update((key, record['receipt']))
    book.new('handovers', target, decision=decision, evidence=sorted(book.evidence),
             basis=basis, alternative=alternative, mode='FROZEN_ALTERNATIVE')
    return dict(code='READY' if decision['ready'] else 'HANDOVER_BLOCKED', quantities=decision)


def query(db, target):
    """Read-only availability of an issued receipt at the current journal time."""
    from .store import Book
    db.execute('BEGIN')
    try:
        book = Book(db, 0, 0, '')
        snapshot = book.find('handovers', target)
        require(snapshot is not None, 'UNKNOWN_OBJECT', object=target)
        now = max((row['time'] for table in ('ice_cells', 'moisture_intervals', 'rules',
                    'thermometer_rounds', 'calibration_records')
                   for row in book.rows(table)), default=0)
        book.time = now
        result = availability(book, snapshot)
        result.update(code='OK', status=0, at=now, receipt_id=target,
                      issued_at=snapshot['time'], issued_ready=snapshot['decision'].get('ready'))
        return result
    finally:
        db.rollback()
