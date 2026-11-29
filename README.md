# 纸品工坊仓库服务

用 Python + FastAPI + SQLite 实现的纸卷仓库服务。所有长度与位置均为**整数毫米**。
缺陷区间一律使用**半开区间** `[start_mm, end_mm)`。

## 快速开始

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn run:app --port 8000        # 数据默认写入 ./warehouse.db
# 或指定数据库：WAREHOUSE_DB=/tmp/demo.db .venv/bin/uvicorn run:app
```

交互式文档：<http://localhost:8000/docs>

运行测试：

```bash
.venv/bin/python -m pytest -q
```

## 领域模型

- **原卷（origin roll）**：入库时创建，`roll_id` 同时是原卷号。原卷号和原料归属
  永不改变、永不回收；即使原卷已被切完，它仍可作为缺陷登记与查询的依据。
- **在库卷（stock roll）**：当前可操作的一卷，由若干**片段（piece）**按顺序组成。
  每个片段记录「本卷内位置区间」和「原卷号 + 原卷内区间」。切分/拼接只重排片段，
  从不改写真假归属；缺陷随材料走，不会因切拼而改变原卷归属。
- **缺陷（defect）**：原卷上的半开区间。登记后生效，可被**登记它的质检员本人**
  撤销；重叠的缺陷是独立行，撤销一条不影响其他条。
- **领料（pick）**：从**单个在库卷**裁出一段**连续且无缺陷**的区间，可横跨该卷
  内部的粘接处。领出部分退出库存；余料（前缀/后缀）各自成为新编号在库卷，保留
  原有顺序与原卷出处。领料记录与交接的片段是不可改写的审计事实。领料可附
  `customer_id`，把这次交接绑定到客户；不附则是普通内部领料，永不进入客户召回。
- **客户召回（recall）**：由一条**仍有效的缺陷**建立，每条缺陷至多一次。建立时
  扫描已绑定客户的交接，列出**仍在客户手中**且命中该缺陷的区段，以**交接起点为
  零的半开毫米区间**表示，并记录首次通知范围。召回区段可被分段处理，状态为
  `pending`（待处理）、`returned`（已退回）、`destroyed`（客户确认销毁）或
  `stopped`（缺陷撤销后停止追索）。
- **处置（disposition）**：客户对某次交接的某个区间实际退回（`returned`）或确认
  销毁（`destroyed`）。实际退回产生隔离品；确认销毁的材料退出流转。一次处置同时
  结清**其他有效召回**中同一次交接的重叠待处理部分。
- **隔离品与放行（quarantine / release）**：退回材料进入隔离，保留原卷出处。仓库
  可按隔离品内坐标复检放行一段：该段须仍在隔离中，且放行时不命中任何有效缺陷。
  放行产生保留出处的新的在库卷，其余部分继续隔离。
- **生产工单（work order）**：调用方给定工单编号，一张工单含 1 至 12 项用料，
  按输入顺序编号，每项长度为正整数毫米。**备料**时一次性为整单每项在**单个在库卷**
  上留出一整段合格纸（可跨卷内粘接处），各项互不重叠，也不占用别的工单的预留。
  预留期间普通领料、切卷、拼接照常进行；预留以**原卷片段**记录，所以卷号或段坐标
  变化后仍能定位同一段实物。工单可被查询、取消；命中有效缺陷时显示为 `blocked`
  并保留原预留；开工时**一次领齐**整单，任一项被阻塞则一项都不领出。

## 核心规则如何落实

| 需求 | 实现 |
| --- | --- |
| 切分消耗原编号且不能再次消费 | `POST /rolls/{id}/cuts` 把源卷置为 `consumed` 并删除其在库片段；对已消耗卷再次切/拼/领返回 409。 |
| 拼接消耗输入卷 | `POST /joins` 校验全部输入在库后，把它们置为 `consumed`，新卷片段按给定卷序拼接。 |
| 保留顺序与原料出处 | 片段表 `pieces(roll_id, seq, position_mm, origin_roll_id, origin_start_mm, length_mm)`；切拼后顺序与出处逐段保留。 |
| 原卷早已消耗也能查询命中 | `GET /defects?origin_roll_id=&start_mm=&end_mm=` 以 `pieces.origin_roll_id` 索引出发，仅定位**当前库存中含该原卷材料**的卷，再与其活跃缺陷求交；不扫描其他原卷、不按毫米展开。命中同时给出在库卷号与该卷内的位置区间。 |
| 撤销自己的一项缺陷 | `POST /defects/{id}/revoke` 校验 `inspector` 必须与登记人一致，且只能撤销一次；重叠的其他缺陷仍然生效。 |
| 领料单卷连续无缺陷、可跨粘接处 | 领料时对每卷把活跃缺陷投影到本卷坐标并合并成阻塞区间，用区间运算找最小可行起点。 |
| 可选时按卷号、再按卷内起点取最小 | 先在卷号最小的在库卷上找最小可行起点，找不到再试下一卷。 |
| 无法领足时不得拼接多个不相邻区段 | 只会选择**一个**连续区间；即使全库空闲总量足够，若没有单段连续可用材料则返回 409。 |
| 质检与领料竞争 | 所有写操作都在 `BEGIN IMMEDIATE` 事务中执行，SQLite 将其串行化：要么缺陷先提交（领料必须避开它），要么领料先提交（交接记录已定格，事后缺陷不能更改它）。 |
| 缺陷生效时不能领出该区段 | 领料在同一写事务内读取已提交缺陷并做重叠判断，检查与扣减之间不会有窗口。 |
| 交接事实不可事后更改 | `picks` / `pick_fragments` / `pick_remainders` 由触发器禁止 UPDATE 与 DELETE；`defects` 的原卷归属、区间、登记人不可改，只能撤销。 |
| 领料可绑定客户，历史/普通领料不受影响 | `picks.customer_id` 可空；旧库启动时自动补列，历史行保持 `NULL`，召回只扫描非空客户。 |
| 每条有效缺陷只建一次召回 | `recalls.defect_id` 唯一；建立时要求缺陷仍有效，重复建立返回 409。 |
| 召回范围按客户与交接列出交接内区间 | 由 `pick_fragments` 按交接内坐标投影，只列出仍由客户持有、命中缺陷、且客户绑定的区段；普通领料不在其中。 |
| 保留首次通知范围 | `recall_segments.notified_start_mm/notified_end_mm` 在分段处理时原样复制到每个子区段。 |
| 分段处置与跨召回结清 | 处置区间须完整落在客户手中且在本召回 `pending` 范围内；同一事务内切分各有效召回的重叠待处理区段。无效/重复处置在写事务中校验失败，不留任何状态。 |
| 缺陷撤销只停止未解决部分 | 撤销时把该缺陷召回中仍为 `pending` 的区段置为 `stopped`，`returned`/`destroyed` 保留。 |
| 放行须复检且不命中有效缺陷 | 放行在同一写事务中重新读取 `active` 缺陷，任何重叠返回 409；成功则生成保留原卷出处的新在库卷。 |
| 事后交接/退回/缺陷不改写历史处置 | `dispositions`、`recalls`、`releases`、隔离片段均有不可改写触发器；已解决的召回区段不会被后续操作重新打开。 |
| 同一段材料不会因并发重复处理 | 所有召回写操作都在 `BEGIN IMMEDIATE` 中读取并校验，SQLite 串行化后只有一个请求能看到 `pending` 状态或 `in_quarantine` 状态。 |
| 工单整单备料、失败无部分预留 | `POST /work-orders` 在同一写事务内规划整单；任一项无解则返回 409 且不写任何行。 |
| 备料不得因先选一项而误报缺料 | 规划按「卷号、段起点」深度优先并**回溯**：把某项放在第一个可行空隙不成立时，会回退尝试更后位置/卷；空闲容量只取决于各空隙剩余长度，故对不可行状态做记忆化而不失完备。 |
| 多解取字典序最小 | 候选按卷号、再按段起点排序，取到的第一个完整方案即为按工单项顺序比较 `(卷号, 段起点)` 的字典序最小值；同一空隙内起点越小越优先。 |
| 各项不重叠、不占用他单预留 | 规划把本单已选段与其它 live 工单的原卷片段一并作为阻塞区间。 |
| 预留期间普通领料只取未预留纸、沿用原选料顺序 | `pick` 的阻塞区间在缺陷之外并入所有 live 工单预留；仍按最小卷号、卷内最小起点选段。 |
| 预留以实物身份存续、坐标可迁移 | 预留按 `(原卷号, 原卷区间)` 片段存储，查询/领出时实时投影到当前在库片段，故切卷、拼接、邻料领料后仍指同一段实物。 |
| 切口不得落在预留内部 | `cut` 前把各预留项投影成本卷区间，任何切点严格落在某项区间内部即 409；落在两项之间合法。 |
| 缺陷命中预留即阻塞并保留预留 | `work_order_json` 由当前有效缺陷实时推导 `blocked`，不写状态；撤销后若无其他有效缺陷命中则恢复 `reserved`。 |
| 重新备料仅在成功时替换 | `POST /work-orders/{no}/re-reserve` 在写事务内以本单现有预留为可用纸重新规划；失败 409 且原预留原封不动。 |
| 开工一次领齐、任一阻塞则不领 | `POST /work-orders/{no}/pick` 先校验无有效缺陷命中，再逐项作为普通内部领料（`customer_id=NULL`）落库；整单失败则整事务回滚。 |
| 工单领料不重复交接 | 同一工单 `status` 变为 `picked`，再次领出返回 409；`work_order_handovers.pick_id` 唯一且不可改写。 |
| 工单操作与库存/质检并发一致 | 所有工单写操作都在 `BEGIN IMMEDIATE` 中完成，缺陷登记、领料、切拼与工单操作串行化；失败请求整体回滚。 |

## API 摘要

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/v1/rolls` | 入库原卷 `{length_mm}` |
| GET | `/api/v1/rolls?include_consumed=false` | 列出在库卷（含片段与出处） |
| GET | `/api/v1/rolls/{id}` | 查看某编号（含已消耗） |
| POST | `/api/v1/rolls/{id}/cuts` | 顺序切分 `{lengths_mm:[...]}`，返回新卷列表 |
| POST | `/api/v1/joins` | 首尾拼接 `{roll_ids:[...]}` |
| POST | `/api/v1/defects` | 登记缺陷 `{origin_roll_id,start_mm,end_mm,inspector}` |
| GET | `/api/v1/defects?origin_roll_id=&start_mm=&end_mm=` | 查询当前命中 |
| POST | `/api/v1/defects/{id}/revoke` | 撤销自己的缺陷 `{inspector}` |
| POST | `/api/v1/picks` | 领料 `{length_mm, inspector?, customer_id?}` |
| GET | `/api/v1/picks/{id}` / `/api/v1/picks` | 查看交接记录（含 `customer_id`） |
| POST | `/api/v1/recalls` | 由有效缺陷建立召回 `{defect_id, created_by?}` |
| GET | `/api/v1/recalls` / `/api/v1/recalls/{id}` | 查看召回及其区段状态 |
| POST | `/api/v1/recalls/{id}/dispositions` | 登记退回/销毁 `{customer_id,pick_id,start_mm,end_mm,kind,actor?}` |
| GET | `/api/v1/quarantine?status=` / `/api/v1/quarantine/{id}` | 查看隔离品（含片段出处） |
| POST | `/api/v1/quarantine/{id}/releases` | 复检放行 `{start_mm,end_mm,inspector?}` |
| POST | `/api/v1/work-orders` | 备料（整单预留）`{work_order_no, items:[长度...]}` |
| GET | `/api/v1/work-orders` / `/api/v1/work-orders/{no}` | 查工单状态、各项当前卷号与区间 |
| POST | `/api/v1/work-orders/{no}/cancel` | 取消未领出的工单，释放整单预留 |
| POST | `/api/v1/work-orders/{no}/re-reserve` | 给被阻塞工单重新备料（成功才替换原预留） |
| POST | `/api/v1/work-orders/{no}/pick` | 开工一次领齐整单，返回逐项交接与原料出处 |

