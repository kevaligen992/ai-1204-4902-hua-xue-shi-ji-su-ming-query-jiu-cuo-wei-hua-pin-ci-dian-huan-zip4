# 规格与数据契约 (`docs/SPEC.md`)

本文档规定 `lab_cas_query` 七个物理独立业务模块的数据结构契约、数学公式、数值误差容限、跨模块版本传播约定与退化输入处置语义。

---

## 1. 跨模块输入输出与状态传播契约

主业务链路输入为实验室中英文/CAS 检索词及候选打分 Logits，输出为**归一化 CAS 检索表达式**或**易制毒/剧毒/OOD 禁搜拦截单**：

1. **`hazard_dict_release` (M3)**：在 SQLite WAL 表 `lexicon_releases` 与 `lexicon_active_pointer` 持久化不可变词典快照及其确定性指纹 `digest = SHA-256(sorted_compounds_and_rules)`。
2. **`chem_span_parser` (M1)**：输出 `ParsedQueryResult`，包含 `normalized_query`、逐字对齐原文 `[raw_start, raw_end)` 的 `ChemSpan` 列表及 `CasValidationResult`。
3. **`cas_synonym_cluster` (M2)**：消费 `ParsedQueryResult` 与当前激活 `LexiconRelease`，输出 `CasResolutionResult`（含 `canonical_cas`、`match_method`、`best_similarity` 与候选列表）。
4. **`purity_slot_binder` (M4)**：消费 `ParsedQueryResult` 与可选 `candidate_logits`，输出 `PurityBindingResult`（规范化等级、纯度下限、浓度、包装量与 `SlotFusionMetrics`）。
5. **`restricted_term_blocker` (M5)**：消费 `CasResolutionResult`、`LexiconRelease` 与 `PurityBindingResult`，先执行条件化规则规格门控（包装量、等级、绑定置信度），再输出 `BlockDecision`（最终裁决动作 `verdict_action`、`SpecGateAssessment`、`RuleConflictReport` 与 `OodAssessment`）。
6. **`formula_query_builder` (M6)**：消费 M1/M2/M3/M4/M5 契约对象，校验管线 DAG 无环，按 `(normalized_query, lexicon_version, lexicon_digest, policy_digest, beam_signature)` 检索或淘汰指纹缓存，输出 `RewriteExpressionResult`。
7. **`chemical_rewrite_ledger` (M7)**：在单个 SQLite WAL 事务内原子写入 `rewrite_audit_ledger` 哈希链记录，按受理单 `query_id` 唯一约束支持幂等重放与晚到证据改判（原处置结论入 `disposition_history`、哈希链自重封、旧拦截单作废留痕）；若 `decision.is_blocked == True`，同步签发并落盘 `PrecursorBlockTicket`。

---

## 2. 核心算法与数学定义

### 2.1 字符级偏移投影与 CAS 校验和（M1 / ）

- 规范化映射函数维护逐字符区间表 `char_spans[k] = (raw_start, raw_end)`：
  - 全角字符与连字符（`０-９`、`－`）、化学上下标（`₀-₉`、`⁰-⁹`、`⁺`、`⁻`）映射到对应 ASCII 字符并保留原始单字符区间；
  - 组合变音字符簇（如 `e + U+0301`）折叠为基础字母，同时其区间覆盖完整原始字素簇 `[idx, cluster_end)`；
  - 任意识别片段均满足不变量：`raw_query[span.raw_start:span.raw_end] == span.raw_text`。
- CAS 号 `P1-P2-C`（`P1` 为 2~7 位且不含前导零，`P2` 为 2 位，`C` 为 1 位）校验和公式：
  $$C = \left(\sum_{i=1}^{n} i \cdot d_i\right) \bmod 10$$
  其中 $d_1, \dots, d_n$ 为去除连字符后按从右向左（不含校验位）排列的数字序列。

### 2.2 等价类并查集与确定性代表元（M2 / ）

- 同义边集合通过路径压缩并查集归并连通分量，每次合并以字典序较小根为父节点。
- 每个连通分量按严格全序键选举标准 CAS 代表元：
  `key(cas) = (0 if cas in active_lexicon else 1, 0 if valid_cas_checksum(cas) else 1, cas_numeric_tuple(cas), cas)`。
- 不变量：对任意同义边输入列表执行任意排列打乱，输出簇数量、成员集合与 `canonical_cas` 严格相等。

