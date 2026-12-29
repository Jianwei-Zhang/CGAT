#!/usr/bin/env python3
"""
TelSeekerVisualizer.py - Generate interactive HTML visualization for TelSeeker results

Generates two types of reports:
1. Global report: Overview of all telomere extension results
2. Task reports: Detailed reports for each chromosome end

Usage:
    python TelSeekerVisualizer.py --out /path/to/telseeker/output

Output:
    --out/visual.report/Global.report.html - Global overview report
    --out/visual.report/<Chr.X>.report.html - Individual task reports
"""

import os
import sys
import json
import re
import base64
import argparse
import logging
import shutil
from pathlib import Path
from typing import Dict, List, Tuple, Any, Optional
from datetime import datetime

try:
    from ReportStyle import degap_logo_html, esc, report_css, telseeker_report_css, theme_toggle_btn_html
except ImportError:
    from .ReportStyle import degap_logo_html, esc, report_css, telseeker_report_css, theme_toggle_btn_html

try:
    from TelomereReport import (
        load_check_evidence,
        render_target_search_section,
        summarize_chr_end_evidence,
        telomere_report_css,
    )
except ImportError:
    from .TelomereReport import (
        load_check_evidence,
        render_target_search_section,
        summarize_chr_end_evidence,
        telomere_report_css,
    )

try:
    from Bio import SeqIO
    HAS_BIOPYTHON = True
except ImportError:
    HAS_BIOPYTHON = False
    print("Warning: BioPython not found. Some features may be limited.")

# ============================================================================
# Part2 Task Report Generator (从 telo_part2_visual.py 移植)
# ============================================================================

class TelSeekerPart2LogParser:
    """
    解析TelSeeker Part2的extension日志文件（1 vs N 检查）。
    
    解析文件：
    - direct.check/direct.check.log: 直接连接检查日志
    - extension/extension.log: 主日志
    - extension/round{N}/round.log: 每轮详细日志
    - extension/round{N}/connection_check/round{N}.check.log: 每轮的1 vs N检查结果
    """
    
    def __init__(self, chr_end_dir: Path):
        self.chr_end_dir = chr_end_dir
        self.chr_end_name = chr_end_dir.name
        self.extension_dir = chr_end_dir / 'extension'
        self.direct_dir = chr_end_dir / 'direct.check'
        
        # 解析的数据
        self.initial_info: Dict = {}
        self.rounds_data: List[Dict] = []
        self.final_info: Dict = {}
        self.summary_info: Dict = {}
        self.config: Dict = {}
        self.direct_check: Dict = {}
    
    def parse(self) -> Dict:
        # 1) 初始信息
        self._parse_initial_info()
        # 2) 直接连接检查
        self._parse_direct_check()
        # 3) 主日志配置
        self._parse_main_log()
        # 4) 轮次信息
        self._parse_rounds()
        # 5) 摘要
        self._parse_summary()
        # 6) 最终状态
        self._parse_final_info()
        
        return {
            'chr_end': self.chr_end_name,
            'chr_end_dir': str(self.chr_end_dir),
            'initial_info': self.initial_info,
            'config': self.config,
            'direct_check': self.direct_check,
            'rounds': self.rounds_data,
            'final_info': self.final_info,
            'summary_info': self.summary_info
        }
    
    def _parse_initial_info(self):
        # seed长度
        seed_file = self.chr_end_dir / 'seed.fa'
        if seed_file.exists():
            seed_seq = self._read_fasta_sequence(seed_file)
            self.initial_info['seed_length'] = len(seed_seq) if seed_seq else 0
        else:
            self.initial_info['seed_length'] = 0
        
        # 解析任务名
        parts = self.chr_end_name.rsplit('.', 1)
        if len(parts) == 2:
            self.initial_info['chr_name'] = parts[0]
            self.initial_info['end_type'] = parts[1]  # 'L' or 'R'
        else:
            self.initial_info['chr_name'] = self.chr_end_name
            self.initial_info['end_type'] = 'L'
        
        # 端粒reads数量
        telo_reads_file = self.chr_end_dir / 'telo.reads.fa'
        if telo_reads_file.exists():
            self.initial_info['telo_reads_count'] = self._count_fasta_records(telo_reads_file)
        else:
            self.initial_info['telo_reads_count'] = 0
    
    def _parse_main_log(self):
        """解析 extension/extension.log 中的参数配置"""
        if (self.extension_dir / 'telomere-result.json').exists():
            from FamilyTelomere import load_telomere_result
            self.family_result = load_telomere_result(self.extension_dir)
            self.config.update(self.family_result['config'])
            return
        defaults = {
            'max_rounds': 30,  # Updated default value to match new unified parameter
            'max_extension_length': 1000000,
            'edge': 500,
            'kmer_num': 10,
            'kmer_size': 41,
        }
        log_file = self.extension_dir / 'extension.log'
        if log_file.exists():
            text = log_file.read_text(encoding='utf-8', errors='ignore')
            m = re.search(r'Max Rounds:\s*(\d+)', text)
            if m: self.config['max_rounds'] = int(m.group(1))
            m = re.search(r'Max Extension Length:\s*(\d+)', text)
            if m: self.config['max_extension_length'] = int(m.group(1))
            m = re.search(r'Edge Tolerance:\s*(\d+)\s*bp', text)
            if m: self.config['edge'] = int(m.group(1))
            m = re.search(r'K-mer Parameters:\s*num=(\d+),\s*size=(\d+)', text)
            if m:
                self.config['kmer_num'] = int(m.group(1))
                self.config['kmer_size'] = int(m.group(2))
        # 填充缺失的配置为默认值
        for k, v in defaults.items():
            if k not in self.config:
                self.config[k] = v
    
    def _parse_rounds(self):
        if getattr(self, 'family_result', None):
            enriched_rounds = []
            for row in self.family_result['rounds']:
                rdata = dict(row)
                rnum = rdata.get('round')
                check_dir = None
                if rdata.get('target_evidence'):
                    check_dir = Path(rdata['target_evidence']).parent
                elif isinstance(rnum, int) and not isinstance(rnum, bool):
                    check_dir = self.extension_dir / 'attempts' / '0' / str(rnum) / 'telomere' / 'connection_check'
                evidence = load_check_evidence(
                    check_dir,
                    embedded_diagnostics=rdata.get('target_search') if isinstance(rdata.get('target_search'), dict) else None,
                    diagnostics_path=rdata.get('target_evidence'),
                )
                if evidence['diagnostics'] is not None:
                    rdata['target_search'] = evidence['diagnostics']
                if evidence['evidence_files']:
                    rdata['evidence_files'] = evidence['evidence_files']
                    if 'target_evidence' not in rdata and 'diagnostics' in evidence['evidence_files']:
                        rdata['target_evidence'] = evidence['evidence_files']['diagnostics']
                if evidence['support'] is not None:
                    rdata['support_evidence'] = evidence['support']
                if evidence['candidates_summary'] is not None:
                    rdata['candidates_summary'] = evidence['candidates_summary']
                enriched_rounds.append(rdata)
            self.rounds_data = enriched_rounds
            return
        if not self.extension_dir.exists():
            return
        round_dirs = sorted([d for d in self.extension_dir.iterdir() if d.is_dir() and d.name.startswith('round')],
                            key=lambda p: int(re.sub('[^0-9]', '', p.name) or 0))
        cumulative = 0
        for rd in round_dirs:
            try:
                num = int(rd.name.replace('round', ''))
            except Exception:
                continue
            rdata = {'round': num}
            rlog = rd / 'round.log'
            if rlog.exists():
                content = rlog.read_text(encoding='utf-8', errors='ignore')
                m = re.search(r'Extension Length:\s*(\d+)\s*bp', content)
                ext_len = int(m.group(1)) if m else 0
                rdata['extension_length'] = ext_len
                cumulative = cumulative + ext_len
                rdata['cumulative_extension'] = cumulative
                rdata['extension_status'] = 'extended' if 'Status: Success' in content else 'no_extension'
            else:
                rdata['extension_length'] = 0
                rdata['cumulative_extension'] = cumulative
                rdata['extension_status'] = 'unknown'
            cdir = rd / 'connection_check'
            if cdir.exists():
                clog = cdir / f'round{num}.check.log'
                if clog.exists():
                    ctext = clog.read_text(encoding='utf-8', errors='ignore')
                    success = 'Status: SUCCESS' in ctext
                    rdata['connection_found'] = success
                    m = re.search(r'Extended Sequence:\s*(.+)', ctext)
                    if m:
                        rdata['extended_seq_file'] = m.group(1).strip()
                    m = re.search(r'Connected Read:\s*(.+)', ctext)
                    if m: rdata['connected_read'] = m.group(1).strip()
                    m = re.search(r'Reads Checked:\s*(\d+)/(\d+)', ctext)
                    if m:
                        rdata['checked_reads'] = int(m.group(1))
                        rdata['total_reads'] = int(m.group(2))
                    m = re.search(r'Alignment Length:\s*(\d+)\s*bp', ctext)
                    if m: rdata['aln_length'] = int(m.group(1))
                    m = re.search(r'Identity:\s*([0-9.]+)%', ctext)
                    if m: rdata['identity'] = float(m.group(1))
                    m = re.search(r'Reference Positions:\s*(\d+)-(\d+)', ctext)
                    if m:
                        rdata['ref_start'] = int(m.group(1))
                        rdata['ref_end'] = int(m.group(2))
                    m = re.search(r'Query Positions:\s*(\d+)-(\d+)', ctext)
                    if m:
                        rdata['qry_start'] = int(m.group(1))
                        rdata['qry_end'] = int(m.group(2))
                    lfa = cdir / f'round{num}.linker.fa'
                    if lfa.exists():
                        rdata['linker_file'] = str(lfa)
                else:
                    rdata['connection_found'] = False
                evidence = load_check_evidence(cdir)
                if evidence['diagnostics'] is not None:
                    rdata['target_search'] = evidence['diagnostics']
                if evidence['evidence_files']:
                    rdata['evidence_files'] = evidence['evidence_files']
                    if 'diagnostics' in evidence['evidence_files']:
                        rdata['target_evidence'] = evidence['evidence_files']['diagnostics']
                if evidence['support'] is not None:
                    rdata['support_evidence'] = evidence['support']
                if evidence['candidates_summary'] is not None:
                    rdata['candidates_summary'] = evidence['candidates_summary']
            else:
                rdata['connection_found'] = False
            self.rounds_data.append(rdata)
    
    def _parse_summary(self):
        if getattr(self, 'family_result', None):
            result = self.family_result['result']
            self.summary_info.update(total_rounds=result['rounds'],
                                     total_extension_length=result['total_extension_length'],
                                     stop_reason=result['stop_reason'],
                                     connection_found=result['success'],
                                     connected_read_id=(result.get('connection_info') or {}).get('read_id'))
            return
        summary_file = self.extension_dir / 'extension.summary'
        if not summary_file.exists():
            return
        content = summary_file.read_text(encoding='utf-8', errors='ignore')
        m = re.search(r'Total Rounds:\s*(\d+)', content)
        if m: self.summary_info['total_rounds'] = int(m.group(1))
        m = re.search(r'Total Extension Length:\s*(\d+)\s*bp', content)
        if m: self.summary_info['total_extension_length'] = int(m.group(1))
        m = re.search(r'Stop Reason:\s*(.+)', content)
        if m: self.summary_info['stop_reason'] = m.group(1).strip()
        self.summary_info['connection_found'] = ('Connection Found: Yes' in content)
        m = re.search(r'Connected Read:\s*(.+)', content)
        if m: self.summary_info['connected_read_id'] = m.group(1).strip()
    
    def _parse_final_info(self):
        ext_success = self.summary_info.get('connection_found', False)
        direct_success = self.direct_check.get('success', False) and not getattr(self, 'family_result', None)
        
        self.final_info['success'] = bool(direct_success or ext_success)
        self.final_info['method'] = 'direct' if direct_success else ('extension' if ext_success else 'none')
        self.final_info['total_rounds'] = self.summary_info.get('total_rounds', len(self.rounds_data))
        self.final_info['total_extension_length'] = self.summary_info.get('total_extension_length', sum(r.get('extension_length', 0) for r in self.rounds_data))
        self.final_info['stop_reason'] = self.summary_info.get('stop_reason', 'unknown' if not direct_success else 'direct_connection_found')
        
        if self.final_info['success']:
            self.final_info['status'] = 'success'
        else:
            reason = self.final_info['stop_reason'].lower()
            if 'no' in reason and 'extension' in reason:
                self.final_info['status'] = 'no_extension'
            elif 'max' in reason:
                self.final_info['status'] = 'max_limit_reached'
            else:
                self.final_info['status'] = 'failed'
    
    @staticmethod
    def _read_fasta_sequence(fasta_file: Path) -> str:
        seq = []
        with open(fasta_file, 'r', encoding='utf-8', errors='ignore') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('>'):
                    continue
                seq.append(line)
        return ''.join(seq)
    
    def _parse_direct_check(self):
        """解析 direct.check 结果"""
        dlog = self.direct_dir / 'direct.check.log'
        info: Dict = {}
        if dlog.exists():
            text = dlog.read_text(encoding='utf-8', errors='ignore')
            info['checked'] = True
            info['success'] = ('Status: SUCCESS' in text)
            m = re.search(r'Connected Read:\s*(.+)', text)
            if m: info['read_id'] = m.group(1).strip()
            m = re.search(r'Alignment Length:\s*(\d+)\s*bp', text)
            if m: info['aln_length'] = int(m.group(1))
            m = re.search(r'Identity:\s*([0-9.]+)%', text)
            if m: info['identity'] = float(m.group(1))
            m = re.search(r'Reads Checked:\s*(\d+)', text)
            if m: info['reads_checked'] = int(m.group(1))
            m = re.search(r'Total Telomeric Reads:\s*(\d+)', text)
            if m: info['total_reads'] = int(m.group(1))
            m = re.search(r'Reference Positions:\s*(\d+)-(\d+)', text)
            if m:
                info['ref_start'] = int(m.group(1))
                info['ref_end'] = int(m.group(2))
            m = re.search(r'Query Positions:\s*(\d+)-(\d+)', text)
            if m:
                info['qry_start'] = int(m.group(1))
                info['qry_end'] = int(m.group(2))
            lfa = self.direct_dir / 'direct.linker.fa'
            if lfa.exists():
                info['linker_file'] = str(lfa)

        evidence = load_check_evidence(self.direct_dir)
        diag = evidence['diagnostics']
        if diag is not None or evidence['evidence_files']:
            info['checked'] = True
            if diag is not None:
                info['target_search'] = diag
                if 'success' not in info:
                    info['success'] = (diag.get('reason') == 'connected')
                if 'supporting_read_ids' in diag and isinstance(diag['supporting_read_ids'], list):
                    info['supporting_read_ids'] = diag['supporting_read_ids']
                if ('support_count_lower_bound' in diag
                        and isinstance(diag['support_count_lower_bound'], int)
                        and not isinstance(diag['support_count_lower_bound'], bool)):
                    info['support_count_lower_bound'] = diag['support_count_lower_bound']
                if ('reads_checked' not in info
                        and isinstance(diag.get('refined_records'), int)
                        and not isinstance(diag.get('refined_records'), bool)):
                    info['reads_checked'] = diag['refined_records']
                if ('total_reads' not in info
                        and isinstance(diag.get('pool_records'), int)
                        and not isinstance(diag.get('pool_records'), bool)):
                    info['total_reads'] = diag['pool_records']
            if evidence['evidence_files']:
                info['evidence_files'] = evidence['evidence_files']
                if 'diagnostics' in evidence['evidence_files']:
                    info['target_evidence'] = evidence['evidence_files']['diagnostics']
            if evidence['support'] is not None:
                info['support_evidence'] = evidence['support']
            if evidence['candidates_summary'] is not None:
                info['candidates_summary'] = evidence['candidates_summary']
            conn = evidence['receipt_connection']
            if isinstance(conn, dict):
                if 'read_id' not in info and conn.get('read_id'):
                    info['read_id'] = conn['read_id']
                aln = conn.get('alignment') if isinstance(conn.get('alignment'), dict) else {}
                if 'aln_length' not in info and isinstance(aln.get('len1'), int):
                    info['aln_length'] = aln['len1']
                if 'identity' not in info and isinstance(aln.get('identity'), (int, float)):
                    info['identity'] = float(aln['identity'])
                for src, dst in (('s1', 'ref_start'), ('e1', 'ref_end'), ('s2', 'qry_start'), ('e2', 'qry_end')):
                    if dst not in info and isinstance(aln.get(src), int):
                        info[dst] = aln[src]
                if 'linker_file' not in info and conn.get('linker_file'):
                    info['linker_file'] = conn['linker_file']
            lfa = self.direct_dir / 'direct.linker.fa'
            if 'linker_file' not in info and lfa.exists():
                info['linker_file'] = str(lfa)

        self.direct_check = info
    
    @staticmethod
    def _count_fasta_records(fasta_file: Path) -> int:
        cnt = 0
        with open(fasta_file, 'r', encoding='utf-8', errors='ignore') as f:
            for line in f:
                if line.startswith('>'):
                    cnt += 1
        return cnt


