# 人工冰场实绩簿

单馆、单冰面、单气区的离线复算工具。设备、读数、物性和限值均为合成训练定义。使用 Python 3.11+ 标准库和 SQLite。

```sh
python3 -B -m rink --help
work=$(mktemp -d)
python3 -B -m rink --db "$work/rink.sqlite" init
python3 -B -m rink --db "$work/rink.sqlite" demo --case all
python3 -B -m rink --db "$work/rink.sqlite" ice show
python3 -B -m rink --db "$work/rink.sqlite" audit
python3 -B -m unittest
```

`demo --case all` 可在指定的同一库重跑，按请求取回原回执。独立案例 `cooling`、`ice`、`air` 和单条联动 `cold`、`door`、`interrupt` 各用新库运行。`demo` 省略 `--db` 时自动使用临时库。其他命令用全局 `--db`。`show` 列出当前状态、账目、业务请求与可追溯凭证。`ice show` 另按最新账内时点重判交付。

## 回执格式

`cooling|ice|air register|execute --input 文件.json` 和 `handover --input 文件.json` 读取一个对象。示例为新库发布载冷规则。

```json
{
  "request_id": "plant-rule-v1",
  "action": "rule",
  "target": "v1",
  "time": 0,
  "expected_version": 0,
  "payload": {"cp": [1, 250], "cop": [1, 3]}
}
```

- `request_id` 全库唯一。`target` 是操作所检查的实体。`expected_version` 新建用 `0`，后续从查询或原回执读取。`time` 用固定原点的整数秒，另以 `seq` 标记提交顺序。
- 实作 `execute` 另提供全库唯一 `actual_id`，交付核定除外。请求键重发忽略 JSON 属性顺序。成功实作换请求键时忽略期望版本，仍返回原回执。领域拒绝写入请求账，修正后换新请求键。
- 外部数值用 JSON 整数或普通十进制字符串，有效绝对值不超过 `10^12`，小数至多九位。正配置系数也可用 `[正整数分子, 正整数分母]`。响应及分录中的精确量使用约分后的 `分子/分母` 字符串。时间与版本为整数。
- `status` 同进程退出码。`0` 表示成功或异常已登记，`2` 表示领域拒绝或输入不合法，`3` 表示存储故障可按原命令重试。`receipt_id`、`object`、`version`、`quantities` 和 `evidence` 用于查账。同库查询和审计使用一致快照。

## 载冷

| 办理 | 动作与目标 | `payload` 必填字段 |
|---|---|---|
| register | `rule` → 规则名 | `cp` kJ/(g·°C)，`cop` 合成比值 |
| register | `store` → 蓄冷池 | `balance`、`capacity` kJ，`source` |
| register | `branch` → 支路 | `store`、`source` |
| register | `load` → 独立负荷 | `source`、`purpose` |
| register | `plan` → 支路 | `plan`、`start`、`end`、`destination` |
| execute | `interval` 或 `interrupt` → 支路 | `segment`、`start`、`end`、`q` g/s、`supply`、`return` m°C、`electricity`、`pump`、`draw`、`charge` kJ、`destination` 冰格或独立负荷。可带 `plan`，中断必带 `reason` 为 `PUMP_STOP` 或 `PIPE_FROZEN` |
| execute | `repair` → 支路 | `incident` 中断实作 ID、`observed` 维修观测秒、`witness`、`source` |

区间 `[start,end)` 的结算时间是 `end`。起点中断允许等长时间和零移热、充提和电耗。修复后的后缀使用新片段和实作 ID。冷量实作 ID 同时是不重复的交付批次 ID。以 `q=100`、`cp=1/250`、供回温差 `5000` 验算，60 秒得 `120 kJ`，25 秒得 `50 kJ`。`STORE_INSUFFICIENT` 指起点或现存余额不足，`STORE_CAPACITY` 指容量越界，`SUPPLY_INSUFFICIENT` 指机组加提款不足，另有 `SIMULTANEOUS_TRANSFER`、`INTERVAL_OVERLAP`、`BRANCH_LOCKED`、`SEGMENT_CLOSED` 和 `STALE_REPAIR`。

## 冰格