### 2.3 半开生效时间窗与重叠检测（M3 / ）

- 词典生效窗口统一归一化至 UTC 并采用严格半开区间 `[effective_from, effective_until)`，要求 `effective_from < effective_until`。
- 同一监管作用域下，候选窗口 $[a, b)$ 与存量未撤回窗口 $[c, d)$ 发生冲突的充要条件为：
  $$\max(a, c) < \min(b, d)$$
- 端点连续相接（$b = c$）视为正常换版切换，不构成冲突；边界时刻 $t = b = c$ 唯一归属于新版本 $[c, d)$。

### 2.4 数值稳定 LogSumExp 与 Softmax（M4 / ）

- 对任意候选打分向量 $x = (x_1, \dots, x_K)$，令 $m = \max_k x_k$：
  $$\mathrm{LogSumExp}(x) = m + \ln \sum_{k=1}^{K} \exp(x_k - m), \quad p_k = \exp\big(x_k - \mathrm{LogSumExp}(x)\big)$$
- 对 $x_k - m < -745$ 的下溢项直接截断为 `0.0`，避免无意义浮点告警。
- 数值误差容限：在 `±500` 极端输入下，无 `NaN`/`Inf`，且与 50 位 `decimal.Decimal` 高精度参考实现绝对误差 `< 1e-6`。

### 2.5 显式优先级裁决与温度校准 OOD 拒识（M5 /  & ）

- 多规则碰撞裁决全序键：`(-action_rank, -rule.priority, rule.rule_id)`，其中动作等级默认 `BLOCK_BAN(500) > BLOCK_PRECURSOR(400) > RESTRICT_LICENSE(300) > REVIEW_HOLD(200) > ALLOW(100)`。
- 温度缩放概率与自由能分数：
  $$p_k(T) = \mathrm{Softmax}(x / T)_k, \quad E(x; T) = -T \cdot \mathrm{LogSumExp}(x / T)$$
- 期望校准误差（10 等宽分箱）：
  $$\mathrm{ECE} = \sum_{b=1}^{B} \frac{|B_b|}{N} \left|\mathrm{acc}(B_b) - \mathrm{conf}(B_b)\right|$$
- OOD 拒识门限：未能在激活词典解析、词典相似度低于 `ood_similarity_floor`，或自由能高于 `ood_energy_threshold` 且相似度不足时，显式返回 `verdict_action = "OOD_REJECTED"` 且 `is_blocked = True`。

### 2.6 长度归一束搜索、合法 BIO 转移与指纹缓存失效（M6 /  & ）

- 束搜索归一化得分采用 Wu 长度惩罚：
  $$\mathrm{LP}(L) = \left(\frac{5 + L}{6}\right)^\alpha, \quad \mathrm{Score}_{\text{norm}} = \frac{\sum_{t=1}^{L} s_t}{\mathrm{LP}(L)}$$
- n-gram 重复阻断禁止子句序列出现重复单元或重复 `no_repeat_ngram_size`-gram。
- BIO 转移硬掩码约束：`O` 或序列起点严禁转移至任意 `I-*`；`B-X`/`I-X` 仅允许转移至同实体类型 `I-X`、任意 `B-*` 或 `O`。
- 缓存失效键由 `(normalized_query, lexicon_version, lexicon_digest, policy_digest, beam_signature)` 经 SHA-256 构造；检测到 `lexicon_digest` 变化即主动清除全部旧摘要条目。

### 2.7 条件化白名单规格门控与受理单改判（M5 / M7）

- 条件化规则 `RuleConditions` 携带三道可核实门槛：包装量上限 `(max_packaging_value, packaging_unit)`、允许等级集合 `allowed_grades`、绑定置信度下限 `binding_confidence_floor`（缺省回退策略参数 `purity_default_confidence_floor`）。
- 包装量按容量/质量量纲分别归一：`VOLUME_TO_ML = {mL:1, μL:1e-3, L:1e3}`、`MASS_TO_G = {mg:1e-3, g:1, kg:1e3}`；跨量纲（如以 `g` 申报 `mL` 门槛）不得放行，判为不可核实。
- 单条条件化规则适用性为三态确定判定：
  - `ELIGIBLE`：各门槛均有可核实证据且全部满足，规则进入显式全序裁决池；硬性禁搜/禁购动作（`BLOCK_BAN`、`BLOCK_PRECURSOR`）始终保留，不被豁免覆盖；
  - `INELIGIBLE`：存在可核实但越界的证据（如 `5000mL > 1000mL`、等级不在白名单），该规则剔除出裁决池，回落基线管控规则；
  - `UNVERIFIABLE`：证据缺失或绑定置信度低于门槛；若不存在任何 `ELIGIBLE` 条件化规则，整体 `hold_required=True`，输出 `verdict_action="REVIEW_HOLD"`（`is_blocked=False`），既不一律拦截合规教学也不直接放过整瓶采购。
