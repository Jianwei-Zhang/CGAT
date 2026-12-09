# GPM2.0 Server

## 从已有染色体开始（Server schema 6）

`-b` / `--backbone` 接受**预先筛好的染色体 FASTA**（单一参数，不提供 `--backbone-chrs`、`--backbone-min-len` 或 `--use-unplaced-lgz`）。程序按文件顺序使用每一条记录；名称取标题首个字段，必须唯一、可安全用作文件名。空序列、全 N 染色体不接受。不自动筛选或回收序列。

- **模式 A（参考引导 LGZ）**：保持原有 `--ref REF --ds DATA` 从头构建方式不变。
- **模式 B（自备骨架 + 供体 LGZ）**：`-b chromosomes.fa` + `--ds` 在自备骨架上执行供体 LGZ 及可选 Gap/端粒精修。
- **模式 C（自备骨架直通，不运行 LGZ）**：`-b chromosomes.fa` 且不传 `--ds` 时必须提供 `--hifi` 和/或 `--ont`（禁止 `--max-fill`），完全跳过 Q0 与 LGZ 三步，直接用读段执行 Gap + 端粒精修。

```bash
# 模式 B：指定供体；未挂载的 scaffold 若要参与填补，单独作为 --ds 传入
bash run.sh -o draft-donors -b chromosomes.fa --ds unplaced scaffolds.fa --ref external.fa
# 模式 C：没有 --ds 时绝不执行 Q0 和 LGZ 三步，直接用读段精修
bash run.sh -o draft-reads -b chromosomes.fa --hifi reads.fq.gz -gt all -tt all
bash run.sh -o draft-reads
```

模式 B 与模式 C 均固定输入染色体坐标系。可选 `--ref` 仅提供独立的外部比较序列（`external`），不能提供填补碱基；不传时标记为 `self_backbone`，即与初始骨架比较，并非外部参考验证。新包需要支持 schema 6/7 的桌面端。详见 `REFINEMENT_zh.md`、`REPORT.md`。

**中文** | [English](README.md)

自动修复引擎 **LGZ** 的全称是 **Linking Inter-assembly Units for Genome Zipping**。