切分要求至少两段且长度之和等于该卷长度；拼接要求至少两卷、无重复、均为在库卷。

### 示例

```bash
curl -s -XPOST localhost:8000/api/v1/rolls -H 'content-type: application/json' \
     -d '{"length_mm":1000}'                       # roll_id=1
curl -s -XPOST localhost:8000/api/v1/rolls/1/cuts -H 'content-type: application/json' \
     -d '{"lengths_mm":[400,600]}'                 # roll 2 = 原卷 [0,400), roll 3 = [400,1000)
curl -s -XPOST localhost:8000/api/v1/defects -H 'content-type: application/json' \
     -d '{"origin_roll_id":1,"start_mm":350,"end_mm":450,"inspector":"alice"}'
curl -s 'localhost:8000/api/v1/defects?origin_roll_id=1&start_mm=300&end_mm=500'
# roll 2 命中 [350,400)，roll 3 命中 [0,50)
curl -s -XPOST localhost:8000/api/v1/picks -H 'content-type: application/json' \
     -d '{"length_mm":300}'                        # 从 roll 2 起点 0 领 300，余料 100 成为新卷
```

### 客户召回示例

```bash
# 以下假设空库（新的 WAREHOUSE_DB）
curl -s -XPOST localhost:8000/api/v1/rolls -H 'content-type: application/json' \
     -d '{"length_mm":1000}'                       # roll_id=1，原卷
# 领 600 mm 交给客户 C-100（交接内坐标 0..600，对应原卷 0..600）
curl -s -XPOST localhost:8000/api/v1/picks -H 'content-type: application/json' \
     -d '{"length_mm":600,"customer_id":"C-100"}'  # pick_id=1
curl -s -XPOST localhost:8000/api/v1/defects -H 'content-type: application/json' \
     -d '{"origin_roll_id":1,"start_mm":100,"end_mm":200,"inspector":"alice"}'  # defect_id=1
curl -s -XPOST localhost:8000/api/v1/recalls -H 'content-type: application/json' \
     -d '{"defect_id":1,"created_by":"qa"}'
# segments: [{"customer_id":"C-100","pick_id":1,"start_mm":100,"end_mm":200,
#             "notified_start_mm":100,"notified_end_mm":200,"status":"pending"}]

# 客户先退回其中 50 mm，生成隔离品，另一有效召回的重叠部分同时结清
curl -s -XPOST localhost:8000/api/v1/recalls/1/dispositions -H 'content-type: application/json' \
     -d '{"customer_id":"C-100","pick_id":1,"start_mm":100,"end_mm":150,"kind":"returned"}'
# 缺陷撤销后，剩余待处理区段变为 stopped，已处置的保持不变
curl -s -XPOST localhost:8000/api/v1/defects/1/revoke -H 'content-type: application/json' \
     -d '{"inspector":"alice"}'
# 复检放行隔离品的前 20 mm：成为保留原卷出处的新在库卷，其余仍在隔离
curl -s -XPOST localhost:8000/api/v1/quarantine/1/releases -H 'content-type: application/json' \
     -d '{"start_mm":0,"end_mm":20,"inspector":"qa"}'
```