# Note: Part2HTMLReportGenerator 类太长，将在下一个 diff 中插入
class Part2HTMLReportGenerator:
    """生成符合 TelSeeker Part2 1vsN 流程的独立HTML报告"""
    def __init__(self, data: Dict, output_dir: Path):
        self.data = data
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
    
    def _ensure_local_file(self, src_path: Any, dest_name: Optional[str] = None) -> Optional[str]:
        """Copy a source file into the report directory and return local file name.
        If dest_name is provided, the file will be saved under that name.
        Returns None if copy fails or file missing.
        """
        try:
            if not src_path:
                return None
            p = Path(src_path)
            if not p.exists():
                return None
            local_name = dest_name or p.name
            dst = self.output_dir / local_name
            # Copy if missing or different size (cheap check)
            try:
                if (not dst.exists()) or (dst.stat().st_size != p.stat().st_size):
                    shutil.copy2(p, dst)
            except Exception:
                # Fallback simple copy
                try:
                    shutil.copyfile(p, dst)
                except Exception:
                    return None
            return local_name
        except Exception:
            return None
    
    def generate(self) -> Path:
        html = self._build_html()
        out_file = self.output_dir / 'telo_part2_report.html'
        out_file.write_text(html, encoding='utf-8')
        # Silent generation - let caller handle output
        return out_file
    
    def _build_html(self) -> str:
        info = self.data.get('initial_info', {})
        conf = self.data.get('config', {})
        fin = self.data.get('final_info', {})
        rounds = self.data.get('rounds', [])
        chr_end = self.data.get('chr_end', 'N/A')
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        header_time = now[:16]
        status_badge = self._status_badge(fin)
        rows_html = '\n'.join(self._row_html(r) for r in rounds)

        css = self._css()
        js = self._js()

        # Hide round details when direct method succeeded
        show_rounds = not (fin.get('method') == 'direct')
        rounds_section = ''
        if show_rounds:
            rounds_section = f"""
  <div class=\"section\">
    <div class=\"section-title\" data-i18n-en=\"Round Details (1 vs N Check)\" data-i18n-zh=\"轮次详情（1 vs N 检查）\">Round Details (1 vs N Check)</div>
    <table class=\"table\">
      <thead>
        <tr>
          <th data-i18n-en=\"Round\" data-i18n-zh=\"轮次\">Round</th>
          <th data-i18n-en=\"Extension Length\" data-i18n-zh=\"延伸长度\">Extension Length</th>
          <th data-i18n-en=\"Cumulative Extension\" data-i18n-zh=\"累计延伸\">Cumulative Extension</th>
          <th data-i18n-en=\"Extension Status\" data-i18n-zh=\"延伸状态\">Extension Status</th>
          <th data-i18n-en=\"Connection Result\" data-i18n-zh=\"连接结果\">Connection Result</th>
          <th data-i18n-en=\"Connected Read\" data-i18n-zh=\"连接的Read\">Connected Read</th>
          <th data-i18n-en=\"Reads Checked\" data-i18n-zh=\"Reads检查\">Reads Checked</th>
          <th data-i18n-en=\"Identity\" data-i18n-zh=\"Identity\">Identity</th>
          <th data-i18n-en=\"Alignment Length\" data-i18n-zh=\"AlnLen\">Alignment Length</th>
        </tr>
      </thead>
      <tbody>
        {rows_html}
      </tbody>
    </table>
  </div>
"""

        total_rounds = fin.get('total_rounds', len(rounds))
        chr_end_esc = esc(chr_end)
        chr_end_i18n = esc(chr_end_esc)
        now_esc = esc(now)
        max_rounds_val = conf.get('max_rounds', 'N/A')
        max_rounds_html = (
            '<span data-i18n-en="No limit" data-i18n-zh="无限制">No limit</span>'
            if max_rounds_val is None else esc(max_rounds_val)
        )
        max_len_val = conf.get('max_extension_length', 'N/A')
        max_len_html = (
            '<span data-i18n-en="No limit" data-i18n-zh="无限制">No limit</span>'
            if max_len_val is None else esc(max_len_val)
        )

        viz_html = self._connection_visualization_html()
        viz_section = (
            f"""
  <div class="section">
    <div class="section-title" data-i18n-en="Connection Visualization" data-i18n-zh="连接情况可视化">Connection Visualization</div>
    {viz_html}
  </div>"""
            if "<svg" in viz_html
            else ""
        )

        brand_icon = degap_logo_html(24)
        theme_btn = theme_toggle_btn_html("themeToggleBtn")
        overview_back_html = (
            '<a class="topbar-pill-link" href="Global.report.html" '
            'data-i18n-en="&larr; Global Report" data-i18n-zh="&larr; 返回总览报告">&larr; Global Report</a>'
            if (self.output_dir / "Global.report.html").exists()
            else ""
        )

        html = f"""<!DOCTYPE html>
<html lang=\"en\" data-lang=\"en\" data-theme=\"light\">
<head>
<meta charset=\"utf-8\">
<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">
<title>DEGAP (TelSeeker) Report · {chr_end_esc}</title>
<style>
{css}
</style>
</head>
<body>
<header class=\"degap-topbar\">
  <div class=\"degap-topbar-inner\">
    <div class=\"degap-topbar-left\">
      {brand_icon}
      <h1>
        <span class=\"degap-heading-prefix\" data-i18n-en=\"DEGAP (TelSeeker) Report · \" data-i18n-zh=\"DEGAP (TelSeeker) 报告 · \">DEGAP (TelSeeker) Report · </span>
        <span class=\"degap-heading-project\">{chr_end_esc}</span>
      </h1>
    </div>
    <div class=\"degap-topbar-right\">
      {overview_back_html}
      <time class=\"degap-time\" datetime=\"{now_esc}\" title=\"{now_esc}\">{esc(header_time)}</time>
      <span class=\"hdr-sep\" aria-hidden=\"true\"></span>
      <div class=\"language-switcher\" role=\"group\" aria-label=\"Language Switcher\">
        <button class=\"language-btn\" data-lang=\"zh\" type=\"button\" aria-pressed=\"false\" aria-label=\"切换为中文\">中文</button>
        <button class=\"language-btn active\" data-lang=\"en\" type=\"button\" aria-pressed=\"true\" aria-label=\"Switch to English\">EN</button>
      </div>
      {theme_btn}
    </div>
  </div>
</header>
<div class=\"container\">
  <div class=\"header\">
    <div class=\"header-top\">
      <div class=\"header-info\">
        <div class=\"report-eyebrow\">CGAT · DEGAP (TelSeeker)</div>
        <div class=\"sub\" data-i18n-en=\"Task: <code>{chr_end_i18n}</code> · Generated: {now_esc}\" data-i18n-zh=\"任务：<code>{chr_end_i18n}</code> · 生成时间：{now_esc}\">Task: <code>{chr_end_esc}</code> · Generated: {now_esc}</div>
      </div>
      <div class=\"header-actions\">
        {status_badge}
      </div>
    </div>
    <div class=\"summary-strip\">
      <span class=\"summary-strip-item\"><span class=\"summary-strip-label\" data-i18n-en=\"Rounds\" data-i18n-zh=\"轮次\">Rounds</span><span class=\"summary-strip-val\">{esc(total_rounds)}</span></span>
      <span class=\"summary-strip-item\"><span class=\"summary-strip-label\" data-i18n-en=\"Seed\" data-i18n-zh=\"Seed\">Seed</span><span class=\"summary-strip-val\">{info.get('seed_length',0):,} bp</span></span>
      <span class=\"summary-strip-item\"><span class=\"summary-strip-label\" data-i18n-en=\"Telo Reads\" data-i18n-zh=\"端粒 Reads\">Telo Reads</span><span class=\"summary-strip-val\">{info.get('telo_reads_count',0):,}</span></span>
      <span class=\"summary-strip-item\"><span class=\"summary-strip-label\" data-i18n-en=\"Stop reason\" data-i18n-zh=\"停止原因\">Stop reason</span><code>{esc(fin.get('stop_reason') or '—')}</code></span>
    </div>
  </div>
{viz_section}

  <div class=\"section\">
    <div class=\"section-title\" data-i18n-en=\"Connection Overview\" data-i18n-zh=\"连接结果总览\">Connection Overview</div>
    {self._connection_overview_html()}
  </div>

  {rounds_section}

  {render_target_search_section(self.data, self.output_dir)}

  <div class=\"fold-panel\">
    <details class=\"fold\">
      <summary><span class=\"fold-title\" data-i18n-en=\"Parameters &amp; Initial Information\" data-i18n-zh=\"参数与初始信息\">Parameters &amp; Initial Information</span></summary>
      <div class=\"fold-body\">
        <table class=\"kv\">
          <tr><td data-i18n-en=\"Chromosome End\" data-i18n-zh=\"染色体端\">Chromosome End</td><td>{esc(info.get('chr_name','N/A'))}.{esc(info.get('end_type','?'))}</td></tr>
          <tr><td data-i18n-en=\"Seed Length\" data-i18n-zh=\"Seed长度\">Seed Length</td><td>{info.get('seed_length',0):,} bp</td></tr>
          <tr><td data-i18n-en=\"Telomere Reads\" data-i18n-zh=\"端粒reads数量\">Telomere Reads</td><td>{info.get('telo_reads_count',0):,}</td></tr>
          <tr><td data-i18n-en=\"Edge Tolerance\" data-i18n-zh=\"边缘阈值\">Edge Tolerance</td><td>{esc(conf.get('edge','N/A'))} bp</td></tr>
          <tr><td data-i18n-en=\"K-mer Parameters\" data-i18n-zh=\"K-mer参数\">K-mer Parameters</td><td>num={esc(conf.get('kmer_num','N/A'))}, size={esc(conf.get('kmer_size','N/A'))}</td></tr>
          <tr><td data-i18n-en=\"Max Rounds\" data-i18n-zh=\"最大轮次\">Max Rounds</td><td>{max_rounds_html}</td></tr>
          <tr><td data-i18n-en=\"Max Extension Length\" data-i18n-zh=\"最大延伸长度\">Max Extension Length</td><td>{max_len_html}</td></tr>
        </table>
      </div>
    </details>
  </div>

  <div class=\"footer\" data-i18n-en=\"Report generated by TelSeekerVisualizer.py.\" data-i18n-zh=\"本报告由 TelSeekerVisualizer.py 自动生成。\">Report generated by TelSeekerVisualizer.py.</div>
</div>
<script>
{js}
</script>
</body>
</html>"""
        return html.replace('<table', '<div class="table-scroll"><table').replace('</table>', '</table></div>')

    def _row_html(self, r: Dict) -> str:
        ext_status = r.get('extension_status')
        if ext_status == 'extended':
            status_html = ('<span data-i18n-en="Extended" data-i18n-zh="成功延伸">Extended</span>')
        elif ext_status == 'no_extension':
            status_html = ('<span data-i18n-en="No Extension" data-i18n-zh="无延伸">No Extension</span>')
        else:
            status_html = ('<span data-i18n-en="Unknown" data-i18n-zh="未知">Unknown</span>')

        if r.get('connection_found'):
            conn_html = ('<span data-i18n-en="Found Connection" data-i18n-zh="找到连接">Found Connection</span>')
        else:
            conn_html = ('<span data-i18n-en="Not Found" data-i18n-zh="未找到">Not Found</span>')

        rid = r.get('connected_read', '-')
        reads_chk = '-'
        if r.get('checked_reads') is not None and r.get('total_reads') is not None:
            reads_chk = f"{r['checked_reads']}/{r['total_reads']}"
        elif isinstance(r.get('target_search'), dict):
            ts = r['target_search']
            if (isinstance(ts.get('refined_records'), int) and not isinstance(ts.get('refined_records'), bool)
                    and isinstance(ts.get('pool_records'), int) and not isinstance(ts.get('pool_records'), bool)):
                reads_chk = f"{ts['refined_records']}/{ts['pool_records']}"
        idt = (f"{r.get('identity', 0):.2f}%" if 'identity' in r else '-')
        alnlen = (f"{r.get('aln_length', 0):,} bp" if 'aln_length' in r else '-')
        return (
            f"<tr>"
            f"<td>{esc(r.get('round', ''))}</td>"
            f"<td>{r.get('extension_length', 0):,} bp</td>"
            f"<td>{r.get('cumulative_extension', 0):,} bp</td>"
            f"<td>{status_html}</td>"
            f"<td>{conn_html}</td>"
            f"<td>{esc(rid)}</td>"
            f"<td>{reads_chk}</td>"
            f"<td>{idt}</td>"
            f"<td>{alnlen}</td>"
            f"</tr>"
        )
    
    def _status_badge(self, fin: Dict) -> str:
        if fin.get('success'):
            if fin.get('method') == 'direct':
                return ('<span class="badge success" data-i18n-en="Direct Connection Success" '
                        'data-i18n-zh="直接连接成功">Direct Connection Success</span>')
            return ('<span class="badge success" data-i18n-en="Extension Connection Success" '
                    'data-i18n-zh="延伸连接成功">Extension Connection Success</span>')
        status = fin.get('status', 'failed')
        if status == 'no_extension':
            return ('<span class="badge danger" data-i18n-en="No Extension" '
                    'data-i18n-zh="无延伸">No Extension</span>')
        if status == 'max_limit_reached':
            return ('<span class="badge warn" data-i18n-en="Limit Reached" '
                    'data-i18n-zh="达到上限">Limit Reached</span>')
        return ('<span class="badge danger" data-i18n-en="Failed" '
                'data-i18n-zh="失败">Failed</span>')
    
    def _css(self) -> str:
        return telseeker_report_css("""
.section { padding: 18px 20px; }
.section-title { margin: -18px -20px 16px; padding: 12px 20px; }
.table-scroll + .table-scroll { margin-top: 16px; }
.progress { height: 8px; background: var(--surface-subtle); border-radius: 4px; overflow: hidden; }
.progress .bar { height: 100%; background: var(--accent); }
.viz-placeholder { color: var(--ink-muted); font-size: 14px; }
.viz-error { color: var(--err-ink); font-size: 14px; }
.section svg { max-width: 100%; height: auto; }
.topbar-pill-link {
  display: inline-flex; align-items: center; height: 28px; padding: 0 10px;
  border-radius: 6px; border: 1px solid var(--border-subtle);
  background: var(--surface-subtle); color: var(--brand);
  font-size: var(--text-sm); font-weight: 600; text-decoration: none; white-space: nowrap;
}
.topbar-pill-link:hover { background: var(--surface-hover); border-color: var(--border-default); text-decoration: none; }
@media (max-width: 768px) {
  .section { padding: 14px; }
  .section-title { margin: -14px -14px 14px; padding: 12px 14px; }
  .kv td:first-child { width: 42%; }
}
""" + telomere_report_css())

    def _js(self) -> str:
        return """
(function(){
  var root = document.documentElement;
  function readPref(key){
    try { return window.localStorage ? window.localStorage.getItem(key) : null; } catch (e) { return null; }
  }
  function writePref(key, val){
    try { if (window.localStorage) window.localStorage.setItem(key, val); } catch (e) {}
  }
  function setTheme(theme){
    var t = theme === 'dark' ? 'dark' : 'light';
    root.setAttribute('data-theme', t);
    writePref('cgat_report_theme', t);
  }
  var savedTheme = readPref('cgat_report_theme');
  if (savedTheme === 'dark' || savedTheme === 'light') {
    root.setAttribute('data-theme', savedTheme);
  }

  function applyTranslations(lang){
    var langAttr = lang === 'zh' ? 'zh-CN' : 'en';
    root.setAttribute('lang', langAttr);
    root.setAttribute('data-lang', lang === 'zh' ? 'zh' : 'en');
    var nodes = document.querySelectorAll('[data-i18n-en]');
    nodes.forEach(function(node){
      var value = node.getAttribute('data-i18n-' + lang);
      if (value !== null) {
        node.innerHTML = value;
      }
    });
  }

  document.addEventListener('DOMContentLoaded', function(){
    var savedLang = readPref('cgat_report_lang');
    var currentLang = (savedLang === 'zh' || savedLang === 'en') ? savedLang : 'en';
    var buttons = Array.prototype.slice.call(document.querySelectorAll('.language-btn'));
    var themeBtn = document.getElementById('themeToggleBtn');

    function setActiveButton(){
      buttons.forEach(function(btn){
        var isActive = btn.getAttribute('data-lang') === currentLang;
        if (isActive) {
          btn.classList.add('active');
          btn.setAttribute('aria-pressed', 'true');
        } else {
          btn.classList.remove('active');
          btn.setAttribute('aria-pressed', 'false');
        }
      });
    }

    function updateLanguage(lang, persist){
      if (!lang) {
        return;
      }
      currentLang = lang === 'zh' ? 'zh' : 'en';
      if (persist) {
        writePref('cgat_report_lang', currentLang);
      }
      applyTranslations(currentLang);
      setActiveButton();
    }

    if (buttons.length) {
      buttons.forEach(function(btn){
        btn.addEventListener('click', function(){
          var lang = btn.getAttribute('data-lang');
          updateLanguage(lang, true);
        });
      });
    }

    if (themeBtn) {
      themeBtn.addEventListener('click', function(){
        var next = root.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
        setTheme(next);
      });
    }

    updateLanguage(currentLang, false);
  });
})();
"""

    def _read_fasta_total_len(self, file_path: Path) -> int:
        try:
            length = 0
            with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
                for line in f:
                    if not line or line.startswith('>'):
                        continue
                    length += len(line.strip())
            return length
        except Exception:
            return 0

    def _read_fasta_len_by_id(self, file_path: Path, read_id: str) -> int:
        try:
            if not file_path.exists():
                return 0
            length = 0
            found = False
            with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
                for line in f:
                    if line.startswith('>'):
                        # new record
                        current_id = line[1:].strip().split()[0]
                        found = (current_id == read_id)
                        length = 0 if found else 0
                        continue
                    if found:
                        length += len(line.strip())
                        # continue until next header or EOF
            return length if found else 0
        except Exception:
            return 0

    def _connection_overview_html(self) -> str:
        direct = self.data.get('direct_check', {})
        fin = self.data.get('final_info', {})
        rounds = self.data.get('rounds', [])
        chr_dir = Path(self.data['chr_end_dir']) if self.data.get('chr_end_dir') else self.output_dir
        # 找到成功的extension轮次（如有）
        ext_success_round = next((r for r in rounds if r.get('connection_found')), None)
        direct_rows = []
        if direct:
            status_text = ('<span data-i18n-en="Success" data-i18n-zh="成功">Success</span>'
                           if direct.get('success') else
                           '<span data-i18n-en="Failed" data-i18n-zh="失败">Failed</span>')
            idt_text = f"{direct.get('identity')}%" if 'identity' in direct else '-'
            alnlen_text = f"{direct.get('aln_length')} bp" if 'aln_length' in direct else '-'
            link_display = '-'
            link_path = direct.get('linker_file')
            if link_path:
                task_name = self.data.get('chr_end', 'task')
                local_name = self._ensure_local_file(link_path, f"{task_name}.linker.fa")
                if local_name:
                    link_display = (f'<a href="{local_name}" target="_blank" rel="noopener" data-i18n-en="View" '
                                    f'data-i18n-zh="查看">View</a>')
            direct_rows.append(
                f"<tr><td data-i18n-en=\"Direct Connection\" data-i18n-zh=\"直接连接\">Direct Connection</td>"
                f"<td>{status_text}</td><td>{esc(direct.get('read_id','-'))}</td>"
                f"<td>{idt_text}</td><td>{alnlen_text}</td><td>{link_display}</td></tr>"
            )
        else:
            direct_rows.append(
                "<tr><td data-i18n-en=\"Direct Connection\" data-i18n-zh=\"直接连接\">Direct Connection</td>"
                "<td colspan=5 data-i18n-en=\"Not run or missing log\" data-i18n-zh=\"未执行或无日志\">Not run or missing log</td></tr>"
            )
        ext_rows = []
        if ext_success_round:
            link = ext_success_round.get('linker_file')
            link_display = '-'
            if link:
                p = Path(link)
                if not p.exists():
                    # try relative to round dir
                    round_no = ext_success_round.get('round')
                    p2 = chr_dir / 'extension' / f"round{round_no}" / Path(link).name
                    if p2.exists():
                        p = p2
                task_name = self.data.get('chr_end', 'task')
                local_name = self._ensure_local_file(p, f"{task_name}.linker.fa")
                if local_name:
                    link_display = (f'<a href="{local_name}" target="_blank" rel="noopener" data-i18n-en="View" '
                                    f'data-i18n-zh="查看">View</a>')
            idt_text = f"{ext_success_round.get('identity')}%" if 'identity' in ext_success_round else '-'
            alnlen_text = f"{ext_success_round.get('aln_length')} bp" if 'aln_length' in ext_success_round else '-'
            round_no = ext_success_round.get('round')
            ext_rows.append(
                f"<tr><td data-i18n-en=\"Extension Connection\" data-i18n-zh=\"延伸连接\">Extension Connection</td>"
                f"<td data-i18n-en=\"Success (Round {esc(round_no)})\" data-i18n-zh=\"成功(第{esc(round_no)}轮)\">Success (Round {esc(round_no)})</td>"
                f"<td>{esc(ext_success_round.get('connected_read','-'))}</td>"
                f"<td>{idt_text}</td><td>{alnlen_text}</td><td>{link_display}</td></tr>"
            )
        else:
            # 直连成功则未执行延伸
            if fin.get('method') == 'direct' and fin.get('success'):
                ext_rows.append(
                    "<tr><td data-i18n-en=\"Extension Connection\" data-i18n-zh=\"延伸连接\">Extension Connection</td>"
                    "<td colspan=5 data-i18n-en=\"Skipped (direct success)\" data-i18n-zh=\"直连成功未执行\">Skipped (direct success)</td></tr>"
                )
            # 如果总状态成功但method是extension，可能未解析到细节
            elif fin.get('method') == 'extension' and fin.get('success'):
                ext_rows.append(
                    "<tr><td data-i18n-en=\"Extension Connection\" data-i18n-zh=\"延伸连接\">Extension Connection</td>"
                    "<td data-i18n-en=\"Success\" data-i18n-zh=\"成功\">Success</td>"
                    "<td colspan=4 data-i18n-en=\"See round table for details\" data-i18n-zh=\"详情见轮次表\">See round table for details</td></tr>"
                )
            else:
                ext_rows.append(
                    "<tr><td data-i18n-en=\"Extension Connection\" data-i18n-zh=\"延伸连接\">Extension Connection</td>"
                    "<td data-i18n-en=\"Not Successful\" data-i18n-zh=\"未成功\">Not Successful</td>"
                    "<td colspan=4>-</td></tr>"
                )
        if fin.get('method') == 'direct':
            used = ('<span data-i18n-en="Direct Connection" data-i18n-zh="直接连接">Direct Connection</span>')
        elif fin.get('method') == 'extension':
            used = ('<span data-i18n-en="Extension Connection" data-i18n-zh="延伸连接">Extension Connection</span>')
        else:
            used = ('<span data-i18n-en="None" data-i18n-zh="无">None</span>')
        return """
<table class=\"table\">
  <thead>
    <tr>
      <th data-i18n-en=\"Type\" data-i18n-zh=\"类型\">Type</th>
      <th data-i18n-en=\"Result\" data-i18n-zh=\"结果\">Result</th>
      <th>Read</th>
      <th data-i18n-en=\"Identity\" data-i18n-zh=\"Identity\">Identity</th>
      <th data-i18n-en=\"Alignment Length\" data-i18n-zh=\"AlnLen\">Alignment Length</th>
      <th data-i18n-en=\"Linker\" data-i18n-zh=\"Linker\">Linker</th>
    </tr>
  </thead>
  <tbody>
    {direct_rows}
    {ext_rows}
    <tr><td data-i18n-en=\"Adopted Result\" data-i18n-zh=\"使用结果\">Adopted Result</td><td colspan=5>{used}</td></tr>
  </tbody>
</table>
""".format(direct_rows=''.join(direct_rows), ext_rows=''.join(ext_rows), used=used)

    def _connection_visualization_html(self) -> str:
        fin = self.data.get('final_info', {})
        info = self.data.get('initial_info', {})
        rounds = self.data.get('rounds', [])
        direct = self.data.get('direct_check', {})
        chr_dir = Path(self.data['chr_end_dir']) if self.data.get('chr_end_dir') else self.output_dir
        if not chr_dir.exists():
            chr_dir = self.output_dir
        end_type = info.get('end_type', 'L')
        ext_len_for_overlay = 0  # 累计延伸长度（仅在延伸连接时使用）

        # Determine which connection to show
        title_en = 'Connection Overview'
        title_zh = '连接总览'

        if fin.get('method') == 'direct' and fin.get('success') and direct:
            # Use direct connection data
            ref_name = 'Seed'
            ref_len = info.get('seed_length', 0)
            # try to recompute from file for accuracy
            seed_path = chr_dir / 'seed.fa'
            if seed_path.exists():
                ref_len = self._read_fasta_total_len(seed_path) or ref_len
            qry_id = direct.get('read_id')
            reads_file = chr_dir / 'telo.reads.fa'
            qry_len = self._read_fasta_len_by_id(reads_file, qry_id) if qry_id else 0
            ref_start = direct.get('ref_start')
            ref_end = direct.get('ref_end')
            qry_start = direct.get('qry_start')
            qry_end = direct.get('qry_end')
            identity = direct.get('identity')
            title_en = f"Direct Connection Success - Read: {qry_id}"
            title_zh = f"直连成功 - Read: {qry_id}"
        else:
            # Find extension success round
            ext_round = next((r for r in rounds if r.get('connection_found')), None)
            if not ext_round:
                return ('<div class="viz-placeholder" data-i18n-en="No successful connection available for visualization" '
                        'data-i18n-zh="无成功连接可可视化">No successful connection available for visualization</div>')
            ref_name = 'ExtendedSeq'
            # extended seq length
            ref_len = 0
            ext_path = ext_round.get('extended_seq_file')
            if ext_path:
                p = Path(ext_path)
                if not p.is_file():
                    # handle relative path from round dir
                    p2 = chr_dir / 'extension' / f"round{ext_round.get('round')}" / Path(ext_path).name
                    if p2.exists():
                        p = p2
                if p.exists():
                    ref_len = self._read_fasta_total_len(p)
            # read length
            qry_id = ext_round.get('connected_read')
            reads_file = chr_dir / 'telo.reads.fa'
            qry_len = self._read_fasta_len_by_id(reads_file, qry_id) if qry_id else 0
            ref_start = ext_round.get('ref_start')
            ref_end = ext_round.get('ref_end')
            qry_start = ext_round.get('qry_start')
            qry_end = ext_round.get('qry_end')
            identity = ext_round.get('identity')
            round_no = ext_round.get('round')
            title_en = f"Extension Connection Success - Round {round_no} - Read: {qry_id}"
            title_zh = f"延伸连接成功 - 第{round_no}轮 - Read: {qry_id}"
            # 记录用于可视化的累计延伸长度（最后一轮）
            try:
                ext_len_for_overlay = int(ext_round.get('cumulative_extension') or 0)
            except Exception:
                ext_len_for_overlay = int(fin.get('total_extension_length') or 0)

        # Prepare label texts
        identity_text = f"{identity:.2f}%" if isinstance(identity, (int, float)) else "-"
        read_aln_len = abs(qry_end - qry_start) + 1 if isinstance(qry_end, int) and isinstance(qry_start, int) else None
        read_len_text = f"{read_aln_len:,} bp" if isinstance(read_aln_len, int) and read_aln_len > 0 else "-"
        read_label_text = f"{read_len_text}; {identity_text}" if identity_text != "-" else read_len_text

        # Fallback lengths from coordinates if missing
        if (not isinstance(ref_len, int)) or ref_len <= 0:
            if isinstance(ref_start, int) and isinstance(ref_end, int):
                ref_len = max(ref_start, ref_end)
        if (not isinstance(qry_len, int)) or qry_len <= 0:
            if isinstance(qry_start, int) and isinstance(qry_end, int):
                qry_len = max(qry_start, qry_end)

        # Validate positions
        missing_any = any(v is None or (isinstance(v, int) and v <= 0) for v in [ref_start, ref_end, qry_start, qry_end])
        if missing_any or ref_len <= 0 or qry_len <= 0:
            return ('<div class="viz-error" data-i18n-en="Missing alignment coordinates or sequence length, unable to render visualization" '
                    'data-i18n-zh="缺少比对坐标或序列长度，无法绘制可视化">Missing alignment coordinates or sequence length, unable to render visualization</div>')

        # ==== Ref axis windowing ====
        # Direct connection: window = min(ref_len, 2 * read_len)
        # Extension connection: window = min(ref_len, cumulative_extension + read_len)
        if isinstance(qry_len, int) and qry_len > 0:
            if fin.get('method') == 'extension':
                base_len = (ext_len_for_overlay if isinstance(ext_len_for_overlay, int) else 0) + qry_len
            else:
                base_len = 2 * qry_len
            ref_view_len = min(ref_len, base_len)
            if end_type == 'L':
                ref_view_start = 1
                ref_view_end = ref_view_len
            else:  # 'R'
                ref_view_start = max(1, ref_len - ref_view_len + 1)
                ref_view_end = ref_len
        else:
            ref_view_start = 1
            ref_view_end = ref_len
            ref_view_len = ref_len

        # SVG params
        svg_width = 1000
        svg_height = 320
        margin = 60
        plot_width = svg_width - 2*margin
        # Move ref 稍微靠上，避免遮盖图注
        ref_y = margin + 30
        qry_y = svg_height - margin - 40
        # Unified scale: longer axis fills, shorter scales proportionally
        scale = plot_width / max(ref_view_len, qry_len, 1)
        # Axis ends
        ref_axis_end = margin + ref_view_len * scale
        qry_axis_end = margin + qry_len * scale
        # Compute positions (clamped to viewing window)
        ref_aln_start = max(min(ref_start, ref_end), ref_view_start)
        ref_aln_end = min(max(ref_start, ref_end), ref_view_end)
        # If alignment window doesn't intersect view, early return placeholder
        if ref_aln_end < ref_aln_start:
            return ('<div class="viz-error" data-i18n-en="No collinear region within the view window" '
                    'data-i18n-zh="可视窗口内无共线区域">No collinear region within the view window</div>')
        ref_x1 = margin + (ref_aln_start - ref_view_start) * scale
        ref_x2 = margin + (ref_aln_end - ref_view_start) * scale
        qry_x1 = margin + min(qry_start, qry_end) * scale
        qry_x2 = margin + max(qry_start, qry_end) * scale
        # Rect widths
        ref_rect_x = min(ref_x1, ref_x2)
        ref_rect_w = abs(ref_x2 - ref_x1)
        qry_rect_x = min(qry_x1, qry_x2)
        qry_rect_w = abs(qry_x2 - qry_x1)

        # Labels for ref axis ends (windowed)
        ref_left_label = f"{ref_view_start:,}"
        ref_right_label = f"{ref_view_end:,}"

        # Extension overlay fragment (only for extension method)
        ext_overlay = ""
        try:
            if fin.get('method') == 'extension' and isinstance(ext_len_for_overlay, int) and ext_len_for_overlay > 0:
                ext_len_clamped = min(max(ext_len_for_overlay, 0), int(ref_view_len) if isinstance(ref_view_len, int) else ref_view_len)
                ext_w = ext_len_clamped * scale
                if end_type == 'R':
                    ext_x1 = ref_axis_end - ext_w
                    ext_x2 = ref_axis_end
                else:  # 'L'
                    ext_x1 = margin
                    ext_x2 = margin + ext_w
                ext_overlay = (
                    f"    <!-- Extension overlay (cumulative extension highlighted) -->\n"
                    f"    <line x1=\"{ext_x1}\" y1=\"{ref_y}\" x2=\"{ext_x2}\" y2=\"{ref_y}\" "
                    f"stroke=\"var(--tone-warn-ink)\" stroke-width=\"8\" stroke-linecap=\"round\"/>\n"
                )
        except Exception:
            ext_overlay = ""

        # Legend (bottom-right). Hide orange when direct connection.
        legend_has_ext = fin.get('method') == 'extension' and isinstance(ext_len_for_overlay, int) and ext_len_for_overlay > 0
        legend_items = 2 + (1 if legend_has_ext else 0)
        legend_w = 138
        legend_h = 20 * legend_items + 12
        legend_x = svg_width - margin - legend_w
        legend_y = svg_height - margin - legend_h + 6
        ly1 = legend_y + 22
        ly2 = ly1 + 20
        ly3 = ly2 + 20
        legend_svg = (
            f"    <!-- Legend -->\n"
            f"    <g>\n"
            f"      <rect x=\"{legend_x}\" y=\"{legend_y}\" width=\"{legend_w}\" height=\"{legend_h}\" rx=\"6\" ry=\"6\" fill=\"var(--surface-panel)\" stroke=\"var(--border-subtle)\"/>\n"
            f"      <line x1=\"{legend_x+10}\" y1=\"{ly1}\" x2=\"{legend_x+34}\" y2=\"{ly1}\" stroke=\"var(--ds-0)\" stroke-width=\"6\" stroke-linecap=\"round\"/>\n"
            f"      <text x=\"{legend_x+42}\" y=\"{ly1+4}\" fill=\"var(--text-primary)\" font-size=\"12\" data-i18n-en=\"Seed\" data-i18n-zh=\"Seed序列\">Seed</text>\n"
            f"      <line x1=\"{legend_x+10}\" y1=\"{ly2}\" x2=\"{legend_x+34}\" y2=\"{ly2}\" stroke=\"var(--ds-2)\" stroke-width=\"6\" stroke-linecap=\"round\"/>\n"
            f"      <text x=\"{legend_x+42}\" y=\"{ly2+4}\" fill=\"var(--text-primary)\" font-size=\"12\" data-i18n-en=\"Read\" data-i18n-zh=\"Read序列\">Read</text>\n"
            + (
                f"      <line x1=\"{legend_x+10}\" y1=\"{ly3}\" x2=\"{legend_x+34}\" y2=\"{ly3}\" stroke=\"var(--tone-warn-ink)\" stroke-width=\"6\" stroke-linecap=\"round\"/>\n"
                f"      <text x=\"{legend_x+42}\" y=\"{ly3+4}\" fill=\"var(--text-primary)\" font-size=\"12\" data-i18n-en=\"Extension\" data-i18n-zh=\"延伸区域\">Extension</text>\n"
              if legend_has_ext else ""
            ) +
            f"    </g>\n"
        )

        # Build SVG
        svg = f"""
<div class=\"synteny-chart\" style=\"margin-top:10px;\">
  <svg width=\"{svg_width}\" height=\"{svg_height}\" viewBox=\"0 0 {svg_width} {svg_height}\">
    <rect width=\"{svg_width}\" height=\"{svg_height}\" rx=\"6\" fill=\"var(--surface-subtle)\" stroke=\"var(--border-subtle)\"/>
    <text x=\"{svg_width/2}\" y=\"24\" text-anchor=\"middle\" fill=\"var(--text-primary)\" font-weight=\"600\" data-i18n-en=\"{esc(esc(title_en))}\" data-i18n-zh=\"{esc(esc(title_zh))}\">{esc(title_en)}</text>
    <!-- Ref axis -->
    <line x1=\"{margin}\" y1=\"{ref_y}\" x2=\"{ref_axis_end}\" y2=\"{ref_y}\" stroke=\"var(--ds-0)\" stroke-width=\"8\" stroke-linecap=\"round\"/>
    <text x=\"{margin}\" y=\"{ref_y+24}\" fill=\"var(--text-muted)\" font-size=\"11\">{ref_left_label}</text>
    <text x=\"{ref_axis_end}\" y=\"{ref_y+24}\" fill=\"var(--text-muted)\" font-size=\"11\">{ref_right_label}</text>
    <!-- Qry axis -->
    <line x1=\"{margin}\" y1=\"{qry_y}\" x2=\"{qry_axis_end}\" y2=\"{qry_y}\" stroke=\"var(--ds-2)\" stroke-width=\"8\" stroke-linecap=\"round\"/>
    <text x=\"{margin}\" y=\"{qry_y+50}\" fill=\"var(--text-muted)\" font-size=\"11\">1</text>
    <text x=\"{qry_axis_end}\" y=\"{qry_y+50}\" fill=\"var(--text-muted)\" font-size=\"11\">{qry_len:,}</text>
{ext_overlay}
    <!-- Alignment rects -->
    <rect x=\"{ref_rect_x}\" y=\"{ref_y-6}\" width=\"{max(ref_rect_w,2)}\" height=\"12\" fill=\"var(--gen-closed)\" opacity=\"0.86\" stroke=\"var(--text-primary)\" stroke-width=\"0.8\"/>
    <rect x=\"{qry_rect_x}\" y=\"{qry_y-6}\" width=\"{max(qry_rect_w,2)}\" height=\"12\" fill=\"var(--gen-closed)\" opacity=\"0.86\" stroke=\"var(--text-primary)\" stroke-width=\"0.8\"/>

    <!-- Connection polygon -->
    <polygon points=\"{ref_x1},{ref_y+6} {ref_x2},{ref_y+6} {qry_x2},{qry_y-6} {qry_x1},{qry_y-6}\" fill=\"var(--gen-closed)\" opacity=\"0.28\" stroke=\"var(--gen-closed)\" stroke-width=\"1\"/>

    <!-- Labels -->
    <text x=\"{(ref_rect_x+ref_rect_x+max(ref_rect_w,2))/2}\" y=\"{ref_y-8}\" text-anchor=\"middle\" fill=\"var(--text-primary)\" font-size=\"11\">{(max(ref_start,ref_end)-min(ref_start,ref_end)+1):,} bp</text>
    <text x=\"{(qry_rect_x+qry_rect_x+max(qry_rect_w,2))/2}\" y=\"{qry_y+22}\" text-anchor=\"middle\" fill=\"var(--text-primary)\" font-size=\"11\">{read_label_text}</text>
{legend_svg}  </svg>
</div>
"""
        return svg