Server 实现与新脚本名称使用 `lgz_*`。已有 `grt_*` Python 导入、生成脚本入口及 `--grt-*` 参数继续作为兼容别名，命名别名保留 LGZ 持久化阶段 ID；独立的编号布局和精修包协议变化见下文。 本命名迁移适用于当前源码；在对应 Server 源码附件刷新前，较早发布的安装目录仍应使用旧名称。详见[Server 命名兼容说明](https://github.com/Jianwei-Zhang/CGAT/blob/master/GPM2.0/docs/lgz-server-implementation.md)。

统一 Gap + 端粒自动与手动精修（`gpm_grt_app_project_v2`、`locus-priority-v2`）、编号结果目录和旧工作区迁移见[精修指南](REFINEMENT_zh.md)。

## 快速开始

在 Linux 服务端依次执行以下命令：从 [Release v2.0.25](https://github.com/Jianwei-Zhang/CGAT/releases/tag/v2.0.25) 下载 GPM Server 工具包（源码），默认解压到 `~/bin/GPM_Server`（也可自定义），然后安装和运行。官网直连下载失败时回退 GitHub；skill 安装器和更新器也遵循此顺序，并校验版本与摘要。下载摘要见官网或 Release 的 SHA-256 清单。

```bash
# 1. 下载并解压到工具目录，不改变当前项目目录
SERVER="$HOME/bin/GPM_Server"  # 可改为自定义路径；已有安装不要覆盖
(
  set -euo pipefail
  mkdir -p "$(dirname "$SERVER")"
  mkdir "$SERVER"
  cd "$SERVER"
  archive=GPM_Server_2.0.25_source.tar.gz
  curl -fL --connect-timeout 8 --max-time 60 -o "$archive" \
    "https://riceome.hzau.edu.cn/cgat/downloads/v2.0.25/$archive" ||
    curl -fL --connect-timeout 8 --max-time 60 -o "$archive" \
      "https://github.com/Jianwei-Zhang/CGAT/releases/download/v2.0.25/$archive"
  curl -fL --connect-timeout 8 --max-time 30 -o SHA256SUMS \
    https://riceome.hzau.edu.cn/cgat/downloads/v2.0.25/SHA256SUMS ||
    curl -fL --connect-timeout 8 --max-time 30 \
      https://api.github.com/repos/Jianwei-Zhang/CGAT/releases/tags/v2.0.25 |
      python3 -c 'import json,sys; r=json.load(sys.stdin); print("\n".join(a["digest"].removeprefix("sha256:")+"  "+a["name"] for a in r["assets"] if a["name"].endswith("_source.tar.gz")))' > SHA256SUMS
  grep "  $archive$" SHA256SUMS | sha256sum -c -
  tar -xzf "$archive" --strip-components=1
  # 2. 安装并验证独立环境
  bash ./install.sh
)
```

仅在安装成功后继续；下面的分析命令在你的项目工作目录执行，不在工具目录执行。

```bash

# 3. 使用安装程序最后打印的命令激活环境，例如
mamba activate cgat-server

# 4. 准备、计算并生成交付包
bash "$SERVER/run.sh" \
  --ref /path/to/reference.fa \
  --ds /path/to/assembly.fa \
  -o ./gpm_server
```

新任务的 FASTA 与发布清单位于 `05_final/`，项目级 Full / Light 交付包位于 `07_delivery/`。打开 `06_report/report.html` 查看交付路径与精修证据。旧任务保留原布局。

报告表格最多内嵌前 200 行预览，并标明准确总行数与来源路径；全量审计明细仍保留在
Server 工作目录中，不再反复塞入 HTML 和 App 报告快照。搜索与分页只针对已标注的预览。


默认使用 pigz 多线程压缩为 `tar.gz`；`--archive-format zip` 可保留 ZIP 格式，App 支持两者。

`--ref` 和可重复使用的 `--ds` 都支持 `<名称> <fasta>` 与仅传 `<fasta>`
两种写法。省略名称时，会从 FASTA 文件名自动推导：不区分大小写地移除
`.gz` 及一个 `.fa`、`.fasta` 或 `.fna` 后缀；名称中除字母、数字、点、
下划线和连字符以外的连续字符会替换为 `_`。需要自定义名称时仍可使用显式写法：

```bash
bash "$SERVER/run.sh" \
  --ref reference /path/to/reference.fa \
  --ds assembly /path/to/assembly.fa \
  -o ./gpm_server
```

安装成功时会明确显示 `GPM Server installation: READY`。以后可执行以下命令只检查、不修改环境：

```bash
bash "$SERVER/install.sh" --check
```

安装程序依次查找 `mamba`、`micromamba`、`conda`。需要明确选择时使用：

```bash
bash "$SERVER/install.sh" --manager conda
```

### ARM64 与集群环境

安装器在 Linux ARM64（`aarch64`/`arm64`）上使用独立依赖清单。Linux ARM64
和 x86_64 统一使用 `meryl=1.4.2`，避开 ARM64 上已复现的 1.4.1 多线程崩溃问题。
部署时请复制完整 `server/` 目录。

如果使用集群 module，需在作业脚本中加载匹配架构的工具及运行库，
并确保 Merqury 安装要求的 `MERQURY` 环境变量已设置。`command -v`
能找到程序不代表程序能正常启动；`GLIBCXX_* not found` 表示 C++ 运行库
不匹配，应加载匹配的 GCC runtime 或使用安装器创建的独立环境。
执行 `run.sh` 时保持环境激活。

外部 QC 命令失败时，Server 主日志会保留其 stdout/stderr 尾部，
即使失败的临时 QC 目录随后被清理，也可查看底层报错。

`run.sh -t 32` 设置总计算线程预算；新准备的工作区会在独立比对任务之间
自动分配线程并行执行。

### 历史工作区来源追踪修复（旧阶段编号）

当连续 N 位于原始 contig 内部，或跨越多个路径片段时，旧版可能报错
`cannot map filtered Step3 gap back to q2`。Step3 现在会在过滤过程中
保留这些 gap 的来源，以及合并 gap 的全部原始来源。
最终阶段的 `accepted event disappeared before q4 without one exact q3 segment`
也可能由 Step2 补片被部分裁剪引起；保留片段修复会记录其精确来源，并保留原始重放历史。

更新方式见下节。完成更新后，在原环境运行或重新提交 `run_all.sh`；流程按需从
Step2 重新生成阶段结果，兼容的 MUMmer 原始比对缓存仍可复用。更新器本身不启动分析。

### 更新工具、skill 与项目运行库

无论只想检查还是准备更新，都执行同一个命令：

```bash
bash ~/bin/GPM_Server/update.sh
```

此入口要求工具包包含 `update.sh`；旧包缺少该脚本时不要直接覆盖安装，先按 Server/skill 更新说明完成一次性接入。

自定义安装请使用实际路径。在项目根目录或子目录执行，会检测当前项目的
`.lib/` 运行时目录（旧项目 `.prepare_lib/` 与旧版编号工作区的 `.runtime/prepared/` 仅作兼容读取/迁移路径），并与 tools 对齐；在项目外执行，不扫描其他项目。
检查和下载优先走[官网](https://riceome.hzau.edu.cn/cgat/zh/downloads)，失败回退
[GitHub Release](https://github.com/Jianwei-Zhang/CGAT/releases/latest)，校验大小、SHA-256
及包内文件清单。tools 与 skill 来自同一发布源码包，同版本附件刷新也能识别。

- 全部最新且一致：告知“当前已是最新版本，无需更新”。
- 有更新或项目运行库未对齐：展示变更、备份原文件后直接更新，不再询问 Y/N。
- 支持关闭标准输入和批处理任务，不需要 `--check`、`--yes`。
- 保留 skill 整个 `local/`、有效绑定、项目输入、结果、日志、缓存、自定义生成脚本及依赖环境。逐字节识别的旧 `run_all.sh` 会备份后升级。
- 独立安装的 skill 通过 `server_tools_path.sh --set` 登记后一起更新，不扫描 agent 配置。

更新前须停止全部受影响任务，包括其他节点上的任务。运行中任务、路径冲突、已知
自定义改动、依赖配置变化和不支持的旧调度计划会阻止更新，不自动重装环境或重跑分析。
显式执行更新时，没有历史清单的旧文件会列出并在替换前备份；有清单且已被修改的官方文件仍拒绝覆盖。
备份位于项目的 `.run_all/server-update-*`；无项目时位于 tools 目录下。
写入失败会尝试回滚，成功后也会打印回滚命令。更新后重新加载 agent 会话。
旧安装尚无 `update.sh` 时，按 [skill 更新参考](skills/gpm-server/references/official-updates.md)
完成一次性接入，不直接覆盖旧目录。官网可独立完成检查；若镜像滞后，不会把已安装的
较新版本/构建降级。网络或校验失败不会被当作“已经最新”。

### 独立 LGZ 阶段控制与执行配置

新建 Q0 时，染色体骨架评分会扣除有明确跨染色体支持的大段序列；仅与参考不一致，不会自动切断原始 contig。需要启用已审核断点时，见[断点证书、坐标与冻结规则](Q0_BREAKPOINTS.md)。

新工作区使用 **package schema 4**，执行步骤和实际产物连续编号：

| 阶段 | 脚本 | 输出 |
| --- | --- | --- |
| 证据驱动初始路径 | `prepare_lgz_inputs.sh` | q0 |
| 补丁验证与处理分支 | `run_lgz_step1.sh` | q1 |
| 结构修正与优化补洞 | `run_lgz_step2.sh` | q2 |
| 端粒恢复与最终路径 | `run_lgz_step3.sh` | q3 |

通常由 `run_all.sh` 按顺序执行。各实际步骤有独立检查点，不再产生 q0r1/q0f
等原样复制版本。Step2 启动前验证 Step1 结果；修复代码变化会使决策缓存失效，
内容与参数一致的原始 MUMmer 比对缓存仍可复用。

历史 schema 2/3 包继续按原编号读取，但不原地重编号或迁移为本流程。
使用新策略时准备新的 schema-4 工作目录并保留旧结果；上面的历史恢复说明
适用于与历史工作区匹配的运行库，不代表编号迁移。

新生成的正式工作流默认启用以下优化路线：

- `--lgz-execution-profile optimized`：启用跨染色体共享且受 CPU / 内存约束的 `nucmer` 池、大分区优先调度、分区 FASTA 复用、精确锚点索引与坐标解析缓存复用，并保持输出与平局选择顺序确定性。
- 默认在 Step 1 MUMmer 之前闭合已验证的直接重叠（`GPM_LGZ_STAGE0_DOVETAIL=1` 或未设置）。在运行 Step 1 前设置 `GPM_LGZ_STAGE0_DOVETAIL=0` 可保留原有 gap 查询，将闭合延至 Step 2。切换模式会改变 Step 1 决策检查点，不改变冻结的 Q0 或原始 MUMmer 缓存格式。
- `--lgz-step1-mummer-scope gap-screen` 与 `--lgz-step2-mummer-scope gap-screen`（默认同时启用）：直接对 gap 侧翼窗口做 MUMmer 比对并投影回全染色体坐标，内置合成边界裁剪保护与针对含禁跨断点（fence）供体的定向全长解析。如需无条件全染色体基线比对，可显式传入 `full`。
- optimized Step2 refill 会同轮合并侧翼查询，并复用经内容校验的 `.mmi` 索引。

如需在**新建工作区**时回退为无筛选基线配置，可向 `run.sh` 或 `prepare.sh` 传入：

```bash
--lgz-execution-profile baseline --lgz-step1-mummer-scope full --lgz-step2-mummer-scope full
```

新 `run.sh` 和新生成的 `run_all.sh` 在分析与运行锁之前先检查更新，更新后重新加载代码，不需要用户配置。联网检查前也会从校验通过的本地安装同步已停止的工作区运行库；旧 updater 漏复制嵌套模块时，离线计算节点不必再下载一次。网络或更新检查在写入前失败时，可继续使用通过完整性校验的已安装运行库；写入或回滚失败则停止启动。Git/开发包及仅查看帮助时不联网更新。停止任务后显式执行 `update.sh` 可同步运行库，并备份后升级逐字节识别的旧 `run_all.sh`；自定义脚本不覆盖。

遇到 Step2 `missing its output gap interval` 时，先同时更新工具和受影响工作区运行库，再恢复运行。结构修复现会登记向前、向后吸收的全部 GAP；部分切入或来源映射歧义将明确拒绝。保留日志、结果和原始比对缓存，无需重装依赖。

## 可选的 AI agent skill

源码包内置官方 [`gpm-server` skill](skills/gpm-server/SKILL.md)（v5），可指导支持 Skill 的 AI 助手规范执行服务端全流程操作（不依赖 AI 亦可直接使用全部 CLI）。

### 1. 核心能力

- **环境与依赖自检**：核验 `cgat-server` 共享环境（`install.sh --check`）、Linux `x86_64` / `aarch64` 架构匹配与输入 FASTA/FASTQ 角色。
- **Mode A / B / C 启动与多工具精修**：支持参考引导从头修复（**Mode A**）、自备染色体骨架 + 供体 LGZ（**Mode B**）、自备骨架直通读段精修（**Mode C**，`-b` 无 `--ds`），以及统一 Gap（`-gt`）+ 端粒（`-tt`）自动精修和 `refine.py` 手动任务批次。
- **HPC 集群提交与断点恢复排障**：联动申请调度器 CPU（`--threads`）与内存配额，跟踪 `.runtime/logs/`，基于证据排障并安全续跑已校验断点。
- **`update.sh` 同步与交付包 SHA-256 核验**：一键对齐工具、Skill 与项目 `.lib/` 运行时，核验 `05_final/results.tsv`、`06_report/report.html` 及 `07_delivery/` 交付包完整性。

### 2. 一步安装与绑定

将以下提示词复制发送给你的 AI Agent 即可完成安装与绑定：

```text
请为当前 AI agent 安装官方 gpm-server skill：
https://github.com/Jianwei-Zhang/CGAT/tree/master/GPM2.0/server/skills/gpm-server
下载和更新优先使用 https://riceome.hzau.edu.cn/cgat/ 的 Server 源码包，
失败时回退 GitHub Release；完整安装其中的 skills/gpm-server/ 目录。
若已安装 Server tools 请询问路径；未安装则默认询问安装至 ~/bin/GPM_Server（或我指定的位置）。
确认后完成安装与路径绑定，并保留已有 local/ 本地经验。
```

若手动将 `skills/gpm-server/` 复制到了 Agent 的 skill 目录，执行一行命令完成绑定登记：

```bash
bash /实际/skill目录/scripts/server_tools_path.sh --set /实际/GPM_Server目录
```

### 3. 三类常用指令模板

- **Mode A — 从头组装修复 + 读段精修**：
  > 按 `$gpm-server` 执行：先检查 `cgat-server` 环境，再按本集群调度规则提交 Mode A 作业至 `-o /work/runs/sample_a`，参考 `--ref /data/ref.fa`，主组装 `--ds /data/hifiasm.fa`，辅助组装 `--ds /data/verkko.fa`，读段 `--hifi /data/hifi.fq.gz`，线程 `-t 32`，完成后汇报 `05_final/` 与 `07_delivery/` 路径及 SHA-256。
- **Mode B / Mode C — 自备染色体骨架（`-b`）精修**：
  > 按 `$gpm-server` 执行：基于预筛染色体骨架 `-b /data/chr_backbone.fa` 输出至 `-o /work/runs/sample_bc`，传入 `--hifi /data/hifi.fq.gz -gt all -tt all -t 32`（传 `--ds /data/donor.fa` 运行 Mode B 供体 LGZ，不传 `--ds` 运行 Mode C 直通读段精修；可选 `--ref /data/ext.fa` 作外部比较参考）。
- **集群中断续跑 / 合成小数据冒烟测试**：
  > 按 `$gpm-server` 排查 `/work/runs/sample_a` 中断原因，核对调度资源后在不改参数、不删缓存的前提下断点续跑（或在新临时目录执行[合成小数据冒烟测试](skills/gpm-server/references/smoke-test.md)验证集群链路）。

### 4. 日常升级与安全边界

- **一键升级同步**：执行 `bash ~/bin/GPM_Server/update.sh`（在项目目录内执行可同步对齐项目 `.lib/`）即可非交互升级工具与已绑定 Skill，详见[更新说明](skills/gpm-server/references/official-updates.md)。
- **经验自动沉淀**：经验证可复用的集群/环境排障经验会自动去重写入 `local/notes.md`，且在版本升级中完整保留，详见[本地经验规则](skills/gpm-server/references/local-learning.md)。
- **严格安全边界**：严守不在登录节点运行重负载计算、不擅自更改科学参数或数据集顺序、不覆盖已有结果或强删活跃锁文件。

## 进度日志与终端颜色

生成的 `run_all.sh` 默认使用精简终端展示：保留阶段起止、有效结果复用、限频的
MUMmer 染色体进度以及警告和错误。逐染色体复制/解析耗时和缓存 hash 保留在完整
日志。运行中的单元静默 60 秒后输出心跳提示；采用逐行追加，不使用终端刷新动画。
未知子进程输出仍保留，不猜测过滤。

- `.runtime/logs/progress.log`：精简纯文本进度，多次运行追加记录。
- `.runtime/logs/run_all.log`：完整时间、run ID、事件与性能指标等诊断信息。
- `06_report/01_lgz/report.html`：格式和数据来源不变。原始事件及子进程输出先进入报告和
  缓存判定，再做展示过滤。报告仍保留原有长度限制的输出尾部，完整诊断以日志为准。

在 Server 工具目录执行：

```bash
# 只读查看；Ctrl+C 只退出查看，不停止分析作业。
python3 "$SERVER/tools/view_run_log.py" --server-dir ./gpm_server --follow
# 改为查看完整诊断。
python3 "$SERVER/tools/view_run_log.py" --server-dir ./gpm_server --detailed --follow
# 不使用查看器也能直接查看纯文本。
tail -F ./gpm_server/.runtime/logs/progress.log
```

颜色只用于显示的状态标签。自动模式仅在交互终端上色，Slurm `.out` 和管道默认
不写颜色，并遵循 `NO_COLOR`、`TERM=dumb`。查看器和生成的 runner 都支持
`--color auto|always|never`，显式 `always` 优先于自动检测和 `NO_COLOR`。
磁盘日志和报告数据不写入展示用颜色控制符。如需在**后续运行**中恢复旧的详细
终端格式，使用 `bash ./gpm_server/run_all.sh --log-style detailed`。
这些参数属于 `run_all.sh`，不是 `run.sh`/`prepare.sh` 的参数。

旧项目保留原有内嵌运行库，只有明确更新后才启用新展示。作业运行期间不要替换
工具或运行库；本次展示调整无需删除缓存、重新准备输入或更换依赖环境。

## Minimap2 CIGAR 断言诊断

每次运行会把 minimap2 的路径、版本、SHA-256 和已有输入索引的长度摘要记录到
`.run_all/diagnostics/<run-id>/minimap2_runtime.json`。长序列只是风险提示，不等于
已发生 CIGAR 溢出；此快照不更改参数，也不能替代实际任务日志或 FASTA 内容校验。

`MINIMAP2_CIGAR_ASSERTION` 表示检测到了 `mm_update_extra`/`mm_fix_cigar` 的区间长度
断言。请保留 `command.sh`/`command.txt`/`command.json`、`stderr.log`、
`tool_version.txt`、部分输出和 Slurm 资源记录。失败任务不会被当成成功继续下游；
LGZ 的多次失败分别保留在 `grt/failed/`，不会覆盖同一进程之前的失败证据。

不要通过删除 `-c`、过滤超长查询或静默更改组装预设来绕过失败。对 minimap2 2.31
的 270 Mb 合成序列测试中，已测试的调参不能解决该单操作长度问题；`--max-qlen`
只是丢掉了查询。详见[参数验证记录](validation/minimap2-long-cigar-20261029.md)。
本次不修改 minimap2 二进制或 CGAT 的默认比对参数，也不宣称客户问题已解决。

## 文件用途

| 文件 | 用途 | 何时执行 |
| --- | --- | --- |
| `install.sh` | 创建、更新并验证 `cgat-server` 环境 | 首次安装或依赖更新时 |
| `update.sh` | 检查并更新 Server 工具、已绑定 skill 与项目 `.lib/` 运行库（旧 `.prepare_lib/` 和 `.runtime/prepared/` 作兼容读取/迁移路径） | 日常升级维护或对齐项目运行库时 |
| `env.sh` | `install.sh` 的兼容入口 | 仅供旧命令继续使用 |
| `run.sh` | 自动准备并执行完整流程，已有工作目录按断点继续 | 首次运行或恢复 |
| `prepare.sh` | 兼容原有的仅准备命令 | 需要单独生成脚本时 |
| `export_final_path_fasta.sh` | 根据 App 导出的 Final Path TSV 重建 FASTA | 流程后期按需使用，不是安装步骤 |

已准备的工作区可用 `bash "$SERVER/run.sh" -o ./gpm_server --from-stage evidence` 直接从证据整理开始。
`--resume-from` 与 `--from-stage` 等价；可用计划中的 unit ID，也可用 `prepare`/`q0`、`step1`、`step2`、
`step3`、`gap`/`refine`、`tel`/`telomere` 或 `package`。之前的步骤记为 `SKIP_BREAKPOINT`，不代表重新运行或验证成功。
普通续跑默认信任成功断点与记录的输出大小（可显式写 `--skip-upstream-checks`），不检测同大小的文件改写。
没有可复用断点的步骤可能重新执行。需要深度核验时，请不指定断点，使用 `--strict-verify` 或 `CGAT_STRICT_VERIFY=1`。

重复同一条 `run.sh` 命令，或执行 `bash "$SERVER/run.sh" -o ./gpm_server` 即可恢复；已通过校验的结果会复用。生成的 `run_all.sh` 仍可直接执行。旧作业停止后，可用 `bash "$SERVER/run.sh" -o ./gpm_server --threads 64` 调整线程预算，也可修改 `--lgz-qc-memory-gb`。省略资源参数或直接运行 `run_all.sh` 时沿用上次生效值；恢复前需申请相应调度资源，不会在线调整正在运行的作业。资源修改不改变分析设置，也不会仅因此使其他条件仍有效的已完成结果失效。

使用 `asm10` 时，Q0 区域补充比对不再限制参考基因组大小。部分已定位的片段按窗口搜索；某个窗口找不到局部目标时，只将该窗口对原候选集合中尚需比较的目标做比对，其他窗口仍使用各自的局部目标。已有通过校验的完整整段结果优先复用。此调度本身不代表缩小证据范围，也不改变 minimap2 过滤参数。

随后按染色体补候选时，如果查询已有定位窗口、但目标没有参考定位，先复用通过校验的完整矩阵。没有该缓存时，只用查询的定位窗口比对这个目标的完整序列，其他目标仍走局部比对。这些结果是窗口证据，不是整段矩阵。查询本身没有可用窗口时，仍沿用原来的完整缓存回退规则。

Q0 不为未定位参考组 `Un`、`chrUn` 建染色体路径（完整名称匹配，不区分大小写），但保留比对证据和原始序列。自动分流仍使用 2 GiB 的基础 PAF 门槛。局部证据最多补两轮；仍有缺口时撤回缺乏支持的定位或精确切点，不因轮数耗尽改跑全量。如果一条受支持的染色体路径也没有，就分别沿用 primary de novo 组装中可用的原始 contig/scaffold，保留长度、方向和已有 gap，报告明确标为未定位。输入损坏或证据校验失败仍会报错。

非区域模式下，Q0 各染色体的候选比对共享 `--threads N`：独立任务可并行，相同请求共用经过校验的 PAF。依赖上一轮结果的发现步骤仍按顺序执行。只有能核实作业内存预算时才会并发，否则保留单任务执行。在 Donau 提交时请同时申请 CPU 和内存，不需要增加 CGAT 参数；不能把整台节点的空闲内存当作本作业配额。

计算节点无法访问更新源时，启动会校验本机安装，并在无需下载的情况下对齐 `.lib/`（旧工作区兼容 `.prepare_lib/` 或 `.runtime/prepared/`）。检查失败的详细信息保存在 `.runtime/run_all/update-check.log`；离线启动不表示本机已经是线上最新版本。

`--max-fill <bp>` 设置 Step2 两轮优化补洞的长度上限，默认 `1000000`。已有工作目录可用 `bash "$SERVER/run.sh" -o ./gpm_server --max-fill 2000000` 调整；更换输入或其他准备参数时使用新的输出目录。


完整参数和客户端说明见仓库上一级的 `README_zh.md`。

### 初始参考比对的速度与内存

初始参考比对按 `--ds` 顺序一次运行一份组装，每份使用完整的 `-t` 线程预算，
不超过作业实际可用的核数。这样可以避免多份组装的内存峰值叠加，但不保证每一阶段
都能占满 CPU。续跑会跳过已通过校验的比对；Q0 和后续 LGZ 阶段的调度不变。

新项目全局使用一个 minimap2 种子过滤参数，默认 `-f 0.005`。创建时可用 `-f 0.001`
等值覆盖（长名 `--minimap-filter`）。初始参考比对、超长窗口、组装间比对、自比对、Q0 补证及后续 LGZ 和精修调用的 minimap2 都继承它，其他比对器不变；
超长窗口沿用原始索引算出的实际出现次数阈值。不分物种或参考大小，也不再启动自动选参测速。
过滤可能改变比对及次级命中。已有工作区保留原策略；改变 `-f` 请新建输出目录，而非混用不同参数的结果。
`-K`/`--minimap-batch` 仍只控制初始参考比对的批大小（默认 `1G`），不是内存上限。

新发布的参考 PAF 会附带 `result.alignment.json`，通过输出
哈希绑定实际策略和源比对参数；完整包、无 FASTA 包都将这些记录保存在
`metadata/alignment_provenance.json` 中，不携带私有日志或缓存。
旧结果没有该记录也可正常打包，但不会为其补造策略信息。

大 PAF 审计改用临时磁盘计算精确统计，不再把 64 MiB 当作正式结果的统一上限。
请提供足够的临时空间；审计错误会保留已完成原生工作，供下次续跑。
校准和复核的执行预算仍有限，不通过抽掉记录来让审计通过。

任务停止后，可用 `bash "$SERVER/run.sh" -o ./gpm_server -K 500M`
调整未完成工作的批大小，不重跑校验有效的已完成比对。
旧项目保留原准备默认值；改变 `-f` 时需使用新的输出目录。
后续新增 dataset 的参考比对也继承已保存的过滤和批大小设置。

### 超长序列的初始参考比对

初始参考 `asm10` 比对对短于 **100,000,000 bp** 的查询保留整条比对；达到或超过该长度时，
不论参考有多大，都用 5 Mb 核心窗口和 100 kb 上下文比对，再还原到原始查询坐标。归属有歧义时保留整条复核。
100 Mb 是性能分界，不是 CIGAR 单操作的 268,435,455 bp 编码上限。不影响自比对、组装间比对或 Q0 补证，也无需用户设置新参数。

长序列处理要求 minimap2 `2.31-r1302`；原生分窗投影支持 Linux ARM64，不需要 x86 辅助程序。
旧的置信度恢复路径仍要求包内与本机匹配的辅助程序（Linux x86_64 或 ARM64，兼容 glibc 2.17），
普通比对不需要该辅助程序。不支持的恢复会明确失败，不发布部分结果或伪造 MAPQ。
续跑仅复用校验有效的已完成分组及明确审核过的运行库迁移。

保留原输入和失败日志。停止任务后可用原 `run.sh` 命令或 `run_all.sh` 恢复；
只有来源核验通过的未完成初始参考命令会迁移，并保存回滚日志。兼容且已完成的
参考检查点保留。本地合成控制通过不代表已验收尚未提供的客户完整小麦数据。

### 端粒 / 着丝粒库

v2.0.20 Server 发布包已包含以下注释库；不追溯改变旧版发布包。
流程自动使用 **官方库 + 用户本地库 + 本次 `--tel` / `--cen` 参数**。
显式参数是追加，不覆盖库，也不会自动保存为本地条目。

```bash
bash "$SERVER/library.sh" list                 # 显示官方和本地条目及 note
bash "$SERVER/library.sh" list cen
bash "$SERVER/library.sh" add-tel TTTTAGGG 5 --note "依据：我的文献"
bash "$SERVER/library.sh" add-cen ./my_repeats.fa --note "依据：accession 或 DOI"
bash "$SERVER/library.sh" remove <local_id>   # 使用 list 中显示的本地 ID
```

`--note` 可省略或为空。修改条目时先 remove 再 add；v1 不能删除或停用官方条目。
官方数据位于 `$SERVER/library/`，本地数据位于 `$SERVER/local/library/`；更新不会替换本地部分。
初始 tel 包括 TTTAGGG、TTAGGG、TTAGG，自动检查双链；初始 cen 包括拟南芥 CEN180、
水稻 CentO、玉米 CentC 和人类 α-satellite，只是代表序列，不代表覆盖所有物种。

`--cen` FASTA 名称不再要求染色体前缀；旧 `<chr>_centromere` 名称仍可用，但名称不参与归属。
所有重复序列都搜索各染色体的 assembly。结果为**着丝粒候选区域**，不是功能着丝粒证明，
也不用于分配染色体。`--cen-min-identity` 过滤单个 MUMmer 命中；`--cen-min-len` 过滤合并后
命中实际覆盖总长度（重叠只计一次，间隔不算支持）。v1 内部合并间隔暂定 200 bp，待真实数据验收。
没有命中不等于没有着丝粒。

Prepare 将序列、阈值、全部来源 ID、SHA-256 和 note 固化到项目的 `03_lgz/06_annotations/tel/`、`03_lgz/06_annotations/cen/` 和
`.runtime/metadata/annotation_library_snapshot.json`。续跑只读并校验项目快照，工具/库更新不会让旧项目
自动使用新库；要采用新库需显式重新 prepare，建议使用新输出目录。完整交付包含注释 FASTA；
轻量交付仍排除所有 FASTA，只保留来源快照与校验值。v2.0.20 App 保留来源信息，并将 schema 7 或更早的工作区迁移到 8，以保存 Local View 任务；升级前请备份，不保证旧版 App
能打开迁移后的工作区。源码 review 与自动化测试已通过，不代表全基因组生物学或原生窗口验收已通过。
具体来源与证据边界见 `library/SOURCES.md`。

## DEGAP2.0 与 Server 共用环境

下方手动导出 App `DEGAP-JOBS` 的流程对应已发布旧布局协议。当前源码收集器已将编号工作区的人工候选隔离到 `04_refinement/automatic/degap/06_manual/01_catalog/`，不追加原 LGZ metadata；匹配源码构建的 App 现已按实际 Server 布局解析运行库，并按身份/内容定位种子来源，不猜测便携路径。受控的 App 导出—Server 收集—原 App 导入检查通过，手动编辑的 Final Path 未改变；这不是原生工具验收。迁移清单绑定的旧人工包可接续，不重跑原任务/比对；未知旧结果 ZIP 仍拒绝覆盖。最终验收仍待完成。它与 LGZ 后自动精修及导入各工具新版 App 包是两条不同入口；当前源码的项目级手动精修任务（`refinement_tasks.zip`）请使用下文 `refine.py` 入口。

GPM v2.0.20 附带固定版本的 DEGAP2.0 Server 运行时，以及下文配套的 App 任务卡工作流。
请同时更新 Server 和 App 后使用。

仓库内运行 `bash server/install.sh`，
或在解压后的 Server 包内运行 `bash install.sh`，即可把 GPM 和 DEGAP 依赖一起
安装到 **cgat-server**，无需另建 `degap_env`。安装器可以更新已有的 CGAT 管理环境；
`--check` 会检查外部命令和 Python 模块。
更新已有环境前先停止相关任务。旧安装请先运行新包中的安装器，再更新已安装工具和
项目运行库（新项目为 `.lib/`，旧项目 `.prepare_lib/` 和旧编号工作区 `.runtime/prepared/` 仅作兼容读取/迁移路径），保留原项目及结果，不要删除或重新准备项目。代码更新器不会代替用户安装依赖。
如果旧更新器仍拒绝依赖规格变化，请在已有项目目录中，用**新包的更新器**更新原安装：
`python /path/to/new/GPM_Server/tools/update_server.py /path/to/installed/GPM_Server`。
这样使用新的依赖验证逻辑，保留原安装路径绑定。

App 的“自定义 DEGAP 路径”留空即可使用项目内置工具；Server 项目目录、HiFi/ONT
reads 路径仍需填写实际远端位置。自定义 DEGAP 路径保留在高级设置中。

1. 在目标 Final Path 染色体中导出 **DEGAP-JOBS**。将**整个导出目录**传到 Server，
   包括 `jobs.tsv`、`degap_jobs/*.json`、任务脚本及 `prepare_degap_shared.sh`。
   保留原 App 工作区，回传结果需要其中的导出来源记录。
2. 激活 `cgat-server`，进入导出目录，运行 `bash run_degap_jobs.sh`。
   脚本会准备共享 reads、依次运行任务并收集已完成候选。如需通过调度器提交，
   先运行共享准备脚本，再提交各任务脚本，结束后运行 `bash collect_degap_results.sh`。
3. 收集器为候选生成比对，追加 Server 候选元数据，生成 `degap_results.zip`，并在
   `.run_all/degap-publish-*` 保留回滚备份。暂存过程复用只读输入 FASTA，
   不为每个候选复制完整项目。收集期间不要同时执行其他项目写入操作。
   未完成或失败任务会记录在结果包清单中，不会被当作成功修复。
4. 回到原 App 项目，在 DEGAP 任务卡点击“导入 DEGAP 结果”，选择
   `degap_results.zip`。无需逐个挑选 FASTA、填写染色体或轨道。
   导入内容是**候选序列**，请检查比对后再决定是否采用；导入不覆盖或修改 Final Path。

导入会拒绝外来或过期来源记录、已变化的源对象、校验不一致的结果包，以及与既有导入记录不一致的结果。
后续收集包可以包含先前已导入的任务：记录完全一致的旧结果会跳过，只加入新候选；
仅含已导入任务的包会被拒绝。批量导入失败或取消时，会撤回本批次新导入的候选。修改输入或参数后请重新导出；
旧输出目录属于其他输入时须使用新目录。旧版单任务脚本仍可使用自定义 DEGAP，
但自动打包和关联需要重新导出带来源记录的任务。

维护者：`python3 GPM2.0/scripts/sync-degap-runtime.py` 从父仓库固定的
`DEGAP2.0` 子模块提交生成 `server/tools/degap_core`，`--check` 用于验证。
不要直接编辑生成目录；其中的 `SOURCE.json` 记录上游提交和逐文件 SHA-256。

当前固定版本限制：GapFiller 最大轮数需至少为 1，或留空；TelSeeker 仍支持 0 轮。内置入口会明确拒绝 0 轮 GapFiller，不会擅自修改参数。

### LGZ 后自动精修（当前源码）

提供 `--hifi` 或 `--ont` 时，默认补 gap 工具是 `degap`；project-output v2 工作区首次提供 reads 且未指定工具时，还会启用 DEGAP TelSeeker。新建任务未提供 reads 时只运行 LGZ。已完成的编号 LGZ-only 工作区可以原地追加 reads，不重跑有效的 LGZ/参考比对。

```bash
bash ./gpm_server/run_all.sh --hifi /reads/hifi.fq.gz --ont /reads/ont.fq.gz
bash ./gpm_server/run_all.sh --gap-tools degap,tgsgapcloser,quartet,lrgapcloser
```

四工具从同一 LGZ 基线串行、独立运行；`--gap-tools none` 只关闭本次精修，不需要 `--final-tool`。reads 分配、固定版本/兼容补丁、保存参数替换规则与恢复边界见[完整指南](REFINEMENT_zh.md)。未编号旧目录必须先显式迁移；不要覆盖 prepare 或删除有效结果。

新建作业从 `05_final/results.tsv` 查直接可用的 LGZ/骨架基线（`<out>.lgz.fa`）、Gap 自动精修工具变体（`<out>.<gap_tool>.fa`）、端粒自动精修工具变体（`<out>.tel-<parent>-<tel_tool>.fa`）以及带快照的手动批次 FASTA（`<out>.manual-<batch16>.fa`），详情见 `06_report/report.html`。`07_delivery/` 发布一对统一项目 Full/Light（`gpm_grt_app_project_v2`）与一份覆盖 Gap + 端粒自动精修的累计自动补丁（`<out>.auto.patch.zip`，schema v2；新任务不再公开生成独立的 `.telomere.<batch>.zip`，旧版 v1 仍保持兼容）。补跑自动精修时同步更新这对包与统一补丁，导入项目包无需事先挑选单一工具版本。

### 项目级手动精修（当前源码）

对于匹配新版 App 导出的项目级手动精修任务包（`refinement_tasks.zip`，schema v3 支持单批次混合 Gap 与多工具端粒任务），从对应 Server 工作区根目录执行：

```bash
python .lib/tools/refine.py refinement_tasks.zip
# 可选：按需覆盖 HiFi / ONT reads（可重复传入）；默认直接校验、准备并执行。
python .lib/tools/refine.py refinement_tasks.zip --hifi /reads/hifi.fq.gz --ont /reads/ont.fq.gz
# 高级选项：仅校验并准备局部输入，不运行原生工具。
python .lib/tools/refine.py refinement_tasks.zip --prepare-only
```

新项目公开运行时目录为 `.lib/`，旧项目 `.prepare_lib/` 与旧版编号工作区的 `.runtime/prepared/` 仅作为兼容读取/迁移路径。`~/bin/refine.py` 也可作为全局入口，但严格遵循当前项目运行时优先（先 `.lib/`，再兼容旧 `.prepare_lib/` 或 `.runtime/prepared/`），不混用不同项目的运行时版本。

手动批次报告在 `04_refinement/manual/<批次完整摘要>/03_report/`。使用带快照的新任务包时，`05_final/<out>.manual-<批次前16位>.fa` 可直接使用；单份 v3 手动批次补丁 `07_delivery/manual/<out>.manual-<批次前16位>.patch.zip` 用于在原 App 项目的 **精修** 面板导回，不重打项目 Full/Light。无完整快照的历史任务只返回局部补丁。按规范策略 `locus-priority-v2`，单批次同时支持 Gap（`degap`、`tgsgapcloser`、`quartet`、`lrgapcloser`）与多工具端粒（`degap`、`teloclip`、`telocomp`）：完整闭合 / 经验证延伸优先，平局顺序为 Gap `degap > tgsgapcloser > quartet > lrgapcloser`、端粒 `degap > teloclip > telocomp`。

### 端粒精修（统一 Gap + 端粒交付）

新建项目时提供 HiFi 或 ONT reads，或首次向仅做过 LGZ 的 project-output v2 工作区追加 reads（如 `bash run.sh -o JOB --hifi reads.fq.gz`），若不指定两类工具，默认先运行 DEGAP GapFiller，再运行 DEGAP TelSeeker。要跳过端粒精修，请用 `-tt none`；如果在添加 reads 之前已明确禁用，之后可用 `-tt degap` 启用。仅用 `-o JOB` 续跑不会启用新工具；已配置为仅补 gap 的项目，即使再次传入 reads，也不会自动启用端粒精修。`--gap-tools` / `-gt`（兼容 `--gapfill-tools`）和 `--telomere-tools` / `-tt`（兼容 `--tel-tools`）都接受 `all`、`none` 或逗号分隔的工具名。有 reads 时，两者默认都是 `degap`：`-gt degap` 选用 GapFiller，`-tt degap` 选用 TelSeeker；`-tt telseeker` 仅保留为 `degap` 的静默兼容别名。未启用过端粒步骤的项目仅显式选择 gap 工具时仍只补 gap。`--tel MOTIF MIN_REPEAT` 设置 LGZ 端粒基序，不是选择工具。

```bash
bash run.sh -o JOB --hifi hifi.fq.gz -gt all -tt degap,teloclip,telocomp
bash run.sh -o JOB -gt none -tt degap   # 直接从 LGZ 做端粒精修
bash install.sh --telomere-tools all        # 显式安装缺少的运行环境
```

本次成功发布的 gap 结果中，先选完全闭合 gap 最多的，再看已接受编辑数，仍相同时按 `locus-priority-v2` 顺序（`degap > tgsgapcloser > quartet > lrgapcloser`）排序。所有端粒工具在同一输入上独立比较。未要求补 gap 或已确认没有 gap 时使用 LGZ；要求的 gap 工具全部失败则报告 `blocked_parent`，不使用旧结果。没有唯一受支持基序时记录跳过，不把它算作回收率零。只交付经过独立末端基序验证的新增序列，保留输入基因组的全部原始碱基；对于 `DEGAP TelSeeker` 的 `assembled_telomere` 模式，准入校验会从经 SHA-256 校验的家族回执产物中绑定并认证胜出轮次的 `used_reads`。阳性信号不等于已达到 T2T。

新的 Server 结果使用 `tel-<parent>-degap`（例如 `tel-lgz-degap` 或 `tel-degap-degap`）；已发布的 `tel-<parent>-telseeker` 文件保留原名，仍可校验。更新 Server 后，若运行环境锁文件已变更，请用上面的安装命令刷新端粒工具环境。

到 `05_final/results.tsv` 查找基因组，到 `06_report/04_telomere/<batch>/` 查看逐末端比较。在 project-output v2（`gpm_grt_app_project_v2`）中，自动端粒版本采用可逆的锚点相对合成，与 Gap 自动精修一并打包进项目 Full/Light 及单份 `07_delivery/<prefix>.auto.patch.zip`（schema v2）；新任务不再公开生成独立的 `07_delivery/<prefix>.telomere.<batch>.zip`（旧版 v1 仍保持兼容）。独立重放可用 `python3 tools/post_lgz_telomere_refinement.py --server-dir JOB --baseline gap:degap -tt degap`；公开启动命令自动选择输入。
