> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 化学试剂俗名查询纠错与危化品词典换版服务 (`lab_cas_query`)

面向科研与化工实验室检索引擎的纯 Python 3.11 标准库后端服务：将中英文混排试剂俗名、化学式、上下标与 CAS 检索词解析归约为标准 CAS 检索表达式，并结合可换版、可回切的危化品/易制毒管控词典执行显式优先级拦截与防篡改审计落盘。

## 核心能力与跨模块状态传播

- **M1 `chem_span_parser`**：处理全角 CAS、化学式上下标（`H₂SO₄`）、希腊字母构型（`α-溴代苯丙酮`、`β-巯基乙醇`）与组合变音符（`N,N-diméthylformamide`），维护每字符到原文 `[raw_start, raw_end)` 的精确偏移投影，并执行国际 CAS 校验位核验。
- **M2 `cas_synonym_cluster`**：基于并查集等价类与显式代表元全序规则，在当前激活词典下将俗名、IUPAC 名、化学式与错别字（如 `无水乙纯` → `乙醇` `64-17-5`）归约为输入顺序无关的标准 CAS 代表元。
- **M3 `hazard_dict_release`**：在 SQLite WAL 中管理危化品管控词典版本发布、半开生效时间窗 `[effective_from, effective_until)` 重叠冲突拦截、确定性 SHA-256 指纹计算与原子切换/回切。
- **M4 `purity_slot_binder`**：提取试剂等级（`AR`/`GR`/`HPLC`/`CP`/`ACS`/`无水`）、纯度下限、浓度与包装槽位，并采用数值稳定 `LogSumExp` / `Softmax` 完成极端 Logits（`±500`）下的置信度融合。
- **M5 `restricted_term_blocker`**：按显式规则动作等级与优先级裁决多条命中规则碰撞并输出冲突明细；对教学微量白名单等条件化规则按可核实包装量、等级与槽位绑定置信度执行三态规格门控（满足放行 / 越界回落管控 / 不可核实挂起 `REVIEW_HOLD`）；同时通过温度缩放校准降低 ECE，结合自由能与词典相似度拒识分布外（OOD）未知别名。
- **M6 `formula_query_builder`**：通过带长度归一与 n-gram 重复阻断的束搜索与硬转移掩码 BIO 解码构造标准 CAS 检索表达式；维护绑定词典指纹与策略哈希的缓存失效机制，换版即自动淘汰旧缓存。
- **M7 `chemical_rewrite_ledger`**：将全链路改写结果与易制毒/剧毒/OOD 禁搜拦截单写入 SQLite WAL 哈希链台账，按受理单 `query_id` 唯一约束支持幂等重放与晚到规格补录改判（原处置结论留痕、哈希链重封、旧拦截单作废可追溯），并支持版本追溯、链式防篡改核验与原子 JSON 审计导出。

### 跨模块依赖 DAG

```text
chem_span_parser (M1) ──┬──► cas_synonym_cluster (M2) ──┬──► restricted_term_blocker (M5) ──► formula_query_builder (M6) ──► chemical_rewrite_ledger (M7)
                        │                               │                                           ▲                                  ▲
hazard_dict_release (M3)┴───────────────────────────────┴───────────────────────────────────────────┴──────────────────────────────────┘
                        │                                                                           │
                        └──► purity_slot_binder (M4) ───────────────────────────────────────────────┘
```

## 快速运行（零第三方依赖，Python 3.11+）

### 1. 运行完整单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. CLI 命令行验证

```bash
# 标准查询 + v1 -> v2 词典换版传播与缓存失效演示
PYTHONPATH=src python3 -m lab_cas_query.cli demo

# 脏输入、全角/下标偏移、±500 Logits、规则冲突、时间窗重叠与 OOD 拒识回归
PYTHONPATH=src python3 -m lab_cas_query.cli degraded

# 单条查询解析改写
PYTHONPATH=src python3 -m lab_cas_query.cli resolve --query "无水乙纯 AR 99.5% 500mL"

# 晚到规格补录：在原受理单 ORD-1 上改判（原结论留痕、哈希链重封）
PYTHONPATH=src python3 -m lab_cas_query.cli readjudicate --query-id "ORD-1" --query "丙酮 教学领用 分析纯 500mL"

# 发布/切换/回切词典与导出审计包
PYTHONPATH=src python3 -m lab_cas_query.cli --db ./data/vault.sqlite3 release --file sample_data/hazard_dict_v2.json --activate
PYTHONPATH=src python3 -m lab_cas_query.cli --db ./data/vault.sqlite3 audit --export ./data/audit_bundle.json
```

