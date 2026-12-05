# CavernLedger 盐穴储能交班账

这是离线合成研究台。洞穴、热层、井筒、压力和设备曲线均采用仓内虚构定义。业务结果仅用于核对合成账目。运行需要 Python 3.11 或更新版本及其标准库。

## 运行

```sh
python3 -B -m cavernledger --help
python3 -B -m cavernledger --db /tmp/cavernledger-local.sqlite init
python3 -B -m cavernledger --db /tmp/cavernledger-demo.sqlite demo
python3 -B -m cavernledger --db /tmp/cavernledger-demo.sqlite audit
python3 -B -m cavernledger --db /tmp/cavernledger-demo.sqlite gas query --scene linked-power --object cave --start 0 --end 30
python3 -B -m unittest
```

请为初次演示使用新的临时路径。`init` 可重复执行，使用 SQLite `user_version` 管理初始化及索引迁移。各子系统有 `register`、`execute` 和 `query`。登记和执行用 `--input` 读取单个 JSON 请求对象。查询需 `--scene`，可用 `--object` 按名称查看状态与关联回执，`--start` 和 `--end` 裁剪事件列表。查询包括请求原文、拒绝和冲突，以及各账当前投影。物理片段使用 `[start,end)`，完成量在 `end` 生效。业务秒原点为 `2000-01-01T00:00:00Z`，同秒通过 `seq` 排序。

`fixtures/` 中的数组逐条给出 `subsystem`、`command`、`data` 和预期状态。通过 CLI 检查时，将单条 `data` 写入本地临时 JSON 文件，再运行相应命令。例如，以下命令从独立气账开账。

```sh
python3 -B -c 'import json; print(json.dumps(json.load(open("fixtures/gas-normal.json"))[0]["data"]))' > /tmp/cavernledger-opening.json
python3 -B -m cavernledger --db /tmp/cavernledger-local.sqlite gas register --input /tmp/cavernledger-opening.json
```

独立夹具按同一子系统的 `normal`、`reject`、`recover` 顺序执行，后两组承接前组余额。`demo` 用同一写入服务运行三个联办夹具，输出实际投影与逐步回执。

## 输入通则

每个写请求都有 `scene` 和 `request_key`。请求载荷比较忽略 JSON 空白及对象键顺序，保留值与类型。同键同文返回原回执，同键异文为 `conflict`。已完成的片段通过 `work` 和实际来源 `source` 唯一记账。更换请求键可以读取同一 `work` 的已办结果。修正拒绝后的操作使用新请求键。

物理量采用 kg、mK、kPa、kJ、m³，数值输入为 JSON 整数或最多九位小数的普通十进制字符串，绝对值不超过 10¹²。秒为 `[0, 10⁹]` 内的 JSON 整数。参与结算的物理量以约分后的 `{"n":分子,"d":分母}` 保存与返回。提交序号、版本、索引等离散属性为整数。

- 独立登记提供 `mode: "independent"`、`id`、`source`，可选 `at`。气账还提供 `V/R/cv/mass/temperature`、温压上下界、分方向质量率、压力变化率及温压容差。热层提供 `capacity/temperature/minimum/maximum`。井账提供 `tubing/outer_region/annulus/external/unlocated`、`drop_limit/rise_limit` 和台架 `source_account/mass/temperature/cv`。
- 联办从 `gas register` 开账。请求包含 `mode: "linked"`、`cavern`、`well`、`layers`（`high` 和 `low`）、`machine`、`low_pressure`、`outlet_pressure`，以及可选 `curves`。对象绑定和期初来源随后固定。联办实注采通过气入口产生机器实气量，实际漏气通过井入口关联气分录。

## 执行字段