# ============================================================================
# Data Parsing Functions (FIXED)
# ============================================================================

def parse_telo_reads_stats(out_dir: Path) -> Dict:
    """
    Parse telomeric reads extraction statistics.
    
    FIXED: Look for the actual file names from TelSeekerPart1 output
    """
    part1_dir = out_dir / 'part1.telo.reads'
    
    stats = {
        'total_reads': 0,
        'hifi_reads': 0,
        'ont_reads': 0,
        'left_reads': 0,
        'right_reads': 0,
        'files': []
    }
    
    if not part1_dir.exists():
        print(f"  ⚠ part1.telo.reads directory not found: {part1_dir}")
        return stats
    
    # Check for left/right merged files (filtered output after second filter or Global pool)
    left_telo = part1_dir / 'left.telo.reads.fa'
    if not left_telo.exists() and (part1_dir / 'Global.left.telo.reads.fa').exists():
        left_telo = part1_dir / 'Global.left.telo.reads.fa'
    right_telo = part1_dir / 'right.telo.reads.fa'
    if not right_telo.exists() and (part1_dir / 'Global.right.telo.reads.fa').exists():
        right_telo = part1_dir / 'Global.right.telo.reads.fa'
    
    if left_telo.exists():
        count = count_fasta_records(left_telo)
        stats['left_reads'] = count
        stats['total_reads'] += count
        stats['files'].append(str(left_telo.name))
        print(f"    ✓ Found {count:,} left telomeric reads")
    
    if right_telo.exists():
        count = count_fasta_records(right_telo)
        stats['right_reads'] = count
        stats['total_reads'] += count
        stats['files'].append(str(right_telo.name))
        print(f"    ✓ Found {count:,} right telomeric reads")
    
    # Check for platform-specific files (if available)
    # Note: These might not exist in all runs
    
    return stats