### 3. 启动 HTTP 服务或 Docker Compose

```bash
# 本地启动（默认监听 0.0.0.0:8000）
PYTHONPATH=src LAB_CAS_PORT=8000 python3 -m lab_cas_query.api

# Docker Compose 启动（宿主机端口 18202 -> 容器端口 8000）
docker compose up --build -d
curl http://127.0.0.1:18202/healthz
curl http://127.0.0.1:18202/routes
```

## HTTP 接口一览

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/healthz` | 服务健康状态、SQLite WAL 模式与当前激活词典版本 |
| `GET` | `/routes` | 返回全部可用路由清单 |
| `POST` | `/api/parse` | M1 化学式/上下标/CAS 精确字符偏移分词 |
| `POST` | `/api/clusters/resolve` | M2 激活词典下的俗名等价类与标准 CAS 归约 |
| `POST` | `/api/lexicon/publish` | M3 危化品词典发布与半开生效窗重叠冲突检测 |
| `POST` | `/api/lexicon/activate` | M3 切换当前生效词典版本 |
| `POST` | `/api/lexicon/rollback` | M3 原子回切至上一激活词典版本 |
| `GET` | `/api/lexicon/active` | M3 获取当前激活词典版本与 SHA-256 摘要 |
| `GET` | `/api/lexicon/releases` | M3 列出全部已发布词典版本 |
| `POST` | `/api/purity/bind` | M4 纯度/规格/浓度槽位绑定与稳定 LogSumExp 融合 |
| `POST` | `/api/blocker/evaluate` | M5 易制毒/剧毒规则优先级裁决与 OOD 拒识 |
| `POST` | `/api/query/rewrite` | M1-M7 端到端 CAS 检索表达式改写与拦截台账落盘（按受理单 `query_id` 幂等） |
| `POST` | `/api/query/readjudicate` | M7 晚到规格补录在原受理单上改判，原结论停用留痕、旧拦截单作废 |
| `GET` | `/api/audit/order?query_id=` | M7 按受理单流水号查询唯一处置记录与完整改判历史 |
| `GET` | `/api/audit/summary` | M7 改写台账汇总与防篡改哈希链校验 |
| `GET` | `/api/audit/tickets?status=EFFECTIVE|REVOKED` | M7 查询禁搜拦截单（含作废状态过滤） |

## 条件化白名单规格门控与受理单改判

以丙酮（`67-64-1`，第三类易制毒且在教学微量白名单）为例，裁决不再只看 CAS 与规则优先级，而是结合可核实的包装、等级与绑定置信度：

| 领用单内容 | 门控证据 | 裁决结果 |
|---|---|---|
| `丙酮 教学领用 分析纯 500mL` | 500mL ≤ 1000mL、等级 AR 在白名单、置信度达标 | `ALLOW`（白名单覆盖许可要求） |
| `丙酮 分析纯 5L` | 5000mL > 1000mL，白名单 `INELIGIBLE` | `RESTRICT_LICENSE`（整瓶采购仍要许可） |
| `丙酮 分析纯`（规格没写清） | 包装/等级证据缺失或置信不足 | `REVIEW_HOLD`（不一律拦、不直接放） |

晚到的规格补录通过 `/api/query/readjudicate` 在**原受理单**上改判：原处置结论写入 `disposition_history` 且原依据快照保留可追溯，SHA-256 哈希链从改行起重封，已签发拦截单置 `REVOKED`；同一受理单同结论重试返回 `is_idempotent_replay=true`，不新增第二条处置记录。

## 目录结构

- `src/lab_cas_query/core/reagent_vault_db.py`：SQLite WAL 仓储连接管理、策略加载与原子 JSON 写入
- `src/lab_cas_query/<module>/`：7 个物理隔离业务子包（每个子包均含 `__init__.py`、`contracts.py`、核心算法引擎与 `service.py`）
- `configs/cas_lexicon_policy.json`：温度校准系数、OOD 门限、束搜索参数与规则动作等级配置
- `sample_data/`：常规检索样例、退化脏输入样例、`v1`/`v2` 词典及时间窗冲突测试词典
