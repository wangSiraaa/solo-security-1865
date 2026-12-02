# 夜班本地归卷登记台 `guijuan_desk`

在既有 [`../museum_update`](../museum_update) 双槽读件机控制器之上新增的**本地归卷登记台**。
它回答的问题是：**换回旧读件机（第五代）以前，今天办过的归卷能不能一笔不丢？**
本包用可运行的演练与测试给出机制化答案：只有切回闸门全部通过才发「可切回收尾条」，
任一能力/手续缺口都挂账说明，绝不先发成功再漏记录。

零第三方依赖，Python 3.11，全部读写本地状态目录，**没有任何网络调用**。

## 一键运行

```bash
cd /workspace
./scripts/guijuan_drill.sh        # 22 个单元/不变量测试 + 8 个演练（92 条断言）
# 或分步：
PYTHONPATH=. python3 -m unittest discover -s tests -v
PYTHONPATH=. python3 -m guijuan_desk.drill
```

产物：

- `../guijuan_lab/演练报告.md`：8 个演练的完整过程、断言与真实度量；
- `../guijuan_lab/drill-result.json`：结构化结果；
- `../guijuan_lab/states/<场景>/`：每个演练的完整可复查状态
  （`controller-state.json`、`slots/GJ1/{a,b}/` 确切装件、`guijuan/` 台账/证据/评估/收尾条/挂账）；
- `../guijuan_lab/diff-pair/`：「只改退路试启回执」的配对比对终端。

也可以用根目录包装器操作单个状态：

```bash
./guijuan init --state-dir /tmp/night --strategy dual
./guijuan --state-dir /tmp/night policy --deadline 2026-12-01T23:00:00+08:00 \
    --quota 256 --window 300 --budget 2 --urgent JG-W-2025-1142
./guijuan --state-dir /tmp/night submit --txn TX-1 --volume JG-W-2025-1142 \
    --cabinet "外馆归还柜 B-02-07" --hander P-10023:周衡 \
    --scope external_origin --origin-library "临江师范学院图书馆" --customer-confirmed
./guijuan --state-dir /tmp/night sign --txn TX-1
./guijuan --state-dir /tmp/night receive --txn TX-1
./guijuan --state-dir /tmp/night inspect
./guijuan --state-dir /tmp/night evaluate      # 通过则在 guijuan/slips/ 发收尾条（退出码 0）；阻断退出码 3
./guijuan --state-dir /tmp/night switch --slip SW-GJ1-...
./guijuan --state-dir /tmp/night readback
```

> 全局参数 `--state-dir/--packages-dir` 要放在子命令之前；`--json` 是各子命令参数。

## 题设要求 → 实现位置

| 题设要求 | 实现 |
|---|---|
| 每条已办凭件含唯一事务号、册号、交出人、应入柜；新格式记多位共同交出人 | [`model.py`](model.py) `ReceiptCore/Hander`；[`codec_sources/v6_codec.py`](codec_sources/v6_codec.py) 支持任意人数 |
| 终端旧功能：验安装包、记录真实试启、失败回另一槽 | 直接复用 [`../museum_update/packages.py`](../museum_update/packages.py) `verify_package`、[`controller.py`](../museum_update/controller.py) 的 HMAC 回执与 `boot_machine` 失败自动回槽；[`probe.py`](probe.py) 是独立子进程，真实加载**槽内确切 codec** 做哈希验件与款式往返；[`terminal_bridge.py`](terminal_bridge.py) 接线 |
| 实际接班组件 / 预备回去版本 / 各自能表达的款式，从启机凭条与确切装件分别查出 | `TerminalBridge.inspect()` 三源视图：签名启机回执 + 槽内字节重算 + 探针 style 结果；CLI `inspect` |
| 不得拿从未试启的位顶替；不得把两位交出人变成一位 | 闸门 `target_real_trial/target_probe_evidence`（无合格试启即阻断，见 `tests/test_guijuan_desk.py::test_never_trialed_slot_cannot_be_target`）；v5 codec 对多人显式 `StyleNotExpressible`，无静默投影 |
| 客户已确认旧记录逐件复查；重复提交不多记一册 | `RegistrationDesk.recheck_all()`；三层去重：事务号幂等/冲突、册号唯一承诺、(册号,身份集合) 复合键 |
| 馆方独立确定最迟转位时刻、过渡期盘格、必须立即收讫卷、签收原件要求 | [`cutover.py`](cutover.py) `make_policy`/`LibraryPolicy`（`guijuan/policy.json`，由馆方写入） |
| 只有目标机确能恢复全部获准归卷且旧号仍通才发收尾条 | `CutoverEvaluator.evaluate()` 12 项检查全过才 `write_slip`；否则写评估 + `exceptions.jsonl` 挂账 + `挂账说明-*.md`，**不产生 slip** |
| 办法一：签收即保回退位可读副账，两份一致，格紧暂歇，切回免转制 | [`strategies.py`](strategies.py) `DualLedger`：双写 v6 主账 + v5 直读副账，写后读回指纹核对 + `consistency.json`；`QuotaPaused` 写前拦截 |
| 办法二：签收只存两代可核原始凭件卷（连续位置），切位前确定足够重组时间 | `OriginalVolume`：`original_volume.jsonl` 连续 position + 哈希链；切位用目标槽 codec 实测重组 `reassembled_v5.json`，基准耗时×安全系数+固定开销与 `transition_window_s` 比对 |
| 两路沿同一册号/身份/事务去重与已承诺约束 | 两条策略共用 [`registry.py`](registry.py) `RegistrationDesk`，策略只决定副本布局 |
| 验收收紧留盘额度与切位时限，按选择核可行性与真实读回；允许暂缓；绝不先发成功再漏 | 演练 7/8 分别演示额度/时限收紧下的 `QuotaPaused` 与时间闸门阻断；所有恢复都经真实 codec 往返+归卷语义指纹 |