def count_fasta_records(fasta_path: Path) -> int:
    """Count number of records in a FASTA file."""
    if not HAS_BIOPYTHON:
        # Fallback: count headers
        count = 0
        try:
            with open(fasta_path, 'r') as f:
                for line in f:
                    if line.startswith('>'):
                        count += 1
        except:
            return 0
        return count
    
    try:
        with open(fasta_path, 'r', encoding='utf-8', errors='ignore') as handle:
            return sum(1 for _ in SeqIO.parse(handle, 'fasta'))
    except Exception:
        return 0


def _first_fasta_record_length(fasta_path: Path) -> int:
    """Read length of the first FASTA sequence record without external dependencies."""
    if not fasta_path or not fasta_path.exists():
        return 0
    if HAS_BIOPYTHON:
        try:
            with open(fasta_path, 'r', encoding='utf-8', errors='ignore') as handle:
                for record in SeqIO.parse(handle, 'fasta'):
                    return len(record.seq)
        except Exception:
            pass
    total = 0
    seen_header = False
    try:
        with open(fasta_path, 'r', encoding='utf-8', errors='ignore') as handle:
            for raw in handle:
                line = raw.strip()
                if not line:
                    continue
                if line.startswith('>'):
                    if seen_header:
                        break
                    seen_header = True
                    continue
                if seen_header:
                    total += len(line)
    except Exception:
        return 0
    return total


def _infer_project_name(out_dir: Path) -> str:
    """Infer a concise human-readable genome/project label when available."""
    try:
        parts = Path(out_dir).resolve().parts
    except Exception:
        parts = Path(out_dir).parts
    for marker in ('04_refinement', '03_lgz'):
        if marker in parts:
            idx = parts.index(marker)
            if idx > 0 and parts[idx - 1] not in ('/', '\\', '', '.'):
                return parts[idx - 1]
    skip = {
        'native', 'output', 'out', 'telseeker', 'telseeker_out',
        'visual.report', 'visualization.report', '.', 'workspace',
    }
    name = Path(out_dir).name
    if (
        name
        and name.lower() not in skip
        and not name.lower().startswith('tmp')
        and not re.fullmatch(r'[0-9a-f]{32}', name)
    ):
        return name
    return ''


MAX_INLINE_PNG_BYTES = 6 * 1024 * 1024


def _resolve_plot_src(
    plot_path: Optional[Path],
    report_dir: Path,
    asset_prefix: str = '',
) -> Optional[str]:
    """Embed PNG plot as an offline Base64 data URI (or local visual.report/assets copy if large)."""
    if plot_path is None or not plot_path.is_file():
        return None
    try:
        raw = plot_path.read_bytes()
    except Exception:
        return None
    if 0 < len(raw) <= MAX_INLINE_PNG_BYTES:
        return 'data:image/png;base64,' + base64.b64encode(raw).decode('ascii')
    if len(raw) > MAX_INLINE_PNG_BYTES:
        try:
            assets_dir = report_dir / 'assets'
            assets_dir.mkdir(parents=True, exist_ok=True)
            safe_name = f"{asset_prefix}_{plot_path.name}" if asset_prefix else plot_path.name
            dst = assets_dir / safe_name
            if not dst.exists() or dst.stat().st_size != len(raw):
                dst.write_bytes(raw)
            return f"assets/{safe_name}"
        except Exception:
            return None
    return None


def parse_part2_results(part2_dir: Path, report_dir: Optional[Path] = None) -> List[Dict]:
    """
    Parse chromosome end extension results from part2.
    
    Returns list of extension results for each chromosome end.
    """
    if not part2_dir.exists():
        print(f"  ⚠ part2.chr.end.job directory not found: {part2_dir}")
        return []
    
    results = []
    chr_end_dirs = sorted([d for d in part2_dir.iterdir() if d.is_dir() and not d.name.startswith(".")])
    
    print(f"    Found {len(chr_end_dirs)} chromosome end directories")
    
    for chr_end_dir in chr_end_dirs:
        chr_end = chr_end_dir.name
        
        # Parse chromosome and end (format: Chr01_100001-246753025.L)
        if '.' in chr_end:
            parts = chr_end.rsplit('.', 1)
            chromosome = parts[0]
            end = parts[1]
        else:
            chromosome = chr_end
            end = 'unknown'
        
        seed_fa = chr_end_dir / 'seed.fa'
        seed_length = _first_fasta_record_length(seed_fa)

        result = {
            'chr_end': chr_end,
            'chromosome': chromosome,
            'end': end,
            'extended': False,
            'connection_type': 'NA',
            'support_tier': 'NA',
            'round_num': 'NA',
            'connected_read': 'NA',
            'seed_length': seed_length,
            'extension_length': 0,
            'net_added_bp': None,
        }
        
        # Check for linker files
        linker_fa = chr_end_dir / 'linker.fa'
        linker_info = chr_end_dir / 'linker.info'
        
        if linker_fa.exists() and linker_info.exists():
            result['extended'] = True
            
            # Parse linker.info
            info = parse_linker_info(linker_info)
            result.update(info)
            
            # Get full linked sequence length from linker.fa (kept as extension_length for contract compatibility)
            result['extension_length'] = _first_fasta_record_length(linker_fa)
        
        # Fallback: If direct connection, fill Connected Read from direct.check log
        try:
            if (str(result.get('connected_read', 'NA')).strip().lower() in ('na', '', 'none')) or \
               (str(result.get('connection_type', 'NA')).strip().lower() in ('na', '', 'none')):
                dlog = chr_end_dir / 'direct.check' / 'direct.check.log'
                if dlog.exists():
                    text = dlog.read_text(encoding='utf-8', errors='ignore')
                    m_read = re.search(r'Connected Read:\s*(.+)', text)
                    if m_read:
                        rid = m_read.group(1).strip()
                        if rid:
                            result['connected_read'] = rid
                            # If connection type unknown, mark as Direct and rounds 0
                            if str(result.get('connection_type', 'NA')).strip().lower() in ('na', '', 'none'):
                                result['connection_type'] = 'Direct'
                                result['round_num'] = '0'
                            # Treat as successful connection for display
                            result['extended'] = True
        except Exception:
            pass

        ev_summary = summarize_chr_end_evidence(chr_end_dir, report_dir=report_dir)
        result['target_evidence_summary'] = ev_summary
        if str(result.get('support_tier', 'NA')).strip().lower() in ('na', '', 'none'):
            ev_tier = ev_summary.get('support_tier')
            if isinstance(ev_tier, str) and ev_tier.strip():
                result['support_tier'] = ev_tier.strip()
            elif result['extended'] and isinstance(ev_summary.get('support_count_lower_bound'), int) and ev_summary['support_count_lower_bound'] >= 2:
                result['support_tier'] = 'multi_molecule'

        if result['extended']:
            if result['extension_length'] > 0 and seed_length > 0 and result['extension_length'] >= seed_length:
                result['net_added_bp'] = result['extension_length'] - seed_length
            elif isinstance(result.get('total_extension_length_bp'), int):
                tail = ev_summary.get('selected_tail_bases')
                result['net_added_bp'] = result['total_extension_length_bp'] + (tail if isinstance(tail, int) and tail > 0 else 0)
        result.pop('total_extension_length_bp', None)

        results.append(result)
    
    return results


def parse_linker_info(linker_info_file: Path) -> Dict:
    """
    Parse linker.info file (handles both legacy and modern TelSeekerPart2 formats).
    """
    info: Dict[str, Any] = {
        'connection_type': 'NA',
        'support_tier': 'NA',
        'round_num': 'NA',
        'connected_read': 'NA',
    }
    
    try:
        with open(linker_info_file, 'r', encoding='utf-8', errors='ignore') as f:
            lines = [line.strip() for line in f.readlines()]
        
        fields: Dict[str, str] = {}
        for line in lines:
            if ':' in line:
                k, v = line.split(':', 1)
                fields[k.strip()] = v.strip()

        method = fields.get('Connection Method', '').strip().lower()
        status = fields.get('Status', '')
        if method == 'direct':
            info['connection_type'] = 'Direct'
            info['round_num'] = '0'
        elif method == 'direct_single_best':
            info['connection_type'] = 'Direct (Single)'
            info['round_num'] = '0'
        elif method == 'isolated_tandem_replacement':
            info['connection_type'] = 'Direct (Tandem)'
            info['round_num'] = '0'
        elif method == 'extension':
            info['connection_type'] = 'Extension'
        elif 'Direct' in status:
            info['connection_type'] = 'Direct'
            info['round_num'] = '0'
        elif 'Extension' in status:
            info['connection_type'] = 'Extension'

        for rk in ('Extension Rounds', 'Extension Rounds Attempted', 'Rounds'):
            if rk in fields and fields[rk]:
                if info['connection_type'] == 'NA':
                    info['connection_type'] = 'Extension'
                info['round_num'] = fields[rk]
                break

        if fields.get('Support Tier'):
            info['support_tier'] = fields['Support Tier']

        if fields.get('Total Extension Length'):
            m_ext = re.search(r'(\d+)', fields['Total Extension Length'])
            if m_ext:
                info['total_extension_length_bp'] = int(m_ext.group(1))

        for line in lines:
            if 'Connected' in line and 'read' in line.lower() and ':' in line:
                parts = line.split(':', 1)
                if len(parts) >= 2 and parts[1].strip():
                    info['connected_read'] = parts[1].strip()
                    break
    
    except Exception as e:
        print(f"    ⚠ Error parsing {linker_info_file}: {e}")
    
    return info


def parse_part3_integration(part3_dir: Path) -> Dict:
    """
    Parse part3 integration results.
    
    FIXED: Handle the actual CSV format from TelSeeker.py Part3
    """
    stats = {
        'csv_exists': False,
        'total_ends': 0,
        'extended_ends': 0,
        'direct_connections': 0,
        'extension_connections': 0,
        'failed_ends': 0
    }
    
    csv_file = part3_dir / 'check_part2_jobs.csv'
    if not csv_file.exists():
        print(f"  ⚠ check_part2_jobs.csv not found: {csv_file}")
        return stats
    
    stats['csv_exists'] = True
    
    with open(csv_file, 'r') as f:
        header = f.readline()  # Skip header: Chr_end,Extended,Connected_read,Round_num,Connection_type
        for line in f:
            line = line.strip()
            if not line:
                continue
            
            parts = line.split(',')
            if len(parts) >= 5:
                stats['total_ends'] += 1
                extended = parts[1].strip().lower()
                conn_type = parts[4].strip().lower()
                
                if extended == 'yes':
                    stats['extended_ends'] += 1
                    if conn_type in ('direct', 'direct_single_best', 'isolated_tandem_replacement'):
                        stats['direct_connections'] += 1
                    elif conn_type == 'extension':
                        stats['extension_connections'] += 1
                else:
                    stats['failed_ends'] += 1
    
    print(f"    ✓ Parsed {stats['total_ends']} chromosome ends from check_part2_jobs.csv")
    print(f"      Extended: {stats['extended_ends']}, Failed: {stats['failed_ends']}")
    
    return stats


def parse_need_extension_list(out_dir: Path) -> List[str]:
    """
    Parse need_extension_chr_end.txt to get the confirmed task list.
    
    Returns:
        List of chromosome ends that need extension
    """
    need_ext_file = out_dir / 'genome.telomere.check' / 'need_extension_chr_end.txt'
    
    if not need_ext_file.exists():
        print(f"  ⚠ need_extension_chr_end.txt not found: {need_ext_file}")
        return []
    
    chr_ends = []
    try:
        with open(need_ext_file, 'r') as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith('#'):
                    chr_ends.append(line)
        
        print(f"  ✓ Found {len(chr_ends)} chromosome ends to extend")
        return chr_ends
    except Exception as e:
        print(f"  ⚠ Error reading need_extension_chr_end.txt: {e}")
        return []


