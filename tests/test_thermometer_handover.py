"""Thermometer rounds, exact bias bounds and handover issuance/availability."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from rink import handover
from rink.audit import audit
from rink.store import connect, init, show, submit

RULE = dict(density=[1, 1000], cpwater=[1, 250], latent=[1, 3], thin=1900, thick=2600,
            neighbor=150, frost_limit=20, temp_min=-12000, temp_max=-5000, max_age=1000)


class Bench:
    """Local SQLite through the public register/execute entry points."""

    def __init__(self):
        directory = TemporaryDirectory()
        self.cleanup = directory.cleanup
        self.path = str(Path(directory.name) / 'rink.sqlite')
        self.db = connect(self.path)
        init(self.db)
        self.seq = 0

    def close(self):
        self.db.close()
        self.cleanup()

    def next_id(self):
        self.seq += 1
        return self.seq

    def register(self, action, target, payload, time, *, version=0, domain='ice'):
        return submit(self.db, domain, 'register', dict(
            request_id=f'{target}#{self.next_id()}', action=action, target=target, time=time,
            expected_version=version, payload=payload, actual_id=None))

    def execute(self, action, target, payload, time, *, version=0, actual=None, domain='ice'):
        key = actual if actual is not None else f'{target}@act#{self.next_id()}'
        return submit(self.db, domain, 'execute', dict(
            request_id=f'{key}#req', action=action, target=target, time=time,
            expected_version=version, payload=payload, actual_id=key))

    def handover(self, target, time):
        return submit(self.db, 'handover', 'execute', dict(
            request_id=f'{target}#{self.next_id()}', action='assess', target=target, time=time,
            expected_version=0, payload={}, actual_id=target))

    def round(self, name, time=0):
        return self.register('round', name, dict(source=f'轮次 {name}'), time)

    def calibration(self, key, kind, instruments, low, high, time):
        payload = dict(round='R', kind=kind, low=low, high=high, source=f'校准单 {key}')
        payload['instrument' if kind == 'standard' else 'instruments'] = instruments
        return self.register('calibration', key, payload, time)

    def withdraw(self, key, time):
        return self.execute('withdraw', key, {}, time, version=self.row('calibration_records', key)['version'])

    def observe(self, key, cell, instrument, temperature, time, *, version, round_id='R'):
        payload = dict(until=100000, temperature=temperature, instrument=instrument,
                       round=round_id, source=f'读数 {key}')
        return self.execute('observe', cell, payload, time, version=version, actual=key)

    def row(self, table, key):
        found = self.db.execute(f'SELECT data FROM {table} WHERE id=?', (key,)).fetchone()
        return json.loads(found[0]) if found else None


def standard(bench, key, instrument, low, high, time):
    return bench.calibration(key, 'standard', instrument, low, high, time)


def comparison(bench, key, first, second, low, high, time):
    return bench.calibration(key, 'comparison', [first, second], low, high, time)


def open_bench(temperatures=(-8000, -3000)):
    b = Bench()
    b.register('rule', 'base', RULE, 0)
    b.register('cell', 'A', dict(rect=[0, 0, 1000, 1000], thickness=2000, source='合成测厚表'), 0)
    b.register('cell', 'B', dict(rect=[1000, 0, 2000, 1000], thickness=2000, source='合成测厚表'), 0)
    b.register('bin', 'chips', dict(source='合成屑仓期初表'), 0)
    b.round('R')
    standard(b, 'P-cal', 'P', 1000, 2000, 1)
    comparison(b, 'PQ-cmp', 'Q', 'P', 1000, 1000, 1)
    b.observe('A-obs', 'A', 'P', temperatures[0], 2, version=1)
    b.observe('B-obs', 'B', 'Q', temperatures[1], 2, version=1)
    return b


def temperature(cell):
    return cell['conditions']['temperature']


class ThermometerTests(unittest.TestCase):
    def setUp(self):
        self.b = None
        self.addCleanup(lambda: self.b and self.b.close())

    def install(self, bench):
        self.b = bench
        return bench

    # --- exact bounds and handover verdicts ----------------------------

    def test_b_is_bound_through_comparison_without_direct_standard_check(self):
        b = self.install(open_bench())
        result = b.handover('H1', 2)
        self.assertEqual(result['code'], 'READY')
        cells = {c['cell']: c for c in result['quantities']['cells']}
        self.assertEqual(temperature(cells['A'])['state'], 'WITHIN')
        self.assertEqual(temperature(cells['B'])['state'], 'WITHIN')
        self.assertEqual(temperature(cells['B'])['measured'], ['-6000/1', '-5000/1'])
        self.assertEqual(cells['B']['blockers'], [])
        self.assertEqual(audit(b.db)['status'], 0)

    def test_boundary_crossing_blocks_despite_a_passing_endpoint(self):
        b = self.install(open_bench(temperatures=(-8000, -2999)))
        result = b.handover('H1', 2)
        self.assertEqual(result['code'], 'HANDOVER_BLOCKED')
        cells = {c['cell']: c for c in result['quantities']['cells']}
        self.assertEqual(temperature(cells['B'])['measured'], ['-5999/1', '-4999/1'])
        self.assertEqual(temperature(cells['B'])['state'], 'BOUNDARY')
        self.assertEqual(temperature(cells['B'])['status'], 'unproven')
        self.assertIn('temperature', cells['B']['blockers'])
        self.assertEqual(cells['A']['blockers'], [])

    def test_interval_completely_outside_shows_out_of_limits(self):
        b = self.install(open_bench(temperatures=(-8000, -11000)))
        result = b.handover('H1', 2)
        cells = {c['cell']: c for c in result['quantities']['cells']}
        self.assertEqual(temperature(cells['B'])['state'], 'OUTSIDE')
        self.assertEqual(temperature(cells['B'])['status'], 'fail')
        self.assertEqual(result['code'], 'HANDOVER_BLOCKED')

    def test_component_without_standard_anchor_is_unproven(self):
        b = Bench()
        b.register('rule', 'base', RULE, 0)
        b.register('cell', 'A', dict(rect=[0, 0, 1000, 1000], thickness=2000, source='s'), 0)
        b.round('R')
        comparison(b, 'PQ', 'Q', 'P', -1000, 1000, 1)
        b.observe('A-obs', 'A', 'Q', -8000, 2, version=1)
        result = b.handover('H1', 2)
        self.install(b)
        cell = result['quantities']['cells'][0]
        self.assertEqual(temperature(cell)['state'], 'UNPROVEN')
        self.assertEqual(temperature(cell)['status'], 'unproven')
        self.assertIsNone(temperature(cell)['value'])
        self.assertIn('temperature', cell['blockers'])

    def test_inconsistent_comparison_is_refused_and_earlier_records_survive(self):
        b = Bench()
        b.round('R')
        comparison(b, 'QP', 'Q', 'P', 900, 1100, 1)
        comparison(b, 'RQ', 'R', 'Q', 900, 1100, 1)
        refused = comparison(b, 'RP-bad', 'R', 'P', 0, 1500, 2)
        self.assertEqual(refused['code'], 'CALIBRATION_INCONSISTENT')
        self.assertEqual(refused['status'], 2)
        self.assertTrue(b.row('calibration_records', 'QP')['active'])
        self.assertTrue(b.row('calibration_records', 'RQ')['active'])
        self.assertIsNone(b.row('calibration_records', 'RP-bad'))
        self.assertEqual(comparison(b, 'RP-good', 'R', 'P', 1800, 2200, 2)['code'], 'OK')
        # Earlier records remain queryable and usable through show.
        state = show(b.db, 'ice')['state']
        self.assertEqual({r['id'] for r in state['calibration_records']}, {'QP', 'RQ', 'RP-good'})

    def test_contradiction_is_refused_even_without_a_standard(self):
        b = Bench()
        b.round('R')
        b.register('calibration', 'one', dict(round='R', kind='comparison', instruments=['Q', 'P'],
                                              low=0, high=100, source='s'), 1)
        b.register('calibration', 'two', dict(round='R', kind='comparison', instruments=['P', 'Q'],
                                              low=50, high=100, source='s'), 2)
        self.assertIsNone(b.row('calibration_records', 'two'))
        b.register('calibration', 'three', dict(round='R', kind='comparison', instruments=['P', 'Q'],
                                                low=-100, high=-50, source='s'), 2)
        self.assertTrue(b.row('calibration_records', 'three')['active'])

    def test_direct_observation_path_still_works(self):
        b = Bench()
        b.register('rule', 'base', RULE, 0)
        b.register('cell', 'A', dict(rect=[0, 0, 1000, 1000], thickness=2000, source='s'), 0)
        b.execute('observe', 'A', dict(until=100000, temperature=-7000, source='合成格温计'), 1, version=1)
        self.install(b)
        result = b.handover('H1', 1)
        self.assertEqual(result['code'], 'READY')
        self.assertEqual(temperature(result['quantities']['cells'][0])['state'], 'DIRECT')

    def test_thermometer_domain_entry_also_feeds_handover(self):
        b = Bench()
        b.register('round', 'R', dict(source='s'), 0, domain='thermometer')
        b.register('calibration', 'P-cal', dict(round='R', kind='standard', instrument='P',
                                                low=1000, high=2000, source='s'), 1, domain='thermometer')
        b.register('rule', 'base', RULE, 0)
        b.register('cell', 'A', dict(rect=[0, 0, 1000, 1000], thickness=2000, source='s'), 0)
        b.observe('A-obs', 'A', 'P', -8000, 2, version=1)
        self.install(b)
        self.assertEqual(b.handover('H1', 2)['code'], 'READY')
        shown = show(b.db, 'thermometer')['state']
        self.assertEqual([r['id'] for r in shown['calibration_records']], ['P-cal'])
        self.assertTrue(shown['availability'][0]['usable'])

    def test_not_yet_calibrated_reading_is_refused_without_round(self):
        b = Bench()
        b.register('rule', 'base', RULE, 0)
        b.register('cell', 'A', dict(rect=[0, 0, 1000, 1000], thickness=2000, source='s'), 0)
        refused = b.execute('observe', 'A', dict(until=100000, temperature=-8000,
                                                 instrument='P', round='missing', source='s'),
                            1, version=1)
        self.install(b)
        self.assertEqual(refused['code'], 'ROUND_REQUIRED')
        self.assertEqual(b.db.execute('SELECT count(*) FROM surface_observations').fetchone()[0], 0)

    def test_instrument_reading_does_not_count_for_moisture(self):
        b = Bench()
        b.register('rule', 'base', RULE, 0)
        b.register('cell', 'A', dict(rect=[0, 0, 1000, 1000], thickness=2000, source='s'), 0)
        b.round('R')
        b.observe('A-obs', 'A', 'P', -8000, 1, version=1)
        issue = b.register('rule', 'base', dict(human=[1, 10], k=[1, 1000000], latent=[1, 5],
                                                saturation=[[-20000, 1], [0, 5]]), 0, domain='air')
        self.assertEqual(issue['code'], 'OK')
        zone = b.register('zone', 'hall', dict(vapor=100, capacity=40, source='s',
                                               spill_account='tray'), 0, domain='air')
        self.assertEqual(zone['code'], 'OK')
        self.assertEqual(zone['version'], 1)
        result = b.execute('settle', 'hall', dict(
            start=1, end=2, person_seconds=0,
            pressure=dict(id='pressure', value=3, observed=2, source='表'),
            doors=[], exhaust=[], condensate=[]), 2, version=1, domain='air')
        self.install(b)
        self.assertEqual(result['code'], 'SURFACE_UNPROVEN')
        self.assertEqual(result['surfaces'][0]['code'], 'SURFACE_UNPROVEN')

    # --- withdrawal and the chosen freeze-at-issue rule ----------------

    def test_primary_withdrawal_pauses_receipt_then_reissue(self):
        b = self.install(open_bench())
        issued = b.handover('H1', 2)
        self.assertEqual(issued['code'], 'READY')
        self.assertEqual(issued['quantities']['basis'], ['P-cal', 'PQ-cmp'])
        self.assertEqual(issued['quantities']['alternative'], None)
        self.assertEqual(issued['quantities']['mode'], 'FROZEN_ALTERNATIVE')
        self.assertEqual(b.withdraw('P-cal', 3)['code'], 'OK')
        status = handover.query(b.db, 'H1')
        self.assertFalse(status['usable'])
        self.assertEqual(status['reason'], 'BASIS_INSUFFICIENT')
        self.assertEqual(status['approved_basis'], ['P-cal', 'PQ-cmp'])
        self.assertEqual(status['basis']['withdrawn'], ['P-cal'])
        # Original issuance result and its evidence remain verbatim.
        stored = b.row('handovers', 'H1')
        self.assertEqual(stored['decision']['basis'], ['P-cal', 'PQ-cmp'])
        self.assertEqual(stored['decision']['ready'], True)
        self.assertEqual(show(b.db, 'ice')['state']['handovers'][0]['decision']['basis'],
                         ['P-cal', 'PQ-cmp'])
        standard(b, 'Q-cal', 'Q', 2000, 3000, 4)
        self.assertEqual(handover.query(b.db, 'H1')['reason'], 'BASIS_INSUFFICIENT')
        reissued = b.handover('H2', 4)
        self.assertEqual(reissued['code'], 'READY')
        self.assertEqual(reissued['quantities']['basis'], ['PQ-cmp', 'Q-cal'])
        self.assertTrue(handover.query(b.db, 'H2')['usable'])
        self.assertEqual(audit(b.db)['status'], 0)

    def test_frozen_alternative_keeps_the_same_receipt_usable(self):
        b = self.install(open_bench())
        standard(b, 'Q-cal', 'Q', 2000, 3000, 2)
        issued = b.handover('H1', 2)
        self.assertEqual(issued['code'], 'READY')
        self.assertEqual(issued['quantities']['basis'], ['P-cal', 'PQ-cmp'])
        self.assertEqual(issued['quantities']['alternative'], ['PQ-cmp', 'Q-cal'])
        b.withdraw('P-cal', 3)
        status = handover.query(b.db, 'H1')
        self.assertTrue(status['usable'])
        self.assertEqual(status['state'], 'fallback')
        self.assertEqual(status['reason'], 'ALTERNATIVE_BASIS_ACTIVE')
        self.assertEqual(status['approved_basis'], ['P-cal', 'PQ-cmp'])
        self.assertEqual(status['approved_alternative'], ['PQ-cmp', 'Q-cal'])
        self.assertEqual(status['alternative']['active'], ['PQ-cmp', 'Q-cal'])
        self.assertEqual(status['basis']['withdrawn'], ['P-cal'])
        self.assertEqual(audit(b.db)['status'], 0)

    def test_shared_comparison_withdrawal_invalidates_both_signing_styles(self):
        b = self.install(open_bench())
        standard(b, 'Q-cal', 'Q', 2000, 3000, 2)
        self.assertEqual(b.handover('H1', 2)['code'], 'READY')
        b.withdraw('PQ-cmp', 3)
        status = handover.query(b.db, 'H1')
        self.assertFalse(status['usable'])
        self.assertEqual(status['reason'], 'BASIS_INSUFFICIENT')
        self.assertEqual(status['shared_withdrawn'], ['PQ-cmp'])
        # A paused style without any frozen alternative loses the receipt too.
        paused = Bench()
        paused.register('rule', 'base', RULE, 0)
        paused.register('cell', 'A', dict(rect=[0, 0, 1000, 1000], thickness=2000, source='s'), 0)
        paused.register('cell', 'B', dict(rect=[1000, 0, 2000, 1000], thickness=2000, source='s'), 0)
        paused.round('R')
        standard(paused, 'P-cal', 'P', 1000, 2000, 1)
        comparison(paused, 'PQ-cmp', 'Q', 'P', 1000, 1000, 1)
        paused.observe('A-obs', 'A', 'P', -8000, 2, version=1)
        paused.observe('B-obs', 'B', 'Q', -3000, 2, version=1)
        self.assertEqual(paused.handover('H1', 2)['code'], 'READY')
        paused.withdraw('PQ-cmp', 3)
        self.assertFalse(handover.query(paused.db, 'H1')['usable'])
        self.addCleanup(paused.close)
        self.assertEqual(audit(b.db)['status'], 0)

    def test_later_calibration_supports_new_issue_not_the_old_one(self):
        b = Bench()
        b.register('rule', 'base', RULE, 0)
        b.register('cell', 'A', dict(rect=[0, 0, 1000, 1000], thickness=2000, source='s'), 0)
        b.round('R')
        b.observe('A-obs', 'A', 'P', -8000, 1, version=1)
        blocked = b.handover('H0', 1)
        self.install(b)
        self.assertEqual(blocked['code'], 'HANDOVER_BLOCKED')
        self.assertIsNone(blocked['quantities']['basis'])
        standard(b, 'P-cal', 'P', 1000, 2000, 2)
        reissued = b.handover('H1', 2)
        self.assertEqual(reissued['code'], 'READY')
        self.assertEqual(reissued['quantities']['basis'], ['P-cal'])
        self.assertEqual(handover.query(b.db, 'H0')['reason'], 'BASIS_INSUFFICIENT')
        self.assertFalse(handover.query(b.db, 'H0')['usable'])

    # --- shaving, stale surface, refreshed observation ------------------

    def test_shave_pauses_then_a_new_observation_reissues(self):
        b = self.install(open_bench())
        standard(b, 'Q-cal', 'Q', 2000, 3000, 2)
        self.assertEqual(b.handover('H1', 2)['code'], 'READY')
        b.register('work', 'W', dict(cell='A', source='合成施工单'), 3)
        shaved = b.execute('shave', 'A', dict(work='W', bin='chips', structure=10, frost=0), 3,
                           version=b.row('ice_cells', 'A')['version'])
        self.assertEqual(shaved['code'], 'OK')
        self.assertEqual(b.row('ice_cells', 'A')['structure'], '1990/1')
        self.assertEqual(b.row('chip_bins', 'chips')['structure'], '10/1')
        status = handover.query(b.db, 'H1')
        self.assertFalse(status['usable'])
        self.assertEqual(status['reason'], 'SURFACE_CHANGED')
        self.assertEqual(status['changed_cells'], ['A'])
        blocked = b.handover('H2', 3)
        self.assertEqual(blocked['code'], 'HANDOVER_BLOCKED')
        cells = {c['cell']: c for c in blocked['quantities']['cells']}
        self.assertNotIn('thickness', cells['A']['blockers'])
        self.assertNotIn('neighbors', cells['A']['blockers'])
        self.assertIn('temperature', cells['A']['blockers'])
        self.assertNotIn('temperature', cells['B']['blockers'])
        cell = b.row('ice_cells', 'A')
        b.execute('observe', 'A', dict(until=100000, temperature=-7990, instrument='P', round='R',
                                       generation=cell['generation'], source='新读数'),
                  4, version=cell['version'], actual='A-new')
        fresh = b.handover('H3', 4)
        self.assertEqual(fresh['code'], 'READY')
        self.assertEqual(fresh['quantities']['basis'], ['P-cal', 'PQ-cmp'])
        cells = {c['cell']: c for c in fresh['quantities']['cells']}
        self.assertEqual(cells['A']['observation'], 'A-new')
        self.assertEqual(cells['B']['observation'], 'B-obs')
        state = show(b.db, 'ice')['state']
        ledger = [(row['unit'], row['source'], row['destination'], row['amount'])
                  for row in state['ledger'] if row['unit'] == 'g']
        self.assertIn(('g', 'structure:A', 'chips:chips:structure', '10/1'), ledger)
        self.assertEqual(b.row('shave_receipts', shaved['instance'])['structure'], '10/1')
        old = b.row('handovers', 'H1')['decision']
        new = b.row('handovers', 'H3')['decision']
        self.assertEqual(old['basis'], ['P-cal', 'PQ-cmp'])
        self.assertEqual(new['cells'][0]['observation'], 'A-new')
        self.assertEqual(new['cells'][1]['observation'], 'B-obs')
        self.assertEqual(audit(b.db)['status'], 0)

    def test_refresh_without_the_right_generation_is_refused(self):
        b = self.install(open_bench())
        self.assertEqual(b.handover('H1', 2)['code'], 'READY')
        b.register('work', 'W', dict(cell='A', source='合成施工单'), 3)
        b.execute('shave', 'A', dict(work='W', bin='chips', structure=10, frost=0), 3,
                  version=b.row('ice_cells', 'A')['version'])
        cell = b.row('ice_cells', 'A')
        stale = b.execute('observe', 'A', dict(until=100000, temperature=-7990, instrument='P',
                                               round='R', generation=0, source='旧代次'), 4,
                          version=cell['version'])
        self.assertEqual(stale['code'], 'STALE_SURFACE')


    def test_full_shift_handover_journal_replays(self):
        b = self.install(open_bench())
        standard(b, 'Q-cal', 'Q', 2000, 3000, 2)
        self.assertEqual(b.handover('H1', 2)['code'], 'READY')
        self.assertEqual(handover.query(b.db, 'H1')['state'], 'usable')
        b.withdraw('P-cal', 3)
        self.assertEqual(handover.query(b.db, 'H1')['state'], 'fallback')
        self.assertEqual(audit(b.db)['status'], 0)
        b.register('work', 'W', dict(cell='A', source='合成施工单'), 4)
        b.execute('shave', 'A', dict(work='W', bin='chips', structure=10, frost=0), 4,
                  version=b.row('ice_cells', 'A')['version'])
        self.assertEqual(handover.query(b.db, 'H1')['reason'], 'SURFACE_CHANGED')
        cell = b.row('ice_cells', 'A')
        b.execute('observe', 'A', dict(until=100000, temperature=-7990, instrument='P', round='R',
                                       generation=cell['generation'], source='新读数'),
                  5, version=cell['version'], actual='A-refreshed')
        final = b.handover('H2', 5)
        self.assertEqual(final['code'], 'READY')
        self.assertEqual(handover.query(b.db, 'H2')['state'], 'usable')
        self.assertEqual(audit(b.db)['status'], 0)
        state = show(b.db, 'ice')
        ledger = [(r['unit'], r['source'], r['destination'], r['amount'])
                  for r in state['state']['ledger'] if r['unit'] == 'g']
        self.assertIn(('g', 'structure:A', 'chips:chips:structure', '10/1'), ledger)
        self.assertEqual([r['result']['receipt_id'] for r in state['history']
                          if r['result']['status'] == 0][-1], final['receipt_id'])
        self.assertEqual(state['state']['handovers'][-1]['decision']['basis'], ['PQ-cmp', 'Q-cal'])


if __name__ == '__main__':
    unittest.main()