## 八个演练的结论（最近一次运行，92/92 断言）

1. **s0-terminal-recovery**：四个包都过旧校验器；故意损坏 codec 的五代包摘要合法但探针真实 `SyntaxError`（rc=2），控制器据失败回执自动 rolled_back 到 A 槽第六代并出恢复回执；换 `gj-g5-full` 重试启成功。
2. **main-dual（主演练·办法一）**：两位共同交出人（林晓 P-11087、陈默 P-11204）凭件停在待受理；唯一已确认 R1（`TX-GJ-20261201-0001` / 册号 `JG-W-2025-1142` / 实交人周衡 P-10023 / 原借馆临江师范学院图书馆 / 外馆归还责任 / 柜 B-02-07 / 签收原件在档）签收；同事务重放、同册同身份新事务均不增册，同号异内容被拒；复查通过；12 项闸门全过，发 `SW-GJ1-...` 收尾条；切到 B 槽五代后真实读回 R1 全字段。
3. **main-original（主演练·办法二）**：同一业务走原始卷路线，链完整、无常驻副账；重组 1 件指纹一致后发条、切位读回成功。
4. **gap-inlib-dual / gap-inlib-original（缺口演练）**：配对终端用同一固定设备密钥/时钟/序列，仅把 B 槽换成 `gj-g5-inlib`（探针实跑成功，但合法记录只能写馆内归卷）。30 个控制器状态叶子差异**全部**落在 B 槽装件、B 退路试启回执及其审计事件，A 槽字节与业务账文件逐字节相同。闸门在 `style_coverage/full_restore_readback/old_numbering` 阻断，R1 以 `target_style_gap` 挂账，缺口 `missing=[origin_library, external_return]`；标准 v5 副账/原始卷中 R1 原文一笔不丢；不发收尾条。
5. **missing-original**：五代能力足够、两卷均收讫，但馆方要求保留的 R2（吴岚，`original_held=false`）缺签收原件；唯一阻断项 `signed_original`，挂账 `signed_original_outstanding`，“不能作已全”。
6. **cost-original-one-ledger（办法二代价）**：2 件真实序列化：原始卷 1163B≈5 格，而双账需 2446B≈11 格；额度按单账设 5 格时两件签收通过；重组实测约 1.2ms（预算 0.01s ≪ 60s 窗口）；时限收到 0.0005s 时间闸门阻断；额度收到 1 件量时第三件 `QuotaPaused` 且仍在待受理、链仍 2 位置。
7. **cost-dual-fast-stop（办法一代价）**：两份常驻账 2446B≈11 格、每次签收双写+读回约 6.8–7.7ms；50ms 极短停机预算下直读核对约 0.5ms 通过并发条切位；0.1ms 收紧被时间闸门拦；额度收到一份量时第三件双写预检 `QuotaPaused`，两份账始终 2 件齐整。

## 状态目录布局

```text
<state-dir>/
├── controller-state.json      # museum_update 终端状态机（GJ1：A=第六代在役，B=第五代备用）
├── journal.jsonl               # 控制器审计事件（含试启/回槽/接班）
├── slots/GJ1/{a,b}/...         # 槽内确切装件字节（codec/receipt_codec.py 等，逐文件 SHA-256）
└── guijuan/
    ├── desk.json               # 登记台元数据与所选办法
    ├── policy.json             # 馆方独立政策
    ├── pending.json            # 已提交未受理（如两位共同交出人件）
    ├── receipts.jsonl          # 已签收归卷事务总账（两路共用权威事件流）
    ├── received.json(.jsonl)   # 立即收讫登记
    ├── exceptions.jsonl        # 挂账
    ├── recheck-report.json     # 逐件复查
    ├── accounts/
    │   ├── primary_v6.json     # 办法一：第六代主账
    │   ├── fallback_v5.json    # 办法一：第五代直读副账（标准 v5 合同）
    │   ├── consistency.json     # 双账语义指纹一致性凭证
    │   ├── original_volume.jsonl   # 办法二：原始凭件卷（position+哈希链）
    │   └── reassembled_v5.json # 办法二：切位前重组产物
    ├── terminal-evidence/      # 每次真实探针结果 + expect 摘要清单
    ├── evaluations/EVAL-*.json # 每次闸门评估（含全部检查证据）
    ├── slips/SW-GJ1-*.json/.md # 收尾条（仅全过才存在）
    └── 挂账说明-EVAL-*.md
```

## 关键不变量（测试锁定）

- 重复提交（同事务重放 / 同册同业务换新事务）只返回原册，已办册数不增加；
- 同事务异内容、同册异业务（换人/换责任/换柜）一律拒绝；
- 多人交出人在第六代往返后人数与身份不变；第五代/馆内专用组件遇到多人或外馆责任
  必须显式报错并列入缺口，**不存在静默降级路径**；
- 没有绑定当前槽字节的成功真实试启回执，目标槽永远不能通过闸门；
- 收尾条只在所有阻断检查通过后写出；阻断路径只写评估与挂账；
- 盘格预检在任何副本写入之前，额度不足只留下待受理件，不产生半账。

## 边界说明

HMAC 回执、设备密钥、探针均为本地模拟/真实本地进程执行的组合：探针确实以子进程
加载槽内 codec 并做文件哈希与编解码往返（不是口头模拟），但它不是硬件信任根/真实
安全启动；盘格按「每 256 字节持久账副本计 1 格」的确定性计量，用于把额度约束变成
可核数字。真实部署还需要硬件槽位、签名启动链与经认证的自检。