def normalize_chr_end_key(value: str) -> str:
    """Normalize chromosome-end labels to <chromosome>.L or <chromosome>.R."""
    value = str(value or '').strip()
    if '.' not in value:
        return value

    chromosome, end = value.rsplit('.', 1)
    normalized_end = end.strip().upper()
    if normalized_end in {'L', 'LEFT'}:
        return f'{chromosome}.L'
    if normalized_end in {'R', 'RIGHT'}:
        return f'{chromosome}.R'
    return value


def parse_manual_review_sequences(
    left_file: Path,
    right_file: Path,
    sequence_base_href: str,
    plot_base_href: str,
    report_dir: Optional[Path] = None,
    asset_prefix: str = '',
) -> List[Dict]:
    """Build chromosome-end review rows from the generated left/right FASTA files."""
    rows = []
    plot_cache: Dict[str, Optional[str]] = {}

    def read_fasta_entries(fasta_file: Path):
        if HAS_BIOPYTHON:
            with open(fasta_file, 'r', encoding='utf-8', errors='ignore') as handle:
                for record in SeqIO.parse(handle, 'fasta'):
                    yield record.id, len(record.seq)
            return

        record_id = None
        sequence_length = 0
        with open(fasta_file, 'r', encoding='utf-8', errors='ignore') as handle:
            for line in handle:
                line = line.strip()
                if line.startswith('>'):
                    if record_id is not None:
                        yield record_id, sequence_length
                    record_id = line[1:].split()[0]
                    sequence_length = 0
                elif record_id is not None:
                    sequence_length += len(line)
        if record_id is not None:
            yield record_id, sequence_length

    for end, fasta_file in (('L', left_file), ('R', right_file)):
        if not fasta_file.exists():
            continue

        for record_id, sequence_length in read_fasta_entries(fasta_file):
            suffix = f'_{end}'
            chromosome = record_id[:-len(suffix)] if record_id.endswith(suffix) else record_id
            plot_file = fasta_file.parent / f'{chromosome}_telomere_motif.png'
            plot_src: Optional[str] = None
            if plot_file.exists():
                if chromosome not in plot_cache:
                    if report_dir is not None:
                        plot_cache[chromosome] = _resolve_plot_src(plot_file, report_dir, asset_prefix=asset_prefix)
                    else:
                        plot_cache[chromosome] = f'{plot_base_href}/{plot_file.name}'
                plot_src = plot_cache[chromosome]
            rows.append({
                'chromosome': chromosome,
                'end': end,
                'chr_end': f'{chromosome}.{end}',
                'sequence_length': sequence_length,
                'sequence_href': f'{sequence_base_href}/{fasta_file.name}',
                'plot_href': plot_src,
            })

    return sorted(rows, key=lambda row: (row['chromosome'], row['end']))


def get_genome_info(genome_path: Path) -> Dict:
    """Get basic genome information."""
    info = {
        'exists': genome_path.exists(),
        'size_mb': 0,
        'chromosomes': 0,
        'total_length': 0
    }
    
    if not info['exists']:
        return info
    
    info['size_mb'] = genome_path.stat().st_size / (1024 * 1024)
    
    if HAS_BIOPYTHON:
        try:
            chr_count = 0
            total_len = 0
            for record in SeqIO.parse(genome_path, 'fasta'):
                chr_count += 1
                total_len += len(record.seq)
            info['chromosomes'] = chr_count
            info['total_length'] = total_len
        except:
            pass
    
    return info


# ============================================================================
# HTML Generation (same as original, no changes needed)
# ============================================================================