| 办理 | 动作与目标 | `payload` 必填字段 |
|---|---|---|
| register | `rule` → 规则名 | `density` g/mm³、`cpwater` kJ/(g·°C)、`latent` kJ/g，厚度限 `thin`、`thick`、邻差 `neighbor` µm，`frost_limit` g，`temp_min`、`temp_max` m°C，`max_age` 秒 |
| register | `cell` → 格 | `rect` 为 `[x1,y1,x2,y2]` mm，`thickness` µm、`source`，可带 `frost` g |
| register | `tank`、`bin` → 水箱或屑仓 | `source`，水箱另有 `mass` g |
| register | `opening_cold` → 格 | `source`、`purpose`、`energy` kJ、`delivery`，须在格启账同秒且施工、交付前 |
| register | `work` → 工单 | `cell`、`source` |
| register | `shave_plan` → 格 | `work`、`structure`、`frost` g |
| execute | `shave` → 格 | `work`、`bin`、`structure`、`frost` g |
| execute | `water` → 格 | `work`、`tank`、`mass` g、`temperature` m°C。浇水实作 ID 为液水批 ID |
| execute | `freeze` → 格 | `work`、`batch`、`mass` g 或 `"remaining"` 选原批精确余水、按扣账顺序排列的 `deliveries`、`witness` |
| execute | `heat` → 格 | `deliveries`、`witness`，从最早未结热批扣起 |
| execute | `observe` → 格 | `temperature` m°C、`until` 有效终点秒、`source`，可带 `observed`、`generation`、`mode` 为 `effective` 或 `archive` |
| execute | `cancel` → 工单 | `{}` |

冻结和移热的 `witness` 由 `id`、`cell`、`batch`、`observed`、`maximum` 和 `source` 构成，`maximum` 分别为实证固化质量 g 或移热 kJ。200 g 水在 20000 m°C 时，每克需 `31/75 kJ`。第一批 `50 kJ` 冻 `3750/31 g`，余 `2450/31 g` 用 `98/3 kJ` 冻尽。以 `1000000 mm²` 和 `1/1000 g/mm³` 复算，200 g 对应 `200 µm`。`PARTIAL_FREEZE` 和 `SHAVE_OUT_OF_LIMITS` 为实绩；`SHAVE_LIMIT` 是预核不通过。`COLD_UNPROVEN`、`COLD_INSUFFICIENT`、`WITNESS_REQUIRED`、`WITNESS_MISMATCH`、`HEAT_ORDER`、`SHAVE_EXCEEDS_STOCK` 和 `WORK_CLOSED_OR_MISMATCH` 表示拒绝。

## 湿气

| 办理 | 动作与目标 | `payload` 必填字段 |
|---|---|---|
| register | `rule` → 规则名 | `human` g/(人·s)、`k` g/(mm²·Pa·s)、`latent` kJ/g、`saturation` 为至少两个升序 `[m°C,Pa]` 点 |
| register | `zone` → 气区 | `vapor` g、`capacity` g、`source`、`spill_account`，可带期初 `stored` g |
| register | `surface` → 独立冷面 | `area` mm²、`source`，可带 `frost` g，及含 `id` 的 `observation` |
| register | `dehumidify_plan` → 气区 | `estimate` g |
| execute | `settle`、`overflow` → 气区 | `start`、`end`、`person_seconds`、`pressure`、`doors`、`exhaust`、`condensate` |
| execute | `frost_settle` → 气区 | 同 `settle`，另带 `frost_measure`（`id`、`mass` g、`observed` s、`source`）和每格 `bounds`（`cell`、`low`、`high` g 闭区间） |
| execute | `frost_weigh` → 气区 | `settlement` 原结算实作 ID、`frost_weighing`（`id`、`cell`、`mass` g、`observed` s、`source`） |
| execute | `drain`、`collect` → 气区 | `mass` g、`destination`、`witness`、`source` |
| execute | `observe` → 独立冷面 | 同冰格观测字段 |

