import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from rink.audit import audit
from rink.fixtures import ICE_RULE, AIR_RULE, Scenario
from rink.store import Book, connect, init, show, submit


def command(key, action, target, time, version, payload, actual=None):
    return dict(request_id=key, action=action, target=target, time=time,
                expected_version=version, payload=payload, actual_id=actual)


RECTS = {
    'L': [0, 0, 1000, 1000],
    'A': [1000, 0, 2000, 1000],
    'W': [2000, 0, 3000, 1000],
    'B': [3000, 0, 4000, 1000],
    'R': [4000, 0, 5000, 1000],
    'S': [2000, 1000, 3000, 2000],
}


def labels(plan):
    return [(step['kind'], step.get('to') or step.get('cell')) for step in plan]


class ResurfacerTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = str(Path(directory.name) / 'rink.sqlite')
        self.db = connect(self.path)
        self.addCleanup(self.db.close)
        init(self.db)
        self.s = Scenario(self.db)

    def row(self, table, key):
        return Book(self.db, 0, 0, '').find(table, key)

    def open_rink(self, cells=('L', 'A', 'W', 'B', 'R', 'S'), works=('wo-W', 'wo-B')):
        self.s.register('ice', 'rule', 'base', 0, ICE_RULE)
        self.s.register('ice', 'bin', 'chips', 0, dict(source='合成屑仓期初表'))
        for cell in cells:
            self.s.register('ice', 'cell', cell, 0,
                            dict(rect=RECTS[cell], thickness=2000, source='合成测厚表'))
        for work in works:
            target = 'W' if work == 'wo-W' else 'B'
            self.s.register('ice', 'work', work, 0, dict(cell=target, source='合成削磨工单'))

    def permit(self, key, refuges, blockables=('A', 'B'), cap=10, policy='dock_first',
               cuts=None, code='OK'):
        payload = dict(start='W', refuges=list(refuges), blockables=list(blockables),
                       frost_cap=cap, bin='chips', policy=policy,
                       cuts=cuts or [dict(work='wo-W', structure=50),
                                     dict(work='wo-B', structure=50)])
        return self.s.register('ice', 'permit', key, 0, payload, code=code)

    # ---- issuance -------------------------------------------------------

    def test_permit_issues_normal_plan_and_every_contingency(self):
        self.open_rink(cells=('L', 'A', 'W', 'B', 'R'))
        receipt = self.permit('P1', ('L', 'R'))
        view = receipt['quantities']
        self.assertEqual(view['state'], 'issued')
        self.assertEqual(view['position'], 'W')
        self.assertEqual(labels(view['active_plan']),
                         [('cut', 'W'), ('move', 'B'), ('cut', 'B'), ('move', 'R')])
        stored = self.row('resurfacer_permits', 'P1')
        self.assertEqual(labels(stored['contingencies']['1:A']),
                         [('cut', 'W'), ('move', 'B'), ('move', 'R')])
        self.assertEqual(labels(stored['contingencies']['1:B']),
                         [('cut', 'W'), ('move', 'A'), ('move', 'L')])
        self.assertEqual(labels(stored['contingencies']['2:A']),
                         [('cut', 'W'), ('cut', 'B'), ('move', 'R')])
        self.assertNotIn('1:W', stored['contingencies'])
        self.assertEqual(audit(self.db)['status'], 0)

    def test_removing_refuge_rejects_when_first_cut_can_trap_cart(self):
        self.open_rink(cells=('L', 'A', 'W', 'B', 'R'))
        refused = self.permit('P2', ('L',), code='PERMIT_NO_RETREAT')
        self.assertEqual(refused['details']['after_cut'], 1)
        self.assertEqual(refused['details']['closed'], 'A')
        self.assertIsNone(self.row('resurfacer_permits', 'P2'))

    def test_two_desk_policies_share_one_application_and_differ_after_closure(self):
        self.open_rink()
        same = dict(start='W', refuges=['L', 'R', 'S'], blockables=['A', 'B'], frost_cap=10,
                    bin='chips', cuts=[dict(work='wo-W', structure=50), dict(work='wo-B', structure=50)])
        dock = self.permit('PD', ('L', 'R', 'S'), policy='dock_first')
        full = self.permit('PC', ('L', 'R', 'S'), policy='complete')
        # Identical normal plan in both signings.
        self.assertEqual(labels(dock['quantities']['active_plan']),
                         labels(full['quantities']['active_plan']))
        dock_row, full_row = self.row('resurfacer_permits', 'PD'), self.row('resurfacer_permits', 'PC')
        # Default signing: dock as soon as possible; B's job stays for next time.
        self.assertEqual(labels(dock_row['contingencies']['1:A']), [('cut', 'W'), ('move', 'S')])
        # Full-work signing: same input, but the second cut through B is pre-authorized.
        self.assertEqual(labels(full_row['contingencies']['1:A']),
                         [('cut', 'W'), ('move', 'B'), ('cut', 'B'), ('move', 'R')])
        self.assertEqual(dock_row['policy'], 'dock_first')
        self.assertEqual(full_row['policy'], 'complete')

    def test_application_validation_uses_named_orders_and_shared_edge_layout(self):
        self.open_rink()
        # Unknown policy, duplicated work, refuge/blockable overlap, unreachable cut.
        bad = submit(self.db, 'ice', 'register', command('x1', 'permit', 'x1', 0, 0,
                     dict(start='W', refuges=['L'], blockables=['A', 'B'], frost_cap=10, bin='chips',
                          policy='overnight', cuts=[dict(work='wo-W', structure=50)])))
        self.assertEqual(bad['code'], 'INVALID_INPUT')
        bad = submit(self.db, 'ice', 'register', command('x2', 'permit', 'x2', 0, 0,
                     dict(start='W', refuges=['L', 'R'], blockables=['A', 'L'], frost_cap=10, bin='chips',
                          cuts=[dict(work='wo-W', structure=50), dict(work='wo-B', structure=50)])))
        self.assertEqual(bad['code'], 'PERMIT_DUPLICATE_CELL')
        bad = submit(self.db, 'ice', 'register', command('x3', 'permit', 'x3', 0, 0,
                     dict(start='W', refuges=['L', 'R'], blockables=['A', 'B'], frost_cap=10, bin='chips',
                          cuts=[dict(work='wo-W', structure=50), dict(work='wo-B', structure=50),
                                dict(work='wo-B', structure=50)])))
        self.assertEqual(bad['code'], 'PERMIT_DUPLICATE_WORK')
        # Cart cannot start from a cell it cannot traverse back to a refuge from.
        bad = submit(self.db, 'ice', 'register', command('x4', 'permit', 'x4', 0, 0,
                     dict(start='S', refuges=['L'], blockables=['A'], frost_cap=10, bin='chips',
                          cuts=[dict(work='wo-W', structure=50)])))
        self.assertEqual(bad['code'], 'PERMIT_NO_RETREAT')

    # ---- execution ------------------------------------------------------

    def test_normal_run_completes_every_order_and_docks(self):
        self.open_rink(cells=('L', 'A', 'W', 'B', 'R'))
        self.permit('P1', ('L', 'R'))
        cut = self.s.execute('ice', 'resurface', 'P1', 1, 'cut-W', dict(work='wo-W'))
        self.assertEqual(cut['code'], 'OK')
        self.assertEqual(cut['quantities']['state'], 'awaiting_recheck')
        # Movement before the recheck is refused.
        early = submit(self.db, 'ice', 'execute', command('early', 'move', 'P1', 1, 2,
                       dict(to='B'), 'early'))
        self.assertEqual(early['code'], 'PERMIT_RECHECK_PENDING')
        self.s.execute('ice', 'recheck', 'P1', 1, 'rc-1', dict(outcome='normal'), actual='rc-1')
        self.s.execute('ice', 'move', 'P1', 1, 'mv-B', dict(to='B'))
        self.s.execute('ice', 'resurface', 'P1', 1, 'cut-B', dict(work='wo-B'))
        self.s.execute('ice', 'recheck', 'P1', 1, 'rc-2', dict(outcome='normal'), actual='rc-2')
        docked = self.s.execute('ice', 'move', 'P1', 1, 'mv-R', dict(to='R'), 'DOCKED')
        self.assertEqual(docked['quantities']['state'], 'docked')
        self.assertEqual(docked['quantities']['position'], 'R')
        self.assertEqual(docked['quantities']['remaining'], [])
        permit = self.row('resurfacer_permits', 'P1')
        self.assertEqual(permit['position'], 'R')
        self.assertEqual(permit['cuts_done'], 2)
        # Chips, surface generation and shave receipt are booked through the shared shave path.
        self.assertEqual(self.row('chip_bins', 'chips')['structure'], '100/1')
        self.assertEqual(self.row('ice_cells', 'W')['structure'], '1950/1')
        self.assertEqual(self.row('ice_cells', 'B')['structure'], '1950/1')
        self.assertEqual(self.row('shave_receipts', 'cut-W')['work'], 'wo-W')
        self.assertEqual(audit(self.db)['status'], 0)

    def test_closure_after_first_cut_routes_to_each_pre_approved_refuge(self):
        self.open_rink(cells=('L', 'A', 'W', 'B', 'R'))
        self.permit('P1', ('L', 'R'))
        self.s.execute('ice', 'resurface', 'P1', 1, 'cut-W', dict(work='wo-W'))
        self.settle_frost(blocked='A')
        # A normal recheck is contradicted by the ledger: A is already over the cap.
        contradiction = submit(self.db, 'ice', 'execute', command('rc-bad', 'recheck', 'P1', 10, 2,
                               dict(outcome='normal'), 'rc-bad'))
        self.assertEqual(contradiction['code'], 'PERMIT_RECHECK_CONTRADICTS_FROST')
        blocked = self.s.execute('ice', 'recheck', 'P1', 10, 'rc-A',
                                 dict(outcome='blocked', closed='A'), actual='rc-A', code='BLOCKED')
        self.assertEqual(blocked['quantities']['mode'], 'blocked')
        self.assertEqual(labels(blocked['quantities']['active_plan']),
                         [('cut', 'W'), ('move', 'B'), ('move', 'R')])
        # A move that leaves the approved escape route (W->B->R) is a step mismatch.
        off_route = submit(self.db, 'ice', 'execute', command('mv-L', 'move', 'P1', 10, 3,
                            dict(to='L'), 'mv-L'))
        self.assertEqual(off_route['code'], 'PERMIT_STEP_MISMATCH')
        # The closed neighbor A is barred by the frost/closure gate even though it is
        # not the next approved step; the cart stays at W.
        refused = submit(self.db, 'ice', 'execute', command('mv-A', 'move', 'P1', 10, 3,
                         dict(to='A'), 'mv-A'))
        self.assertEqual(refused['code'], 'FROST_CAP_BLOCKED')
        self.assertEqual(refused['details']['cell'], 'A')
        self.assertEqual(self.row('resurfacer_permits', 'P1')['position'], 'W')
        self.s.execute('ice', 'move', 'P1', 10, 'esc-1', dict(to='B'))
        docked = self.s.execute('ice', 'move', 'P1', 10, 'esc-2', dict(to='R'), 'DOCKED')
        self.assertEqual(docked['quantities']['position'], 'R')
        self.assertEqual(docked['quantities']['remaining'], ['wo-B'])
        # Mirror outcome: B closes, the approved escape runs through A to L.
        self.setUp()
        self.open_rink(cells=('L', 'A', 'W', 'B', 'R'))
        self.permit('P1', ('L', 'R'))
        self.s.execute('ice', 'resurface', 'P1', 1, 'cut-W', dict(work='wo-W'))
        self.settle_frost(blocked='B')
        self.s.execute('ice', 'recheck', 'P1', 10, 'rc-B',
                       dict(outcome='blocked', closed='B'), actual='rc-B', code='BLOCKED')
        self.s.execute('ice', 'move', 'P1', 10, 'esc-1', dict(to='A'))
        docked = self.s.execute('ice', 'move', 'P1', 10, 'esc-2', dict(to='L'), 'DOCKED')
        self.assertEqual(docked['quantities']['position'], 'L')
        self.assertEqual(audit(self.db)['status'], 0)

    def test_frost_cap_rejects_move_before_recheck_is_recorded(self):
        self.open_rink(cells=('L', 'A', 'W', 'B', 'R'))
        self.permit('P1', ('L', 'R'))
        self.s.execute('ice', 'resurface', 'P1', 1, 'cut-W', dict(work='wo-W'))
        self.settle_frost(blocked='A')
        # A normal recheck is contradicted by the ledger, so the closure must be recorded first.
        contradiction = submit(self.db, 'ice', 'execute', command('rc-bad', 'recheck', 'P1', 10, 2,
                               dict(outcome='normal'), 'rc-bad'))
        self.assertEqual(contradiction['code'], 'PERMIT_RECHECK_CONTRADICTS_FROST')
        self.s.execute('ice', 'recheck', 'P1', 10, 'rc-A',
                       dict(outcome='blocked', closed='A'), actual='rc-A', code='BLOCKED')
        # The approved escape starts W->B; if B's booked frost later crosses the cap as
        # well, the frost gate refuses entry and the cart stays at W with the cut booked.
        cell = self.row('ice_cells', 'B')
        self.db.execute('UPDATE ice_cells SET data=? WHERE id=?',
                        (json.dumps(dict(cell, frost='12/1')), 'B'))
        refused = submit(self.db, 'ice', 'execute', command('mv-B', 'move', 'P1', 10, 3,
                         dict(to='B'), 'mv-B'))
        self.assertEqual(refused['code'], 'FROST_CAP_BLOCKED')
        self.assertEqual(self.row('resurfacer_permits', 'P1')['position'], 'W')
        self.assertEqual(self.row('chip_bins', 'chips')['structure'], '50/1')
        self.assertIsNotNone(self.row('shave_receipts', 'cut-W'))

    def test_dock_first_docks_at_s_and_keeps_second_order_open(self):
        self.open_rink()
        self.permit('PD', ('L', 'R', 'S'), policy='dock_first')
        self.s.execute('ice', 'resurface', 'PD', 1, 'cut-W', dict(work='wo-W'))
        self.settle_frost(blocked='A')
        blocked = self.s.execute('ice', 'recheck', 'PD', 10, 'rc-A',
                                 dict(outcome='blocked', closed='A'), actual='rc-A', code='BLOCKED')
        self.assertEqual(labels(blocked['quantities']['active_plan']), [('cut', 'W'), ('move', 'S')])
        docked = self.s.execute('ice', 'move', 'PD', 10, 'mv-S', dict(to='S'), 'DOCKED')
        self.assertEqual(docked['quantities']['state'], 'docked')
        self.assertEqual(docked['quantities']['position'], 'S')
        self.assertEqual(docked['quantities']['remaining'], ['wo-B'])
        self.assertEqual(audit(self.db)['status'], 0)

    def test_complete_policy_authorizes_second_cut_after_closure(self):
        self.open_rink()
        self.permit('PC', ('L', 'R', 'S'), policy='complete')
        self.s.execute('ice', 'resurface', 'PC', 1, 'cut-W', dict(work='wo-W'))
        self.settle_frost(blocked='A')
        self.s.execute('ice', 'recheck', 'PC', 10, 'rc-A',
                       dict(outcome='blocked', closed='A'), actual='rc-A', code='BLOCKED')
        self.s.execute('ice', 'move', 'PC', 10, 'mv-B', dict(to='B'))
        second = self.s.execute('ice', 'resurface', 'PC', 11, 'cut-B', dict(work='wo-B'))
        self.assertEqual(second['quantities']['cuts_done'], 2)
        self.assertEqual(second['quantities']['remaining'], [])
        self.s.execute('ice', 'recheck', 'PC', 11, 'rc-2', dict(outcome='normal'), actual='rc-2')
        docked = self.s.execute('ice', 'move', 'PC', 11, 'mv-R', dict(to='R'), 'DOCKED')
        self.assertEqual(docked['quantities']['position'], 'R')
        self.assertEqual(self.row('chip_bins', 'chips')['structure'], '100/1')
        self.assertEqual(audit(self.db)['status'], 0)

    def test_replayed_receipts_never_cut_twice_or_advance_position(self):
        self.open_rink(cells=('L', 'A', 'W', 'B', 'R'))
        self.permit('P1', ('L', 'R'))
        original = self.s.execute('ice', 'resurface', 'P1', 1, 'cut-W', dict(work='wo-W'))
        self.s.execute('ice', 'recheck', 'P1', 1, 'rc-1', dict(outcome='normal'), actual='rc-1')
        moved = self.s.execute('ice', 'move', 'P1', 1, 'mv-B', dict(to='B'))
        # Resending the exact request id returns the stored journal response and books nothing.
        duplicate = submit(self.db, 'ice', 'execute', command('cut-W', 'resurface', 'P1', 1,
                           original['version'], dict(work='wo-W'), 'cut-W'))
        self.assertEqual(duplicate['code'], 'REQUEST_CONFLICT')
        duplicate_move = submit(self.db, 'ice', 'execute', command('mv-B', 'move', 'P1', 1,
                                  moved['version'], dict(to='B'), 'mv-B'))
        self.assertEqual(duplicate_move['code'], 'REQUEST_CONFLICT')
        # A new request that reuses a consumed physical action id is an action conflict.
        conflict = submit(self.db, 'ice', 'execute', command('again', 'resurface', 'P1', 2, 3,
                          dict(work='wo-B'), 'cut-W'))
        self.assertEqual(conflict['code'], 'ACTION_CONFLICT')
        self.assertEqual(self.row('resurfacer_permits', 'P1')['position'], 'B')
        self.assertEqual(self.row('resurfacer_permits', 'P1')['cuts_done'], 1)
        self.assertEqual(self.row('chip_bins', 'chips')['structure'], '50/1')
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM shave_receipts WHERE id='cut-W'").fetchone()[0], 1)
        self.assertEqual(audit(self.db)['status'], 0)

    def test_frost_gate_blocks_an_otherwise_approved_move(self):
        self.open_rink(cells=('L', 'A', 'W', 'B', 'R'))
        self.permit('P1', ('L', 'R'))
        self.s.execute('ice', 'resurface', 'P1', 1, 'cut-W', dict(work='wo-W'))
        self.s.execute('ice', 'recheck', 'P1', 1, 'rc-1', dict(outcome='normal'), actual='rc-1')
        # The approved next move is W->B; push B over the 10g cap and the gate refuses it.
        cell = self.row('ice_cells', 'B')
        self.db.execute('UPDATE ice_cells SET data=? WHERE id=?',
                        (json.dumps(dict(cell, frost='12/1')), 'B'))
        version = self.row('resurfacer_permits', 'P1')['version']
        refused = submit(self.db, 'ice', 'execute', command('mv-B', 'move', 'P1', 2, version,
                         dict(to='B'), 'mv-B'))
        self.assertEqual(refused['code'], 'FROST_CAP_BLOCKED')
        self.assertEqual(refused['details']['frost'], '12/1')
        self.assertEqual(self.row('resurfacer_permits', 'P1')['position'], 'W')
        self.assertEqual(self.row('chip_bins', 'chips')['structure'], '50/1')

    def test_ledger_show_and_audit_report_permit_progress(self):
        self.open_rink(cells=('L', 'A', 'W', 'B', 'R'))
        self.permit('P1', ('L', 'R'))
        self.s.execute('ice', 'resurface', 'P1', 1, 'cut-W', dict(work='wo-W'))
        state = show(self.db, 'ice')['state']
        permit = next(row for row in state['resurfacer_permits'] if row['id'] == 'P1')
        self.assertEqual(permit['position'], 'W')
        self.assertEqual(permit['cuts_done'], 1)
        self.assertEqual(permit['remaining'], ['wo-B'])
        self.assertEqual(audit(self.db)['status'], 0)

    def test_docked_permit_and_pre_cut_recheck_are_refused(self):
        self.open_rink(cells=('L', 'A', 'W', 'B', 'R'))
        self.permit('P1', ('L', 'R'))
        # No cut has run: a recheck cannot be recorded.
        early = submit(self.db, 'ice', 'execute', command('rc0', 'recheck', 'P1', 1, 1,
                       dict(outcome='normal'), 'rc0'))
        self.assertEqual(early['code'], 'PERMIT_RECHECK_BEFORE_CUT')
        self.s.execute('ice', 'resurface', 'P1', 1, 'cut-W', dict(work='wo-W'))
        self.s.execute('ice', 'recheck', 'P1', 1, 'rc-1', dict(outcome='normal'), actual='rc-1')
        self.s.execute('ice', 'move', 'P1', 1, 'mv-B', dict(to='B'))
        self.s.execute('ice', 'resurface', 'P1', 1, 'cut-B', dict(work='wo-B'))
        self.s.execute('ice', 'recheck', 'P1', 1, 'rc-2', dict(outcome='normal'), actual='rc-2')
        self.s.execute('ice', 'move', 'P1', 1, 'mv-R', dict(to='R'), 'DOCKED')
        version = self.row('resurfacer_permits', 'P1')['version']
        for action, payload, actual in (
                ('resurface', dict(work='wo-B'), 'extra-cut'),
                ('move', dict(to='B'), 'extra-move'),
                ('recheck', dict(outcome='normal'), 'extra-rc')):
            refused = submit(self.db, 'ice', 'execute',
                             command(actual, action, 'P1', 2, version, payload, actual))
            self.assertEqual(refused['code'], 'PERMIT_CLOSED', action)
        self.assertEqual(self.row('resurfacer_permits', 'P1')['position'], 'R')

    def test_legacy_shave_without_permit_keeps_original_entry(self):
        self.open_rink()
        # Work orders not named on any permit still go through the plain shave entry.
        self.s.register('ice', 'work', 'legacy', 0, dict(cell='S', source='旧工单'))
        receipt = self.s.execute('ice', 'shave', 'S', 1, 'legacy-cut',
                                 dict(work='legacy', bin='chips', structure=40, frost=0))
        self.assertEqual(receipt['code'], 'OK')
        self.assertEqual(self.row('ice_cells', 'S')['structure'], '1960/1')
        self.assertEqual(self.row('shave_receipts', 'legacy-cut')['work'], 'legacy')
        # Permit actions are unavailable for an unrelated target.
        ghost = submit(self.db, 'ice', 'execute', command('g', 'resurface', 'NOPE', 1, 0,
                       dict(work='legacy'), 'g'))
        self.assertEqual(ghost['code'], 'UNKNOWN_OBJECT')
        self.assertEqual(audit(self.db)['status'], 0)

    # ---- official moisture settlement drives the closure ----------------

    def observe_all(self, time, blocked):
        for cell in ('L', 'A', 'W', 'B', 'R', 'S'):
            if not self.row('ice_cells', cell):
                continue
            temperature = -10000 if cell == blocked else 0
            self.s.execute('ice', 'observe', cell, time, f'obs-{cell}',
                           dict(observed=time, until=1000, temperature=temperature, source=f'{cell}表温计'))

    def settle_frost(self, blocked, start=5, end=10):
        """Official air execute settlement: blocked cell gains 15g, the others 5g each."""
        self.s.register('air', 'rule', 'air-base', 1, AIR_RULE)
        self.s.register('air', 'zone', 'hall', 1,
                        dict(vapor=100, capacity=40, source='湿区期初表', spill_account='tray'))
        self.observe_all(start, blocked)
        payload = dict(start=start, end=end,
                       pressure=dict(id='pressure', value=6, observed=end, source='分压计'),
                       doors=[], exhaust=[], person_seconds=0, condensate=[])
        result = self.s.execute('air', 'settle', 'hall', end, 'frost-settle', payload)
        deposits = {row['cell']: row['frost'] for row in result['surfaces'] if row['code'] == 'OK'}
        self.assertEqual(deposits[blocked], '15/1')
        for cell, frost in deposits.items():
            if cell != blocked:
                self.assertEqual(frost, '5/1')
        self.assertEqual(self.row('ice_cells', blocked)['frost'], '15/1')
        return result


if __name__ == '__main__':
    unittest.main()