| 子系统与 `action` | 字段及业务结果 |
| --- | --- |
| `gas inject / withdraw / bypass` | `cavern/work/source/start/end/mass`。注气需 `temperature/source_account`，采气需 `destination`。联办机器段显式给 `layer`。可给 `version`、`layer_version`、`curve_revision` 校验证据版本。旁通只记气量与去向。 |
| `gas dispatch_inject` | 限电窗口模拟实作：`cavern/layer/work/source/source_account/temperature/target/start/end/rates/power_limits/total_power_limit/min_layer_heat`。`rates` 按秒给出候选质量率（每秒一至四个，零速仅在列出时可停机），`power_limits` 给出逐秒用电上限。窗口最多十二秒，灌足目标质量后可提前结束。每秒有流量时保持所选质量率，以气账模型复核压力、温度与变化率；随气体进洞按实际跨过的压比格对应质量结算电与热，格界端点的零质量接触不计费，缺格轨迹不可选。选轨按总用电最少、完工最早、速率字典序确定，成功后逐秒记气账、机器段、电收据与入层/散热分录，重放同文请求只回原回执。 |
| `gas plan / resume` | `job/at/window_start/window_end`。登记另需 `direction/target`，续办需当前 `revision`。实绩引用 `job/segment/revision`，只有成功实绩减少计划余量。 |
| `gas abnormal / pending / confirm` | 异常实绩显式给 `direction`、实际来源与归属，保留违反项。`pending` 以 `evidence/claim/reason` 保存待核材料。`confirm` 提供 `evidence/source` 与补充归属字段，确认仍须通过实量守恒及身份校验。 |
| `gas measure` | `cavern/source/at/pressure/temperature`，可选 `sample_seq` 指定采样能见的提交位置。超过任一容差或缺模型锚点记待核。 |
| `thermal curve` | `machine/direction/revision/at/ratios/rates/cells`。每格为 `ratio_index/rate_index/electric/heat`，膨胀格另有 `minimum`。系数单位为 kJ/kg，最末轴格包括右边界。 |
| `thermal inject / withdraw` | 台架实绩提供 `machine/layer/work/source/start/end/mass/high_pressure/low_pressure`。压缩溢热进入具名散热去向 `spill_account`，默认为 `ambient`。 |
| `thermal supplement` | `layer/source/at/heat`。超过目标层可接收空间整笔拒绝。 |
| `well close_intent / position / sample` | 通用 `well/source/at`。意图和实位提供 `generation/barrier`，实位另给 `position`。采样提供 `region/pressure`，可显式给 `generation`。 |
| `well test` | `well/source/start/end/region/tubing_start/tubing_end/annulus_start/annulus_end/collected`。试验引用各自实关证据、两端环空观测及代次。 |
| `well fault / repair / approve` | `well/source/at`。故障提供 `incident`，可带环空 `sample`。修复提供 `incident/generation`，核准提供 `generation/test`。联办核准后仍需两道分立的当前代次实开回执。 |
| `well leak / relocate` | 漏气提供 `well/incident/work/source/start/end/mass`，有定位依据时附 `diagnosis`。迁移提供 `well/leak/source/at/diagnosis`，只移动待定位存量及伴随内能。 |

## 回执与审计

| 退出码 | `status` | 意义 |
| --- | --- | --- |
| 0 | `ok` | 操作、查询或审计成功 |
| 2 | `input_error` | CLI 参数、JSON 文件或字段值错误 |
| 3 | `rejected` | 领域规则拒绝，`reasons` 给出原因，部分拒绝附 `evidence` |
| 4 | `conflict` | 请求或实绩身份冲突 |
| 5 | `storage_error` | SQLite 初始化、读取或写入失败 |
| 6 | `audit_failed` | 重放与持久投影不一致，`differences` 定位差异 |

写事务先核对请求和实绩身份，再基于最新可见状态办理。领域拒绝留下回执，物理分录回滚。SQLite 故障回滚本次写事务，之前的成功记录可继续查询。审计从新临时库重放按提交顺序保存的原始请求，核对回执与所有业务实体。观测待核、领域拒绝和冲突可作为交班记录查询，只有通过过账路径的实绩改变物理余额。