`pressure` 含 `id`、`value` Pa、`observed` s 和 `source`。门、排气、凝水均为列表，每个事件含 `id`、`mass` g、`observed` s、`source`，无事件用空数组。联办时湿区处理同库的冰格。`SURFACE_UNPROVEN` 保留未知温度下的未核定状态，同时结清可核水汽。`OVERFLOW_RECEIPT_REQUIRED` 可改用显式 `overflow` 收实账，返回 `OVERFLOW_RECORDED`。`EVIDENCE_REUSED` 阻止同一来源 ID 重记，`VAPOR_INSUFFICIENT` 阻止透支，`TANK_CAPACITY` 阻止超容量计划。墙面与人员的质量例使用 `100+20+30−10−40=100 g`，温差对应分压差 `3 Pa`、5 秒时凝华 `15 g`，气态余 `85 g`，以 `1/5 kJ/g` 产生 `3 kJ` 待移热。

### 实称霜结算与补称归格

`frost_settle` 是带具名全场秤单的湿气结算：只办单气区、表面全为结构冰格的工况，沿用区间、读数、有效表温和凝水的同一核定。`frost_measure.mass` 是全场新增霜实称量，`bounds` 为每格新增霜的闭区间，须覆盖全部冰格。按表温、分压和面积算出的沉积潜力仍是各格上限；整场实称量不得超过扣完排汽和凝水后的在账水汽（`FROST_EXCEEDS_VAPOR`），且各格量必须同时落在各自范围并加总到实称量，否则 `FROST_NO_SOLUTION` 整笔退回，凝水、霜和热账都不变化。气区出现独立冷面时以 `FROST_STRUCTURE_ONLY` 拒绝。

落账时整场实称量立刻从气区水汽划到待归格账 `pending:frost:<结算>`，气区只余未结霜的水汽；凡被整组证据唯一确定（可行闭区间退化为一点）的冰格，当场按全量记霜和凝华热、推进表面代次，可经 `ice` 的 `shave` 照常报工；未确定部分继续留在待归格账，并在气区记 `frost_open` 与 `frost_pending`。归格未完成时，待归格冰格拒绝新的有效表温、浇水、冻结和移热（`FROST_ATTRIBUTION_OPEN`），气区也不能开下一段湿气区间。

`frost_weigh` 用新的具名实作引用原结算补称：新秤单与已采纳读数共同重算可行区间，导致整组无解的秤单以 `FROST_NO_SOLUTION` 拒绝，已采纳秤单和已入屑实绩保留；只剩一格未定时按余量自动确定并闭轮。默认允许清掉每种相容分配都保证存在的霜：`shave` 可在格内实存之外再削该保证量，屑仓立即收货，金额从待归格账划出并在结算里登记已取走量，后续归格只把净额补到格上、凝华热仍按沉积全量只记一次；超过保证量则仍是 `SHAVE_EXCEEDS_STOCK`。暂缓清霜则不发削磨，归格时整量入格。`frost_weighings`、`shave_receipts` 的 `pending_frost`/`frost_held` 与待归格分录让台账能区分同一报工是暂缓还是已交屑仓。没有实称附件的旧结算仍走原 `settle`/`overflow` 路径。

## 交付与审计

交付用 `action: "assess"`、具名快照 `target` 和空 `payload`。逐格检查液水、结构冰厚、正长度共享边邻格厚差、霜、待移热、当前代次表温和最近湿区表面依据。未核定、待移热或任何越界都会产生 `HANDOVER_BLOCKED` 快照。修整、浇水、固化、凝华和移热都产生新代次。`archive` 观测可留出处供回看。历史快照保留原判定及证据。

通用拒绝码包括 `REQUEST_CONFLICT`、`ACTION_CONFLICT`、`VERSION_CONFLICT`、`TIME_ORDER`、`UNKNOWN_OBJECT`、`ALREADY_REGISTERED`、`INVALID_INPUT`、`INVALID_NUMBER`。实称霜另用 `FROST_EXCEEDS_VAPOR`、`FROST_NO_SOLUTION`、`FROST_STRUCTURE_ONLY`、`FROST_BOUND_INCOMPLETE`、`FROST_OUT_OF_BOUNDS`、`FROST_CELL_NOT_OPEN`、`FROST_SETTLEMENT_CLOSED` 和 `FROST_ATTRIBUTION_OPEN`。审计按请求提交序在隔离内存库重新办理，逐行核对原回执、投影、证据、分录与核定，差异附原值、复算值及可计算的精确差额。基线包含双连接蓄冷竞争、冻结扣冷后回滚、湿区扣账后回滚、关闭重开以及原请求恢复。全部夹具由 `rink/fixtures.py` 本地生成。
