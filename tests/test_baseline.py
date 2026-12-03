from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from fractions import Fraction
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest

from rink import air, cooling, ice
from rink.audit import audit
from rink.fixtures import Scenario, demo, storage_fault
from rink.store import Book, connect, init, number, Refusal, show, submit


def setUpModule():
    root = Path(__file__).resolve().parents[1]
    for module in (cooling, ice, air):
        print(module.__file__, flush=True)
        assert Path(module.__file__).resolve().is_relative_to(root)


def command(key, action, target, time, version, payload, actual=None):
    return dict(request_id=key, action=action, target=target, time=time,
                expected_version=version, payload=payload, actual_id=actual)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = str(Path(directory.name) / 'rink.sqlite')
        self.reopen()
        init(self.db)

    def reopen(self):
        if hasattr(self, 'db'):
            self.db.close()
        self.db = connect(self.path)
        self.addCleanup(self.db.close)
        self.s = Scenario(self.db)

    def row(self, table, key):
        return Book(self.db, 0, 0, '').find(table, key)

    def test_independent_fixtures(self):
        for domain, key, values in (
            ('cooling', 'bench-good', {'cooling': '120/1'}),
            ('ice', 'standalone-partial', {'frozen': '3750/31', 'remaining': '2450/31'}),
            ('air', 'standalone-wet', {'vapor': '85/1', 'stored': '40/1'}),
        ):
            with self.subTest(domain=domain), closing(connect(':memory:')) as db:
                init(db)
                result = demo(db, domain)
                self.assertEqual(result['status'], 0)
                self.assertTrue(any(item['status'] == 2 for item in result['receipts']))
                receipt = next(r for r in result['receipts'] if r['receipt_id'] == key)
                for field, amount in values.items():
                    self.assertEqual(receipt['quantities'][field], amount)
                self.assertTrue(show(db, domain)['history'])

    def test_three_cross_domain_paths_and_idempotent_demo(self):
        first = demo(self.db, 'all')
        self.assertEqual(first['audit']['differences'], [])
        receipts = {r['receipt_id']: r for r in first['receipts'] if 'receipt_id' in r}
        self.assertEqual(receipts['C-reject']['code'], 'COLD_UNPROVEN')
        self.assertEqual(receipts['C-finish']['quantities']['energy'], '98/3')
        self.assertEqual(receipts['C-stale']['surfaces'][0]['code'], 'SURFACE_UNPROVEN')
        self.assertEqual(receipts['C-threshold']['surfaces'][0]['frost'], '0/1')
        self.assertEqual(receipts['C-frost']['surfaces'][0]['heat'], '3/1')
        self.assertEqual(receipts['D-overflow']['quantities']['overflow'], '10/1')
        self.assertEqual(receipts['D-double-cold']['code'], 'COLD_INSUFFICIENT')
        self.assertEqual(self.row('chip_bins','chips')['structure'], '200/1')
        self.assertEqual(self.row('water_tanks','water')['mass'], '400/1')
        self.assertEqual(receipts['I-partial']['quantities']['remaining'], '2450/31')
        self.assertEqual(receipts['I-interrupt']['quantities']['cooling'], '50/1')
        self.assertEqual(receipts['I-ready']['code'], 'READY')
        self.assertEqual(sum(r['status'] == 3 for r in first['receipts']), 2)
        second = demo(self.db, 'all')
        self.assertEqual(second['receipts'], [r for r in first['receipts'] if r['status'] != 3])
        self.assertEqual(show(self.db, 'ice')['current']['ready'], True)

    def test_rollback_freeze_and_reopen(self):
        self.s.open_ice()
        self.s.register('ice','opening_cold','A',0,dict(source='opening',purpose='test',energy=200,delivery='cold'))
        self.s.open_work('W',0)
        self.s.water('water-actual',1,'W')
        self.s.freeze('missing',1,'W','water-actual','none','COLD_UNPROVEN')
        version = self.row('ice_cells','A')['version']
        p = dict(work='W',batch='water-actual',mass='remaining', deliveries=['cold'],
                 witness=dict(id='solid',cell='A',batch='water-actual',observed=2,maximum=200,source='scale'))
        doc = command('retry','freeze','A',2,version,p,'physical')
        self.assertEqual(submit(self.db,'ice','execute',doc,fault=storage_fault('freeze_after_cold'))['status'],3)
        self.reopen()
        self.assertEqual(self.row('water_applications','water-actual')['remaining'], '200/1')
        self.assertEqual(self.row('cold_deliveries','cold')['remaining'], '200/1')
        self.assertIsNone(self.row('evidence','solid'))
        self.assertIsNone(self.row('freeze_receipts','physical'))
        receipt = submit(self.db,'ice','execute',doc)
        self.assertEqual(receipt['quantities']['frozen'], '200/1')
        self.assertEqual(receipt, submit(self.db,'ice','execute',dict(doc,request_id='forward',expected_version=0)))
        self.assertEqual('ACTION_CONFLICT', submit(self.db,'ice','execute',dict(doc,request_id='different',time=3))['code'])
        self.assertEqual('REQUEST_CONFLICT', submit(self.db,'ice','execute',dict(doc,time=3))['code'])
        self.assertEqual(audit(self.db)['status'],0)

    def test_wet_rollback_reopen_and_evidence_reuse(self):
        self.s.open_air(0,standalone=True)
        p = dict(start=0,end=5,pressure=dict(id='pressure',value=6,observed=5,source='pressure'),
                 doors=[],exhaust=[],person_seconds=0,
                 condensate=[dict(id='condensate',mass=40,observed=5,source='scale')])
        doc = command('wet','settle','hall',5,1,p,'wet-actual')
        self.assertEqual(submit(self.db,'air','execute',doc,fault=storage_fault('air_before_heat'))['status'],3)
        self.reopen()
        self.assertEqual(self.row('air_zones','hall')['vapor'], '100/1')
        self.assertEqual(self.row('air_surfaces','A')['frost'], '0/1')
        for table in ('heat_batches','frost_deposits','dehumidifier_runs'):
            self.assertEqual(self.db.execute(f'SELECT count(*) FROM {table}').fetchone()[0],0)
        self.assertEqual(submit(self.db,'air','execute',doc)['quantities']['vapor'], '45/1')
        second = dict(p,start=5,end=6,pressure=dict(p['pressure'],id='new-pressure',observed=6))
        refused = command('wet2','overflow','hall',6,2,second,'wet2-actual')
        self.assertEqual(submit(self.db,'air','execute',refused)['code'], 'EVIDENCE_REUSED')
        self.assertEqual(submit(self.db,'air','execute',refused)['code'], 'EVIDENCE_REUSED')
        self.assertEqual(self.row('air_zones','hall')['vapor'], '45/1')
        self.assertEqual(audit(self.db)['status'],0)

    def test_independent_connections_contend_for_same_storage(self):
        self.s.open_cooling('bench')
        self.s.register('cooling','branch','backup',0,dict(store='pool',source='bench'))
        barrier = Barrier(2)

        def run(branch):
            p = dict(segment=branch,start=0,end=25,destination='bench',q=100,supply=-10000,
                     electricity=0,pump=0,draw=50,charge=0,**{'return':-5000})
            doc = command(branch,'interval',branch,25,1,p,branch)
            with closing(connect(self.path)) as db:
                barrier.wait(timeout=5)
                return submit(db,'cooling','execute',doc)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run, ('branch','backup')))
        self.assertEqual(sorted(r['code'] for r in results), ['OK','STORE_INSUFFICIENT'])
        self.assertEqual(self.row('cold_store','pool')['balance'], '10/1')
        loser = next(r['object'] for r in results if r['status'] == 2)
        p = dict(segment='recover',start=25,end=50,destination='bench',q=100,supply=-10000,
                 electricity=150,pump=2,draw=0,charge=0,**{'return':-5000})
        receipt = self.s.execute('cooling','interval',loser,50,'recover',p)
        self.assertEqual(receipt['quantities']['pump'], '2/1')
        self.assertEqual(self.row('cold_store','pool')['balance'], '10/1')
        self.assertEqual(audit(self.db)['status'],0)

    def test_exact_numbers_and_audit_difference(self):
        for val in [True,1.0,float('nan'),'1e1','0.0000000001',10**12+1,'NaN']:
            with self.subTest(val=val), self.assertRaises(Refusal):
                number(val)
        self.assertEqual(number('0.0400'), Fraction(1,25))
        self.assertEqual(number([2,6],config=True), Fraction(1,3))
        self.s.open_cooling('bench')
        self.s.cooling('zero',0,10,electrical=0,destination='bench',**{'return':-10000})
        state = self.row('cold_store','pool')
        self.db.execute('UPDATE cold_store SET data=? WHERE id=?',(json.dumps(dict(state,balance='61/1')),'pool'))
        result = audit(self.db)
        self.assertEqual(result['code'],'AUDIT_DIFFERENCE')
        self.assertEqual(result['differences'][0]['difference'],'1/1')
        self.assertEqual(self.row('cold_store','pool')['balance'],'61/1')

    def test_neighbor_and_thin_are_per_cell(self):
        self.s.open_ice()
        self.s.register('ice','cell','B',0,dict(rect=[1000,0,2000,1000],thickness=2200,source='survey'))
        self.s.open_work('W',0)
        p = dict(work='W',bin='chips',structure=150,frost=0)
        self.s.register('ice','shave_plan','A',1,p,code='SHAVE_LIMIT')
        self.assertEqual(self.row('ice_cells','A')['structure'],'2000/1')
        actual = self.s.execute('ice','shave','A',1,'shave',p,'SHAVE_OUT_OF_LIMITS')
        self.assertFalse(actual['quantities']['thickness_passed'])
        self.assertEqual(actual['quantities']['neighbors'][0]['difference'],'350/1')
        self.assertEqual(self.row('chip_bins','chips')['structure'],'150/1')
        self.s.observe('new',1)
        result = self.s.execute('handover','assess','N',1,'N',{},'HANDOVER_BLOCKED')
        a,b = result['quantities']['cells']
        self.assertIn('thickness', a['blockers'])
        self.assertIn('neighbors', b['blockers'])

    def test_air_sorted_cells_share_one_inventory(self):
        self.s.open_air(0,standalone=True)
        self.s.register('air','surface','B',0,dict(area=1000000,source='test',observation=dict(
            id='b-observation',until=50,temperature=-10000,source='meter')))
        result = self.s.wet('shared',0,5,6,exhaust=85)
        self.assertEqual([(r['cell'], r['frost']) for r in result['surfaces']], [('A','15/1'),('B','0/1')])
        self.assertEqual(result['quantities']['vapor'], '0/1')

    def test_charge_capacity_and_zero_duration_interruption(self):
        self.s.open_cooling('bench')
        self.s.cooling('over-capacity',0,1,electrical=300,destination='bench',charge=61,code='STORE_CAPACITY')
        self.s.cooling('simultaneous',0,1,electrical=300,destination='bench',charge=1,draw=1,
                       code='SIMULTANEOUS_TRANSFER')
        self.s.cooling('charged',0,1,electrical=300,destination='bench',charge=60)
        self.assertEqual(self.row('cold_store','pool')['balance'],'120/1')
        self.s.cooling('zero-stop',1,1,electrical=0,destination='bench',action='interrupt',
                       reason='PIPE_FROZEN',code='PIPE_FROZEN')
        self.assertEqual(self.row('cooling_intervals','zero-stop')['cooling'],'0/1')
        self.assertEqual(self.row('coolant_branches','branch')['state'],'locked')
        self.assertEqual(audit(self.db)['status'],0)

    def test_late_wet_surface_is_archive_only(self):
        self.s.open_ice()
        self.s.open_air(0)
        self.s.wet('unmeasured',0,5,3,'SURFACE_UNPROVEN')
        p = dict(observed=2,until=50,temperature=-10000,source='late thermometer')
        self.s.execute('ice','observe','A',5,'late',p,'STALE_SURFACE')
        self.s.execute('ice','observe','A',5,'archive',dict(p,mode='archive'),'ARCHIVED')
        self.s.handover('still-blocked',5,'HANDOVER_BLOCKED')
        self.s.observe('new-temperature',5)
        self.s.wet('next-segment',5,6,3)
        self.s.handover('now-ready',6,'READY')
