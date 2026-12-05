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
| execute | `split` → 原格 | `source`、`children` 为恰两项 `{id, rect:[x1,y1,x2,y2], mass g, witness, 可带 observed/source}`；`actual_id` 即拆格单 ID |
| execute | `cancel` → 工单 | `{}` |

冻结和移热的 `witness` 由 `id`、`cell`、`batch`、`observed`、`maximum` 和 `source` 构成，`maximum` 分别为实证固化质量 g 或移热 kJ。200 g 水在 20000 m°C 时，每克需 `31/75 kJ`。第一批 `50 kJ` 冻 `3750/31 g`，余 `2450/31 g` 用 `98/3 kJ` 冻尽。以 `1000000 mm²` 和 `1/1000 g/mm³` 复算，200 g 对应 `200 µm`。`PARTIAL_FREEZE` 和 `SHAVE_OUT_OF_LIMITS` 为实绩；`SHAVE_LIMIT` 是预核不通过。`COLD_UNPROVEN`、`COLD_INSUFFICIENT`、`WITNESS_REQUIRED`、`WITNESS_MISMATCH`、`HEAT_ORDER`、`SHAVE_EXCEEDS_STOCK` 和 `WORK_CLOSED_OR_MISMATCH` 表示拒绝。

## 实测拆格

`ice execute split` 以原格为目标、拆格单 `actual_id` 为单据 ID，`children` 写明两个新格的编号、矩形和各自实称结构冰质量（`witness` 为两份独立秤证 ID）。办理在一个事务内完成，任一条件不满足则整单退回、原格版本与余额不变，原格仍可报工：

- 两块矩形必须都在原格内、各自正面积、内部不重叠，且面积之和等于原格面积；严丝合缝的精确覆盖用分数判定。面积和相等却同时有缝隙与重叠时退 `SPLIT_RECT_OVERLAP`，其余几何问题为 `SPLIT_RECT_OUTSIDE`、`SPLIT_RECT_GAP`。
- 两份实称质量之和必须等于原格在账结构冰（`SPLIT_MASS_MISMATCH`）；厚度一律沿用原格密度、以新格自身面积与实称质量按 `1000*m/(area*density)` 计算，回执给出两格厚度及互为邻边的高差复算。
- 只办没有余水（`SPLIT_LIQUID_REMAINING`）、在账霜为零（`SPLIT_FROST_REMAINING`）且没有未清凝华热批（`SPLIT_HEAT_OPEN`）的格；拆格区间不得与未结束的湿气结算重叠（`TIME_ORDER`）。
- 拆格把原格结构冰按两份见证质量经台账 `structure:原格 → structure:新格` 平移，不产生新的期初冰量。原格置 `state:"split"` 退役：新工单、浇水、冻结、结热、表温观测和湿气结算都只认两个（及以后的）有效格；旧格的表温观测按格 ID 隔离，绝不会成为子格的表温依据。旧格的工单、实绩、交付与回执仍可经 `show`、`Book.find` 和审计回查。

冷量继承采用**拆格时刻固定的面积比例签法**，签法写死在 `rink/ice.py`，请求参数不能改变：拆格时枚举仍挂在原格名下、余额为正的每一笔具名交付（含此前拆格继承到该格的批次），把其余额按两个新格的矩形面积比例拆成两笔新的具名继承交付（ID 形如 `<拆格单>.<原交付>.<新格>`），各自 `target` 为新格并带 `parent_delivery`、`root_delivery`、`split` 谱系；原交付行余额清零并保留 `quantity` 与已核销 `allocated`，台账同时登记 `cold:原交付 → cold:继承交付` 的 kJ 平移。已花掉的冷量留在原冻结/结热回执里，绝不进入拆分。此后冻结和结热仍凭 `deliveries` 中的批次对**同格**扣冷：送给 A 的新批次不能给 B 扣冷（`COLD_UNPROVEN`）；某子格名下实际交付的冷量在该格再次拆分时，只按同一签法供它自己的后继格。每一笔核销都经冻结/结热回执的 `allocations` → 继承批次 → 原交付形成唯一可追链。拆格回执的 `quantities.signing` 写明每笔原交付分给两格的确切能量，两份后续报工的裁决（如各 20 kJ 只够各冻 60 g）直接体现在各自冻结回执的 `code`、`frozen`、`energy` 与 `allocations` 中。重发同一请求键或同一 `actual_id` 只回原回执，不会补回余额或重新启用旧格。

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

交付用 `action: "assess"`、具名快照 `target` 和空 `payload`。逐格检查液水、结构冰厚、正长度共享边邻格厚差、霜、待移热、当前代次表温和最近湿区表面依据。未核定、待移热或任何越界都会产生 `HANDOVER_BLOCKED` 快照。修整、浇水、固化、凝华和移热都产生新代次。`archive` 观测可留出处供回看。历史快照保留原判定及证据。

通用拒绝码包括 `REQUEST_CONFLICT`、`ACTION_CONFLICT`、`VERSION_CONFLICT`、`TIME_ORDER`、`UNKNOWN_OBJECT`、`ALREADY_REGISTERED`、`INVALID_INPUT`、`INVALID_NUMBER`。审计按请求提交序在隔离内存库重新办理，逐行核对原回执、投影、证据、分录与核定，差异附原值、复算值及可计算的精确差额。基线包含双连接蓄冷竞争、冻结扣冷后回滚、湿区扣账后回滚、关闭重开以及原请求恢复。全部夹具由 `rink/fixtures.py` 本地生成。
