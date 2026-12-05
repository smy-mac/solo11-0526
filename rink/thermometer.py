"""Named thermometer rounds, provenance records and exact bias intervals.

A bias is ``reading - true temperature``.  A standard record bounds one
instrument's bias against the standard meter (whose bias is zero).  A
comparison record bounds the difference between two instruments' biases.
All values are milli-degrees Celsius and are kept as exact fractions.
"""
from fractions import Fraction as F
from itertools import combinations
from .store import name, number, require

TABLES = ('thermometer_rounds', 'calibration_records')
ROUTES = {
    'register': {'round': 'thermometer_rounds', 'calibration': 'calibration_records'},
    'execute': {'withdraw': 'calibration_records'},
}
ANCHOR = '@standard'
KINDS = ('standard', 'comparison')


def route(verb, action):
    return ROUTES[verb][action], verb == 'execute'


def record_edges(record):
    """Difference constraints ``bias[x] - bias[y] <= w`` as edges y -> x."""
    low, high = F(record['low']), F(record['high'])
    if record['kind'] == 'standard':
        instrument = record['instruments'][0]
        return [(ANCHOR, instrument, high), (instrument, ANCHOR, -low)]
    first, second = record['instruments']
    return [(second, first, high), (first, second, -low)]


def graph(records):
    nodes = {ANCHOR}
    edges = []
    for record in records:
        edges.extend(record_edges(record))
        nodes.update(record['instruments'])
    return nodes, edges


def feasible(records):
    """True when one assignment of biases satisfies every closed interval."""
    nodes, edges = graph(records)
    distance = {node: F(0) for node in nodes}
    for _ in range(len(nodes)):
        changed = False
        for left, right, weight in edges:
            candidate = distance[left] + weight
            if candidate < distance[right]:
                distance[right] = candidate
                changed = True
        if not changed:
            return True
    return False


def shortest(nodes, edges, source):
    """Shortest-path distances from a node; callers establish feasibility."""
    distance = {source: F(0)}
    for _ in range(len(nodes)):
        changed = False
        for left, right, weight in edges:
            if left not in distance:
                continue
            candidate = distance[left] + weight
            if right not in distance or candidate < distance[right]:
                distance[right] = candidate
                changed = True
        if not changed:
            break
    return distance


def bias_bounds(records, instrument):
    """Reachable bias interval, or None when no standard anchor is linked."""
    if not feasible(records):
        return None
    nodes, edges = graph(records)
    if instrument not in nodes:
        return None
    forward = shortest(nodes, edges, ANCHOR)
    reverse = shortest(nodes, [(right, left, weight) for left, right, weight in edges], ANCHOR)
    if instrument not in forward or instrument not in reverse:
        return None
    return -reverse[instrument], forward[instrument]


def true_bounds(records, round_id, instrument, reading):
    """True-temperature interval for a reading, or None without a standard."""
    subset = [r for r in records if r['round'] == round_id]
    bounds = bias_bounds(subset, instrument)
    if bounds is None:
        return None
    low_bias, high_bias = bounds
    return F(reading) - high_bias, F(reading) - low_bias


def passing(bounds, rule):
    return bounds is not None and F(rule['temp_min']) <= bounds[0] and bounds[1] <= F(rule['temp_max'])


def first_basis(book, rule, cells, *, skip=frozenset(), skip_standards=frozenset()):
    """Earliest smallest sufficient record set for all observed cells.

    ``cells`` are the effective readings used for delivery.  Direct readings
    carry a temperature and need no calibration records.  ``skip`` excludes
    exact record-id sets; ``skip_standards`` excludes record ids, so a
    standard anchor can be replaced by an independently calibrated one while
    shared comparison records stay usable.
    """
    rounds = {cell['round'] for cell in cells
              if cell['instrument']}
    records = sorted((r for r in book.rows('calibration_records')
                      if r['active'] and r['round'] in rounds
                      and (r['kind'] != 'standard' or r['id'] not in skip_standards)),
                     key=lambda r: (r['seq'], r['id']))

    def sufficient(subset):
        for cell in cells:
            instrument = cell['instrument']
            if not instrument:
                continue
            bounds = true_bounds(subset, cell['round'], instrument, cell['temperature'])
            if not passing(bounds, rule):
                return False
        return True

    for size in range(len(records) + 1):
        for subset in combinations(records, size):
            if skip and frozenset(r['id'] for r in subset) in skip:
                continue
            if sufficient(subset):
                return list(subset)
    return None


def apply(book, verb, action, target, p, actual):
    if action == 'round':
        source = name(p['source']) if 'source' in p else None
        book.new('thermometer_rounds', target, source=source)
        return {}
    if action == 'calibration':
        round_id = name(p['round'])
        round_row = book.get('thermometer_rounds', round_id)
        book.check_time(round_row)
        kind = p['kind']
        require(kind in KINDS, 'INVALID_CALIBRATION')
        if kind == 'standard':
            instruments = [name(p['instrument'])]
        else:
            require(isinstance(p['instruments'], list) and len(p['instruments']) == 2, 'INVALID_CALIBRATION')
            instruments = [name(value) for value in p['instruments']]
            require(instruments[0] != instruments[1], 'INVALID_CALIBRATION')
        low, high = number(p['low']), number(p['high'])
        require(low <= high, 'CALIBRATION_INTERVAL')
        candidate = dict(kind=kind, instruments=instruments, low=low, high=high)
        effective = [r for r in book.rows('calibration_records')
                     if r['round'] == round_id and r['active']]
        require(feasible(effective + [candidate]), 'CALIBRATION_INCONSISTENT')
        book.new('calibration_records', target, round=round_id, kind=kind, instruments=instruments,
                 low=low, high=high, source=name(p['source']), active=True, withdrawn=None)
        return dict(quantities=dict(low=low, high=high))
    if action == 'withdraw':
        record = book.get('calibration_records', target)
        require(record['active'], 'CALIBRATION_INACTIVE')
        book.update('calibration_records', record, active=False, withdrawn=book.time)
        return {}
    raise AssertionError(action)
