# 人工冰场实绩簿

单馆、单冰面、单气区的离线复算工具。设备、读数、物性和限值均为合成训练定义。使用 Python 3.11+ 标准库和 SQLite。

```sh
python3 -B -m rink --help
work=$(mktemp -d)
python3 -B -m rink --db "$work/rink.sqlite" init
python3 -B -m rink --db "$work/rink.sqlite" demo --case all
python3 -B -m rink --db "$work/rink.sqlite" ice show
python3 -B -m rink --db "$work/rink.sqlite" handover-status --target 某交付单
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
| execute | `observe` → 格 | `temperature` m°C、`until` 有效终点秒、`source`，可带 `observed`、`generation`、`mode` 为 `effective` 或 `archive`；可另带 `instrument` 与 `round` 报仪器读数 |
| execute | `cancel` → 工单 | `{}` |

冻结和移热的 `witness` 由 `id`、`cell`、`batch`、`observed`、`maximum` 和 `source` 构成，`maximum` 分别为实证固化质量 g 或移热 kJ。200 g 水在 20000 m°C 时，每克需 `31/75 kJ`。第一批 `50 kJ` 冻 `3750/31 g`，余 `2450/31 g` 用 `98/3 kJ` 冻尽。以 `1000000 mm²` 和 `1/1000 g/mm³` 复算，200 g 对应 `200 µm`。`PARTIAL_FREEZE` 和 `SHAVE_OUT_OF_LIMITS` 为实绩；`SHAVE_LIMIT` 是预核不通过。`COLD_UNPROVEN`、`COLD_INSUFFICIENT`、`WITNESS_REQUIRED`、`WITNESS_MISMATCH`、`HEAT_ORDER`、`SHAVE_EXCEEDS_STOCK` 和 `WORK_CLOSED_OR_MISMATCH` 表示拒绝。

## 测温轮次与校准

具名轮次用 `ice register` 的 `round` 动作登记，`source` 可省。两种有出处的记录都用 `calibration` 动作登记到 `thermometer_rounds` 与 `calibration_records`：`kind` 为 `standard` 时给 `instrument`，偏差为“读数减真温”的闭区间 `low`、`high`（m°C）；`kind` 为 `comparison` 时给两支表 `instruments`，记录为“第一支偏差减第二支偏差”的闭区间。记录带全库唯一的 `target` 身份与 `round`，可用 `execute` 的 `withdraw` 动作单独撤回（`{}`）。

同一轮内全部仍有效记录必须由一组仪器偏差同时解释，否则 `CALIBRATION_INCONSISTENT` 退回，已收记录不受影响。没有绝对参照的连通部分即使自洽，也只会判为尚未证实。冰格读数带 `instrument` 与 `round` 时，按表面代次、观测时刻和有效窗口的要求与直接测温一致，且只用于交付测温，不参与湿区表面分压判定。`ice show` 可查轮次、记录与各交付单当前可用性。

## 湿气

| 办理 | 动作与目标 | `payload` 必填字段 |
|---|---|---|
| register | `rule` → 规则名 | `human` g/(人·s)、`k` g/(mm²·Pa·s)、`latent` kJ/g、`saturation` 为至少两个升序 `[m°C,Pa]` 点 |
| register | `zone` → 气区 | `vapor` g、`capacity` g、`source`、`spill_account`，可带期初 `stored` g |
| register | `surface` → 独立冷面 | `area` mm²、`source`，可带 `frost` g，及含 `id` 的 `observation` |
| register | `dehumidify_plan` → 气区 | `estimate` g |
| execute | `settle`、`overflow` → 气区 | `start`、`end`、`person_seconds`、`pressure`、`doors`、`exhaust`、`condensate` |
| execute | `drain`、`collect` → 气区 | `mass` g、`destination`、`witness`、`source` |
| execute | `observe` → 独立冷面 | 同冰格观测字段 |

`pressure` 含 `id`、`value` Pa、`observed` s 和 `source`。门、排气、凝水均为列表，每个事件含 `id`、`mass` g、`observed` s、`source`，无事件用空数组。联办时湿区处理同库的冰格。`SURFACE_UNPROVEN` 保留未知温度下的未核定状态，同时结清可核水汽。`OVERFLOW_RECEIPT_REQUIRED` 可改用显式 `overflow` 收实账，返回 `OVERFLOW_RECORDED`。`EVIDENCE_REUSED` 阻止同一来源 ID 重记，`VAPOR_INSUFFICIENT` 阻止透支，`TANK_CAPACITY` 阻止超容量计划。墙面与人员的质量例使用 `100+20+30−10−40=100 g`，温差对应分压差 `3 Pa`、5 秒时凝华 `15 g`，气态余 `85 g`，以 `1/5 kJ/g` 产生 `3 kJ` 待移热。

## 交付与审计

交付用 `action: "assess"`、具名快照 `target` 和空 `payload`。逐格检查液水、结构冰厚、正长度共享边邻格厚差、霜、待移热、当前代次表温和最近湿区表面依据。表温按精确偏差区间求上下界：整段闭区间都在 `temp_min`–`temp_max` 内才通过，完全在限外为超限，横跨边界或缺绝对参照为尚未证实。未核定、待移热或任何越界都会产生 `HANDOVER_BLOCKED` 快照。修整、浇水、固化、凝华和移热都产生新代次。`archive` 观测可留出处供回看。历史快照保留原判定及证据。

签发规则为“冻结可独立成立的替代依据”：签发时核定最先收到的足够记录集 `basis`，并尽量再核一套不依赖前者标准表的 `alternative`。`handover-status --target`（或 `ice show` 的 `availability`）回答交付单为何可用：`BASIS_ACTIVE` 表示原依据仍有效；`ALTERNATIVE_BASIS_ACTIVE` 表示原依据被撤回但冻结的独立替代依据仍足以证明；`SURFACE_CHANGED` 表示格面代次变了，需按当前代次补测重签；`BASIS_INSUFFICIENT` 表示两套依据都已失效或不足以证明，需按当前记录重新核定。签发后才收到的校准单只能支持新单。

通用拒绝码包括 `REQUEST_CONFLICT`、`ACTION_CONFLICT`、`VERSION_CONFLICT`、`TIME_ORDER`、`UNKNOWN_OBJECT`、`ALREADY_REGISTERED`、`INVALID_INPUT`、`INVALID_NUMBER`。审计按请求提交序在隔离内存库重新办理，逐行核对原回执、投影、证据、分录与核定，差异附原值、复算值及可计算的精确差额。基线包含双连接蓄冷竞争、冻结扣冷后回滚、湿区扣账后回滚、关闭重开以及原请求恢复。全部夹具由 `rink/fixtures.py` 本地生成。