### 工单备料与开工领料示例

```bash
# 以下假设空库（新的 WAREHOUSE_DB）
curl -s -XPOST localhost:8000/api/v1/rolls -H 'content-type: application/json' \
     -d '{"length_mm":1000}'                       # roll 1
# 工单 WO-1001：两项 300 mm、200 mm，按输入顺序编号
curl -s -XPOST localhost:8000/api/v1/work-orders -H 'content-type: application/json' \
     -d '{"work_order_no":"WO-1001","items":[300,200]}'
# items: [{"item_no":1,"roll_id":1,"start_mm":0,"end_mm":300,...},
#         {"item_no":2,"roll_id":1,"start_mm":300,"end_mm":500,...}]

# 普通领料只能取未预留的纸，仍按原有顺序选最小卷号、最小起点
curl -s -XPOST localhost:8000/api/v1/picks -H 'content-type: application/json' \
     -d '{"length_mm":100}'                        # 从 roll 1 的 500 mm 起领出
# 查询工单：预留仍是同一段实物，卷号/坐标随余料迁移
curl -s localhost:8000/api/v1/work-orders/WO-1001

# 在预留区段之外切卷、或整体拼接均可；切口规则见下例

# 新缺陷命中某项预留 -> 工单显示 blocked，原预留保留
curl -s -XPOST localhost:8000/api/v1/defects -H 'content-type: application/json' \
     -d '{"origin_roll_id":1,"start_mm":0,"end_mm":50,"inspector":"alice"}'
curl -s localhost:8000/api/v1/work-orders/WO-1001   # status: "blocked"

# 被阻塞时开工领料：整单失败，不领出任何一项
curl -s -XPOST localhost:8000/api/v1/work-orders/WO-1001/pick   # 409

# 请求重新备料：成功才替换原预留，失败则原预留全部保留
curl -s -XPOST localhost:8000/api/v1/work-orders/WO-1001/re-reserve

# 撤销缺陷后按仍有效缺陷重新判断；恢复可领即可开工
curl -s -XPOST localhost:8000/api/v1/defects/1/revoke -H 'content-type: application/json' \
     -d '{"inspector":"alice"}'
curl -s -XPOST localhost:8000/api/v1/work-orders/WO-1001/pick
# handovers: 每项给出 pick_id、source_roll_id、start/end、fragments(原卷出处)
#            与 remainders（余料新卷，其他工单预留随余料保留）

# 取消尚未领出的工单，释放整单预留
curl -s -XPOST localhost:8000/api/v1/work-orders/WO-1001/cancel
```

