"""End-to-end ledger tests for measured cell splits and inherited cold balances.

Every case drives the real submission entry point (`rink.store.submit`) with the same
JSON documents the CLI accepts, then checks committed rows, stored receipts and the
independent audit rebuild.
"""
import unittest
from fractions import Fraction as F
from pathlib import Path
from tempfile import TemporaryDirectory

from rink import air, cooling, ice
from rink.audit import audit
from rink.fixtures import AIR_RULE, ICE_RULE
from rink.store import Book, connect, init, submit


def split_payload(source, children):
    return dict(source=source, children=children)


def half_children(prefix, masses=(2000, 2000), *, width=2000, height=1000,
                  x0=0, y0=0, ids=('A', 'B'), witness_prefix='w'):
    """Two exact halves of a width x height rectangle split along the vertical midline."""
    half = width // 2
    (m1, m2) = masses
    (id1, id2) = ids
    return [
        dict(id=id1, rect=[x0, y0, x0 + half, y0 + height], mass=m1,
             witness=f'{witness_prefix}-{id1}-scale'),
        dict(id=id2, rect=[x0 + half, y0, x0 + width, y0 + height], mass=m2,
             witness=f'{witness_prefix}-{id2}-scale'),
    ]


class CellSplitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = str(Path(self._tmp.name) / 'rink.sqlite')
        self.db = connect(self.path)
        self.addCleanup(self.db.close)
        init(self.db)

    def reopen(self):
        self.db.close()
        self.db = connect(self.path)
        self.addCleanup(self.db.close)
        init(self.db)

    def row(self, table, key):
        return Book(self.db, 0, 0, '').find(table, key)

    def rows(self, table):
        return Book(self.db, 0, 0, '').rows(table)

    def document(self, key, action, target, time, payload, domain='ice', verb='execute',
                 actual=None, expected=None):
        module = {'ice': ice, 'cooling': cooling, 'air': air}[domain]
        table, physical = module.route(verb, action)
        if expected is None:
            lookup = f'{domain}:{target}' if table == 'rules' else target
            previous = Book(self.db, 0, 0, '').find(table, lookup)
            expected = previous['version'] if previous else 0
        return dict(request_id=key, action=action, target=target, time=time,
                    expected_version=expected, payload=payload,
                    actual_id=actual if actual is not None else (key if physical else None))

    def call(self, domain, verb, key, action, target, time, payload, **kw):
        doc = self.document(key, action, target, time, payload, domain, verb, **kw)
        return submit(self.db, domain, verb, doc), doc

    def reg(self, key, action, target, time, payload, domain='ice', **kw):
        result, _ = self.call(domain, 'register', key, action, target, time, payload, **kw)
        return result

    def exe(self, key, action, target, time, payload, domain='ice', **kw):
        result, _ = self.call(domain, 'execute', key, action, target, time, payload, **kw)
        return result

    def seed_ice_shell(self, cell_rect=(0, 0, 2000, 1000), thickness=2000, structure=4000,
                       tank_mass=1000):
        self.assertEqual(self.reg('ice-rule', 'rule', 'base', 0, ICE_RULE)['code'], 'OK')
        x1, y1, x2, y2 = cell_rect
        area = (x2 - x1) * (y2 - y1)
        self.reg('ice-cell-C', 'cell', 'C', 0,
                 dict(rect=list(cell_rect), thickness=thickness, source='合成测厚表'))
        self.reg('ice-tank', 'tank', 'water', 0, dict(mass=tank_mass, source='合成水箱期初表'))
        self.reg('ice-bin', 'bin', 'chips', 0, dict(source='合成屑仓期初表'))
        return area

    def seed_used_original_cold(self, *, opening_energy=60, old_water_mass=60, old_freeze_mass=60,
                                old_temp=0, split_time=10, child_masses=(2000, 2000),
                                split_key='split-1'):
        """Canonical ledger: 2000x1000/4000 g cell, a 60 kJ delivery with 20 kJ already
        written off by an old-cell freeze; the 60 g frozen layer is shaved back (a real old
        实绩), so the split witnesses are the canonical 2000 g halves."""
        self.seed_ice_shell()
        self.reg('D0-open', 'opening_cold', 'C', 0,
                 dict(source='独立合成期初冷量表', purpose='冻结验算', energy=opening_energy,
                      delivery='D0'))
        self.reg('C-work', 'work', 'W0', 1, dict(cell='C', source='合成施工单'))
        self.exe('C-water', 'water', 'C', 2,
                 dict(work='W0', tank='water', mass=old_water_mass, temperature=old_temp))
        old_witness = dict(id='C-old-scale', cell='C', batch='C-water', observed=3,
                           maximum=old_freeze_mass, source='合成结构冰秤')
        old_freeze = self.exe('C-freeze-old', 'freeze', 'C', 3, dict(
            work='W0', batch='C-water', mass=old_freeze_mass, deliveries=['D0'],
            witness=old_witness))
        self.assertEqual(old_freeze['code'], 'OK')
        self.assertEqual(old_freeze['quantities']['energy'], '20/1')
        self.assertEqual(self.row('cold_deliveries', 'D0')['remaining'], '40/1')

        # Shave the just-frozen 60 g back to the chip bin; the parent is back to 4000 g
        # and thickness 2000 um before the measured split.
        shave = self.exe('C-shave-back', 'shave', 'C', 4, dict(
            work='W0', bin='chips', structure=old_freeze_mass, frost=0))
        self.assertEqual(shave['code'], 'OK', shave)
        self.assertEqual(self.row('chip_bins', 'chips')['structure'], f'{old_freeze_mass}/1')
        self.assertEqual(self.row('ice_cells', 'C')['structure'], '4000/1')

        children = half_children('split', masses=child_masses, witness_prefix=split_key)
        payload = split_payload('合成实测拆格单-' + split_key, children)
        split_result, split_doc = self.call(
            'ice', 'execute', split_key, 'split', 'C', split_time, payload)
        self.assertEqual(split_result['status'], 0, split_result)
        self.assertEqual(split_result['code'], 'OK')
        self.assertEqual(
            {c['id']: c['thickness'] for c in split_result['quantities']['children']},
            {'A': '2000/1', 'B': '2000/1'})
        return split_result, split_doc

    # ------------------------------------------------------------------ geometry

    def test_geometry_acceptance_bad_tiling_rejected_and_old_cell_still_works(self):
        self.seed_ice_shell()

        # Equal total area but simultaneous gap and overlap: the whole order is returned.
        bad = split_payload('缝隙加重叠', [
            dict(id='D1', rect=[0, 0, 1200, 1000], mass=1200, witness='bad-gap-overlap-1'),
            dict(id='D2', rect=[800, 0, 1600, 1000], mass=800, witness='bad-gap-overlap-2'),
        ])
        rejected = self.exe('split-bad-geometry', 'split', 'C', 10, bad)
        self.assertEqual(rejected['status'], 2)
        self.assertEqual(rejected['code'], 'SPLIT_RECT_OVERLAP')
        self.assertEqual(self.row('ice_cells', 'C')['version'], 1)
        self.assertEqual(self.row('ice_cells', 'C').get('state', 'active'), 'active')
        self.assertEqual(self.row('ice_cells', 'C')['structure'], '4000/1')
        self.assertEqual(self.rows('cell_splits'), [])
        self.assertIsNone(self.row('evidence', 'bad-gap-overlap-1'))
        self.assertIsNone(self.row('ice_cells', 'D1'))
        self.assertIsNone(self.row('ice_cells', 'D2'))

        # Mass sum mismatch is independently rejected as well.
        bad_mass = split_payload('质量不符', half_children(
            'mass', masses=(1999, 2000), witness_prefix='bad-mass'))
        rejected_mass = self.exe('split-bad-mass', 'split', 'C', 11, bad_mass)
        self.assertEqual(rejected_mass['code'], 'SPLIT_MASS_MISMATCH')
        self.assertEqual(rejected_mass['details']['witnessed'], '3999/1')
        self.assertEqual(self.row('ice_cells', 'C')['structure'], '4000/1')

        # The original cell remains a valid reporting target after rejected orders.
        still_works = self.exe('C-observe-after-reject', 'observe', 'C', 12, dict(
            until=1000, temperature=-10000, source='合成格温计'))
        self.assertEqual(still_works['code'], 'OK')

        # The acceptance split: 2000 x 1000 mm / 4000 g into two 1000 x 1000 / 2000 g halves.
        good = split_payload('合成实测拆格单-geo', half_children('geo', witness_prefix='geo'))
        receipt = self.exe('split-geo', 'split', 'C', 20, good)
        self.assertEqual(receipt['status'], 0, receipt)
        children = {c['id']: c for c in receipt['quantities']['children']}
        self.assertEqual({k: children[k]['thickness'] for k in ('A', 'B')},
                         {'A': '2000/1', 'B': '2000/1'})
        self.assertEqual(children['A']['area'], '1000000/1')
        geometry = receipt['quantities']['geometry']
        self.assertTrue(geometry['A']['thickness_passed'])
        self.assertTrue(geometry['B']['thickness_passed'])
        neighbor_a = geometry['A']['neighbors'][0]
        self.assertEqual(neighbor_a['cell'], 'B')
        self.assertEqual(neighbor_a['difference'], '0/1')
        self.assertTrue(neighbor_a['passed'])
        self.assertEqual(geometry['B']['neighbors'][0]['cell'], 'A')

        stored_split = self.row('cell_splits', 'split-geo')
        self.assertEqual(stored_split['original'], 'C')
        self.assertEqual([c['id'] for c in stored_split['children']], ['A', 'B'])
        self.assertEqual(stored_split['signing'], [])  # no cold on this minimal ledger

        parent = self.row('ice_cells', 'C')
        self.assertEqual(parent['state'], 'split')
        self.assertEqual(parent['structure'], '0/1')
        self.assertEqual(parent['split_children'], ['A', 'B'])
        for cid in ('A', 'B'):
            child = self.row('ice_cells', cid)
            self.assertEqual(child['state'], 'active')
            self.assertEqual(child['parent'], 'C')
            self.assertEqual(child['density'], '1/1000')
            self.assertEqual(child['structure'], f'{2000}/1')

        # Ice mass moved along the ledger, never created as new opening ice.
        moves = [(r['source'], r['destination'], r['amount'])
                 for r in self.rows('ledger') if r['unit'] == 'g'
                 and r['source'] == 'structure:C' and r['destination'].startswith('structure:')]
        self.assertIn(('structure:C', 'structure:A', '2000/1'), moves)
        self.assertIn(('structure:C', 'structure:B', '2000/1'), moves)

        # New reports must use the successor cells: the retired id refuses writes.
        retired_observe = self.exe('C-observe-retired', 'observe', 'C', 21, dict(
            until=10000, temperature=-10000, source='合成格温计'))
        self.assertEqual(retired_observe['code'], 'CELL_RETIRED')
        retired_work = self.reg('C-new-work', 'work', 'C-work-late', 21,
                                dict(cell='C', source='迟到工单'))
        self.assertEqual(retired_work['code'], 'CELL_RETIRED')

        self.assertEqual(audit(self.db)['status'], 0)

    def test_partition_helper_covers_exact_and_non_exact_rectangles(self):
        from rink.ice import partition_problem, rect_of
        old = rect_of([0, 0, 2000, 1000])
        self.assertIsNone(partition_problem(old, [rect_of(r) for r in (
            [0, 0, 1000, 1000], [1000, 0, 2000, 1000])]))
        self.assertIsNone(partition_problem(old, [rect_of(r) for r in (
            [0, 0, 2000, 500], [0, 500, 2000, 1000])]))
        self.assertIsNone(partition_problem(old, [rect_of(r) for r in (
            [0, 0, 800, 1000], [800, 0, 2000, 1000])]))
        self.assertEqual(partition_problem(old, [rect_of(r) for r in (
            [0, 0, 1200, 1000], [800, 0, 1600, 1000])]), 'SPLIT_RECT_OVERLAP')
        self.assertEqual(partition_problem(old, [rect_of(r) for r in (
            [0, 0, 900, 1000], [1100, 0, 2000, 1000])]), 'SPLIT_RECT_GAP')
        self.assertEqual(partition_problem(old, [rect_of(r) for r in (
            [0, 0, 1000, 1000], [1000, -100, 2000, 1000])]), 'SPLIT_RECT_OUTSIDE')

    def test_split_requires_clean_cell(self):
        self.seed_ice_shell(cell_rect=(0, 0, 1000, 1000), thickness=2000, structure=2000)
        self.reg('clean-work', 'work', 'W', 1, dict(cell='C', source='施工单'))
        self.exe('clean-water', 'water', 'C', 2,
                 dict(work='W', tank='water', mass=200, temperature=0))
        payload = split_payload('余水未净', half_children(
            'wet', masses=(1000, 1000), ids=('A', 'B'), width=1000, witness_prefix='wet'))
        result = self.exe('split-wet', 'split', 'C', 3, payload)
        self.assertEqual(result['code'], 'SPLIT_LIQUID_REMAINING')
        self.assertEqual(self.row('ice_cells', 'C').get('state', 'active'), 'active')
        self.assertEqual(self.rows('cell_splits'), [])

    # ------------------------------------------------------- cold signing choice

    def test_fixed_area_signing_adjudicates_a_then_b_reports(self):
        receipt, _ = self.seed_used_original_cold()
        signing = receipt['quantities']['signing']
        self.assertEqual(len(signing), 1)
        grant = signing[0]
        self.assertEqual(grant['delivery'], 'D0')
        self.assertEqual(grant['root'], 'D0')
        self.assertEqual(grant['remaining'], '40/1')
        grants = {g['cell']: g for g in grant['grants']}
        self.assertEqual(set(grants), {'A', 'B'})
        self.assertEqual(grants['A']['delivery'], 'split-1.D0.A')
        self.assertEqual(grants['B']['delivery'], 'split-1.D0.B')
        self.assertEqual(grants['A']['energy'], '20/1')
        self.assertEqual(grants['B']['energy'], '20/1')
        self.assertEqual(grants['A']['area_share'], '1/2')
        # The split receipt itself carries the chain to the original delivery and the
        # original 20 kJ write-off receipt.
        self.assertIn('D0-open', receipt['evidence'])
        self.assertIn('C-freeze-old', receipt['evidence'])
        self.assertEqual(self.row('cold_deliveries', 'D0')['quantity'], '60/1')
        self.assertEqual(self.row('cold_deliveries', 'D0')['allocated'], '20/1')
        self.assertEqual(self.row('cold_deliveries', 'D0')['remaining'], '0/1')

        # Both successors receive 90 g @ 0 C water (full-solidification witnesses).
        self.reg('A-work', 'work', 'A-W', 11, dict(cell='A', source='A施工单'))
        self.reg('B-work', 'work', 'B-W', 11, dict(cell='B', source='B施工单'))
        self.exe('A-water', 'water', 'A', 12,
                 dict(work='A-W', tank='water', mass=90, temperature=0))
        self.exe('B-water', 'water', 'B', 12,
                 dict(work='B-W', tank='water', mass=90, temperature=0))

        a_receipt = self.exe('A-freeze', 'freeze', 'A', 13, dict(
            work='A-W', batch='A-water', mass=90, deliveries=['split-1.D0.A'],
            witness=dict(id='A-scale', cell='A', batch='A-water', observed=13,
                         maximum=90, source='合成固化复测')))
        # 20 kJ at 1/3 kJ/g freezes exactly 60 g of the 90 g witnessed.
        self.assertEqual(a_receipt['code'], 'PARTIAL_FREEZE')
        self.assertEqual(a_receipt['quantities']['frozen'], '60/1')
        self.assertEqual(a_receipt['quantities']['remaining'], '30/1')
        self.assertEqual(a_receipt['quantities']['energy'], '20/1')
        a_booked = self.row('freeze_receipts', 'A-freeze')
        self.assertEqual(a_booked['allocations'],
                         [dict(delivery='split-1.D0.A', energy='20/1')])

        b_receipt = self.exe('B-freeze', 'freeze', 'B', 14, dict(
            work='B-W', batch='B-water', mass=90, deliveries=['split-1.D0.B'],
            witness=dict(id='B-scale', cell='B', batch='B-water', observed=14,
                         maximum=90, source='合成固化复测')))
        self.assertEqual(b_receipt['code'], 'PARTIAL_FREEZE')
        self.assertEqual(b_receipt['quantities']['frozen'], '60/1')
        self.assertEqual(b_receipt['quantities']['energy'], '20/1')
        self.assertEqual(self.row('freeze_receipts', 'B-freeze')['allocations'],
                         [dict(delivery='split-1.D0.B', energy='20/1')])

        # Each side can answer its own remaining cold balance independently.
        self.assertEqual(self.row('cold_deliveries', 'split-1.D0.A')['remaining'], '0/1')
        self.assertEqual(self.row('cold_deliveries', 'split-1.D0.A')['allocated'], '20/1')
        self.assertEqual(self.row('cold_deliveries', 'split-1.D0.B')['remaining'], '0/1')
        self.assertEqual(self.row('cold_deliveries', 'split-1.D0.B')['allocated'], '20/1')
        child_a = self.row('cold_deliveries', 'split-1.D0.A')
        self.assertTrue(child_a['inherited'])
        self.assertEqual(child_a['parent_delivery'], 'D0')
        self.assertEqual(child_a['root_delivery'], 'D0')
        self.assertEqual(child_a['split'], 'split-1')
        self.assertEqual(self.row('cell_splits', 'split-1')['signing'][0]['delivery'], 'D0')

        # A report cannot spend the parent batch still labelled with the retired cell.
        steal = self.exe('A-use-parent-D0', 'freeze', 'A', 15, dict(
            work='A-W', batch='A-water', mass=10, deliveries=['D0'],
            witness=dict(id='A-steal-scale', cell='A', batch='A-water', observed=15,
                         maximum=10, source='秤')))
        self.assertEqual(steal['code'], 'COLD_UNPROVEN')
        self.assertEqual(self.row('cold_deliveries', 'D0')['remaining'], '0/1')
        self.assertEqual(audit(self.db)['status'], 0)

    # ----------------- second split, new delivery boundary, reopen and audit

    def test_second_split_new_delivery_boundary_reopen_and_audit(self):
        _, split1_doc = self.seed_used_original_cold()
        ca, cb = 'split-1.D0.A', 'split-1.D0.B'

        # A spends its inherited 20 kJ and freezes a solid 60 g.
        self.reg('A-work', 'work', 'A-W', 11, dict(cell='A', source='A施工单'))
        self.exe('A-water', 'water', 'A', 12,
                 dict(work='A-W', tank='water', mass=90, temperature=0))
        a_freeze = self.exe('A-freeze-60', 'freeze', 'A', 13, dict(
            work='A-W', batch='A-water', mass=60, deliveries=[ca],
            witness=dict(id='A60-scale', cell='A', batch='A-water', observed=13,
                         maximum=60, source='合成固化复测')))
        self.assertEqual(a_freeze['code'], 'OK')
        self.assertEqual(a_freeze['quantities']['frozen'], '60/1')
        self.assertEqual(self.row('cold_deliveries', ca)['remaining'], '0/1')

        # New measured cold is delivered through the coolant entry explicitly to B: 8 kJ.
        self.reg('cool-rule', 'rule', 'base', 0, dict(cp=[1, 250], cop=[1, 3]), domain='cooling')
        self.reg('cool-pool', 'store', 'pool', 0,
                 dict(balance=60, capacity=120, source='合成机房期初表'), domain='cooling')
        self.reg('cool-branch', 'branch', 'branch', 0,
                 dict(store='pool', source='合成回路铭牌'), domain='cooling')
        interval = self.exe('D8', 'interval', 'branch', 24, dict(
            start=20, end=24, segment='D8-seg', destination='B', q=100,
            supply=-10000, **{'return': -5000}, electricity=24, pump=0, draw=0, charge=0),
            domain='cooling')
        self.assertEqual(interval['code'], 'OK', interval)
        self.assertEqual(interval['quantities']['cooling'], '8/1')
        self.assertEqual(self.row('cold_deliveries', 'D8')['target'], 'B')
        self.assertEqual(self.row('cold_deliveries', 'D8')['remaining'], '8/1')
        self.assertEqual(self.row('cooling_intervals', 'D8-seg')['delivery'], 'D8')

        # B has never been watered; split it again into two equal successors.
        b_children = half_children('split2', masses=(1000, 1000), width=1000,
                                   x0=1000, ids=('B1', 'B2'), witness_prefix='split-2')
        split2 = self.exe('split-2', 'split', 'B', 30,
                          split_payload('B格二次实测拆格单', b_children))
        self.assertEqual(split2['status'], 0, split2)
        signing = {item['delivery']: item for item in split2['quantities']['signing']}
        self.assertEqual(set(signing), {cb, 'D8'})
        cb_grants = {g['cell']: g['delivery'] for g in signing[cb]['grants']}
        d8_grants = {g['cell']: g['delivery'] for g in signing['D8']['grants']}
        self.assertEqual(cb_grants, {'B1': 'split-2.split-1.D0.B.B1',
                                     'B2': 'split-2.split-1.D0.B.B2'})
        self.assertEqual(d8_grants, {'B1': 'split-2.D8.B1', 'B2': 'split-2.D8.B2'})
        for grant in signing[cb]['grants']:
            self.assertEqual(grant['energy'], '10/1')
        for grant in signing['D8']['grants']:
            self.assertEqual(grant['energy'], '4/1')
        self.assertEqual(self.row('ice_cells', 'B')['state'], 'split')
        self.assertEqual(self.row('ice_cells', 'B1')['structure'], '1000/1')
        self.assertEqual(self.row('ice_cells', 'B2')['structure'], '1000/1')
        self.assertEqual(split2['quantities']['geometry']['B1']['thickness'], '2000/1')

        # A's new ice report referencing the 8 kJ batch delivered to B is refused.
        a_steal_d8 = self.exe('A-use-D8', 'freeze', 'A', 31, dict(
            work='A-W', batch='A-water', mass=10, deliveries=['D8'],
            witness=dict(id='A-D8-scale', cell='A', batch='A-water', observed=31,
                          maximum=10, source='秤')))
        self.assertEqual(a_steal_d8['code'], 'COLD_UNPROVEN')
        a_steal_grant = self.exe('A-use-D8-grant', 'freeze', 'A', 31, dict(
            work='A-W', batch='A-water', mass=10, deliveries=['split-2.D8.B1'],
            witness=dict(id='A-D8g-scale', cell='A', batch='A-water', observed=31,
                         maximum=10, source='秤')))
        self.assertEqual(a_steal_grant['code'], 'COLD_UNPROVEN')

        # B's successor may choose the balance of B's own new delivery: 12 g @ 0 C costs 4 kJ.
        self.reg('B1-work', 'work', 'B1-W', 32, dict(cell='B1', source='B1施工单'))
        self.exe('B1-water', 'water', 'B1', 33,
                 dict(work='B1-W', tank='water', mass=12, temperature=0))
        b1_freeze = self.exe('B1-freeze', 'freeze', 'B1', 34, dict(
            work='B1-W', batch='B1-water', mass=12, deliveries=['split-2.D8.B1'],
            witness=dict(id='B1-scale', cell='B1', batch='B1-water', observed=34,
                         maximum=12, source='合成固化复测')))
        self.assertEqual(b1_freeze['code'], 'OK')
        self.assertEqual(b1_freeze['quantities']['frozen'], '12/1')
        self.assertEqual(b1_freeze['quantities']['energy'], '4/1')
        self.assertEqual(self.row('freeze_receipts', 'B1-freeze')['allocations'],
                         [dict(delivery='split-2.D8.B1', energy='4/1')])

        # The inherited D0 share under B reaches B2 and freezes 30 g for 10 kJ.
        self.reg('B2-work', 'work', 'B2-W', 35, dict(cell='B2', source='B2施工单'))
        self.exe('B2-water', 'water', 'B2', 36,
                 dict(work='B2-W', tank='water', mass=30, temperature=0))
        b2_freeze = self.exe('B2-freeze', 'freeze', 'B2', 37, dict(
            work='B2-W', batch='B2-water', mass=30,
            deliveries=['split-2.split-1.D0.B.B2'],
            witness=dict(id='B2-scale', cell='B2', batch='B2-water', observed=37,
                         maximum=30, source='合成固化复测')))
        self.assertEqual(b2_freeze['code'], 'OK')
        self.assertEqual(b2_freeze['quantities']['energy'], '10/1')

        # The original D0 batch itself can no longer be spent by any successor.
        self.exe('B1-water-extra', 'water', 'B1', 38,
                 dict(work='B1-W', tank='water', mass=3, temperature=0))
        successor_uses_root = self.exe('B1-use-D0', 'freeze', 'B1', 39, dict(
            work='B1-W', batch='B1-water-extra', mass=3, deliveries=['D0'],
            witness=dict(id='B1-D0-scale', cell='B1', batch='B1-water-extra', observed=39,
                         maximum=3, source='秤')))
        self.assertEqual(successor_uses_root['code'], 'COLD_UNPROVEN')

        # The two already-written 20 kJ pieces remain in the original performance records.
        self.assertEqual(self.row('freeze_receipts', 'C-freeze-old')['allocations'],
                         [dict(delivery='D0', energy='20/1')])
        self.assertEqual(self.row('freeze_receipts', 'A-freeze-60')['allocations'],
                         [dict(delivery=ca, energy='20/1')])
        # Source conservation along the D0 lineage: 60 = 50 written off + 10 still live.
        d0_live = sum((F(r['remaining']) for r in self.rows('cold_deliveries')
                       if r.get('root_delivery') == 'D0'), F(0))
        d0_spent = sum((F(r['allocated']) for r in self.rows('cold_deliveries')
                        if r['id'] == 'D0' or r.get('root_delivery') == 'D0'), F(0))
        self.assertEqual(d0_live, 10)
        self.assertEqual(d0_spent, 50)
        d8_live = sum((F(r['remaining']) for r in self.rows('cold_deliveries')
                       if r.get('root_delivery') == 'D8'), F(0))
        self.assertEqual(d8_live, 4)

        # ---- Reopen the ledger after the supplementary ice work and verify by audit.
        self.reopen()
        report = audit(self.db)
        self.assertEqual(report['status'], 0, report['differences'][:3])
        self.assertEqual(report['differences'], [])

        # Original receipts are still readable and unchanged from the reopened book.
        self.assertEqual(self.row('freeze_receipts', 'C-freeze-old')['allocations'],
                         [dict(delivery='D0', energy='20/1')])
        self.assertEqual(self.row('freeze_receipts', 'A-freeze-60')['allocations'],
                         [dict(delivery=ca, energy='20/1')])
        self.assertEqual(self.row('cell_splits', 'split-1')['original'], 'C')
        self.assertEqual(self.row('cell_splits', 'split-2')['original'], 'B')

        # Ice quantities after reopen: the canonical 4000 g split mass plus every later
        # verified freeze (old 60 g was shaved back before the first split).
        active_structure = sum((F(cell['structure']) for cell in self.rows('ice_cells')
                               if cell.get('state', 'active') == 'active'), F(0))
        self.assertEqual(active_structure, 4102)  # A 2060 + B1 1012 + B2 1030
        self.assertEqual(self.row('water_tanks', 'water')['mass'], '805/1')
        self.assertEqual(self.row('cold_deliveries', 'D0')['remaining'], '0/1')
        self.assertEqual(self.row('cold_deliveries', ca)['remaining'], '0/1')

        # The live assessment sees exactly the three active successor cells.
        from rink.store import show
        shown = show(self.db, 'ice')
        self.assertEqual([cell['cell'] for cell in shown['current']['cells']],
                         ['A', 'B1', 'B2'])

        # Re-reporting the first split's exact document returns the original receipt and
        # neither restores balances nor re-enables the retired parent.
        replay = submit(self.db, 'ice', 'execute', split1_doc)
        self.assertEqual(replay['code'], 'OK')
        self.assertEqual(replay['receipt_id'], 'split-1')
        self.assertEqual(self.row('ice_cells', 'C')['state'], 'split')
        self.assertEqual(len(self.rows('cell_splits')), 2)
        self.assertEqual(self.row('cold_deliveries', 'D0')['remaining'], '0/1')
        self.assertEqual(self.row('cold_deliveries', cb)['remaining'], '0/1')

        # Same physical actual id under a new request key replays the stored adjudication.
        replay_doc = dict(split1_doc, request_id='split-1-rereport', expected_version=2)
        rereport = submit(self.db, 'ice', 'execute', replay_doc)
        self.assertEqual(rereport['code'], 'OK')
        self.assertEqual(rereport['receipt_id'], 'split-1')
        self.assertEqual(rereport['instance'], 'split-1')
        self.assertEqual(len(self.rows('cell_splits')), 2)
        self.assertEqual(self.row('ice_cells', 'C')['state'], 'split')
        self.assertEqual(audit(self.db)['status'], 0)

    # ------------------------------------------------------------- moisture panel

    def test_moisture_settlement_sees_only_active_children(self):
        self.seed_ice_shell()
        self.reg('air-rule', 'rule', 'base', 0, AIR_RULE, domain='air')
        self.reg('air-zone', 'zone', 'hall', 0, dict(
            vapor=100, capacity=40, source='合成湿区期初表', spill_account='tray'), domain='air')
        # The old whole-cell thermometer existed before the split.
        old_obs = self.exe('obs-C-old', 'observe', 'C', 1, dict(
            until=1000, temperature=-10000, source='旧格温度计'))
        self.assertEqual(old_obs['code'], 'OK')

        children = half_children('wet', witness_prefix='split-wet')
        split = self.exe('split-wet', 'split', 'C', 10,
                         split_payload('拆格后湿气结算', children))
        self.assertEqual(split['status'], 0, split)

        # Effective table temperature is registered for only one successor.
        obs_a = self.exe('obs-A-new', 'observe', 'A', 11, dict(
            until=10000, temperature=-10000, source='新格A温度计'))
        self.assertEqual(obs_a['code'], 'OK')

        settle = self.exe('wet-after-split', 'settle', 'hall', 12, dict(
            start=11, end=12,
            pressure=dict(id='pressure-after-split', value=3, observed=12,
                          source='合成分压计'),
            doors=[], exhaust=[], condensate=[], person_seconds=0), domain='air')
        self.assertEqual(settle['status'], 0, settle)
        surfaces = settle['surfaces']
        self.assertEqual([(item['cell'], item['code']) for item in surfaces],
                         [('A', 'OK'), ('B', 'SURFACE_UNPROVEN')])
        basis_a = next(item for item in surfaces if item['cell'] == 'A')
        self.assertEqual(basis_a['observation'], 'obs-A-new')
        self.assertEqual(basis_a['frost'], '0/1')
        basis_b = next(item for item in surfaces if item['cell'] == 'B')
        self.assertIsNone(basis_b['observation'])
        self.assertIsNone(basis_b['frost'])
        # The retired parent is not part of this ice surface panel at all.
        self.assertNotIn('C', [item['cell'] for item in surfaces])
        interval = self.row('moisture_intervals', 'wet-after-split')
        self.assertEqual([item['cell'] for item in interval['surfaces']], ['A', 'B'])
        self.assertEqual(audit(self.db)['status'], 0)


if __name__ == '__main__':
    unittest.main()
