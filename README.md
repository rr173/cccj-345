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
  原有顺序与原卷出处。领料记录与交接的片段是不可改写的审计事实。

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
| 不管理运输与客户召回 | 不提供相关模型或接口。 |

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
| POST | `/api/v1/picks` | 领料 `{length_mm, inspector?}` |
| GET | `/api/v1/picks/{id}` / `/api/v1/picks` | 查看交接记录 |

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

## 数据模型

- `rolls`：所有编号（在库/已消耗），含 `is_origin`
- `origins`：原卷身份与长度（永久）
- `pieces`：在库卷的片段序列与出处（出处字段有触发器保护）
- `defects`：原卷缺陷区间、登记人、活跃标记
- `picks` / `pick_fragments` / `pick_remainders`：不可改写的交接记录
- `events`：成功写操作的全局顺序（用于审计，并供竞争测试核对先后）

## 测试

`tests/` 覆盖入库、切分/拼接的组合、跨粘接处领料、余料保留出处、缺陷查询
（含原卷已消耗后查询、仅触及相关原卷）、撤销与重叠语义，以及两个写入方在真实
SQLite 连接上的竞争。竞争测试还包括一个「先持有写锁、再让领料阻塞」的确定性
用例，验证领料确实排在提交后的缺陷之后。