- 受理单改判以 `query_id` 为唯一键：处置指纹 `conclusion_fingerprint = SHA-256(canonical_cas, lexicon_version/digest, verdict_action, is_blocked, is_ood, winning_rule_id, spec_gate)`；指纹相同的重试原样返回（`is_idempotent_replay=True`），不新增第二条处置记录；指纹变化则在原行上 `revision += 1`、原结论快照追加至 `disposition_history`，并从该行起重算全部 `prev_hash/entry_hash` 完成哈希链重封。
- 改判导致拦截结论失效时，原 `block_tickets` 行置 `status='REVOKED'` 并记录 `revoked_reason/revoked_at`，行数据保留可追溯；汇总同时给出 `ticket_count/effective_ticket_count/revoked_ticket_count`。

---

## 3. 退化与异常原因码清单

| 原因码 | 归属模块 | 触发条件 | 处置动作 |
|---|---|---|---|
| `INVALID_CAS_FORMAT` | M1 | 不满足 `\d{2,7}-\d{2}-\d` 格式 | 标记格式非法，不作为有效 CAS 提取 |
| `LEADING_ZERO_IN_CAS_PREFIX` | M1 | CAS 首段出现前导零 | 拒绝作为合法 CAS |
| `CHECKSUM_MISMATCH` | M1 | CAS 校验位与加权模 10 不一致 | 保留诊断码并从有效 CAS 列表剔除 |
| `EFFECTIVE_WINDOW_OVERLAP` | M3 | 新词典半开时间窗与存量版本重叠 | 拒绝发布（HTTP 409）并返回重叠区间 |
| `MULTIPLE_PURITY_VALUES_DETECTED_USING_MAX` | M4 | 单条查询出现多个纯度百分比 | 取最大纯度下限并写入告警列表 |
| `UNRESOLVED_CHEMICAL_ENTITY` | M5 | 激活词典内无精确或合格模糊匹配 | 触发 `OOD_REJECTED` 拒识并签发拦截单 |
| `LOW_LEXICON_SIMILARITY` | M5 | 最高字符相似度低于配置下限 | 触发 `OOD_REJECTED` 拒识 |
| `HIGH_OOD_ENERGY` | M5 | 自由能分数高于 OOD 能量阈值 | 触发 `OOD_REJECTED` 拒识 |
| `PACKAGING_SPEC_UNVERIFIABLE` | M5 | 条件化白名单要求包装量但查询无容量包装槽位或量纲不可比 | 挂起 `REVIEW_HOLD` 人工补录规格 |
| `PACKAGING_DIMENSION_MISMATCH` | M5 | 申报包装量纲（质量/容量）与规则门槛量纲不一致 | 挂起 `REVIEW_HOLD`，禁止跨量纲放行 |
| `PACKAGING_EXCEEDS_ALLOWLIST(v>limit)` | M5 | 可核实包装量超出白名单上限（如 5000mL>1000mL） | 白名单规则判 `INELIGIBLE`，回落基线许可/拦截 |
| `GRADE_SPEC_UNVERIFIABLE` | M5 | 规则约束等级但查询未绑定任何等级槽位 | 挂起 `REVIEW_HOLD` |
| `GRADE_OUTSIDE_ALLOWLIST(grades)` | M5 | 可核实等级不在条件化规则允许集合内 | 白名单规则判 `INELIGIBLE`，回落基线管控 |
| `BINDING_CONFIDENCE_BELOW_FLOOR(conf<floor)` | M5 | 规格槽位与试剂实体绑定置信度低于门槛 | 证据不可信，挂起 `REVIEW_HOLD` |
| `Cyclic stage dependency detected` | M6 | 管线依赖图存在环 | 抛出 `ValueError` 并附带环路径 |
