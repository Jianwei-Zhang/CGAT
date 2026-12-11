# <img src="GPM2.0/app/readme-assets/cgat-logo.svg" alt="CGAT 标志" width="40" height="40" align="absmiddle"> CGAT — 完整基因组组装工具集

[English](README.md) | **中文**

[![CGAT Docs](https://img.shields.io/badge/在线文档与直连下载-riceome.hzau.edu.cn-0f766e)](https://riceome.hzau.edu.cn/cgat/zh/)
[![GitHub Releases](https://img.shields.io/badge/Releases-v2.0.26-2563eb)](https://github.com/Jianwei-Zhang/CGAT/releases)

**CGAT（Complete Genome Assembly Toolkit）** 是面向染色体级基因组组装、多组装共线性复核与长读段定点精修的一体化工具集。它将 Linux 服务端的高通量比对与自动修复（**GPM2.0 服务端**）、Windows / macOS 桌面端的交互式证据检查与路径编辑（**GPM2.0 桌面端**），以及基于 HiFi / ONT 长读段的缺口补洞与端粒延伸（**DEGAP2.0**）紧密衔接在一起。

<img src="GPM2.0/app/readme-assets/cgat-main-figure.svg" alt="CGAT 工作流总览" width="100%">

统一 Gap + 端粒精修流程、自备骨架入口（`-b` / `--backbone`）、编号结果目录与旧工作区迁移见[精修指南](GPM2.0/server/REFINEMENT_zh.md)与[服务端手册](GPM2.0/server/README_zh.md)。

---

## 核心组件

| 组件 | 运行平台 | 核心职责 | 文档入口 |
| --- | --- | --- | --- |
| **GPM2.0 服务端** | Linux | 支持参考引导 LGZ（`--ref` + `--ds`）与自备骨架入口（`-b` / `--backbone`，含或不含 `--ds`），可选 Gap + 端粒自动精修（`-gt` / `-tt`），在 `05_final/` 输出直接 FASTA，在 `06_report/report.html` 生成自包含报告，在 `07_delivery/` 产出统一 `Full` / `Light` 交付包与 `<prefix>.auto.patch.zip`。 | [GPM2.0 指南](GPM2.0/README_zh.md) · [服务端手册](GPM2.0/server/README_zh.md) |
| **GPM2.0 桌面端** | Windows / macOS | 导入服务端交付包，查看交付/入口/精修标识徽章，提供染色体级 **Preview** 来源总览、带端粒/着丝粒标记的 **Assembly** 与 **Subview** 比对、统一 Gap + 端粒 **精修** 切换与手动精修队列（`refinement_tasks.zip`）、**Final Path** 编辑及多格式导出。 | [GPM2.0 指南](GPM2.0/README_zh.md#桌面端-app) · [在线文档](https://riceome.hzau.edu.cn/cgat/zh/guide/getting-started) |
| **DEGAP2.0** | Linux | 利用 HiFi 和/或 ONT 长读段进行局部缺口补洞（GapFiller）、contig 连接（CtgLinker）与染色体端粒延伸（TelSeeker）。 | [DEGAP2.0 指南](DEGAP2.0/README.md) · [在线文档](https://riceome.hzau.edu.cn/cgat/zh/guide/degap) |

---

## 快速开始

### 1. 在 Linux 运行 GPM2.0 服务端

下载并安装 `GPM_Server` 至 `~/bin/GPM_Server`（优先使用国内文档站直连下载，失败时自动回退 GitHub Release），随后在项目目录下运行完整流程：

```bash
# 下载、解压并安装独立的 cgat-server 环境
SERVER="$HOME/bin/GPM_Server"
(
  set -euo pipefail
  mkdir -p "$(dirname "$SERVER")" && mkdir "$SERVER" && cd "$SERVER"
  archive=GPM_Server_2.0.26_source.tar.gz
  curl -fL --connect-timeout 8 --max-time 60 -o "$archive" \
    "https://riceome.hzau.edu.cn/cgat/downloads/v2.0.26/$archive" ||
    curl -fL --connect-timeout 8 --max-time 60 -o "$archive" \
      "https://github.com/Jianwei-Zhang/CGAT/releases/download/v2.0.26/$archive"
  tar -xzf "$archive" --strip-components=1
  bash ./install.sh
)

# 按安装程序提示激活环境（micromamba / mamba / conda）
micromamba activate cgat-server

# 运行比对、LGZ 修复、报告生成与归档打包
bash "$SERVER/run.sh" \
  --ref /path/to/reference.fa \
  --ds /path/to/primary_assembly.fa \
  --ds /path/to/auxiliary_assembly.fa \
  -o ./gpm_server \
  -t 10
```

运行完成后将在 `gpm_server/05_final/` 输出直接 FASTA（`gpm_server.lgz.fa`、各精修工具变体及 `results.tsv`），在 `gpm_server/07_delivery/` 输出 `gpm_server.full.tar.gz`（Full 完整包）和 `gpm_server.light.tar.gz`（Light 轻量包），并在 `gpm_server/06_report/report.html` 生成总览报告。追加 `--hifi` 和/或 `--ont`（可选 `-gt` / `--gap-tools` 与 `-tt` / `--telomere-tools`，默认均为 `degap`）即可自动执行 Gap + 端粒精修；也可传入 `-b` / `--backbone <chr.fa>` 从预先筛选好的草图染色体直接启动。完整参数与 SHA-256 校验说明见 [GPM2.0/README_zh.md](GPM2.0/README_zh.md)。

### 2. 在 GPM2.0 桌面端复核与编辑（Windows / macOS）

1. 从 [CGAT 在线下载页](https://riceome.hzau.edu.cn/cgat/zh/downloads)（免 GitHub 直连）或 [GitHub Releases](https://github.com/Jianwei-Zhang/CGAT/releases) 下载对应架构的桌面端安装包（`win-x86`、`win-arm64`、`mac-arm64`、`mac-x86`）。
2. 导入 `gpm_server.full.tar.gz`、`gpm_server.light.tar.gz` 或官方演示包 `1_MH63.light.tar.gz`。
3. 在项目右侧查看交付/入口/精修状态标识，在 **精修** 面板预览并切换统一 Gap + 端粒自动精修，在 **Preview**、**Assembly** 与 **Subview** 中核对共线性证据与端粒/着丝粒标记，在 **Final Path** 中编辑路径并导出 PNG、TSV、AGP、日志或 FASTA。

### 3. 使用 DEGAP2.0 与多工具进行长读段补洞与端粒延伸（按需）

针对剩余缺口或染色体末端，可在 **GPM2.0 桌面端** 登记 Gap（`DEGAP GapFiller`、`TGS-GapCloser`、`quarTeT`、`LR_Gapcloser`）与端粒（`DEGAP TelSeeker`、`Teloclip`、`TeloComp`）精修任务并导出 `refinement_tasks.zip`（在 Linux 运行 `python .lib/tools/refine.py` 后导回 `<prefix>.manual-<batch16>.patch.zip`），也可导出旧版 `DEGAP-JOBS` 或直接在 Linux 运行 **[DEGAP2.0](DEGAP2.0/README.md)**（支持 `GapFiller`、`CtgLinker`、`TelSeeker`、`TelSeeker Ctg` 与 `AutoGapfiller` 五种模式）。

---

## 文档与下载入口

- **官方文档站与国内直连下载**：<https://riceome.hzau.edu.cn/cgat/zh/>
- **GitHub Releases**：<https://github.com/Jianwei-Zhang/CGAT/releases>
- **GPM2.0 完整指南**：[中文](GPM2.0/README_zh.md) | [English](GPM2.0/README.md)
- **GPM2.0 服务端手册**：[中文](GPM2.0/server/README_zh.md) | [English](GPM2.0/server/README.md)
- **DEGAP2.0 用户指南**：[English](DEGAP2.0/README.md)

---

## 论文引用

如果在研究中使用了 **CGAT**、**GPM2.0** 或 **DEGAP2.0**，请引用以下文献：

- **GPM**：Zhang, J. et al. Genome Puzzle Master (GPM): an integrated pipeline for building and editing pseudomolecules from fragmented sequences. *Bioinformatics* **32**(20), 3058–3064 (2016). <https://doi.org/10.1093/bioinformatics/btw370>
- **DEGAP**：Huang, Y. et al. DEGAP: Dynamic Elongation of a Genome Assembly Path. *Briefings in Bioinformatics* **25**(3), bbae194 (2024). <https://doi.org/10.1093/bib/bbae194>

## 联系方式

如有问题或建议，欢迎通过 [GitHub Issues](https://github.com/Jianwei-Zhang/CGAT/issues) 反馈，或发送邮件至 <jzhang@mail.hzau.edu.cn>。
