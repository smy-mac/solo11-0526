"""Synthetic, offline receipts submitted through the same API as the CLI."""
import json
import sqlite3
from . import air, cooling, handover, ice
from .audit import audit
from .store import submit


ICE_RULE = dict(density=[1,1000], cpwater=[1,250], latent=[1,3], thin=1900, thick=2600,
                neighbor=150, frost_limit=20, temp_min=-12000, temp_max=-5000, max_age=1000)
AIR_RULE = dict(human=[1,10], k=[1,1000000], latent=[1,5], saturation=[[-20000,1],[0,5]])


class Scenario:
    def __init__(self, db):
        self.db = db
        self.results = []

    def call(self, domain, verb, action, target, time, key, payload, code='OK', *, actual=None, fault=None):
        module = {'cooling': cooling, 'ice': ice, 'air': air, 'handover': handover}[domain]
        table, physical = module.route(verb, action)
        old = self.db.execute('SELECT command FROM requests WHERE id=?', (key,)).fetchone()
        identity = f'{domain}:{target}' if table == 'rules' else target
        row = self.db.execute(f'SELECT data FROM {table} WHERE id=?', (identity,)).fetchone()
        expected = json.loads(old[0])['expected_version'] if old else (json.loads(row[0])['version'] if row else 0)
        document = dict(request_id=key, action=action, target=target, time=time, expected_version=expected,
                        payload=payload, actual_id=(actual or key) if physical else None)
        if fault and not old:
            failed = submit(self.db, domain, verb, document, fault=fault)
            if failed['code'] != 'STORAGE_RETRY':
                raise AssertionError(failed)
            self.results.append(failed)
        result = submit(self.db, domain, verb, document)
        if result['code'] != code:
            raise AssertionError((key, code, result))
        self.results.append(result)
        return result

    def register(self, domain, action, target, time, payload, *, key=None, code='OK'):
        return self.call(domain, 'register', action, target, time, key or f'{domain}.{action}.{target}', payload, code)

    def execute(self, domain, action, target, time, key, payload, code='OK', **options):
        return self.call(domain, 'execute', action, target, time, key, payload, code, **options)

    def open_cooling(self, destination=None):
        self.register('cooling','rule','base',0,dict(cp=[1,250], cop=[1,3]))
        self.register('cooling','store','pool',0,dict(balance=60,capacity=120,source='合成机房期初表'))
        self.register('cooling','branch','branch',0,dict(store='pool',source='合成回路铭牌'))
        if destination:
            self.register('cooling','load',destination,0,dict(source='独立负荷期初表',purpose='验证 Time/Q'))

    def open_ice(self):
        self.register('ice','rule','base',0,ICE_RULE)
        self.register('ice','cell','A',0,dict(rect=[0,0,1000,1000],thickness=2000,source='合成测厚表'))
        self.register('ice','tank','water',0,dict(mass=1000,source='合成水箱期初表'))
        self.register('ice','bin','chips',0,dict(source='合成屑仓期初表'))

    def open_work(self, key, time):
        self.register('ice','work',key,time,dict(cell='A',source='合成施工单'))

    def open_air(self, time, standalone=False):
        self.register('air','rule','base',time,AIR_RULE)
        self.register('air','zone','hall',time,dict(vapor=100,capacity=40,source='合成湿区期初表',spill_account='tray'))
        if standalone:
            self.register('air','surface','A',time,dict(area=1000000,source='合成独立冷面试验',
                          observation=dict(id='opening-thermometer',until=1000,temperature=-10000,source='合成温度计')))

    def cooling(self, key, start, end, *, electrical=150, destination='A', action='interval', code='OK', **values):
        p = dict(start=start,end=end,segment=key,destination=destination,q=100,supply=-10000,
                 **{'return':-5000},electricity=electrical,pump=0,draw=0,charge=0)
        p.update(values)
        return self.execute('cooling',action,'branch',end,key,p,code)

    def remainder_cold(self, prefix, start):
        self.register('cooling','rule',prefix+'-rule',start,dict(cp=[1,300],cop=[1,3]))
        self.cooling(prefix+'-cold',start,start+20,electrical=98,q=98)
        self.register('cooling','rule',prefix+'-reset',start+20,dict(cp=[1,250],cop=[1,3]))
        return prefix+'-cold'

    def water(self, key, time, work):
        self.execute('ice','water','A',time,key,dict(work=work,tank='water',mass=200,temperature=20000))

    def freeze(self, key, time, work, batch, cold, code='OK', *, actual=None, witness=None, fault=None):
        return self.execute('ice','freeze','A',time,key,dict(work=work,batch=batch,mass='remaining',
            deliveries=[cold],witness=dict(id=witness or f'{key}-scale',cell='A',batch=batch,observed=time,
                                          maximum=200,source='合成固化复测')),code,actual=actual,fault=fault)

    def observe(self, key, time):
        return self.execute('ice','observe','A',time,key,dict(until=1000,temperature=-10000,source='合成格温计'))

    def wet(self, key, start, end, pressure, code='OK', *, door=0, exhaust=0, condensate=0, people=0,
            action='settle', fault=None):
        def reading(kind, mass):
            return [dict(id=f'{key}-{kind}',mass=mass,observed=end,source=f'合成{kind}计')] if mass else []
        return self.execute('air',action,'hall',end,key,dict(start=start,end=end,
            pressure=dict(id=f'{key}-pressure',value=pressure,observed=end,source='合成分压计'),
            doors=reading('door',door),exhaust=reading('exhaust',exhaust),condensate=reading('condensate',condensate),
            person_seconds=people),code,fault=fault)

    def heat(self, key, time, cold, code='OK'):
        prior = self.db.execute('SELECT command FROM requests WHERE id=?', (key,)).fetchone()
        if prior:
            batch = json.loads(prior[0])['payload']['witness']['batch']
        else:
            rows = [json.loads(row[0]) for row in self.db.execute('SELECT data FROM heat_batches')]
            batch = max(rows, key=lambda r: r['seq'])['id']
        self.execute('ice','heat','A',time,key,dict(deliveries=[cold],witness=dict(id=f'{key}-meter',cell='A',
            batch=batch,observed=time,maximum=3,source='合成格上移热表')),code)

    def handover(self, key, time, code):
        self.execute('handover','assess',key,time,key,{},code)