切口规则可单独验证（新开一卷，预留 [0,40)）：

```bash
curl -s -XPOST localhost:8000/api/v1/rolls -H 'content-type: application/json' \
     -d '{"length_mm":100}'                        # roll 2
curl -s -XPOST localhost:8000/api/v1/work-orders -H 'content-type: application/json' \
     -d '{"work_order_no":"WO-2001","items":[40]}' # 预留 roll 2 [0,40)
curl -s -XPOST localhost:8000/api/v1/rolls/2/cuts -H 'content-type: application/json' \
     -d '{"lengths_mm":[20,80]}'                   # 409：切点在预留内部
curl -s -XPOST localhost:8000/api/v1/rolls/2/cuts -H 'content-type: application/json' \
     -d '{"lengths_mm":[40,60]}'                   # 允许：切点正好在预留边界
```

## 数据模型

- `rolls`：所有编号（在库/已消耗），含 `is_origin`
- `origins`：原卷身份与长度（永久）
- `pieces`：在库卷的片段序列与出处（出处字段有触发器保护）
- `defects`：原卷缺陷区间、登记人、活跃标记
- `picks` / `pick_fragments` / `pick_remainders`：不可改写的交接记录，可带 `customer_id`
- `recalls`：每条缺陷至多一条召回，快照首次通知的原卷与区间
- `recall_segments`：召回区段（交接内坐标）与状态，分段后仍保留原通知范围
- `dispositions`：不可改写的退回/销毁事实
- `quarantine_items` / `quarantine_pieces`：隔离品及其原卷片段出处
- `releases` / `release_remainders`：放行记录、生成的在库卷与继续隔离的余料
- `work_orders` / `work_order_items`：工单身份（编号唯一、状态）、按输入顺序的用料长度
- `work_order_reservations`：各项预留的原卷片段（实物身份，随切拼迁移坐标）
- `work_order_handovers`：工单开工时逐项领出的内部交接（指向普通 `picks`）
- `events`：成功写操作的全局顺序（用于审计，并供竞争测试核对先后）

## 测试

`tests/` 覆盖入库、切分/拼接的组合、跨粘接处领料、余料保留出处、缺陷查询
（含原卷已消耗后查询、仅触及相关原卷）、撤销与重叠语义，以及两个写入方在真实
SQLite 连接上的竞争。竞争测试还包括一个「先持有写锁、再让领料阻塞」的确定性
用例，验证领料确实排在提交后的缺陷之后。

`tests/test_recall.py` 覆盖召回范围计算、交接内坐标（含切分/拼接后）、逐段处置、
跨召回结清、撤销只停止未解决部分、隔离与放行、放行后正常领用、旧库迁移以及
不可改写约束；`tests/test_races.py` 另含并发重复退回、退回与销毁竞争、并发放行、
放行与新缺陷竞争，验证同一段材料恰有一个业务结果且状态一致。