def generate_html_visualization(out_dir: Path, output_path: Path, motif: str = 'TTAGGG'):
    """Generate the complete HTML visualization.
    
    Args:
        out_dir: TelSeeker output directory
        output_path: Path to write HTML file
        motif: Telomere motif sequence (default: TTAGGG)
    """
    
    print("\n" + "="*80)
    print("TelSeeker Visualization Report Generator")
    print("="*80)
    
    # Locate the manual-review evidence prepared before extension.
    print("\n[1/6] Locating initial manual-review evidence...")
    initial_check_dir = out_dir / 'genome.telomere.check'
    initial_left = initial_check_dir / 'genome.telomere.check.left.2kb.fa'
    initial_right = initial_check_dir / 'genome.telomere.check.right.2kb.fa'
    initial_combined_plot = initial_check_dir / 'all_chromosomes_combined.png'
    print(f"  Initial review directory: {initial_check_dir}")
    
    print("\n[2/6] Parsing extension task list...")
    need_extension_list = parse_need_extension_list(out_dir)
    
    print("\n[3/6] Parsing telomeric reads extraction...")
    telo_reads_stats = parse_telo_reads_stats(out_dir)
    print(f"  ✓ Total telomeric reads: {telo_reads_stats['total_reads']:,}")
    print(f"    Files found: {telo_reads_stats.get('files', [])}")
    
    print("\n[4/6] Parsing chromosome end extension results...")
    part2_dir = out_dir / 'part2.chr.end.job'
    extension_results = parse_part2_results(part2_dir, report_dir=output_path.parent)
    print(f"  ✓ Processed {len(extension_results)} chromosome ends")
    
    print("\n[5/6] Parsing final integration results...")
    part3_dir = out_dir / 'part3.integration.results'
    parse_part3_integration(part3_dir)
    
    # Locate the final manual-review evidence generated by TelSeekerCheck.
    final_check_dir = part3_dir / 'final.genome.telomere.check'
    final_left = final_check_dir / 'final.genome.telomere.check.left.2kb.fa'
    final_right = final_check_dir / 'final.genome.telomere.check.right.2kb.fa'
    final_combined_plot = final_check_dir / 'all_chromosomes_combined.png'
    print(f"  Final review directory: {final_check_dir}")

    print("\n[6/6] Generating HTML report...")

    report_dir = output_path.parent
    report_dir.mkdir(parents=True, exist_ok=True)
    project_name = _infer_project_name(out_dir)
    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    header_time = now_str[:16]

    selected_end_keys = {
        normalize_chr_end_key(chr_end) for chr_end in need_extension_list
    }
    extension_by_end = {
        normalize_chr_end_key(result.get('chr_end')): result
        for result in extension_results
    }

    initial_review_rows = parse_manual_review_sequences(
        initial_left,
        initial_right,
        '../genome.telomere.check',
        '../genome.telomere.check',
        report_dir=report_dir,
        asset_prefix='initial',
    )
    for row in initial_review_rows:
        row['selected'] = row['chr_end'] in selected_end_keys

    final_review_rows = parse_manual_review_sequences(
        final_left,
        final_right,
        '../part3.integration.results/final.genome.telomere.check',
        '../part3.integration.results/final.genome.telomere.check',
        report_dir=report_dir,
        asset_prefix='final',
    )
    for row in final_review_rows:
        extension = extension_by_end.get(row['chr_end'])
        if extension and extension.get('extended'):
            row['extension_status'] = 'connected'
        elif extension:
            row['extension_status'] = 'failed'
        elif row['chr_end'] in selected_end_keys:
            row['extension_status'] = 'targeted'
        else:
            row['extension_status'] = 'not_targeted'
        row['manual_review'] = 'manual_review'

    # Compute KPI metrics for Section 01
    all_end_keys = set()
    all_chroms = set()
    for row in initial_review_rows:
        all_end_keys.add(row['chr_end'])
        all_chroms.add(row['chromosome'])
    for row in final_review_rows:
        all_end_keys.add(row['chr_end'])
        all_chroms.add(row['chromosome'])
    for key in selected_end_keys:
        all_end_keys.add(key)
        if '.' in key:
            all_chroms.add(key.rsplit('.', 1)[0])
    for res in extension_results:
        all_end_keys.add(normalize_chr_end_key(res.get('chr_end')))
        if res.get('chromosome'):
            all_chroms.add(res['chromosome'])

    inspected_ends_count = max(len(all_end_keys), len(all_chroms) * 2)
    chrom_count = len(all_chroms)
    target_ends_count = len(need_extension_list)
    connected_rows = [r for r in extension_results if r.get('extended')]
    connected_count = len(connected_rows)
    direct_count = sum(
        1 for r in connected_rows
        if str(r.get('connection_type', '')).strip().lower().startswith('direct')
    )
    iter_ext_count = sum(
        1 for r in connected_rows
        if str(r.get('connection_type', '')).strip().lower() == 'extension'
    )
    failed_count = sum(1 for r in extension_results if not r.get('extended'))

    multi_mol_count = 0
    single_mol_count = 0
    corroborated_lb_count = 0
    for r in connected_rows:
        tier = str(r.get('support_tier') or '').strip().lower()
        ev = r.get('target_evidence_summary') or {}
        lb = ev.get('support_count_lower_bound')
        if isinstance(lb, int) and lb >= 2:
            corroborated_lb_count += 1
        if tier == 'multi_molecule' or ((not tier or tier == 'na') and isinstance(lb, int) and lb >= 2):
            multi_mol_count += 1
        elif tier == 'single_molecule_best':
            single_mol_count += 1

    known_added_bps = [r['net_added_bp'] for r in connected_rows if isinstance(r.get('net_added_bp'), int)]
    total_net_added_bp = sum(known_added_bps) if known_added_bps else 0
    total_linked_bp = sum(int(r.get('extension_length') or 0) for r in connected_rows)

    if multi_mol_count or single_mol_count:
        support_kpi_val = f"{multi_mol_count:,}"
        support_kpi_note_en = f"multi-mol · {single_mol_count:,} single-best"
        support_kpi_note_zh = f"多分子佐证 · {single_mol_count:,} 单分子最优"
    elif connected_count > 0:
        support_kpi_val = f"{corroborated_lb_count:,} / {connected_count:,}"
        support_kpi_note_en = "corroborated (&ge; 2 reads)"
        support_kpi_note_zh = "达多 read 佐证下界 (&ge; 2)"
    else:
        support_kpi_val = "0"
        support_kpi_note_en = "no connected ends"
        support_kpi_note_zh = "暂无连接成功端点"

    if known_added_bps:
        added_kpi_val = f"+{total_net_added_bp:,} bp"
        added_kpi_note_en = f"linker span {total_linked_bp:,} bp"
        added_kpi_note_zh = f"拼接序列总长 {total_linked_bp:,} bp"
    elif total_linked_bp > 0:
        added_kpi_val = f"{total_linked_bp:,} bp"
        added_kpi_note_en = "total linked fasta span"
        added_kpi_note_zh = "拼接 linker 序列总长"
    else:
        added_kpi_val = "0 bp"
        added_kpi_note_en = "net terminal growth"
        added_kpi_note_zh = "新增延伸总碱基"

    # Prepare data for JavaScript (escape HTML-sensitive chars for inline script safety)
    def _safe_json(value: Any) -> str:
        return (
            json.dumps(value, indent=2)
            .replace('<', '\\u003c')
            .replace('>', '\\u003e')
            .replace('&', '\\u0026')
        )

    js_need_extension_list = _safe_json(need_extension_list)
    js_extension_results = _safe_json(extension_results)
    js_initial_review_rows = _safe_json(initial_review_rows)
    js_final_review_rows = _safe_json(final_review_rows)

    # Embed motif plots as offline Base64 data URIs (or bounded visual.report/assets copies)
    # so standalone/copied report directories have 100% zero broken images.
    motif_suffix = '_telomere_motif.png'
    motif_images = sorted(final_check_dir.glob(f'*{motif_suffix}'))
    chrom_names_list = [path.name[:-len(motif_suffix)] for path in motif_images]
    final_motif_map: Dict[str, str] = {}
    final_combined_src = _resolve_plot_src(final_combined_plot, report_dir, asset_prefix='final')
    if final_combined_src:
        final_motif_map['all'] = final_combined_src
    for path in motif_images:
        chr_key = path.name[:-len(motif_suffix)]
        src_uri = _resolve_plot_src(path, report_dir, asset_prefix='final')
        if src_uri:
            final_motif_map[chr_key] = src_uri

    initial_combined_src = _resolve_plot_src(initial_combined_plot, report_dir, asset_prefix='initial')
    js_chrom_names = _safe_json(chrom_names_list)
    js_final_motif_map = _safe_json(final_motif_map)

    if initial_left.exists() or initial_right.exists() or initial_combined_src:
        initial_plot_block = (
            f'<div class="motif-plot-container"><img src="{esc(initial_combined_src)}" '
            'alt="Initial telomere motif distribution" style="width: 100%; height: auto; display: block;"></div>'
            if initial_combined_src
            else ''
        )
        initial_review_html = f"""
                <p class="section-note" data-i18n-en="Review the initial chromosome-end sequences and motif plots, then select target ends manually. No automatic telomeric call is made."
                   data-i18n-zh="请查看初始染色体末端序列和 motif 图，再人工选择延伸端点；这里不做自动端粒判定。">
                    Review the initial chromosome-end sequences and motif plots, then select target ends manually. No automatic telomeric call is made.
                </p>
                <p class="artifact-inline-links">
                    <a class="artifact-link" href="../genome.telomere.check/genome.telomere.check.left.2kb.fa">Left-end FASTA (2 kb)</a>
                    <a class="artifact-link" href="../genome.telomere.check/genome.telomere.check.right.2kb.fa">Right-end FASTA (2 kb)</a>
                </p>
                {initial_plot_block}
        """
    else:
        initial_review_html = """
                <p class="empty-state" data-i18n-en="Initial manual-review files are not present in this run. Target ends were supplied directly."
                   data-i18n-zh="本次运行中没有初始人工检查文件；延伸端点由用户直接提供。">
                    Initial manual-review files are not present in this run. Target ends were supplied directly.
                </p>
        """

    final_review_links = """
                <p class="artifact-inline-links">
                    <a class="artifact-link" href="../part3.integration.results/final.genome.telomere.check/final.genome.telomere.check.left.2kb.fa">Left-end FASTA (2 kb)</a>
                    <a class="artifact-link" href="../part3.integration.results/final.genome.telomere.check/final.genome.telomere.check.right.2kb.fa">Right-end FASTA (2 kb)</a>
                </p>
    """ if final_left.exists() or final_right.exists() else """
                <p class="empty-state" data-i18n-en="Final chromosome-end review files are not available."
                   data-i18n-zh="最终染色体末端人工检查文件尚不可用。">Final chromosome-end review files are not available.</p>
    """

    if final_combined_src:
        final_motif_html = f"""
            <div class="ov-subblock">
                <div class="ov-sub-head">
                    <h3 data-i18n-en="Final Genome Motif Distribution" data-i18n-zh="最终基因组端粒 Motif 分布">Final Genome Motif Distribution</h3>
                    <select id="motif-chr-selector" class="chr-selector" aria-label="Select chromosome motif plot">
                        <option value="all" data-i18n-en="All Chromosomes" data-i18n-zh="所有染色体" selected>All Chromosomes</option>
                    </select>
                </div>
                <div class="motif-plot-container">
                    <img id="motif-plot-img" src="{esc(final_combined_src)}" alt="Final telomere motif distribution" style="width: 100%; height: auto; display: block;">
                </div>
            </div>
        """
    else:
        final_motif_html = ""

    brand_icon = degap_logo_html(24)
    theme_btn = theme_toggle_btn_html("themeToggleBtn")
    if project_name:
        heading_html = (
            '<span class="degap-heading-prefix" data-i18n-en="DEGAP (TelSeeker) Report: " '
            'data-i18n-zh="DEGAP (TelSeeker) 报告：">DEGAP (TelSeeker) Report: </span>'
            f'<span class="degap-heading-project" title="{esc(project_name)}">{esc(project_name)}</span>'
        )
        doc_title = f"DEGAP (TelSeeker) Report: {esc(project_name)}"
    else:
        heading_html = (
            '<span class="degap-heading-project" data-i18n-en="DEGAP (TelSeeker) Report" '
            'data-i18n-zh="DEGAP (TelSeeker) 报告">DEGAP (TelSeeker) Report</span>'
        )
        doc_title = "DEGAP (TelSeeker) Report"

    html_content = f"""<!DOCTYPE html>
<html lang="en" data-lang="en" data-theme="light">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{doc_title}</title>
    <style>
{telseeker_report_css()}
.sec-head-left {{ display: inline-flex; align-items: center; gap: 8px; min-width: 0; }}
.sec-num {{
  display: inline-flex; align-items: center; justify-content: center;
  min-width: 24px; height: 20px; padding: 0 6px; border-radius: 4px;
  background: var(--brand-soft); color: var(--brand);
  font-family: var(--font-mono); font-size: 11px; font-weight: 700;
}}
.sec-meta {{ font-size: var(--text-sm); font-weight: 500; color: var(--text-muted); font-variant-numeric: tabular-nums; }}
.ov-subblock + .ov-subblock {{ margin-top: 16px; padding-top: 16px; border-top: 1px solid var(--border-subtle); }}
.ov-sub-head {{ display: flex; align-items: center; justify-content: space-between; gap: 8px 14px; flex-wrap: wrap; margin: 0 0 10px; }}
.ov-sub-head h3 {{ margin: 0; font-size: var(--text-sub); font-weight: 600; color: var(--text-primary); }}
.artifact-inline-links {{ display: flex; flex-wrap: wrap; gap: 8px; margin: 8px 0 12px; }}
.review-evidence {{ display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }}
.review-evidence a, .plot-preview-btn {{
  display: inline-flex; align-items: center; gap: 4px; padding: 2px 8px;
  border-radius: 4px; border: 1px solid var(--border-subtle);
  background: var(--surface-subtle); color: var(--brand);
  font-size: 0.78rem; font-weight: 500; cursor: pointer; text-decoration: none; white-space: nowrap;
}}
.review-evidence a:hover, .plot-preview-btn:hover {{ background: var(--surface-hover); border-color: var(--border-default); text-decoration: none; }}
.chromosome-task-tracks {{ display: grid; gap: 8px; margin: 10px 0 12px; }}
.task-track {{
  display: grid; grid-template-columns: minmax(90px, 150px) minmax(130px, 195px) minmax(80px, 1fr) minmax(130px, 195px);
  align-items: center; gap: 10px; padding: 7px 10px;
  background: var(--surface-subtle); border: 1px solid var(--border-subtle); border-radius: var(--radius-sm);
}}
.task-track-name {{ font-family: var(--font-mono); font-weight: 600; font-size: var(--text-sm); color: var(--text-primary); overflow-wrap: anywhere; }}
.task-track-bar {{
  position: relative; height: 10px; border-radius: 999px;
  background: var(--surface-muted); border: 1px solid var(--border-default);
}}
.end-pill {{
  display: inline-flex; align-items: center; justify-content: space-between; gap: 6px;
  padding: 3px 8px; border-radius: 4px; border: 1px solid var(--border-subtle);
  background: var(--surface-panel); font-size: 0.78rem; min-width: 0; text-decoration: none; color: var(--text-primary);
}}
a.end-pill:hover {{ border-color: var(--brand); background: var(--surface-hover); text-decoration: none; }}
.end-pill-left {{ display: inline-flex; align-items: center; gap: 6px; min-width: 0; }}
.end-side-tag {{ font-family: var(--font-mono); font-size: 0.72rem; font-weight: 700; color: var(--text-muted); }}
.end-delta {{ font-family: var(--font-mono); font-size: 0.74rem; font-weight: 600; color: var(--tone-ok-ink); white-space: nowrap; }}
.end-marker {{ display: inline-block; width: 10px; height: 10px; border-radius: 50%; flex-shrink: 0; }}
.end-marker.not-targeted {{ background: var(--border-strong); }}
.end-marker.targeted {{ background: var(--brand); }}
.end-marker.connected {{ background: var(--gen-closed); }}
.end-marker.failed {{ background: var(--tone-warn-ink); }}
.task-legend {{ display: flex; flex-wrap: wrap; gap: 14px; color: var(--ink-secondary); font-size: 0.81rem; }}
.task-legend > span {{ display: inline-flex; align-items: center; gap: 6px; }}
.matrix-toolbar {{
  display: flex; align-items: center; justify-content: space-between; gap: 10px;
  flex-wrap: wrap; margin-bottom: 10px;
}}
.filter-pills {{
  display: inline-flex; flex-wrap: wrap; gap: 2px; padding: 2px;
  background: var(--surface-muted); border: 1px solid var(--border-subtle); border-radius: 6px;
}}
.filter-pill {{
  border: 0; background: transparent; color: var(--text-secondary);
  padding: 4px 10px; border-radius: 4px; font: inherit; font-size: var(--text-xs);
  font-weight: 500; cursor: pointer;
}}
.filter-pill.active {{
  background: var(--surface-panel); color: var(--brand); font-weight: 650;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.08);
}}
.matrix-search {{
  height: 30px; min-width: 210px; padding: 0 10px; border-radius: var(--radius-sm);
  border: 1px solid var(--border-default); background: var(--surface-panel);
  color: var(--text-primary); font: inherit; font-size: var(--text-sm);
}}
.chr-selector {{ background: var(--surface); border: 1px solid var(--border-default); color: var(--ink); padding: 5px 10px; border-radius: var(--radius-sm); font: inherit; font-size: 13px; cursor: pointer; min-width: 160px; max-width: 100%; }}
.chr-selector:hover {{ border-color: var(--accent); }}
.motif-plot-container {{ text-align: center; background: var(--surface); padding: 10px; border-radius: var(--radius-sm); border: 1px solid var(--border); }}
.motif-plot-container img {{ max-width: 100%; height: auto; }}
.global-ev-cell {{ font-size: 0.8rem; min-width: 195px; }}
.global-ev-meta {{ margin-top: 3px; color: var(--ink-secondary); font-variant-numeric: tabular-nums; }}
.global-ev-link {{ margin-left: 6px; font-size: 0.76rem; white-space: nowrap; }}
.need-ext-chips {{ display: flex; flex-wrap: wrap; gap: 6px; margin: 0; padding: 0; list-style: none; }}
.need-ext-chip {{
  display: inline-flex; align-items: center; gap: 6px; padding: 4px 9px;
  border-radius: 4px; border: 1px solid var(--border-subtle);
  background: var(--surface-subtle); color: var(--text-primary); font-family: var(--font-mono); font-size: 0.8rem;
}}
.need-ext-chip b {{ color: var(--brand); font-size: 0.74rem; }}
dialog.motif-dialog {{
  width: min(980px, calc(100vw - 28px)); max-height: calc(100vh - 36px);
  padding: 0; border: 1px solid var(--border-default); border-radius: var(--radius-md);
  background: var(--surface-panel); color: var(--text-primary);
  box-shadow: 0 20px 50px rgba(15, 23, 42, 0.25);
}}
dialog.motif-dialog::backdrop {{ background: rgba(15, 23, 42, 0.45); }}
.motif-dlg-head {{
  display: flex; align-items: center; justify-content: space-between; gap: 12px;
  padding: 10px 16px; border-bottom: 1px solid var(--border-subtle);
}}
.motif-dlg-body {{ padding: 14px 16px; overflow: auto; max-height: calc(100vh - 110px); text-align: center; }}
.motif-dlg-body img {{ max-width: 100%; height: auto; }}
.motif-dlg-close {{
  border: 1px solid var(--border-subtle); background: var(--surface-subtle);
  color: var(--text-secondary); border-radius: 4px; padding: 3px 10px; cursor: pointer; font: inherit; font-size: var(--text-sm);
}}
@media (max-width: 860px) {{
  .task-track {{ grid-template-columns: minmax(0, 1fr); gap: 6px; }}
  .task-track-bar {{ display: none; }}
  .card-header {{ flex-wrap: wrap; gap: 10px; }}
}}
    </style>
</head>
<body>
    <header class="degap-topbar">
        <div class="degap-topbar-inner">
            <div class="degap-topbar-left">
                {brand_icon}
                <h1>{heading_html}</h1>
            </div>
            <div class="degap-topbar-right">
                <time class="degap-time" datetime="{esc(now_str)}" title="{esc(now_str)}">{esc(header_time)}</time>
                <span class="hdr-sep" aria-hidden="true"></span>
                <div class="language-switcher" role="group" aria-label="Language Switcher">
                    <button class="language-btn" data-lang="zh" type="button" aria-pressed="false" aria-label="切换为中文">中文</button>
                    <button class="language-btn active" data-lang="en" type="button" aria-pressed="true" aria-label="Switch to English">EN</button>
                </div>
                {theme_btn}
            </div>
        </div>
    </header>

    <main class="container">
        <!-- 01 KPI Strip -->
        <section class="card" id="kpi-overview">
            <div class="card-header">
                <span class="sec-head-left">
                    <span class="sec-num">01</span>
                    <span data-i18n-en="Core Metrics Overview" data-i18n-zh="核心指标概览">Core Metrics Overview</span>
                </span>
                <span class="report-eyebrow">CGAT · DEGAP (TelSeeker)</span>
            </div>
            <div class="card-content">
                <div class="metrics-grid metrics-grid-six">
                    <div class="metric-card">
                        <div class="metric-label" data-i18n-en="Inspected Ends (2N)" data-i18n-zh="总检测末端数 (2N)">Inspected Ends (2N)</div>
                        <div class="metric-value">{inspected_ends_count:,}</div>
                        <div class="metric-note" data-i18n-en="{chrom_count:,} chromosomes (5&prime; L / 3&prime; R)" data-i18n-zh="{chrom_count:,} 条染色体（5&prime; L / 3&prime; R）">{chrom_count:,} chromosomes (5&prime; L / 3&prime; R)</div>
                    </div>
                    <div class="metric-card">
                        <div class="metric-label" data-i18n-en="Target Candidate Ends" data-i18n-zh="候选待修补末端数">Target Candidate Ends</div>
                        <div class="metric-value accent">{target_ends_count:,}</div>
                        <div class="metric-note" data-i18n-en="{len(extension_results):,} Part2 tasks executed" data-i18n-zh="已执行 {len(extension_results):,} 个末端延伸任务">{len(extension_results):,} Part2 tasks executed</div>
                    </div>
                    <div class="metric-card">
                        <div class="metric-label" data-i18n-en="Connected / Extended Ends" data-i18n-zh="成功连接 / 延伸末端数">Connected / Extended Ends</div>
                        <div class="metric-value ok">{connected_count:,}</div>
                        <div class="metric-note" data-i18n-en="Direct: {direct_count:,} · Iterative: {iter_ext_count:,} · Failed: {failed_count:,}" data-i18n-zh="直连：{direct_count:,} · 多轮延伸：{iter_ext_count:,} · 未连：{failed_count:,}">Direct: {direct_count:,} · Iterative: {iter_ext_count:,} · Failed: {failed_count:,}</div>
                    </div>
                    <div class="metric-card">
                        <div class="metric-label" data-i18n-en="Support Tier" data-i18n-zh="独立分子佐证分级">Support Tier</div>
                        <div class="metric-value">{esc(support_kpi_val)}</div>
                        <div class="metric-note" data-i18n-en="{support_kpi_note_en}" data-i18n-zh="{support_kpi_note_zh}">{support_kpi_note_en}</div>
                    </div>
                    <div class="metric-card">
                        <div class="metric-label" data-i18n-en="Net Added Bases" data-i18n-zh="新增延伸总碱基数">Net Added Bases</div>
                        <div class="metric-value ok">{esc(added_kpi_val)}</div>
                        <div class="metric-note" data-i18n-en="{esc(added_kpi_note_en)}" data-i18n-zh="{esc(added_kpi_note_zh)}">{esc(added_kpi_note_en)}</div>
                    </div>
                    <div class="metric-card">
                        <div class="metric-label" data-i18n-en="Target Telomere Motif" data-i18n-zh="目标端粒 Motif">Target Telomere Motif</div>
                        <div class="metric-value mono">{esc(motif)}</div>
                        <div class="metric-note" data-i18n-en="Reads: {telo_reads_stats['total_reads']:,} (L {telo_reads_stats.get('left_reads', 0):,} / R {telo_reads_stats.get('right_reads', 0):,})" data-i18n-zh="端粒 Reads：{telo_reads_stats['total_reads']:,}（L {telo_reads_stats.get('left_reads', 0):,} / R {telo_reads_stats.get('right_reads', 0):,}）">Reads: {telo_reads_stats['total_reads']:,} (L {telo_reads_stats.get('left_reads', 0):,} / R {telo_reads_stats.get('right_reads', 0):,})</div>
                    </div>
                </div>
            </div>
        </section>

        <!-- 02 Chromosome Dual-End Panorama & Extension Matrix -->
        <section class="card" id="dual-end-panorama">
            <div class="card-header">
                <span class="sec-head-left">
                    <span class="sec-num">02</span>
                    <span data-i18n-en="Chromosome-End Task Status &amp; Extension Matrix" data-i18n-zh="染色体双端（5&prime; L / 3&prime; R）全景与延伸矩阵">Chromosome-End Task Status &amp; Extension Matrix</span>
                </span>
                <span class="sec-meta" data-i18n-en="5&prime; Left &rarr; 3&prime; Right terminal state &amp; per-end receipts" data-i18n-zh="5&prime; 左端 &rarr; 3&prime; 右端状态与逐端连接凭证">5&prime; Left &rarr; 3&prime; Right terminal state &amp; per-end receipts</span>
            </div>
            <div class="card-content">
                <div class="ov-subblock">
                    <div class="ov-sub-head">
                        <h3 data-i18n-en="Chromosome-End Task Status" data-i18n-zh="染色体末端任务状态">Chromosome-End Task Status</h3>
                        <div class="task-legend">
                            <span><i class="end-marker not-targeted"></i> <span data-i18n-en="Not targeted" data-i18n-zh="未选择">Not targeted</span></span>
                            <span><i class="end-marker targeted"></i> <span data-i18n-en="Targeted" data-i18n-zh="已选择">Targeted</span></span>
                            <span><i class="end-marker connected"></i> <span data-i18n-en="Connected" data-i18n-zh="已连接">Connected</span></span>
                            <span><i class="end-marker failed"></i> <span data-i18n-en="Failed" data-i18n-zh="延伸失败">Failed</span></span>
                        </div>
                    </div>
                    <div id="chromosome-task-tracks" class="chromosome-task-tracks"></div>
                    <p class="section-note" style="margin:6px 0 0;"
                       data-i18n-en="Shows target selection and connection status only. Connected does not mean telomere-complete."
                       data-i18n-zh="仅展示目标选择与连接状态；Connected 不代表端粒完整。">
                        Shows target selection and connection status only. Connected does not mean telomere-complete.
                    </p>
                </div>

                <div class="ov-subblock">
                    <div class="ov-sub-head">
                        <h3 data-i18n-en="Chromosome End Extension" data-i18n-zh="染色体端延伸明细">Chromosome End Extension</h3>
                    </div>
                    <div class="matrix-toolbar">
                        <div class="filter-pills" role="group" aria-label="Filter extension tasks">
                            <button type="button" class="filter-pill active" data-ext-filter="all" data-i18n-en="All" data-i18n-zh="全部">All</button>
                            <button type="button" class="filter-pill" data-ext-filter="connected" data-i18n-en="Connected" data-i18n-zh="已连接">Connected</button>
                            <button type="button" class="filter-pill" data-ext-filter="direct" data-i18n-en="Direct Check" data-i18n-zh="直连">Direct Check</button>
                            <button type="button" class="filter-pill" data-ext-filter="extension" data-i18n-en="Iterative Extension" data-i18n-zh="多轮延伸">Iterative Extension</button>
                            <button type="button" class="filter-pill" data-ext-filter="failed" data-i18n-en="Failed" data-i18n-zh="未连接">Failed</button>
                        </div>
                        <input type="search" id="extension-search" class="matrix-search" placeholder="Search chromosome end or read..." aria-label="Search extension tasks">
                    </div>
                    <div class="table-container">
                        <table id="extension-table">
                            <thead>
                                <tr>
                                    <th data-i18n-en="Chr End" data-i18n-zh="染色体端">Chr End</th>
                                    <th data-i18n-en="Extended" data-i18n-zh="是否连接">Extended</th>
                                    <th data-i18n-en="Connection / Tier" data-i18n-zh="连接方式 / 佐证分级">Connection / Tier</th>
                                    <th data-i18n-en="Rounds" data-i18n-zh="轮次">Rounds</th>
                                    <th data-i18n-en="Net Growth (&Delta; bp)" data-i18n-zh="净延伸 (&Delta; bp)">Net Growth (&Delta; bp)</th>
                                    <th data-i18n-en="Linked Sequence Length" data-i18n-zh="拼接后序列长度" title="Full length of the final linked sequence (linker.fa), not chromosome-side assembly growth alone">Linked Sequence Length</th>
                                    <th data-i18n-en="Connected Read" data-i18n-zh="连接 Read">Connected Read</th>
                                    <th data-i18n-en="Target Evidence" data-i18n-zh="目标检索证据">Target Evidence</th>
                                    <th data-i18n-en="Details" data-i18n-zh="过程报告">Details</th>
                                </tr>
                            </thead>
                            <tbody id="extension-tbody">
                                <!-- Populated by JavaScript -->
                            </tbody>
                        </table>
                    </div>
                    <details class="fold-inline" style="margin:8px 0 0;">
                        <summary data-i18n-en="Metric &amp; evidence notes" data-i18n-zh="指标与证据口径说明">Metric &amp; evidence notes</summary>
                        <p data-i18n-en="Net Growth (&Delta; bp) measures terminal bases added beyond the initial seed; Linked Sequence Length reports the full final linker FASTA length (linker.fa), not chromosome-side assembly growth alone. Target evidence summarizes per-end bounded-batch large-pool search counts (pool / retrieved / batches / eligible), decision reason, selected tel-read tail vs tested outward junction span, and lower-bound read support (&ge; N, not an exact total). Legacy runs without diagnostics show Unavailable."
                           data-i18n-zh="净延伸（&Delta; bp）统计超出初始 seed 的新增末端碱基数；拼接后序列长度显示最终 linker FASTA（linker.fa）的全长，而非仅染色体侧组装延伸长度。目标检索证据汇总各端有界批次大池检索计数（池 / 检索 / 批次 / 合格）、判定原因、入选端粒 read 尾长与实测向外接合区跨度，以及 read 佐证下界（&ge; N，并非精确总数）。缺少诊断文件的旧版运行显示为不可用。">
                            Net Growth (&Delta; bp) measures terminal bases added beyond the initial seed; Linked Sequence Length reports the full final linker FASTA length (linker.fa), not chromosome-side assembly growth alone. Target evidence summarizes per-end bounded-batch large-pool search counts (pool / retrieved / batches / eligible), decision reason, selected tel-read tail vs tested outward junction span, and lower-bound read support (&ge; N, not an exact total). Legacy runs without diagnostics show Unavailable.
                        </p>
                    </details>
                </div>
            </div>
        </section>

        <!-- 03 Terminal Motif Distribution & Manual Sequence Review -->
        <section class="card" id="motif-sequence-review">
            <div class="card-header">
                <span class="sec-head-left">
                    <span class="sec-num">03</span>
                    <span data-i18n-en="Final Chromosome-End Manual Review &amp; Motif Distribution" data-i18n-zh="最终染色体末端 Motif 分布与序列核验">Final Chromosome-End Manual Review &amp; Motif Distribution</span>
                </span>
            </div>
            <div class="card-content">
                <div class="notice notice-neutral">
                    <p data-i18n-en="Review the final chromosome-end sequences and motif plots manually. A successful extension means that a linker was produced; it is not an automatic telomere-completeness call. Terminal motif detection or linker connection provides per-end evidence and does not automatically declare an entire chromosome gap-free T2T."
                       data-i18n-zh="请人工检查最终染色体末端序列和 motif 图。延伸成功仅表示已生成 linker，端粒 Motif 检出或 Linker 成功连接属于独立末端证据，不等同于自动判定端粒完整或宣称整条染色体达到无缺口 T2T。">
                        Review the final chromosome-end sequences and motif plots manually. A successful extension means that a linker was produced; it is not an automatic telomere-completeness call. Terminal motif detection or linker connection provides per-end evidence and does not automatically declare an entire chromosome gap-free T2T.
                    </p>
                </div>
                {final_motif_html}
                <div class="ov-subblock">
                    <div class="ov-sub-head">
                        <h3 data-i18n-en="Final Chromosome-End Manual Review" data-i18n-zh="最终染色体末端人工检查表">Final Chromosome-End Manual Review</h3>
                    </div>
                    {final_review_links}
                    <div class="table-container">
                        <table id="final-review-table">
                            <thead>
                                <tr>
                                    <th data-i18n-en="Chromosome" data-i18n-zh="染色体">Chromosome</th>
                                    <th data-i18n-en="End" data-i18n-zh="端点">End</th>
                                    <th data-i18n-en="Sequence Length" data-i18n-zh="窗口长度">Sequence Length</th>
                                    <th data-i18n-en="Extension Status" data-i18n-zh="延伸状态">Extension Status</th>
                                    <th data-i18n-en="Review Evidence" data-i18n-zh="检查证据">Review Evidence</th>
                                    <th data-i18n-en="Final Assessment" data-i18n-zh="最终判定">Final Assessment</th>
                                </tr>
                            </thead>
                            <tbody id="final-review-tbody"></tbody>
                        </table>
                    </div>
                </div>
            </div>
        </section>

        <!-- Secondary details folded -->
        <div class="fold-panel">
            <details class="fold">
                <summary><span class="fold-title" data-i18n-en="Initial Chromosome-End Manual Review" data-i18n-zh="初始染色体末端人工检查">Initial Chromosome-End Manual Review</span></summary>
                <div class="fold-body">
                    {initial_review_html}
                    <div class="table-container">
                        <table id="initial-review-table">
                            <thead>
                                <tr>
                                    <th data-i18n-en="Chromosome" data-i18n-zh="染色体">Chromosome</th>
                                    <th data-i18n-en="End" data-i18n-zh="端点">End</th>
                                    <th data-i18n-en="Sequence Length" data-i18n-zh="窗口长度">Sequence Length</th>
                                    <th data-i18n-en="Selected Target" data-i18n-zh="人工选择目标">Selected Target</th>
                                    <th data-i18n-en="Review Evidence" data-i18n-zh="检查证据">Review Evidence</th>
                                </tr>
                            </thead>
                            <tbody id="initial-review-tbody"></tbody>
                        </table>
                    </div>
                </div>
            </details>
            <details class="fold">
                <summary><span class="fold-title" data-i18n-en="Target Ends &amp; Extracted Reads Files" data-i18n-zh="目标端点与提取的 Reads 文件">Target Ends &amp; Extracted Reads Files</span></summary>
                <div class="fold-body">
                    <div id="need-extension-list" style="margin-bottom:10px;">
                        <!-- Populated by JavaScript -->
                    </div>
                    <ul style="margin:0;padding-left:18px;color:var(--ink-muted);font-size:0.83rem;" data-i18n-wrapper="file-list">
                        {"".join(f"<li>{esc(f)}</li>" for f in telo_reads_stats.get('files', [])) if telo_reads_stats.get('files') else "<li data-i18n-en='No files found' data-i18n-zh='未找到文件'>No files found</li>"}
                    </ul>
                </div>
            </details>
        </div>

        <div class="footer" data-i18n-en="DEGAP (TelSeeker) Report · Generated by TelSeekerVisualizer.py." data-i18n-zh="DEGAP (TelSeeker) 报告 · 由 TelSeekerVisualizer.py 生成。">DEGAP (TelSeeker) Report · Generated by TelSeekerVisualizer.py.</div>
    </main>

    <dialog id="motif-preview-dialog" class="motif-dialog">
        <div class="motif-dlg-head">
            <strong id="motif-dlg-title">Motif Plot</strong>
            <button type="button" class="motif-dlg-close" id="motif-dlg-close" data-i18n-en="Close" data-i18n-zh="关闭">Close</button>
        </div>
        <div class="motif-dlg-body">
            <img id="motif-dlg-img" src="" alt="Chromosome motif plot">
        </div>
    </dialog>

    <script>
        // Data from Python
        const needExtensionList = {js_need_extension_list};
        const extensionResults = {js_extension_results};
        const initialReviewRows = {js_initial_review_rows};
        const finalReviewRows = {js_final_review_rows};
        const motifChromosomes = {js_chrom_names};
        const finalMotifPlots = {js_final_motif_map};

        function readPref(key) {{
            try {{ return window.localStorage ? window.localStorage.getItem(key) : null; }} catch (e) {{ return null; }}
        }}
        function writePref(key, val) {{
            try {{ if (window.localStorage) window.localStorage.setItem(key, val); }} catch (e) {{}}
        }}
        function applyTheme(theme, persist) {{
            const tVal = theme === 'dark' ? 'dark' : 'light';
            document.documentElement.setAttribute('data-theme', tVal);
            if (persist) writePref('cgat_report_theme', tVal);
        }}
        const initTheme = readPref('cgat_report_theme');
        if (initTheme === 'dark' || initTheme === 'light') {{
            applyTheme(initTheme, false);
        }}

        let currentLang = readPref('cgat_report_lang') === 'zh' ? 'zh' : 'en';
        let currentExtFilter = 'all';
        let currentExtQuery = '';
        let languageButtons = [];

        const translations = {{
            en: {{
                no_extension_needed: 'No target chromosome ends were supplied.',
                no_extension_data: 'No extension tasks match the current filter.',
                yes: 'Yes',
                no: 'No',
                sequence: 'Sequence',
                motif_plot: 'Motif plot',
                connected: 'Connected',
                failed: 'Failed',
                targeted: 'Targeted',
                not_targeted: 'Not targeted',
                manual_review: 'Manual review',
                no_review_data: 'No chromosome-end review data available.',
                unavailable: 'Unavailable',
                direct: 'Direct',
                direct_single: 'Direct (Single)',
                direct_tandem: 'Direct (Tandem)',
                extension: 'Extension',
                tier_multi_molecule: 'Multi-molecule',
                tier_single_molecule_best: 'Single-best',
                view_report: 'Report ↗',
                search_placeholder: 'Search chromosome end or read...',
                reason_connected: 'Connected',
                reason_insufficient_read_support: 'Insufficient read support',
                reason_no_eligible_alignment: 'No eligible alignment',
                reason_no_sampled_nonrepeat_anchor: 'No sampled non-repeat anchor',
                ev_pool: 'Pool',
                ev_retrieved: 'Retrieved',
                ev_batches: 'Batches',
                ev_eligible: 'Eligible',
                ev_support: 'Support',
                ev_tail: 'Tel-read tail',
                ev_junction: 'Junction tested',
                lower_bound: 'lower bound',
                diagnostics: 'JSON'
            }},
            zh: {{
                no_extension_needed: '未提供需要延伸的目标染色体端。',
                no_extension_data: '当前筛选条件下没有匹配的延伸任务。',
                yes: '是',
                no: '否',
                sequence: '末端序列',
                motif_plot: 'Motif 图',
                connected: '已连接',
                failed: '延伸失败',
                targeted: '已选择',
                not_targeted: '未选择',
                manual_review: '人工检查',
                no_review_data: '没有可用的染色体末端检查数据。',
                unavailable: '不可用',
                direct: '直连',
                direct_single: '直连（单分子）',
                direct_tandem: '直连（串联替换）',
                extension: '多轮延伸',
                tier_multi_molecule: '多分子佐证',
                tier_single_molecule_best: '单分子最优',
                view_report: '详情 ↗',
                search_placeholder: '搜索染色体端或 Read ID...',
                reason_connected: '已连接',
                reason_insufficient_read_support: '支持 read 不足',
                reason_no_eligible_alignment: '无合格比对',
                reason_no_sampled_nonrepeat_anchor: '无采样非重复锚点命中',
                ev_pool: '池',
                ev_retrieved: '检索',
                ev_batches: '批次',
                ev_eligible: '合格',
                ev_support: '佐证',
                ev_tail: '端粒尾长',
                ev_junction: '实测接合区',
                lower_bound: '下界',
                diagnostics: '诊断'
            }}
        }};

        function t(key) {{
            const langPack = translations[currentLang] || translations.en;
            if (langPack && Object.prototype.hasOwnProperty.call(langPack, key)) {{
                return langPack[key];
            }}
            if (translations.en && Object.prototype.hasOwnProperty.call(translations.en, key)) {{
                return translations.en[key];
            }}
            return key;
        }}

        function applyAttributeTranslations(lang) {{
            const langAttr = lang === 'zh' ? 'zh-CN' : 'en';
            document.documentElement.setAttribute('lang', langAttr);
            document.documentElement.setAttribute('data-lang', lang === 'zh' ? 'zh' : 'en');
            document.querySelectorAll('[data-i18n-en]').forEach((node) => {{
                const value = node.getAttribute('data-i18n-' + lang);
                if (value !== null) {{
                    node.innerHTML = value;
                }}
            }});
            const searchInput = document.getElementById('extension-search');
            if (searchInput) searchInput.placeholder = t('search_placeholder');
        }}

        function setActiveLanguageButton() {{
            languageButtons.forEach((btn) => {{
                const isActive = btn.getAttribute('data-lang') === currentLang;
                if (isActive) {{
                    btn.classList.add('active');
                    btn.setAttribute('aria-pressed', 'true');
                }} else {{
                    btn.classList.remove('active');
                    btn.setAttribute('aria-pressed', 'false');
                }}
            }});
        }}

        function getConnectionTypeLabel(type) {{
            if (!type) {{
                return 'NA';
            }}
            const normalized = String(type).trim().toLowerCase();
            if (normalized === 'direct') {{
                return t('direct');
            }}
            if (normalized === 'direct (single)' || normalized === 'direct_single_best') {{
                return t('direct_single');
            }}
            if (normalized === 'direct (tandem)' || normalized === 'isolated_tandem_replacement') {{
                return t('direct_tandem');
            }}
            if (normalized === 'extension') {{
                return t('extension');
            }}
            if (normalized === 'na' || normalized === 'n/a' || normalized === 'none') {{
                return 'NA';
            }}
            return type;
        }}

        function refreshLanguageSensitiveContent() {{
            populateInitialReviewTable();
            populateNeedExtensionList();
            populateExtensionTable();
            populateFinalReviewTable();
            generateChromosomeTaskTracks();
            try {{
                const sel = document.getElementById('motif-chr-selector');
                if (sel) {{
                    const firstOpt = sel.querySelector('option[value="all"]');
                    if (firstOpt) {{
                        firstOpt.textContent = currentLang === 'zh' ? '所有染色体' : 'All Chromosomes';
                    }}
                }}
            }} catch (e) {{}}
        }}

        function updateLanguage(lang, persist) {{
            if (!lang) {{
                return;
            }}
            currentLang = lang === 'zh' ? 'zh' : 'en';
            if (persist) {{
                writePref('cgat_report_lang', currentLang);
            }}
            applyAttributeTranslations(currentLang);
            refreshLanguageSensitiveContent();
            setActiveLanguageButton();
        }}

        function openMotifPreview(src, label) {{
            if (!src) return;
            const dlg = document.getElementById('motif-preview-dialog');
            const img = document.getElementById('motif-dlg-img');
            const ttl = document.getElementById('motif-dlg-title');
            if (dlg && img && typeof dlg.showModal === 'function') {{
                img.src = src;
                if (ttl) ttl.textContent = label || 'Motif Plot';
                dlg.showModal();
            }}
        }}

        document.addEventListener('DOMContentLoaded', () => {{
            languageButtons = Array.prototype.slice.call(document.querySelectorAll('.language-btn'));
            languageButtons.forEach((btn) => {{
                btn.addEventListener('click', () => {{
                    updateLanguage(btn.getAttribute('data-lang'), true);
                }});
            }});

            const themeBtn = document.getElementById('themeToggleBtn');
            if (themeBtn) {{
                themeBtn.addEventListener('click', () => {{
                    const next = document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
                    applyTheme(next, true);
                }});
            }}

            document.querySelectorAll('[data-ext-filter]').forEach((pill) => {{
                pill.addEventListener('click', () => {{
                    currentExtFilter = pill.getAttribute('data-ext-filter') || 'all';
                    document.querySelectorAll('[data-ext-filter]').forEach(p => p.classList.toggle('active', p === pill));
                    populateExtensionTable();
                }});
            }});

            const searchInput = document.getElementById('extension-search');
            if (searchInput) {{
                searchInput.addEventListener('input', () => {{
                    currentExtQuery = (searchInput.value || '').trim().toLowerCase();
                    populateExtensionTable();
                }});
            }}

            const dlg = document.getElementById('motif-preview-dialog');
            const dlgClose = document.getElementById('motif-dlg-close');
            if (dlg && dlgClose) {{
                dlgClose.addEventListener('click', () => dlg.close());
                dlg.addEventListener('click', (ev) => {{
                    if (ev.target === dlg) dlg.close();
                }});
            }}

            document.addEventListener('click', (ev) => {{
                const btn = ev.target && ev.target.closest ? ev.target.closest('[data-plot-src]') : null;
                if (btn) {{
                    ev.preventDefault();
                    openMotifPreview(btn.getAttribute('data-plot-src'), btn.getAttribute('data-plot-label'));
                }}
            }});

            updateLanguage(currentLang, false);

            // Initialize motif selector backed by inline Base64 data URIs
            const motifSelector = document.getElementById('motif-chr-selector');
            const motifImg = document.getElementById('motif-plot-img');
            if (motifSelector && motifImg) {{
                try {{
                    (motifChromosomes || []).forEach(chr => {{
                        if (finalMotifPlots && finalMotifPlots[chr]) {{
                            const opt = document.createElement('option');
                            opt.value = chr;
                            opt.textContent = chr;
                            motifSelector.appendChild(opt);
                        }}
                    }});
                }} catch (e) {{}}

                motifSelector.addEventListener('change', () => {{
                    const val = motifSelector.value;
                    if (finalMotifPlots && finalMotifPlots[val]) {{
                        motifImg.src = finalMotifPlots[val];
                    }} else if (finalMotifPlots && finalMotifPlots.all) {{
                        motifImg.src = finalMotifPlots.all;
                    }}
                }});
            }}
        }});

        function escapeHtml(value) {{
            return String(value ?? '')
                .replaceAll('&', '&amp;')
                .replaceAll('<', '&lt;')
                .replaceAll('>', '&gt;')
                .replaceAll('"', '&quot;')
                .replaceAll("'", '&#039;');
        }}

        function evidenceLinks(row, stageLabel) {{
            const links = [];
            if (row.sequence_href) {{
                links.push(`<a href="${{escapeHtml(row.sequence_href)}}">${{t('sequence')}}</a>`);
            }}
            if (row.plot_href) {{
                const label = `${{row.chromosome}} (${{stageLabel}})`;
                if (String(row.plot_href).startsWith('data:image/')) {{
                    links.push(`<button type="button" class="plot-preview-btn" data-plot-src="${{escapeHtml(row.plot_href)}}" data-plot-label="${{escapeHtml(label)}}">${{t('motif_plot')}}</button>`);
                }} else {{
                    links.push(`<a href="${{escapeHtml(row.plot_href)}}" target="_blank" rel="noopener">${{t('motif_plot')}}</a>`);
                }}
            }}
            return links.length ? links.join(' ') : '-';
        }}

        function populateInitialReviewTable() {{
            const tbody = document.getElementById('initial-review-tbody');
            if (!tbody) return;
            tbody.innerHTML = '';

            if (initialReviewRows.length === 0) {{
                tbody.innerHTML = `<tr><td colspan="5" class="empty-state">${{t('no_review_data')}}</td></tr>`;
                return;
            }}

            initialReviewRows.forEach(row => {{
                const tr = document.createElement('tr');
                const selectedClass = row.selected ? 'selected' : 'not-targeted';
                const selectedLabel = row.selected ? t('yes') : t('no');
                tr.innerHTML = `
                    <td class="mono">${{escapeHtml(row.chromosome)}}</td>
                    <td class="mono">${{escapeHtml(row.end)}}</td>
                    <td class="num">${{Number(row.sequence_length || 0).toLocaleString()}} bp</td>
                    <td><span class="badge badge-${{selectedClass}}">${{selectedLabel}}</span></td>
                    <td class="review-evidence">${{evidenceLinks(row, 'Initial')}}</td>
                `;
                tbody.appendChild(tr);
            }});
        }}

        function populateFinalReviewTable() {{
            const tbody = document.getElementById('final-review-tbody');
            if (!tbody) return;
            tbody.innerHTML = '';

            if (finalReviewRows.length === 0) {{
                tbody.innerHTML = `<tr><td colspan="6" class="empty-state">${{t('no_review_data')}}</td></tr>`;
                return;
            }}

            finalReviewRows.forEach(row => {{
                const status = row.extension_status || 'not_targeted';
                const statusClass = status.replaceAll('_', '-');
                const tr = document.createElement('tr');
                tr.innerHTML = `
                    <td class="mono">${{escapeHtml(row.chromosome)}}</td>
                    <td class="mono">${{escapeHtml(row.end)}}</td>
                    <td class="num">${{Number(row.sequence_length || 0).toLocaleString()}} bp</td>
                    <td><span class="badge badge-${{statusClass}}">${{t(status)}}</span></td>
                    <td class="review-evidence">${{evidenceLinks(row, 'Final')}}</td>
                    <td><span class="badge badge-manual-review">${{t('manual_review')}}</span></td>
                `;
                tbody.appendChild(tr);
            }});
        }}

        function normalizeEndKey(chr, end) {{
            return `${{chr}}.${{end}}`;
        }}

        function generateChromosomeTaskTracks() {{
            const container = document.getElementById('chromosome-task-tracks');
            if (!container) return;
            container.innerHTML = '';

            const extMap = {{}};
            extensionResults.forEach(r => {{
                const key = r.chromosome && r.end ? `${{r.chromosome}}.${{String(r.end).toUpperCase()}}` : r.chr_end;
                extMap[key] = r;
            }});

            const sourceRows = finalReviewRows.length
                ? finalReviewRows
                : initialReviewRows.map(row => ({{
                    ...row,
                    extension_status: row.selected ? 'targeted' : 'not_targeted'
                }}));

            const chromosomeEnds = {{}};
            sourceRows.forEach(row => {{
                if (!chromosomeEnds[row.chromosome]) chromosomeEnds[row.chromosome] = {{}};
                chromosomeEnds[row.chromosome][row.end] = row.extension_status || 'not_targeted';
            }});
            extensionResults.forEach(r => {{
                if (!r.chromosome) return;
                const endKey = String(r.end || '').toUpperCase();
                if (endKey !== 'L' && endKey !== 'R') return;
                if (!chromosomeEnds[r.chromosome]) chromosomeEnds[r.chromosome] = {{}};
                if (!chromosomeEnds[r.chromosome][endKey]) {{
                    chromosomeEnds[r.chromosome][endKey] = r.extended ? 'connected' : 'failed';
                }}
            }});

            const chromNames = Object.keys(chromosomeEnds).sort();
            if (chromNames.length === 0) {{
                container.innerHTML = `<div class="empty-state">${{t('no_review_data')}}</div>`;
                return;
            }}

            function renderEndPill(chr, side, status) {{
                const key = normalizeEndKey(chr, side);
                const ext = extMap[key];
                const cls = status.replaceAll('_', '-');
                const sideLabel = side === 'L' ? "5' L" : "3' R";
                const delta = (ext && typeof ext.net_added_bp === 'number' && ext.net_added_bp > 0)
                    ? `<span class="end-delta">+${{ext.net_added_bp.toLocaleString()}} bp</span>`
                    : '';
                const inner = `
                    <span class="end-pill-left">
                        <i class="end-marker ${{cls}}"></i>
                        <span class="end-side-tag">${{sideLabel}}</span>
                        <span>${{t(status)}}</span>
                    </span>
                    ${{delta}}
                `;
                if (ext) {{
                    const href = `${{ext.chr_end}}.report.html`;
                    return `<a class="end-pill" href="${{escapeHtml(href)}}" target="_blank" rel="noopener" title="${{escapeHtml(ext.chr_end)}}">${{inner}}</a>`;
                }}
                return `<span class="end-pill">${{inner}}</span>`;
            }}

            chromNames.forEach(chromosome => {{
                const ends = chromosomeEnds[chromosome];
                const leftStatus = ends.L || 'not_targeted';
                const rightStatus = ends.R || 'not_targeted';
                const track = document.createElement('div');
                track.className = 'task-track';
                track.innerHTML = `
                    <div class="task-track-name">${{escapeHtml(chromosome)}}</div>
                    ${{renderEndPill(chromosome, 'L', leftStatus)}}
                    <div class="task-track-bar" aria-hidden="true"></div>
                    ${{renderEndPill(chromosome, 'R', rightStatus)}}
                `;
                container.appendChild(track);
            }});
        }}

        function populateNeedExtensionList() {{
            const container = document.getElementById('need-extension-list');
            if (!container) return;
            container.innerHTML = '';

            if (needExtensionList.length === 0) {{
                const msg = document.createElement('p');
                msg.className = 'muted';
                msg.textContent = t('no_extension_needed');
                container.appendChild(msg);
                return;
            }}

            const list = document.createElement('ul');
            list.className = 'need-ext-chips';
            needExtensionList.forEach((chrEnd, index) => {{
                const li = document.createElement('li');
                li.className = 'need-ext-chip';
                li.innerHTML = `<b>#${{index + 1}}</b><span>${{escapeHtml(chrEnd)}}</span>`;
                list.appendChild(li);
            }});
            container.appendChild(list);
        }}

        function formatOptionalCount(val) {{
            return (typeof val === 'number' && Number.isFinite(val)) ? val.toLocaleString() : t('unavailable');
        }}

        function formatOptionalBp(val) {{
            return (typeof val === 'number' && Number.isFinite(val)) ? `${{val.toLocaleString()}} bp` : t('unavailable');
        }}

        function renderTargetEvidenceCell(ev) {{
            if (!ev || !ev.available) {{
                return `<span class="muted">${{t('unavailable')}}</span>`;
            }}
            const reasonKey = ev.reason ? ('reason_' + ev.reason) : '';
            const reasonLabel = (reasonKey && Object.prototype.hasOwnProperty.call(translations.en, reasonKey))
                ? t(reasonKey)
                : (ev.reason ? escapeHtml(ev.reason) : t('unavailable'));
            const tone = ev.reason === 'connected' ? 'ok'
                : (ev.reason === 'insufficient_read_support' || ev.reason === 'no_eligible_alignment') ? 'warn'
                : ev.reason === 'no_sampled_nonrepeat_anchor' ? 'muted' : 'info';
            const poolText = formatOptionalCount(ev.pool_records);
            const retText = formatOptionalCount(ev.retrieved_records);
            const batchText = formatOptionalCount(ev.alignment_batches);
            const eligText = formatOptionalCount(ev.eligible_records);
            const tailText = formatOptionalBp(ev.selected_tail_bases);
            const juncText = formatOptionalBp(ev.junction_bases_tested);
            let supportText = t('unavailable');
            if (typeof ev.support_count_lower_bound === 'number' && Number.isFinite(ev.support_count_lower_bound)) {{
                const lbPrefix = ev.support_count_lower_bound > 0 ? '&ge; ' : '';
                supportText = `${{lbPrefix}}${{ev.support_count_lower_bound.toLocaleString()}} (${{t('lower_bound')}})`;
            }}
            const diagLink = ev.diagnostics_href
                ? `<a class="global-ev-link" href="${{escapeHtml(ev.diagnostics_href)}}" target="_blank" rel="noopener">${{t('diagnostics')}}</a>`
                : '';
            return `
                <div class="global-ev-cell">
                    <span class="badge badge-${{tone}}">${{reasonLabel}}</span>${{diagLink}}
                    <div class="global-ev-meta">${{t('ev_pool')}}: ${{poolText}} · ${{t('ev_retrieved')}}: ${{retText}} · ${{t('ev_batches')}}: ${{batchText}} · ${{t('ev_eligible')}}: ${{eligText}} · ${{t('ev_support')}}: ${{supportText}}</div>
                    <div class="global-ev-meta">${{t('ev_tail')}}: ${{tailText}} · ${{t('ev_junction')}}: ${{juncText}}</div>
                </div>
            `;
        }}

        function renderSupportTierBadge(row) {{
            const rawTier = String(row.support_tier || '').trim().toLowerCase();
            if (rawTier === 'multi_molecule') {{
                return ` <span class="badge badge-ok">${{t('tier_multi_molecule')}}</span>`;
            }}
            if (rawTier === 'single_molecule_best') {{
                return ` <span class="badge badge-warn">${{t('tier_single_molecule_best')}}</span>`;
            }}
            return '';
        }}

        function populateExtensionTable() {{
            const tbody = document.getElementById('extension-tbody');
            if (!tbody) return;
            tbody.innerHTML = '';

            const filtered = extensionResults.filter(row => {{
                const normType = String(row.connection_type || '').trim().toLowerCase();
                if (currentExtFilter === 'connected' && !row.extended) return false;
                if (currentExtFilter === 'failed' && row.extended) return false;
                if (currentExtFilter === 'direct' && !(row.extended && normType.startsWith('direct'))) return false;
                if (currentExtFilter === 'extension' && !(row.extended && normType === 'extension')) return false;
                if (currentExtQuery) {{
                    const hay = `${{row.chr_end || ''}} ${{row.connected_read || ''}} ${{row.connection_type || ''}}`.toLowerCase();
                    if (!hay.includes(currentExtQuery)) return false;
                }}
                return true;
            }});

            if (filtered.length === 0) {{
                tbody.innerHTML = `<tr><td colspan="9" class="empty-state">${{t('no_extension_data')}}</td></tr>`;
                return;
            }}

            filtered.forEach(row => {{
                const tr = document.createElement('tr');
                const normalizedType = row.connection_type ? String(row.connection_type).trim().toLowerCase() : 'na';
                const connTypeBadge = normalizedType.startsWith('direct') ? 'direct' :
                                      normalizedType === 'extension' ? 'extension' : 'na';
                const extendedLabel = row.extended ? t('yes') : t('no');
                const connectionTypeLabel = getConnectionTypeLabel(row.connection_type);
                const reportFileName = `${{row.chr_end}}.report.html`;
                const netDeltaText = (typeof row.net_added_bp === 'number' && Number.isFinite(row.net_added_bp))
                    ? `${{row.net_added_bp >= 0 ? '+' : ''}}${{row.net_added_bp.toLocaleString()}} bp`
                    : '-';
                tr.innerHTML = `
                    <td class="mono">${{escapeHtml(row.chr_end)}}</td>
                    <td><span class="badge badge-${{row.extended ? 'yes' : 'no'}}">${{extendedLabel}}</span></td>
                    <td><span class="badge badge-${{connTypeBadge}}">${{escapeHtml(connectionTypeLabel)}}</span>${{renderSupportTierBadge(row)}}</td>
                    <td class="num">${{escapeHtml(row.round_num)}}</td>
                    <td class="num">${{netDeltaText}}</td>
                    <td class="num">${{row.extension_length > 0 ? row.extension_length.toLocaleString() + ' bp' : '-'}}</td>
                    <td class="mono" style="font-size: 0.82rem; color: var(--ink-secondary);">${{escapeHtml(row.connected_read)}}</td>
                    <td>${{renderTargetEvidenceCell(row.target_evidence_summary)}}</td>
                    <td><a class="artifact-link" href="${{escapeHtml(reportFileName)}}" target="_blank" rel="noopener" title="DEGAP (TelSeeker) Report · ${{escapeHtml(row.chr_end)}}">${{t('view_report')}}</a></td>
                `;
                tbody.appendChild(tr);
            }});
        }}

    </script>
</body>
</html>"""
    
    # Write HTML file
    with open(output_path, 'w', encoding='utf-8') as f:
        f.write(html_content)
    
    print(f"\n✓ HTML report generated successfully!")
    print(f"  Output: {output_path}")
    print(f"\n{'='*80}\n")


