# GPM2.0

**中文** | [English](README.md)

自动修复引擎 **LGZ** 的全称是 **Linking Inter-assembly Units for Genome Zipping**。

Server 实现与新脚本名称使用 `lgz_*`。已有 `grt_*` Python 导入、生成脚本入口及 `--grt-*` 参数继续作为兼容别名，命名别名保留 LGZ 持久化阶段 ID；独立的编号布局和精修包协议变化见下文。 本命名迁移适用于当前源码；在对应 Server 源码附件刷新前，较早发布的安装目录仍应使用旧名称。详见[Server 命名兼容说明](docs/lgz-server-implementation.md)。

GPM2.0 将多种 de novo 组装结果统一到以参考基因组为锚点的流程中，用于导入、浏览、轻量编辑和 Final Path 导出。

统一 Gap + 端粒自动与手动精修（`gpm_grt_app_project_v2`、`locus-priority-v2`）、自备骨架入口（`-b` / `--backbone`）、编号结果目录与旧工作区迁移见[精修指南](server/REFINEMENT_zh.md)与[服务端手册](server/README_zh.md)。

## 项目架构

| 组件 | 运行平台 | 核心职责 |
| --- | --- | --- |
| **GPM2.0 服务端** | Linux | 支持参考引导 LGZ（`--ref` + `--ds`）与自备骨架入口（`-b` / `--backbone`，含或不含 `--ds`）、可选 Gap + 端粒自动精修（`-gt` / `-tt`）、`05_final/` 直接 FASTA、`06_report/report.html` 报告与 `07_delivery/` 统一 Full / Light 及 `.auto.patch.zip` 交付包。 |
| **GPM2.0 桌面端** | Windows / macOS | 导入交付包，展示交付/入口/精修标识与数据集角色（自备骨架项目显示“初始骨架”），提供带端粒/着丝粒标记的 **Preview**、**Assembly** 与 **Subview** 检查、统一 Gap + 端粒 **精修** 切换与手动精修队列（`refinement_tasks.zip`）、**Final Path** 编辑与导出。 |