def storage_fault(point):
    def fail(reached):
        if reached == point:
            raise sqlite3.OperationalError('synthetic transaction failure')
    return fail


def cold_path(s):
    s.open_work('C-work',1)
    s.observe('C-before-water',1)
    s.water('C-water',2,'C-work')
    s.freeze('C-reject',2,'C-work','C-water','C-first','COLD_UNPROVEN')
    s.cooling('C-first',2,27)
    s.freeze('C-partial',27,'C-work','C-water','C-first','PARTIAL_FREEZE')
    cold = s.remainder_cold('C-remainder',27)
    s.freeze('C-finish',47,'C-work','C-water',cold)
    s.wet('C-stale',47,48,3,'SURFACE_UNPROVEN')
    s.observe('C-sensor',48)
    s.wet('C-threshold',48,50,3)
    s.wet('C-frost',50,55,6,fault=storage_fault('air_before_heat'))
    s.handover('C-blocked',55,'HANDOVER_BLOCKED')
    s.cooling('C-heat-cold',55,56,electrical=9,**{'return':-2500})
    s.heat('C-heat',56,'C-heat-cold')
    s.observe('C-release-temp',56)
    s.handover('C-ready',56,'READY')


def door_path(s, start):
    t = start
    s.open_work('D-work',t)
    s.observe('D-observe',t)
    s.wet('D-door',t,t+5,6,door=30,exhaust=10,condensate=40,people=200)
    s.register('air','dehumidify_plan','hall',t+5,dict(estimate=10),key='D-plan',code='TANK_CAPACITY')
    s.observe('D-after-deposit',t+5)
    s.wet('D-await-overflow',t+5,t+6,3,'OVERFLOW_RECEIPT_REQUIRED',condensate=10)
    s.wet('D-overflow',t+5,t+6,3,'OVERFLOW_RECORDED',action='overflow',condensate=10)
    s.execute('ice','shave','A',t+6,'D-shave',dict(work='D-work',bin='chips',structure=200,frost=15),
              'SHAVE_OUT_OF_LIMITS' if t == 1 else 'OK')
    s.water('D-water',t+6,'D-work')
    s.cooling('D-first',t+6,t+31)
    s.freeze('D-partial',t+31,'D-work','D-water','D-first','PARTIAL_FREEZE')
    s.heat('D-double-cold',t+31,'D-first','COLD_INSUFFICIENT')
    s.execute('air','drain','hall',t+31,'D-drain',dict(witness='D-drain-meter',source='合成排液表',destination='drain',mass=40))
    s.execute('air','collect','hall',t+31,'D-collect',dict(witness='D-collect-meter',source='合成托盘表',destination='bucket',mass=10))
    cold = s.remainder_cold('D-remainder',t+31)
    s.freeze('D-finish',t+51,'D-work','D-water',cold)
    s.cooling('D-heat-cold',t+51,t+52,electrical=9,**{'return':-2500})
    s.heat('D-heat',t+52,'D-heat-cold')
    s.observe('D-release-temp',t+52)
    s.handover('D-ready',t+52,'READY')