# ============================================================================
# Main Function
# ============================================================================


def generate_all_task_reports(out_dir: Path) -> Tuple[int, int]:
    """
    生成所有单任务报告
    
    Returns:
        (success_count, total_count)
    """
    job_dir = out_dir / 'part2.chr.end.job'
    if not job_dir.exists():
        print(f"  ⚠ Job directory not found: {job_dir}")
        return 0, 0
    
    task_dirs = [d for d in job_dir.iterdir() if d.is_dir() and not d.name.startswith(".")]
    if not task_dirs:
        print(f"  ⚠ No task directories found in {job_dir}")
        return 0, 0
    
    print(f"Found {len(task_dirs)} tasks to process\n")
    
    visual_report_dir = out_dir / 'visual.report'
    visual_report_dir.mkdir(parents=True, exist_ok=True)
    
    success_count = 0
    for task_dir in sorted(task_dirs):
        try:
            chr_end_name = task_dir.name
            print(f"  Processing {chr_end_name}...", end=" ")
            
            # 1. 解析日志
            parser = TelSeekerPart2LogParser(task_dir)
            data = parser.parse()
            
            # 2. 生成HTML
            generator = Part2HTMLReportGenerator(data=data, output_dir=visual_report_dir)
            report_file = generator.generate()
            
            # 3. 重命名
            target_report = visual_report_dir / f'{chr_end_name}.report.html'
            if report_file.exists():
                if target_report.exists():
                    target_report.unlink()
                report_file.rename(target_report)
                print(f"✓")
                success_count += 1
            else:
                print(f"✗ (failed)")
        except Exception as e:
            print(f"✗ (error: {e})")
    
    return success_count, len(task_dirs)