`win-x86`、`win-arm64`、`mac-x86`、`mac-arm64` 安装包可通过 [官方文档站直连下载](https://riceome.hzau.edu.cn/cgat/zh/downloads) 或 [GitHub Releases](https://github.com/Jianwei-Zhang/CGAT/releases) 获取。开发和发布检查见[质量门禁](QUALITY_zh.md)。

## 服务端流程

![GPM 服务端流程](app/readme-assets/serve_pipeline_zh.png)

### 1. 下载工具并创建环境

在 Linux 服务端执行以下命令，优先从[官网](https://riceome.hzau.edu.cn/cgat/zh/downloads)下载 Server 工具包，失败时回退 [Release v2.0.23](https://github.com/Jianwei-Zhang/CGAT/releases/tag/v2.0.23)，校验后解压安装：

新安装默认使用 `~/bin/GPM_Server`，已有安装保留原路径。以下子 shell 不会改变当前工作目录，项目结果仍写入当前工作目录。若不使用 AI，可直接按下列命令安装；AI 安装提示词见[Server README](server/README_zh.md#给-ai-agent-的安装提示词)。

```bash
SERVER="$HOME/bin/GPM_Server"  # 可改为自定义路径；已有安装不要覆盖
(
  set -euo pipefail
  mkdir -p "$(dirname "$SERVER")"
  mkdir "$SERVER"
  cd "$SERVER"
  archive=GPM_Server_2.0.23_source.tar.gz
  curl -fL --connect-timeout 8 --max-time 60 -o "$archive" \
    "https://riceome.hzau.edu.cn/cgat/downloads/v2.0.23/$archive" ||
    curl -fL --connect-timeout 8 --max-time 60 -o "$archive" \
      "https://github.com/Jianwei-Zhang/CGAT/releases/download/v2.0.23/$archive"
  curl -fL --connect-timeout 8 --max-time 30 -o SHA256SUMS \
    https://riceome.hzau.edu.cn/cgat/downloads/v2.0.23/SHA256SUMS ||
    curl -fL --connect-timeout 8 --max-time 30 \
      https://api.github.com/repos/Jianwei-Zhang/CGAT/releases/tags/v2.0.23 |
      python3 -c 'import json,sys; r=json.load(sys.stdin); print("\n".join(a["digest"].removeprefix("sha256:")+"  "+a["name"] for a in r["assets"] if a["name"].endswith("_source.tar.gz")))' > SHA256SUMS
  grep "  $archive$" SHA256SUMS | sha256sum -c -
  tar -xzf "$archive" --strip-components=1
  bash ./install.sh
)
```

脚本会复用 `mamba`、`micromamba` 或 `conda`；均不存在时，为当前用户无 sudo 安装 micromamba。也可用 `--manager conda|mamba|micromamba` 明确选择。安装结束显示 `GPM Server installation: READY` 后，按脚本打印的命令激活环境，例如：

```bash
micromamba activate cgat-server
```

随时可以只检查、不修改环境：

```bash
bash "$SERVER/install.sh" --check
```

再次运行 `install.sh` 会校验托管环境，仅在依赖配置变化时更新；原 `env.sh` 入口继续兼容。`SERVER` 保存工具的实际路径；计算命令在项目工作目录执行，避免将结果写入 `~/bin/`。使用仓库源码时，将 `SERVER` 设为 `GPM2.0/server/` 的绝对路径。更多说明见[服务端快速入门](server/README_zh.md)。

| 用途 | 安装或要求的命令 |
| --- | --- |
| 核心流程 | `python3`、`samtools`、`zip`、`gzip` |
| LGZ Final Path | `minimap2`、`nucmer`、`delta-filter`、`show-coords` |
| 可选 LGZ 后 Gap + 端粒精修 | 共享 Server 环境内附固定版本 DEGAP2.0 及 Gap（`tgsgapcloser`、`quartet`、`lrgapcloser`）与端粒（`teloclip`、`telocomp`）工具运行环境；通过 `--hifi` 和/或 `--ont` 启用 |
| 旧工作区 reads 质控 | 保存的 QC 配方仍使用 `meryl`、`merqury.sh`，完整 QC 还需 CRAQ |

执行 `run.sh` 时保持该环境已激活。

#### 更新 Server tools、skill 与当前项目运行库

在项目目录或子目录执行同一个入口（自定义安装请使用实际路径）：

```bash
bash ~/bin/GPM_Server/update.sh
```

此入口要求工具包包含 `update.sh`；旧包缺少该脚本时不要直接覆盖安装，先按 Server/skill 更新说明完成一次性接入。

检查和下载优先使用[官网](https://riceome.hzau.edu.cn/cgat/zh/downloads)，失败时回退 GitHub Release。tools 和 skill 使用同一发布源码包。
全部最新且一致时直接告知；否则列出变更、备份原文件后直接更新，不再询问 Y/N，
支持关闭标准输入，无需额外参数。旧安装自身的 updater 在首次升级时仍可能询问一次。
新版 `run.sh` 和新生成的 `run_all.sh` 在分析前检查更新；离线时也可从校验通过的
本地工具同步已停止的工作区运行库。
在项目内执行会同时对齐 `.prepare_lib/`；不在项目内则不扫描其他项目。
保留 skill `local/`、实际路径、日志、结果、缓存与依赖环境，不自动重跑分析。
更新前停止所有受影响任务（含其他节点），失败可用备份回滚。
遇到 Step2 `missing its output gap interval` 时，先同时更新工具和受影响工作区运行库，再恢复运行；保留日志、结果与原始比对缓存。
旧安装首次接入和限制见[Server 更新说明](server/README_zh.md#更新工具skill-与项目运行库)。

### 2. 运行完整流程

GPM2.0 服务端支持三种入口模式：

- **模式 A（参考引导 LGZ）**：`--ref` + `--ds` 以参考基因组构建染色体并运行 LGZ，提供 `--hifi` / `--ont` 时自动衔接待选 Gap + 端粒精修。
- **模式 B（自备骨架 + 供体 LGZ）**：`-b` / `--backbone <chr.fa>` + `--ds` 以预先筛选好的染色体 FASTA 为固定工作骨架，利用显式 `--ds` 供体执行 LGZ 及可选 Gap + 端粒精修（默认 `self_backbone`，也可附加 `--ref` 作为外部比较参考）。
- **模式 C（自备骨架直通，不运行 LGZ）**：`-b` / `--backbone <chr.fa>` 且不传 `--ds`（必须提供 `--hifi` 和/或 `--ont`，禁止 `--max-fill`），完全跳过 Q0 与 LGZ，直接在自备骨架上运行 Gap + 端粒精修。

模式 A 显式指定输出目录的最简示例：

```bash
bash "$SERVER/run.sh" \
  --ref /path/to/rice_IRGSP_1_0.fa \
  --ds /path/to/hifiasm.fa \
  --ds /path/to/flye.fa \
  --ds /path/to/canu2.fa \
  -o ./gpm_server \
  -t 10
```

模式 B / 模式 C 示例：

```bash
# 模式 B：预筛染色体 FASTA + 显式供体组装（可选附加外部比较参考 --ref）
bash "$SERVER/run.sh" -o ./draft_donors -b /path/to/chromosomes.fa --ds /path/to/donor.fa --ref /path/to/external.fa -t 10

# 模式 C：直接在预筛染色体上执行 Gap + 端粒精修（无 --ds，完全跳过 Q0 与 LGZ）
bash "$SERVER/run.sh" -o ./draft_reads -b /path/to/chromosomes.fa --hifi /path/to/hifi.fq.gz -gt all -tt all -t 10
```

`--ref` 和 `--ds` 均支持 `<名称> <fasta>` 与仅传 `<fasta>` 两种写法。省略名称时，会从 FASTA 文件名自动推导：不区分大小写地移除 `.gz` 及一个 `.fa`、`.fasta` 或 `.fna` 后缀；名称中除字母、数字、点、下划线和连字符以外的连续字符会替换为 `_`。例如 `/data/primary assembly.fa.gz` 会得到名称 `primary_assembly`；需要其他名称时仍可使用原有显式写法。

准备模式 A 工作目录时，第一个 `--ds` 作为主组装（primary dataset），其余 `--ds` 作为辅助组装（auxiliary datasets）；这些角色用于本次 LGZ 计算并保持不变。使用 `-b` / `--backbone <chr.fa>` 时，FASTA 中的每条记录按原始顺序直接作为目标染色体（不提供 `--backbone-chrs`、`--backbone-min-len` 或 `--use-unplaced-lgz` 参数），显式 `--ds` 仅作为供体组装。支持普通或 gzip 压缩的 `.fa`、`.fasta`、`.fna` 输入。生成的 `add_dataset.sh` 同样支持名称可省略的 `--ds` 写法。

#### 通用参数

| 参数 | 必填 / 默认值 | 说明 |
| --- | --- | --- |
| `--ref [<名称>] <fasta>` | 模式 A 必填；模式 B/C 可选 | 参考基因组 FASTA（模式 A 作为工作坐标系；模式 B/C 仅作外部比较参考）。 |
| `--ds [<名称>] <fasta>` | 模式 A 必填；模式 B 可选供体 | 组装数据集；省略名称时从文件名自动推导。模式 A 第一个为主组装；模式 B 仅作为显式供体；模式 C 不传。 |
| `-b, --backbone <chr.fa>` | 模式 B/C 专用（单次） | 预先筛好的染色体级 FASTA（配合 `--ds` 为模式 B，不传 `--ds` 且配 reads 为模式 C）。 |
| `-o, --out <目录>` | `./gpm_server` | 服务端工作目录及生成脚本的位置。 |
| `-s, --score <0-100>` | `60` | 染色体分配的最小覆盖率百分比。 |
| `-t, --threads <数量>` | `10` | 比对及可选 LGZ 后精修工具共享的总线程预算；旧工作区 QC 也遵守此预算。 |
| `--skip-self` | 关闭 | 跳过同 dataset 自比对；同 dataset Subview 将不可用。 |
| `--tel <motif> <次数>` | 可追加，可重复 | 在自动启用的官方库 + 本地库之外，追加本次端粒规则（不用于选择端粒精修工具）。 |
| `--cen <fasta>` | 可追加 | 追加本次着丝粒相关重复序列；FASTA 名称不绑定染色体。 |
| `--cen-min-len <bp>` | `10000` | 合并后着丝粒候选区域的最小命中覆盖长度，不计间隔。 |
| `--cen-min-identity <百分比>` | `80` | 单个着丝粒重复命中的最小一致性百分比。 |
| `--hifi <文件...>` | 可选，可重复 | Gap + 端粒自动精修用的 HiFi reads；不启用旧前置 QC，保留独立 LGZ 基线。 |
| `--ont <文件...>` | 可选，可重复 | ONT reads；可以单独使用，也可与 `--hifi` 同时提供。 |
| `-gt, --gap-tools <列表>` | 有 reads 时默认 `degap` | Gap 精修工具（兼容别名 `--gapfill-tools`）：`degap`、`tgsgapcloser`、`quartet`、`lrgapcloser`、`all` 或 `none`。 |
| `-tt, --telomere-tools <列表>` | 首次提供 reads 默认 `degap` | 端粒精修工具（兼容别名 `--tel-tools`）：`degap`、`teloclip`、`telocomp`、`all` 或 `none`（`telseeker` 保留为 `degap` 的静默兼容别名）。新建任务或首次向 `lgz-only` project-output v2 工作区追加 reads 且未显式指定 `-gt`/`-tt` 时，默认同时启用 Gap + 端粒精修（`degap`）。 |
| `--lgz-qc-memory-gb <数量>` | `80` | 旧工作区 reads 质控的内存上限。 |
| `--lgz-kmer-size <数量>` | `21` | 旧 reads QC 的 k-mer 大小；新 DEGAP 任务不使用。 |
| `--max-fill <bp>` | `1000000` | Step2 两轮优化补洞的长度上限；恢复时可修改（仅模式 A/B；模式 C 禁止）。 |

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

Prepare 将序列、阈值、全部来源 ID、SHA-256 和 note 固化到项目的 `tel/`、`cen/` 和
`metadata/annotation_library_snapshot.json`。续跑只读并校验项目快照，工具/库更新不会让旧项目
自动使用新库；要采用新库需显式重新 prepare，建议使用新输出目录。完整交付包含注释 FASTA；
轻量交付仍排除所有 FASTA，只保留来源快照与校验值。v2.0.20 App 保留来源信息，并将 schema 7 或更早的工作区迁移到 8，以保存 Local View 任务；升级前请备份，不保证旧版 App
能打开迁移后的工作区。源码 review 与自动化测试已通过，不代表全基因组生物学或原生窗口验收已通过。
具体来源与证据边界见 `server/library/SOURCES.md`。

#### 比对引擎专属参数

| 引擎 | 参数 | 可选值 / 默认值 |
| --- | --- | --- |
| `minimap2` | `--minimap-preset` | `asm10` 或 `asm5`；默认 `asm10` |
| `minimap2` | `-K, --minimap-batch <bases>` | 初始参考比对的 query 批大小：默认 `1G`；内存不足可尝试 `500M`。不是内存上限。 |
| `minimap2` | `-f, --minimap-filter <fraction>` | 新项目全局默认 `0.005`（不再执行自动校准）；显式覆盖可能改变比对与次级命中。 |

GPM Server 的全基因组/成对比对使用 Minimap2，cen 重复扫描使用 MUMmer4。BLASTN 与 Winnowmap 的全基因组运行无法满足当前流程的时间和内存要求，因此不再提供这两个引擎。LGZ 计算始终从 `PATH` 解析 `minimap2` 和 MUMmer4 命令。

### 3. 恢复与监控

```bash
bash "$SERVER/run.sh" -o ./gpm_server
```

当前源码串行执行计划并在复用前核对 checkpoint。普通科学阶段失败会停止后续分析；精修工具独立失败，其他成功工具及 LGZ 基线仍可交付，但总退出码非零。`--out` 中的编号结果和交付位置为：

| 结果 / 交付 | 路径与用途 |
| --- | --- |
| LGZ / 骨架基线 | `05_final/<out>.lgz.fa`；不被后续精修覆盖。 |
| Gap 与端粒结果 | `05_final/<out>.<gap_tool>.fa`、`05_final/<out>.tel-<parent>-<tel_tool>.fa` 与 `05_final/<out>.manual-<batch16>.fa`；`05_final/results.tsv` 列出全部已发布的 FASTA。 |
| Full / Light 与自动补丁 | `07_delivery/` 中发布一对项目包（`<out>.full.<fmt>`、`<out>.light.<fmt>`）与一份统一 Gap + 端粒自动补丁（`<out>.auto.patch.zip`，schema v2 / `gpm_grt_app_project_v2`）。新任务不再公开生成独立的 `.telomere.<batch>.zip`（旧版 v1 仍保持兼容）。手动批次发布 `07_delivery/manual/<out>.manual-<batch16>.patch.zip`（v3）。 |
| 报告入口 | `06_report/report.html` 总览 → `01_lgz` 过程报告、`02_refinement/<工具>/report.html`、`04_telomere/<batch>/`、job 诊断及 `03_comparison/<batch>/`。 |

已有编号任务保留原来的逐工具目录。默认 pigz 多线程 `tar.gz`，`--archive-format zip` 改用 ZIP。不再向输出目录旁边散放新交付文件，也不递归打包 `07_delivery`。只运行 LGZ 或仅存在工具目录不能声明本次精修成功。

LGZ 过程报告会保留失败、中断、未执行阶段及显式缓存记录，历史在 `.runtime/history/reports/`；完整日志在 `.runtime/logs/run_all.log`。其独立报告目录可复制后运行 `python3 /path/to/report/render_report.py` 离线重建，详见[报告格式与边界](server/REPORT.md)。精修报告使用自己的全部原始 gap 分母，不用 LGZ 过程报告的 ≥100 N 统计阈值替代；打开 `06_report/report.html` 查看精修状态、失败原因及诊断。固定版本 DEGAP 的交互报告已在工作区和解压后的 Full/Light 包中验证可离线浏览。参数保存/替换、固定版本、逐工具读取策略、真实最终路径和迁移命令见[精修使用指南](server/REFINEMENT_zh.md)。

首次 `run.sh` 会自动准备并运行完整流程；恢复时重复原命令，或仅指定 `-o`。原有 `prepare.sh` 和生成的 `run_all.sh` 仍兼容。旧作业停止后，可用 `bash "$SERVER/run.sh" -o ./gpm_server --threads 64` 调整线程预算，也可修改 `--lgz-qc-memory-gb`。已完成且校验有效的工作会复用；省略资源参数时沿用上次生效值。恢复前需申请相应调度资源，这些参数不会在线调整正在运行的作业。生成的 `run_all.sh` 会继承已保存的预算，但不新增资源参数入口；仍不支持 `--from`、`--until` 或 `--stage` 覆盖。

```bash
tail -F ./gpm_server/.runtime/logs/progress.log
```

runner 默认输出精简进度，`.runtime/logs/progress.log` 保存相同的纯文本展示，
`.runtime/logs/run_all.log` 保留完整诊断。自动颜色仅用于交互输出，Slurm 日志保持纯文本。
可用只读查看器彩色监控；加 `--detailed` 切换为完整日志：

```bash
python3 "$SERVER/tools/view_run_log.py" --server-dir ./gpm_server --follow
```

`report/report.html` 继续接收原始事件及诊断输出，不使用精简后的显示内容。
详见 [日志控制与兼容说明](server/README_zh.md#进度日志与终端颜色)。
不要更新正在运行作业的工具或内嵌运行库。

当前单元状态写入 `gpm_server/logs/status.tsv`。同一工作目录同时只允许一个 runner。

### 4. 追加数据与重新打包

向已有桌面端工作区/项目追加一个 dataset：

```bash
bash ./gpm_server/add_dataset.sh \
  --ds ds4_name /path/to/ds4.fa \
  -o ./gpm_server/add_ds4_name.zip
```

新数据集会合并进服务端工作目录，但不参与已经完成的 LGZ 计算，也不会改写预计算的 Final Path；其 contig 仍可在 App 中手工编辑。

初次 `run_all.sh` 已自动生成两种交付包。仅在后续执行 `add_dataset.sh`、`add_ctg.sh` 等操作后按需重新打包：

```bash
bash ./gpm_server/package_full_zip.sh
bash ./gpm_server/package_light_zip.sh
```

新建桌面端工作区或完整重新导入时使用重新生成的完整包；追加包只用于已有工作区/项目。

## 桌面端 App

### 安装与导入

从 [GitHub Releases](https://github.com/Jianwei-Zhang/CGAT/releases) 下载与客户端架构匹配的安装包，然后导入任一服务端交付包。

macOS App 使用 ad-hoc 签名，未经 Apple 公证。请先将 `GPM2.0.app` 拖入 `/Applications` 再打开。如果 macOS 阻止首次启动，请进入 **系统设置 -> 隐私与安全性** 并选择 **仍要打开**。如果该控件不可用，仅对从本项目官方 GitHub Release 下载的 App 执行：

```bash
xattr -dr com.apple.quarantine /Applications/GPM2.0.app
```

交付包保留 LGZ 计算时确定的主组装与辅助组装角色，并直接载入服务端预计算的 Final Path。项目级路径仍可编辑，并可继续进入 DEGAP 或导出流程。

### 桌面端核心工作流

| 工作区模块 | 功能说明 |
| --- | --- |
| **1. 项目导入、数据集表与统一精修** | 导入 Full / Light 交付包或 `1_MH63.light.tar.gz`，在首页右侧查看交付/入口/精修状态标识（`Full` / `Light`、`参考引导 · LGZ` / `自备骨架 · LGZ` / `自备骨架直通（未运行 LGZ）`、`LGZ-only` / `自动精修 · Gap + Tel`、`待补齐序列`、`Reads QC`），汇总查看数据集（自备骨架包角色显示为“初始骨架”）的序列数、总长度、N50 与 N90，查看骨架对比视图，并在统一 **精修** 面板切换 Gap + 端粒自动精修、预览并应用变更或导入补丁。 |
| **2. Preview（来源总览）** | 全局浏览各染色体 Final Path 的来源数据集分布、剩余 Gap 位置以及端粒/着丝粒标记，快速定位待复核染色体。 |
| **3. Assembly 与 Subview** | 在染色体尺度检查共线性比对色带与端粒/着丝粒标记、调整筛选条件、移动/翻转/隐藏/镜像 contig，并在 Subview（Local View）中放大核对局部成对比对与锚点证据。 |
| **4. Final Path 编辑与导出** | 编辑染色体片段顺序与方向（含端粒/着丝粒标记、按染色体一键恢复服务端预计算基线及 Final Path 日志贡献表），在统一 `1 行 = 1 (位点 × 工具)` 精修队列登记并**导出精修任务**（`refinement_tasks.zip` v3，支持混合 Gap + 多工具端粒任务，配合 `refine.py`）或**旧版 DEGAP-JOBS（脚本包）**，或导出 PNG、TSV、日志、AGP 与 FASTA。 |

**组装结构导出：** 有源序列时，Home 和装配页一起写出 `<名称>.agp` 和 `<名称>.components.fa`。AGP 第 6 列与 FASTA 标题的首字段一致（`原ContigID__原数据集名`）。每条被引用的组件只写一次，保留完整正向序列，截取范围和方向由 AGP 指定；名称如需转义，FASTA 标题的描述中保留原名。“组装序列”另行导出拼好的染色体。Light 项目提供“仅 AGP”，沿用原组件 ID，遇到重名歧义会报错。路径若全是 gap，则没有组件 FASTA。

### 应用内更新（已启用更新的构建）

以下流程适用于已启用签名更新的构建；不含更新模块的旧版本仍需手动安装一次首个支持更新的版本。

- 在设置面板底部打开 **App 设置 → 应用更新**，查看当前版本并点击 **检查更新**。App 也会在后台检查，发现新版后弹窗提醒。
- 更新清单、更新说明和更新包均 **优先使用 docs 下载源，失败时回退 GitHub Releases**。docs 若返回有效但尚未同步的旧清单，不会额外查询 GitHub。
- 更新弹窗跟随 App 当前语言、主题和字号，只加载所选语言的更新说明。勾选 **24 小时内不再提醒** 后，重启 App 仍不自动提醒；手动检查不受影响。
- 在 App 内依次点击 **下载更新**、**安装并重启**，无需跳转下载网页，也无需手动寻找和执行安装包；系统仍可能要求安装权限确认。
- 安装前必须通过更新包校验并成功保存项目状态。正在执行的任务需先完成，保存失败会停止安装。此操作只更新桌面 App，不更新远端 Server 工具或工作目录。

### 项目数据集表格与交付包标识

项目页右侧头部直接展示紧凑的交付包标识：载荷类型（`Full` / `Light`）、入口模式（`参考引导 · LGZ`、`自备骨架 · LGZ`、`自备骨架直通（未运行 LGZ）` 或 `本地组装`）、自动精修范围（`LGZ-only`、`自动精修 · Gap + Tel`、`自动精修 · Gap` 或 `自动精修 · Tel`）、Light 包序列补齐提示（`待补齐序列 (n)`），以及旧工作区的 `Reads QC · 已启用`。

项目数据集表汇总参考（自备骨架包中角色显示为 **初始骨架**）、主组装、辅助组装及派生数据集的序列数、总长度、N50、N90。统计包含全部序列，不按 N 拆分，也不受组装视图中 contig 移动或隐藏的影响；Light 轻量包同样支持。

可编辑显示名称和备注，原始标识、文件名和序列名保持不变。

### 从 Light 轻量包导出 Final Path FASTA

先在 App 中导出 Final Path TSV，再将 TSV 放回保留原始 FASTA 的服务器：

```bash
bash "$SERVER/export_final_path_fasta.sh" \
  --tsv /path/to/project_Chr01_path.tsv \
  --gpm_server ./gpm_server \
  -o /path/to/project_Chr01_path.fa
```

`gpm_server/` 内生成的 helper 会自动识别工作目录：

```bash
bash ./gpm_server/export_final_path_fasta.sh \
  --tsv /path/to/project_Chr01_path.tsv \
  -o /path/to/project_Chr01_path.fa
```

GPM v2.0.20 在 Server 中附带固定版本的 DEGAP2.0，与 GPM 共用 `cgat-server` 环境，并提供配套的 App 任务卡工作流。App 的自定义 DEGAP 路径留空即可。导出任务后在 Server 执行 `bash run_degap_jobs.sh`，再通过“导入 DEGAP 结果”导入 `degap_results.zip`；结果作为候选加入，不改变 Final Path。调度器、旧项目更新和来源校验说明见 Server 指南。

当前 `master` 源码已将自动与手动 Gap + 端粒精修统一至 `gpm_grt_app_project_v2` 契约与 `locus-priority-v2` 策略（Gap 优先级 `degap > tgsgapcloser > quartet > lrgapcloser`；端粒优先级 `degap > teloclip > telocomp`，采用可逆的锚点相对端粒合成）：

- **项目页 → 精修**：勾选或取消 Gap 与端粒自动工具并实时预览差异（**应用选择** / **锁定此候选** / **撤销位点** / **恢复按优先级**），查看自备骨架包的骨架对比视图，并通过右上角入口导入统一自动补丁 `<prefix>.auto.patch.zip`（v2，支持 Light 包序列补齐）或手动批次补丁 `<prefix>.manual-<batch16>.patch.zip`（v3）。
- **装配页 → 精修任务**：采用统一 `1 行 = 1 (位点 × 工具)` 列表并带左侧 `Gap` / `左端粒` / `右端粒` 徽章，界面工具名对称显示为 `DEGAP GapFiller` 与 `DEGAP TelSeeker`（服务端命令行参数仍为 `-gt degap` / `-tt degap`），Gap（`DEGAP GapFiller`、`TGS-GapCloser`、`quarTeT`、`LR_Gapcloser`）与端粒（`DEGAP TelSeeker`、`Teloclip`、`TeloComp`）均支持多工具选择；顶部共享单个端粒 Motif 输入框并自动提示 SQLite `telomere_rule` 中的项目默认基序。
- **服务端手动运行**：在对应工作区执行 `python .lib/tools/refine.py refinement_tasks.zip`（报告位于 `04_refinement/manual/<batch_sha256>/03_report/` 与 `06_report/report.html`，HTML 不暴露私有 reads 路径；直接全基因组 FASTA 位于 `05_final/<prefix>.manual-<batch16>.fa`，单份 v3 补丁位于 `07_delivery/manual/<prefix>.manual-<batch16>.patch.zip`）。详见 [server/REFINEMENT_zh.md](server/REFINEMENT_zh.md)。