def interrupt_path(s, t):
    s.open_work('I-work',t)
    s.water('I-water',t,'I-work')
    s.cooling('I-interrupt',t,t+25,action='interrupt',code='PUMP_STOP',reason='PUMP_STOP')
    s.freeze('I-partial',t+25,'I-work','I-water','I-interrupt','PARTIAL_FREEZE')
    s.cooling('I-locked',t+25,t+26,code='BRANCH_LOCKED',segment='I-interrupt')
    s.handover('I-blocked',t+25,'HANDOVER_BLOCKED')
    s.wet('I-wet',t+25,t+26,3,'SURFACE_UNPROVEN',condensate=5)
    s.execute('cooling','repair','branch',t+26,'I-old-repair',dict(observed=t,incident='I-interrupt',
              source='合成维修单',witness='I-repair-meter'),'STALE_REPAIR')
    s.execute('cooling','repair','branch',t+26,'I-repair',dict(observed=t+26,incident='I-interrupt',
              source='合成维修单',witness='I-repair-meter'))
    cold = s.remainder_cold('I-remainder',t+26)
    s.execute('ice','cancel','I-work',t+46,'I-cancel',{})
    s.open_work('I-resume',t+46)
    s.freeze('I-finish',t+46,'I-resume','I-water',cold,fault=storage_fault('freeze_after_cold'))
    s.freeze('I-forward',t+46,'I-resume','I-water',cold,actual='I-finish',witness='I-finish-scale')
    s.observe('I-observe',t+46)
    s.wet('I-valid-wet',t+46,t+47,3)
    s.handover('I-ready',t+47,'READY')


def demo(db, case):
    s = Scenario(db)
    if case == 'cooling':
        s.open_cooling('bench')
        s.cooling('bench-reject',0,60,electrical=0,destination='bench',code='SUPPLY_INSUFFICIENT')
        s.cooling('bench-good',0,60,electrical=360,destination='bench')
    elif case == 'ice':
        s.open_ice()
        s.register('ice','opening_cold','A',0,dict(source='独立合成期初冷量表',purpose='冻结验算',energy=50,delivery='opening-50'))
        s.open_work('standalone',0)
        s.water('standalone-water',1,'standalone')
        s.freeze('standalone-reject',1,'standalone','standalone-water','wrong','COLD_UNPROVEN')
        s.freeze('standalone-partial',1,'standalone','standalone-water','opening-50','PARTIAL_FREEZE')
    elif case == 'air':
        s.open_air(0,standalone=True)
        s.wet('standalone-reject',0,5,6,'VAPOR_INSUFFICIENT',exhaust=101)
        s.wet('standalone-wet',0,5,6,door=30,exhaust=10,condensate=40,people=200)
    else:
        s.open_cooling()
        s.open_ice()
        s.open_air(0)
        if case in ('all','cold'):
            cold_path(s)
        if case in ('all','door'):
            door_path(s,60 if case == 'all' else 1)
        if case in ('all','interrupt'):
            interrupt_path(s,120 if case == 'all' else 1)
    result = audit(db)
    return dict(code=result['code'], status=result['status'], case=case, receipts=s.results, audit=result)