def main():
    parser = argparse.ArgumentParser(
        description='Generate interactive HTML visualization for TelSeeker results'
    )
    parser.add_argument(
        '--out',
        required=True,
        help='TelSeeker output directory path'
    )
    parser.add_argument(
        '-m', '--motif',
        default='TTAGGG',
        help='Telomere motif sequence (default: TTAGGG for vertebrates)'
    )
    
    args = parser.parse_args()
    
    print("\n" + "="*80)
    print("TelSeeker Visualization Report Generator")
    print("="*80)
    print()
    
    # Validate output directory
    out_dir = Path(args.out)
    if not out_dir.exists():
        print(f"Error: Output directory does not exist: {out_dir}")
        sys.exit(1)
    
    # Check for required files
    initial_check = out_dir / 'genome.telomere.check'
    if not initial_check.exists():
        print(f"Warning: Initial telomere check not found: {initial_check}")
        print("  This may indicate TelSeeker has not been run yet.")
    
    # Generate output path to visual.report directory
    visual_report_dir = out_dir / 'visual.report'
    visual_report_dir.mkdir(parents=True, exist_ok=True)
    
    # Validate motif
    motif = args.motif.upper()
    if not motif or not all(c in 'ACGT' for c in motif):
        print(f"Error: Invalid motif '{args.motif}'. Must contain only A, C, G, T.")
        sys.exit(1)
    
    # ========================================
    # 1. Generate Global Report
    # ========================================
    print("\n[1/2] Generating Global Report...")
    print("-" * 80)
    output_path = visual_report_dir / 'Global.report.html'
    generate_html_visualization(out_dir, output_path, motif=motif)
    print(f"  ✓ Global report: {output_path}")
    
    # ========================================
    # 2. Generate Task Reports
    # ========================================
    print("\n[2/2] Generating Task Reports...")
    print("-" * 80)
    success_count, total_count = generate_all_task_reports(out_dir)
    if total_count > 0:
        print(f"  ✓ Task reports: {success_count}/{total_count} successful")
    
    # ========================================
    # Summary
    # ========================================
    print("\n" + "="*80)
    print("Report Generation Complete")
    print("="*80)
    print(f"Output directory: {visual_report_dir}")
    print(f"  - Global.report.html      : Global overview")
    if total_count > 0:
        print(f"  - <Chr.X>.report.html     : {total_count} task reports")
    print("\nOpen Global.report.html in a web browser to view the results.")
    print("="*80 + "\n")


if __name__ == "__main__":
    main()
