"""Measured frost settlement: named scale tickets, interval attribution and early clears."""
import json
from fractions import Fraction as F
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from rink.audit import audit
from rink.fixtures import Scenario
from rink.store import Book, connect, init, show, submit

FROST_RULE = dict(density=[1, 1000], cpwater=[1, 250], latent=[1, 3], thin=1900, thick=2600,
                  neighbor=150, frost_limit=20, temp_min=-12000, temp_max=-5000, max_age=1000)
AIR_RULE = dict(human=[1, 10], k=[1, 1000000], latent=[1, 5], saturation=[[-20000, 1], [0, 5]])
CELLS = ('A', 'B', 'C', 'D')


class FrostAttributionTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = str(Path(directory.name) / 'frost.sqlite')
        self.reopen()
        init(self.db)
        self.s = Scenario(self.db)
        self.open_book()

    def reopen(self):
        if hasattr(self, 'db'):
            self.db.close()
        self.db = connect(self.path)
        self.addCleanup(self.db.close)
        self.s = Scenario(self.db)

    def row(self, table, key):
        return Book(self.db, 0, 0, '').find(table, key)

    def open_book(self):
        self.s.register('ice', 'rule', 'base', 0, FROST_RULE)
        for cell in CELLS:
            x = CELLS.index(cell) * 1000
            self.s.register('ice', 'cell', cell, 0,
                            dict(rect=[x, 0, x + 1000, 1000], thickness=2000, source='结构冰格期初表', frost=0))
            self.s.register('ice', 'bin', f'chips-{cell}', 0, dict(source='屑仓期初表'))
            self.s.register('ice', 'work', f'{cell}-work', 0, dict(cell=cell, source='清霜工单'))
            self.s.execute('ice', 'observe', cell, 0, f'{cell}-obs-0',
                           dict(until=1000, temperature=0, source='格温计'))
        self.s.register('air', 'rule', 'base', 0, AIR_RULE)
        # 100 g opening vapor; the interval books no inputs and no exhaust/condensate,
        # leaving the full 14 g-in-scope figure driven by exhaust/condensate below.
        self.s.register('air', 'zone', 'hall', 0,
                        dict(vapor=100, capacity=100, source='湿区期初表', spill_account='tray'))

    def settle_payload(self, total, request_id):
        return dict(
            start=0, end=5, person_seconds=0,
            pressure=dict(id=f'{request_id}-pressure', value=6, observed=5, source='分压计'),
            doors=[], exhaust=[dict(id=f'{request_id}-exhaust', mass=86, observed=5, source='排汽计')],
            condensate=[],
            frost_measure=dict(id=f'{request_id}-scale', mass=total, observed=5, source='全场霜秤单'),
            bounds=[dict(cell='A', low=2, high=4), dict(cell='B', low=2, high=4),
                    dict(cell='C', low=2, high=2), dict(cell='D', low=2, high=4)])

    def measured_settle(self, total=10, request_id='frost-1', action='frost_settle', code='FROST_MEASURED'):
        return self.s.execute('air', action, 'hall', 5, request_id,
                              self.settle_payload(total, request_id), code)

    def shave(self, key, cell, frost, time, code='OK'):
        return self.s.execute('ice', 'shave', cell, time, key,
                              dict(work=f'{cell}-work', bin=f'chips-{cell}', structure=0, frost=frost), code)

    def weigh(self, key, cell, mass, time, code='FROST_ADOPTED'):
        return self.s.execute('air', 'frost_weigh', 'hall', time, key,
                              dict(settlement='frost-1',
                                   frost_weighing=dict(id=f'{key}-ticket', cell=cell, mass=mass,
                                                       observed=time, source=f'{cell}补秤单')), code)

    def test_measured_settlement_guaranteed_clear_and_full_attribution(self):
        receipt = self.measured_settle()
        self.assertEqual(receipt['quantities']['measured'], '10/1')
        self.assertEqual(receipt['quantities']['determined'], '2/1')
        self.assertEqual(receipt['quantities']['pending'], '8/1')
        self.assertEqual(receipt['quantities']['vapor'], '4/1')
        spans = {cell: tuple(map(F, span)) for cell, span in receipt['spans'].items()}
        self.assertEqual(spans['A'], (F(2), F(4)))
        self.assertEqual(spans['B'], (F(2), F(4)))
        self.assertEqual(spans['C'], (F(2), F(2)))
        self.assertEqual(spans['D'], (F(2), F(4)))
        # The whole measured mass leaves the air zone immediately.
        self.assertEqual(self.row('air_zones', 'hall')['vapor'], '4/1')
        self.assertEqual(self.row('air_zones', 'hall')['frost_pending'], '8/1')
        self.assertEqual(self.row('air_zones', 'hall')['frost_open'], 'frost-1')
        # C alone is uniquely fixed: full frost and full deposition heat booked once.
        self.assertEqual(self.row('ice_cells', 'C')['frost'], '2/1')
        c_batch = [r for r in Book(self.db, 0, 0, '').rows('heat_batches') if r['cell'] == 'C']
        self.assertEqual(len(c_batch), 1)
        self.assertEqual(c_batch[0]['remaining'], '2/5')
        self.assertEqual(self.row('ice_cells', 'C')['generation'], 1)
        for cell in ('A', 'B', 'D'):
            self.assertEqual(self.row('ice_cells', cell)['frost'], '0/1')
            self.assertEqual(self.row('ice_cells', cell)['generation'], 0)

        # The determined cell works through the original shave entry; chips arrive at once,
        # the heat debt is untouched.
        shave = self.shave('shave-c', 'C', 2, 7)
        self.assertEqual(shave['code'], 'OK')
        self.assertEqual(self.row('chip_bins', 'chips-C')['frost'], '2/1')
        self.assertEqual(self.row('ice_cells', 'C')['frost'], '0/1')
        self.assertEqual(self.row('heat_batches', c_batch[0]['id'])['remaining'], '2/5')
        # Reopening the book keeps every account and allows the next shift to continue.
        self.reopen()
        self.assertEqual(self.row('ice_cells', 'C')['frost'], '0/1')
        self.assertEqual(self.row('air_zones', 'hall')['frost_pending'], '8/1')

        # A cannot clear 3 g: only 2 g is guaranteed across every compatible allocation.
        self.shave('shave-a-3', 'A', 3, 7, code='SHAVE_EXCEEDS_STOCK')
        # Default policy: clear the guaranteed 2 g now; the ledger shows it already entered chips.
        early = self.shave('shave-a-2', 'A', 2, 7)
        self.assertEqual(early['code'], 'OK')
        held_row = self.row('shave_receipts', 'shave-a-2')
        self.assertEqual(held_row['frost_held'], '0/1')
        self.assertEqual(held_row['pending_frost'], '2/1')
        self.assertEqual(held_row['settlement'], 'frost-1')
        self.assertEqual(self.row('chip_bins', 'chips-A')['frost'], '2/1')
        self.assertEqual(self.row('air_zones', 'hall')['frost_pending'], '6/1')
        # The early shave advanced A's surface generation even before attribution.
        self.assertEqual(self.row('ice_cells', 'A')['generation'], 1)

        # Pending cells refuse new effective observations, water, freeze and heat;
        # the air zone cannot start another interval until attribution finishes.
        self.s.execute('ice', 'observe', 'A', 8, 'a-blocked',
                       dict(until=1000, temperature=0, source='格温计'), 'FROST_ATTRIBUTION_OPEN')
        self.s.execute('ice', 'water', 'A', 8, 'a-water-blocked',
                       dict(work='A-work', tank='water', mass=1, temperature=0),
                       'FROST_ATTRIBUTION_OPEN')
        self.s.execute('ice', 'heat', 'A', 8, 'a-heat-blocked',
                       dict(deliveries=[], witness=dict(id='x', cell='A', batch='x',
                                                        observed=8, maximum=1, source='表')),
                       'FROST_ATTRIBUTION_OPEN')
        blocked_interval = dict(self.settle_payload(10, 'blocked-interval'), start=7, end=8)
        blocked_interval['pressure'] = dict(id='blocked-pressure', value=6, observed=8, source='分压计')
        blocked_interval['exhaust'] = [dict(id='blocked-exhaust', mass=0, observed=8, source='排汽计')]
        self.s.execute('air', 'frost_settle', 'hall', 8, 'blocked-interval', blocked_interval,
                       'FROST_ATTRIBUTION_OPEN')

        # A is weighed at 4 g and adopted; the 2 g already removed stays physically gone.
        adopt_a = self.weigh('weigh-a', 'A', 4, 8)
        self.assertEqual(adopt_a['code'], 'FROST_ADOPTED')
        self.assertEqual(self.row('ice_cells', 'A')['frost'], '2/1')
        a_batch = [r for r in Book(self.db, 0, 0, '').rows('heat_batches') if r['cell'] == 'A']
        self.assertEqual(len(a_batch), 1)
        # Full deposition heat, not heat for the residual in-cell mass.
        self.assertEqual(a_batch[0]['heat'], '4/5')
        self.assertEqual(a_batch[0]['remaining'], '4/5')
        self.assertEqual(self.row('air_zones', 'hall')['frost_pending'], '4/1')

        # B at 4 g looks fine alone, but with A=4, C=2 it forces D to 0: refuse wholesale.
        before_b = self.snapshot()
        self.weigh('weigh-b-bad', 'B', 4, 9, code='FROST_NO_SOLUTION')
        self.assertEqual(self.snapshot(), before_b)
        self.assertIsNone(self.row('frost_weighings', 'weigh-b-bad'))
        self.assertEqual(self.row('frost_weighings', 'weigh-a')['cell'], 'A')

        # B at 2 g is adopted; D is then forced to the residual 2 g and the round closes.
        close = self.weigh('weigh-b', 'B', 2, 10, code='FROST_CLOSED')
        adopted = {item['cell']: item for item in close['adopted']}
        self.assertEqual(adopted['B']['frost'], '2/1')
        self.assertEqual(adopted['D']['frost'], '2/1')
        self.assertEqual(self.row('ice_cells', 'B')['frost'], '2/1')
        self.assertEqual(self.row('ice_cells', 'D')['frost'], '2/1')
        settlement = self.row('frost_settlements', 'frost-1')
        self.assertEqual(settlement['state'], 'closed')
        self.assertEqual(settlement['fixed'], {'A': '4/1', 'B': '2/1', 'C': '2/1', 'D': '2/1'})
        self.assertEqual(settlement['pending'], '0/1')
        self.assertIsNone(self.row('air_zones', 'hall')['frost_open'])
        self.assertEqual(self.row('air_zones', 'hall')['frost_pending'], '0/1')
        self.assertEqual(self.row('air_zones', 'hall')['vapor'], '4/1')

        # A holds only the 2 g not yet shaved; its cumulative heat stays the full 4/5.
        self.assertEqual(self.row('ice_cells', 'A')['frost'], '2/1')
        self.assertEqual(sum(F(r['heat']) for r in Book(self.db, 0, 0, '').rows('heat_batches')
                             if r['cell'] == 'A'), F(4, 5))
        # C's shaved frost is not re-added and its heat debt is not booked a second time.
        self.assertEqual(self.row('ice_cells', 'C')['frost'], '0/1')
        self.assertEqual(len([r for r in Book(self.db, 0, 0, '').rows('heat_batches') if r['cell'] == 'C']), 1)
        self.assertEqual(self.row('heat_batches', c_batch[0]['id'])['remaining'], '2/5')

        # Replaying adopted weighings and shaves moves nothing again. A new request reusing
        # the original physical action id returns the stored receipt instead of re-booking.
        replay_state = self.snapshot()
        for original in ('weigh-a', 'weigh-b', 'shave-c', 'shave-a-2'):
            domain = 'ice' if original.startswith('shave') else 'air'
            command = json.loads(self.db.execute(
                'SELECT command FROM requests WHERE id=?', (original,)).fetchone()[0])
            command.pop('domain', None)
            command.pop('verb', None)
            result = submit(self.db, domain, 'execute',
                            dict(command, request_id=f'{original}-replay', expected_version=0))
            self.assertEqual(result['status'], 0)
            self.assertEqual(result['receipt_id'], original)
        self.assertEqual(self.snapshot(), replay_state)

        # A closed settlement rejects further weighing for an already fixed cell.
        self.weigh('weigh-c-again', 'C', 2, 10, code='FROST_SETTLEMENT_CLOSED')

        # After closure, surfaces accept observations again and the next interval can settle.
        for cell in CELLS:
            generation = self.row('ice_cells', cell)['generation']
            self.s.execute('ice', 'observe', cell, 11, f'{cell}-obs-11',
                           dict(until=2000, temperature=0, source='格温计', generation=generation))
        next_payload = dict(
            start=11, end=12, person_seconds=0,
            pressure=dict(id='next-pressure', value=5, observed=12, source='分压计'),
            doors=[], exhaust=[], condensate=[])
        nxt = self.s.execute('air', 'settle', 'hall', 12, 'next-interval', next_payload)
        self.assertEqual(nxt['code'], 'OK')
        self.assertEqual(sum(F(r['frost']) for r in nxt['surfaces']), F(0))
        self.assertEqual(nxt['quantities']['vapor'], '4/1')

        # The original moisture receipt is the audit root for totals, pending balance,
        # later scale tickets and the clears that already happened.
        view = show(self.db, 'air')
        interval = next(r for r in view['state']['moisture_intervals'] if r['id'] == 'frost-1')
        self.assertEqual(interval['measured_total'], '10/1')
        self.assertEqual(interval['settlement'], 'frost-1')
        ids = {record['result']['receipt_id'] for record in view['history']}
        self.assertIn('frost-1', ids)
        self.assertIn('weigh-a', ids)
        self.assertIn('weigh-b', ids)
        self.assertIn('weigh-b-bad', ids)
        ledger = {(r['source'], r['destination']): F(r['amount']) for r in view['state']['ledger']}
        self.assertEqual(ledger[('air:hall', 'pending:frost:frost-1')], F(10))
        self.assertEqual(ledger[('pending:frost:frost-1', 'chips:chips-A:frost')], F(2))
        self.assertEqual(ledger[('pending:frost:frost-1', 'frost:C')], F(2))
        self.assertEqual(audit(self.db)['status'], 0)

    def test_deferred_clear_keeps_frost_on_cell_until_attribution(self):
        self.measured_settle()
        # Alternative policy in use: the shift waits. The request is simply not sent as a
        # shave, so nothing enters chips and no guaranteed frost is reserved.
        self.assertEqual(self.row('chip_bins', 'chips-A')['frost'], '0/1')
        self.weigh('weigh-a', 'A', 4, 7)
        self.weigh('weigh-b-bad', 'B', 4, 8, code='FROST_NO_SOLUTION')
        close = self.weigh('weigh-b', 'B', 2, 9, code='FROST_CLOSED')
        self.assertEqual({item['cell']: item['frost'] for item in close['adopted']},
                         {'B': '2/1', 'D': '2/1'})
        # With nothing removed early, A now physically holds the full 4 g.
        self.assertEqual(self.row('ice_cells', 'A')['frost'], '4/1')
        self.assertEqual(sum(F(r['heat']) for r in Book(self.db, 0, 0, '').rows('heat_batches')
                             if r['cell'] == 'A'), F(4, 5))
        self.assertEqual(self.row('air_zones', 'hall')['vapor'], '4/1')
        self.assertEqual(audit(self.db)['status'], 0)

    def test_infeasible_tickets_are_fully_refunded_on_a_fresh_book(self):
        # Same first submission with the measured total raised to 15 g: the whole
        # settlement is refused, so vapor, condensate, frost and heat books never move.
        before = self.snapshot()
        self.measured_settle(total=15, request_id='frost-15', code='FROST_EXCEEDS_VAPOR')
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.row('air_zones', 'hall')['vapor'], '100/1')
        self.assertIsNone(self.row('frost_settlements', 'frost-15'))
        self.assertEqual(Book(self.db, 0, 0, '').rows('frost_deposits'), [])
        self.assertEqual(Book(self.db, 0, 0, '').rows('heat_batches'), [])
        self.assertIsNone(self.row('air_zones', 'hall').get('frost_open'))

        # A total within the vapor cap but outside every compatible allocation is refused too.
        impossible = dict(self.settle_payload(10, 'frost-unsolvable'),
                          bounds=[dict(cell='A', low=4, high=4), dict(cell='B', low=4, high=4),
                                  dict(cell='C', low=2, high=2), dict(cell='D', low=2, high=4)])
        self.s.execute('air', 'frost_settle', 'hall', 5, 'frost-unsolvable', impossible,
                       'FROST_NO_SOLUTION')
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(audit(self.db)['status'], 0)

    def test_measured_settlement_requires_structural_ice_cells(self):
        self.s.register('air', 'surface', 'wall', 0, dict(area=1000000, source='独立冷面',
                        observation=dict(id='wall-obs', until=1000, temperature=0, source='墙面温度计')))
        payload = self.settle_payload(10, 'with-wall')
        self.s.execute('air', 'frost_settle', 'hall', 5, 'with-wall', payload, 'FROST_STRUCTURE_ONLY')
        self.assertIsNone(self.row('frost_settlements', 'with-wall'))

    def test_early_and_deferred_clears_are_distinguishable_in_the_book(self):
        self.measured_settle()
        ice_view = show(self.db, 'ice')
        # Nothing cleared yet: no shave receipt exists for A.
        self.assertFalse(any(r.get('cell') == 'A' and 'frost_held' in r
                             for r in ice_view['state']['shave_receipts']))
        self.shave('shave-a-2', 'A', 2, 6)
        ice_view = show(self.db, 'ice')
        receipt = next(r for r in ice_view['state']['shave_receipts'] if r['id'] == 'shave-a-2')
        self.assertEqual(receipt['frost_held'], '0/1')
        self.assertEqual(receipt['pending_frost'], '2/1')
        self.assertEqual(receipt['settlement'], 'frost-1')
        air_view = show(self.db, 'air')
        ledger = {(r['source'], r['destination']): F(r['amount']) for r in air_view['state']['ledger']}
        # The guaranteed 2 g went straight into chips out of the pending account.
        self.assertEqual(ledger[('pending:frost:frost-1', 'chips:chips-A:frost')], F(2))
        # The waiting alternative never touches the pending account or chips.
        self.assertEqual(audit(self.db)['status'], 0)

    def test_handover_blocks_while_attribution_is_open(self):
        self.measured_settle()
        blocked = self.s.execute('handover', 'assess', 'blocked', 6, 'blocked', {},
                                 'HANDOVER_BLOCKED')
        blockers = {row['cell']: row['blockers'] for row in blocked['quantities']['cells']}
        for cell in ('A', 'B', 'D'):
            self.assertIn('moisture_basis', blockers[cell])
        # Closing the round removes the pending-attribution blocker (other debt may remain).
        self.weigh('weigh-a', 'A', 4, 7)
        self.weigh('weigh-b', 'B', 2, 8, code='FROST_CLOSED')
        released = self.s.execute('handover', 'assess', 'closed', 8, 'closed', {},
                                  'HANDOVER_BLOCKED')
        for row in released['quantities']['cells']:
            self.assertNotIn('moisture_basis', row['blockers'])
        self.assertEqual(audit(self.db)['status'], 0)

    def test_classic_settlement_without_measure_still_works(self):
        # Old intervals without a measured attachment follow the original deposition path.
        payload = dict(
            start=0, end=5, person_seconds=0,
            pressure=dict(id='classic-pressure', value=6, observed=5, source='分压计'),
            doors=[], exhaust=[], condensate=[])
        receipt = self.s.execute('air', 'settle', 'hall', 5, 'classic', payload)
        self.assertEqual(receipt['code'], 'OK')
        self.assertEqual([r['frost'] for r in receipt['surfaces']],
                         ['5/1', '5/1', '5/1', '5/1'])
        self.assertIsNone(self.row('air_zones', 'hall').get('frost_open'))
        self.assertEqual(audit(self.db)['status'], 0)

    def snapshot(self):
        book = Book(self.db, 0, 0, '')
        tables = ('air_zones', 'ice_cells', 'chip_bins', 'frost_settlements', 'frost_weighings',
                  'frost_deposits', 'heat_batches', 'moisture_intervals', 'ledger', 'evidence')
        return {table: book.rows(table) for table in tables}
