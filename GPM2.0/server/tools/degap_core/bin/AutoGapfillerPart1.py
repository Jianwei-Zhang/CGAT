#!/usr/bin/env python3
"""
Reads Preprocessor Module for AutoGapfiller v3
功能：预处理 HiFi/ONT reads，包括格式转换、索引构建、统计生成
"""

import os
import sys
import subprocess
import math
import tempfile
from pathlib import Path
from Bio import SeqIO
import json

from ExtensionFamilies import atomic_json, read_json
from PreparedReads import contract as reads_contract, prepare as prepare_reads
import ExternalReads


class ReadsPreprocessor:
    """Reads预处理器"""
    
    def __init__(self, output_dir, filterDepthHifi=None, filterDepthOnt=None):
        """
        初始化预处理器

        Args:
            output_dir: 输出目录路径（主输出目录）
            filterDepthHifi: HiFi reads 深度过滤参数 (float, 例如 0.3)
            filterDepthOnt: ONT reads 深度过滤参数 (float, 例如 0.2)
        """
        # 主输出目录
        self.main_output_dir = Path(output_dir)

        # 预处理结果保存到 01.reads_preprocessor/ 子目录
        self.output_dir = self.main_output_dir / "01.reads_preprocessor"
        self.output_dir.mkdir(parents=True, exist_ok=True)

        # processed_reads 目录
        self.processed_dir = self.output_dir / "processed_reads"
        self.processed_dir.mkdir(parents=True, exist_ok=True)

        # 深度过滤参数
        self.filterDepthHifi = filterDepthHifi
        self.filterDepthOnt = filterDepthOnt

        # 存储处理结果
        self.hifi_fasta = None
        self.ont_fasta = None
        self.hifi_stats = {}
        self.ont_stats = {}
        self.stats_sources = {}
        self.data_type = None
    
    def process(self, hifi_reads=None, ont_reads=None, *, prepared_hifi_fasta=None,
                prepared_ont_fasta=None, prepared_hifi_parts=None, prepared_ont_parts=None,
                prepared_hifi_manifest=None, prepared_ont_manifest=None, routing=None):
        """
        处理reads文件

        Args:
            hifi_reads: HiFi reads文件路径 (FASTA/FASTQ，支持 .fa/.fasta/.fq/.fastq 及 .gz 压缩)
            ont_reads: ONT reads文件路径 (FASTA/FASTQ，支持 .fa/.fasta/.fq/.fastq 及 .gz 压缩)

        Returns:
            dict: 包含处理结果的字典
        """
        from GapFillDefaults import ROUTING_KEYS, resolve_read_subtraction, use_kmers
        from ReadSubtraction import route
        routing = dict(routing or {})
        explicit_read_sub = routing.get('read_subtraction')
        has_depth_filter = any(v is not None for v in (self.filterDepthHifi, self.filterDepthOnt))
        if explicit_read_sub not in (None, 'off') and has_depth_filter:
            raise ValueError('Use either whole-genome subtraction or legacy depth filtering, not both')
        external = {}
        has_pre_subtracted = False
        for kind, raw, fasta, parts, depth in (
                ('hifi', hifi_reads, prepared_hifi_fasta, prepared_hifi_parts, self.filterDepthHifi),
                ('ont', ont_reads, prepared_ont_fasta, prepared_ont_parts, self.filterDepthOnt)):
            if fasta and depth:
                raise ValueError(f'Depth filtering cannot be combined with prepared {kind} input')
            info = ExternalReads.validate(kind, raw, fasta, parts, self.main_output_dir,
                                          prepared_hifi_manifest if kind == "hifi" else prepared_ont_manifest, baseline=routing.get("baseline"))
            if info:
                if info.get('parent_fasta') and info['path'] != info['parent_fasta']:
                    has_pre_subtracted = True
                    if explicit_read_sub not in (None, 'off'):
                        raise ValueError('Use --read-subtraction off to consume a pre-subtracted library')
                external[kind] = info
        effective_read_sub = resolve_read_subtraction(
            bool(routing.get('baseline')),
            explicit=explicit_read_sub,
            has_depth_filter=has_depth_filter,
            has_pre_subtracted=has_pre_subtracted,
        )
        if effective_read_sub != 'off' or explicit_read_sub is not None:
            routing['read_subtraction'] = effective_read_sub
        if routing.get('read_subtraction') == 'auto':
            for info in external.values():
                info.pop('parts', None)
        hifi_reads = hifi_reads or prepared_hifi_fasta
        ont_reads = ont_reads or prepared_ont_fasta
        if not hifi_reads and not ont_reads:
            raise ValueError("At least one of hifi_reads or ont_reads must be provided")

        config_file = self.output_dir / "preprocessing_config.json"
        pending = self.output_dir / "preprocessing-inputs.json"
        input_contract = {"reads": reads_contract(hifi_reads, ont_reads),
                          "depth_hifi": self.filterDepthHifi, "depth_ont": self.filterDepthOnt}
        config = read_json(config_file) if config_file.exists() else None
        if routing.get('read_subtraction', 'off') != 'off' or routing.get('kmer_mode') or routing.get('kmer_filter') is False:
            input_contract['routing'] = {key: routing[key] for key in (*ROUTING_KEYS,'edge','baseline','kmer_filter') if key in routing}
        if external:
            input_contract['external'] = external
        if ((config is not None and config.get("input_contract") != input_contract) or
                (pending.exists() and read_json(pending) != input_contract)):
            raise ValueError("AutoGapfiller preprocessing inputs or depth options changed; use a new output directory")
        if not pending.exists():
            atomic_json(pending, input_contract)
        prepared = prepare_reads(self.processed_dir, input_contract['reads'], external)
        for kind, info in external.items():
            ExternalReads.bind(prepared[kind], info['path'])
            # Never run an index writer on the source pathname. The FASTA alias
            # is local; an existing faidx can be referenced through a second alias.
            source_index = Path(info['path'] + '.fai')
            if source_index.is_file() and source_index.stat().st_size:
                ExternalReads.bind(Path(str(prepared[kind]) + '.fai'), source_index.resolve())
            if 'parts' in info:
                ExternalReads.bind(self.output_dir / f'{kind}_reads_part', info['parts'])
        if config is not None:
            from ReadStore import fasta_stats, read_stats_file, stats_match_parent
            from ReadSubtraction import verify_parts
            for kind, parent in prepared.items():
                label = 'HiFi' if kind == 'hifi' else 'ONT'
                full_parent = Path(external.get(kind, {}).get('parent_fasta', parent)).resolve()
                depth_active = (self.filterDepthHifi is not None) if kind == 'hifi' else (self.filterDepthOnt is not None)
                recorded_source = (config.get('stats_sources') or {}).get(kind)
                if routing.get('read_subtraction', 'off') != 'off':
                    stats_parent = full_parent
                    if recorded_source and Path(recorded_source.get('path', '')).resolve() != full_parent:
                        raise ValueError(f"Saved {label} statistics source mismatches full parent library")
                elif recorded_source:
                    stats_parent = Path(recorded_source['path']).resolve()
                    if not depth_active and stats_parent != full_parent:
                        raise ValueError(f"Saved {label} statistics source mismatches full parent library")
                    if not self._verify_stats_source(recorded_source, stats_parent):
                        raise ValueError(f"Saved {label} statistics source missing or changed: {stats_parent}")
                elif depth_active and config.get(kind + '_fasta'):
                    stats_parent = Path(config[kind + '_fasta']).resolve()
                else:
                    stats_parent = full_parent
                saved_stats = config.get(kind + '_stats')
                stats_file = self.output_dir / f"{label}.reads.stat"
                if saved_stats or routing.get('read_subtraction', 'off') != 'off' or stats_file.exists():
                    expected = fasta_stats(stats_parent, directory=self._parent_stats_index_dir(stats_parent))
                    if not stats_match_parent(saved_stats, expected):
                        raise ValueError(f"Saved {label} statistics mismatch source library")
                    if stats_file.exists() and not stats_match_parent(read_stats_file(stats_file), expected):
                        raise ValueError(f"Saved {label}.reads.stat mismatches source library")
                if routing.get('read_subtraction','off') != 'off':
                    pool = Path(route(routing, parent, kind, self.output_dir, config[kind+'_stats']['SeedLength']))
                else:
                    pool = Path(config.get(kind + '_fasta') or parent)
                recorded_parts = config.get(kind + '_reads_part')
                parts_required = bool(recorded_parts) or (
                    'routing' in input_contract
                    and pool.is_file()
                    and pool.stat().st_size > 0
                    and use_kmers(routing, pool)
                )
                if parts_required:
                    parts_dir = Path(recorded_parts) if recorded_parts else (self.output_dir / f"{kind}_reads_part")
                    shards = sorted(parts_dir.glob('*.fa*')) if parts_dir.is_dir() else []
                    if not shards or any(not shard.is_file() or shard.stat().st_size <= 0 for shard in shards):
                        raise ValueError(f"Missing or empty required {kind} reads parts: {parts_dir}")
                    if routing.get('read_subtraction') == 'auto':
                        verify_parts(pool, parts_dir)
            print(f"Using verified preprocessing: {config_file}")
            return {
                'data_type': config.get('data_type'),
                'hifi_fasta': config.get('hifi_fasta'),
                'ont_fasta': config.get('ont_fasta'),
                'hifi_stats': config.get('hifi_stats', {}),
                'ont_stats': config.get('ont_stats', {}),
                'output_dir': str(self.output_dir),
                'processed_dir': str(self.processed_dir),
                'read_subtraction': effective_read_sub,
                'skipped': True
            }

        # 确定数据类型
        if hifi_reads and ont_reads:
            self.data_type = 'mixed'
        elif hifi_reads:
            self.data_type = 'hifi'
        else:
            self.data_type = 'ont'

        print(f"\n{'='*60}")
        print(f"Reads Preprocessing - Data Type: {self.data_type.upper()}")
        print(f"{'='*60}\n")

        self.hifi_fasta = prepared.get("hifi")
        self.ont_fasta = prepared.get("ont")

        # 深度过滤（可选，与 DEGAP.py 一致）
        print("\n[3/5] Depth filtering...")
        final_hifi_fasta, final_ont_fasta = self._apply_depth_filter()

        # 建立索引和生成统计（使用过滤后的文件）
        print("\n[4/5] Building index and generating statistics...")
        for kind, label, parent in [('hifi', 'HiFi', final_hifi_fasta), ('ont', 'ONT', final_ont_fasta)]:
            if not parent:
                continue
            stats_source = Path(external.get(kind, {}).get('parent_fasta', parent)).resolve()
            stats = self._generate_stats(stats_source, label)
            self.stats_sources[kind] = self._stats_source_binding(stats_source)
            pool = Path(route(routing, parent, kind, self.output_dir, stats.get('SeedLength', 0)))
            setattr(self, kind+'_stats', stats)
            setattr(self, kind+'_fasta', pool)
            self._build_index(pool, label)
            if use_kmers(routing, pool) and pool.stat().st_size and 'parts' not in external.get(kind, {}):
                self._split_reads(pool, kind)

        # 保存配置
        print("\nSaving preprocessing configuration...")
        self._save_config(input_contract)

        # 返回结果
        result = {
            'data_type': self.data_type,
            'hifi_fasta': str(self.hifi_fasta) if self.hifi_fasta else None,
            'ont_fasta': str(self.ont_fasta) if self.ont_fasta else None,
            'hifi_stats': self.hifi_stats,
            'ont_stats': self.ont_stats,
            'stats_sources': self.stats_sources,
            'seed_length': self._get_unified_seed_length(),
            'hifi_reads_part': str(self.output_dir / 'hifi_reads_part') if (self.output_dir/'hifi_reads_part').is_dir() else None,
            'ont_reads_part': str(self.output_dir / 'ont_reads_part') if (self.output_dir/'ont_reads_part').is_dir() else None,
            'read_subtraction': effective_read_sub,
        }

        print(f"\n{'='*60}")
        print("Preprocessing completed successfully!")
        print(f"{'='*60}\n")

        return result
    
    def _build_index(self, fasta_file, label):
        from ReadStore import FaiReadStore, open_store
        with FaiReadStore(fasta_file, directory=self.processed_dir):
            pass
        if os.environ.get('DEGAP_LEGACY_INDEX_DB')=='1' or (self.output_dir/(label.lower()+'_reads.idx')).exists():
            open_store(fasta_file, self.output_dir, label.lower()).close()

    @staticmethod
    def _stats_source_binding(path):
        from FamilyTools import content_hash, _STAT_FINGERPRINT_MIN_BYTES
        resolved = Path(path).resolve()
        st = resolved.stat()
        info = {
            'path': str(resolved),
            'size': st.st_size,
            'mtime_ns': st.st_mtime_ns,
            'ctime_ns': st.st_ctime_ns,
        }
        if os.environ.get('CGAT_STRICT_VERIFY') == '1' or st.st_size < _STAT_FINGERPRINT_MIN_BYTES:
            info['sha256'] = content_hash(resolved)
        return info

    @staticmethod
    def _verify_stats_source(recorded, path):
        from FamilyTools import content_hash
        resolved = Path(path).resolve()
        if not isinstance(recorded, dict) or str(resolved) != recorded.get('path') or not resolved.is_file():
            return False
        st = resolved.stat()
        if st.st_size != recorded.get('size'):
            return False
        if 'sha256' in recorded:
            return content_hash(resolved) == recorded['sha256']
        return st.st_mtime_ns == recorded.get('mtime_ns') and st.st_ctime_ns == recorded.get('ctime_ns')

    def _parent_stats_index_dir(self, fasta_file):
        fasta = Path(fasta_file).absolute()
        processed = self.processed_dir.absolute()
        if fasta.parent == processed and not processed.is_symlink():
            return processed
        return self.output_dir.absolute()

    def _generate_stats(self, fasta_file, label):
        """
        生成reads统计信息
        
        Args:
            fasta_file: FASTA文件路径
            label: 标签 ('HiFi' 或 'ONT')
        
        Returns:
            dict: 统计信息字典
        """
        from ReadStore import fasta_stats, stats_match_parent

        stats_file = self.output_dir / f"{label}.reads.stat"
        expected = fasta_stats(fasta_file, directory=self._parent_stats_index_dir(fasta_file))
        
        # 检查是否已存在且与完整母库一致
        if stats_file.exists() and stats_file.stat().st_size > 0:
            existing = self._read_stats_file(stats_file)
            if stats_match_parent(existing, expected):
                print(f"  ✓ {label} statistics file already exists: {stats_file}")
                return existing
            print(f"  ⚠ Existing {label} statistics file mismatches parent library; recomputing: {stats_file}")
        
        print(f"  Generating {label} statistics with seqkit stats...")
        
        try:
            # 运行 seqkit stats
            cmd = ['seqkit', 'stats', str(fasta_file), '-T']
            result = subprocess.run(cmd, check=True, capture_output=True, text=True)
            
            # 解析输出
            lines = [l for l in result.stdout.strip().split('\n') if l.strip()]
            if len(lines) < 2:
                raise RuntimeError('seqkit stats returned no data')
            
            cols = lines[1].split('\t')
            if len(cols) < 8:
                raise RuntimeError('seqkit stats TSV columns insufficient')
            
            # 提取统计信息
            num_seqs = int(cols[3])
            sum_len = int(cols[4])
            min_len = int(cols[5])
            avg_len = float(cols[6])
            max_len = int(cols[7])

            # 计算 SeedLength（使用 DEGAP.py 的算法）
            # 算法：将 max_length 向上取整到下一个"整数倍"的数量级
            # 例如：25000 -> 35000, 150000 -> 250000
            a = 10**(int(math.log(max_len, 10))) if max_len > 0 else 1
            b = max_len / a + 1
            seed_len = int(a * b)
            
            stats = {
                'Number': num_seqs,
                'TolalLenth': sum_len,  # 保持拼写以兼容旧版
                'MinLength': min_len,
                'MeanLength': avg_len,
                'MaxLength': max_len,
                'SeedLength': seed_len
            }
            
            if not stats_match_parent(stats, expected):
                raise ValueError(f"Computed {label} statistics mismatch full parent library")

            # 保存统计文件
            self._write_stats_file(stats_file, stats)
            
            print(f"  ✓ Statistics generated:")
            print(f"    Number:     {num_seqs:,}")
            print(f"    Total:      {sum_len:,} bp")
            print(f"    Mean:       {avg_len:.1f} bp")
            print(f"    Max:        {max_len:,} bp")
            print(f"    SeedLength: {seed_len:,} bp")
            
            return stats
            
        except subprocess.CalledProcessError as e:
            print(f"  ✗ Error running seqkit stats:")
            print(f"    {e.stderr}")
            sys.exit(1)
        except Exception as e:
            print(f"  ✗ Error generating statistics: {e}")
            sys.exit(1)
    
    def _write_stats_file(self, stats_file, stats):
        """写入统计文件"""
        with open(stats_file, 'w') as f:
            for key, value in stats.items():
                f.write(f"{key}\t{value}\n")
    
    def _read_stats_file(self, stats_file):
        """读取统计文件"""
        stats = {}
        with open(stats_file, 'r') as f:
            for line in f:
                parts = line.strip().split('\t')
                if len(parts) == 2:
                    key, value = parts
                    # 尝试转换为数字
                    try:
                        if '.' in value:
                            stats[key] = float(value)
                        else:
                            stats[key] = int(value)
                    except ValueError:
                        stats[key] = value
        return stats
    
    def _apply_depth_filter(self):
        """
        执行深度过滤（可选）
        与 DEGAP.py 的 STEP 2 逻辑一致

        Returns:
            tuple: (final_hifi_fasta, final_ont_fasta) 过滤后的文件路径
        """
        # 默认使用原始转换后的文件
        final_hifi = self.hifi_fasta
        final_ont = self.ont_fasta

        # 检查是否需要深度过滤
        filter_hifi = self.filterDepthHifi is not None
        filter_ont = self.filterDepthOnt is not None

        if not filter_hifi and not filter_ont:
            print("  Depth filtering disabled, using preprocessed files directly")
            if final_hifi:
                print(f"    HiFi: {final_hifi}")
            if final_ont:
                print(f"    ONT:  {final_ont}")
            return final_hifi, final_ont

        print("  Depth filtering enabled:")
        print(f"    HiFi: {'Yes' if filter_hifi else 'No'} (threshold={self.filterDepthHifi if filter_hifi else 'N/A'})")
        print(f"    ONT:  {'Yes' if filter_ont else 'No'} (threshold={self.filterDepthOnt if filter_ont else 'N/A'})")

        # 构建 selectRawReads 参数（临时参数列表）
        # 使用 gapfiller 模式的参数格式
        temp_param_list = [
            'gapfiller',                    # mode
            2,                              # remove
            '20',                           # thread
            str(self.hifi_fasta) if self.hifi_fasta else '',  # reads
            str(self.output_dir.parent),    # out (使用主输出目录)
            '',                             # seqleft (dummy)
            '',                             # seqright (dummy)
            'left',                         # flag
            500,                            # edge
            self.filterDepthHifi,           # filterDepthHifi
            self.filterDepthOnt,            # filterDepthOnt
            None,                           # MaximumExtensionLength
            None,                           # MaximumExtensionRound
            self.data_type,                 # data_type
            str(self.ont_fasta) if self.ont_fasta else None  # ont_reads
        ]

        # 临时 seedlen (在真正建立索引前，使用一个临时值)
        temp_seedlen = 10000

        try:
            # 导入 selectRawReads
            from selectRawReads import selectRawReads

            print("  Executing depth filtering...")
            selected_reads = selectRawReads(temp_param_list, temp_seedlen)

            # 更新过滤后的文件路径
            if filter_hifi:
                final_hifi = Path(selected_reads.readFile)
                print(f"  ✓ HiFi depth filtering completed: {final_hifi}")
            else:
                print(f"  ⊗ HiFi depth filtering skipped, using: {final_hifi}")

            if filter_ont and self.data_type == 'mixed':
                if hasattr(selected_reads, 'ont_readFile') and selected_reads.ont_readFile:
                    final_ont = Path(selected_reads.ont_readFile)
                    print(f"  ✓ ONT depth filtering completed: {final_ont}")
                else:
                    print("  ⚠ Warning: ONT filtering enabled but no filtered file generated")
            elif filter_ont and self.data_type == 'ont':
                # ONT-only模式，readFile 包含 ONT 数据
                final_hifi = Path(selected_reads.readFile)
                print(f"  ✓ ONT depth filtering completed: {final_hifi}")
            else:
                if self.data_type == 'mixed' and final_ont:
                    print(f"  ⊗ ONT depth filtering skipped, using: {final_ont}")

            print("  Depth filtering summary:")
            if final_hifi:
                print(f"    Final HiFi: {final_hifi}")
            if final_ont:
                print(f"    Final ONT:  {final_ont}")

        except ImportError as e:
            print(f"  ✗ Error: Failed to import selectRawReads module: {e}")
            print(f"  ⚠ Warning: Depth filtering skipped, using original files")
        except Exception as e:
            print(f"  ✗ Error during depth filtering: {e}")
            print(f"  ⚠ Warning: Depth filtering failed, using original files")
            import traceback
            traceback.print_exc()

        return final_hifi, final_ont

    def _get_unified_seed_length(self):
        """
        获取统一的SeedLength
        Mixed模式取HiFi和ONT中的较大值
        """
        if self.data_type == 'mixed':
            # Mixed模式：取HiFi和ONT中的较大值
            hifi_seed = self.hifi_stats.get('SeedLength', 10000)
            ont_seed = self.ont_stats.get('SeedLength', 10000)
            return max(hifi_seed, ont_seed)
        elif self.data_type == 'hifi':
            return self.hifi_stats.get('SeedLength', 10000)
        else:  # ont
            return self.ont_stats.get('SeedLength', 10000)
    
    def _split_reads(self, fasta_file, reads_type):
        self.split_pool(self.output_dir, fasta_file, reads_type)

    @staticmethod
    def split_pool(output_dir, fasta_file, reads_type):
        split_dir = Path(output_dir) / f"{reads_type}_reads_part"
        # 检查是否已存在分割文件
        if split_dir.exists() and list(split_dir.glob('*.fa*')):
            split_files = list(split_dir.glob('*.fa*'))
            print(f"  ✓ Found {len(split_files)} existing {reads_type.upper()} split files, skipping")
            return

        if split_dir.is_symlink():
            raise ValueError(f'Refusing to split into a linked directory: {split_dir}')

        print(f"  Splitting {reads_type.upper()} reads into chunks (100,000 reads per file)...")
        print(f"    Input:  {fasta_file}")
        print(f"    Output: {split_dir}/")

        try:
            with tempfile.TemporaryDirectory(dir=output_dir, prefix='.split-') as work:
                chunks = Path(work) / 'chunks'
                source = Path(work)/Path(fasta_file).name
                source.symlink_to(Path(fasta_file).resolve(strict=True))
                cmd = ['seqkit', 'split', str(source), '-O', str(chunks),
                       '--by-size', '100000', '--two-pass', '-w', '0']
                subprocess.run(cmd, check=True, capture_output=True, text=True)
                if not any(chunks.glob('*.fa*')):
                    raise ValueError(f'No {reads_type} FASTA parts produced')
                if (Path(fasta_file).resolve().parent/'read-subtraction.json').is_file():
                    from ReadSubtraction import parts_binding
                    atomic_json(chunks/'subtraction-parts.json', parts_binding(fasta_file, chunks))
                os.replace(chunks, split_dir)

            # 统计生成的文件数
            split_files = list(split_dir.glob('*.fa*'))
            print(f"  ✓ Splitting completed: {len(split_files)} files generated")

        except subprocess.CalledProcessError as e:
            print(f"  ✗ Error splitting {reads_type.upper()} reads:")
            print(f"    {e.stderr}")
            raise

    def _save_config(self, input_contract):
        """保存预处理配置到JSON文件（使用绝对路径）"""
        config = {
            "input_contract": input_contract,
            'data_type': self.data_type,
            'hifi_fasta': str(self.hifi_fasta.resolve()) if self.hifi_fasta else None,
            'ont_fasta': str(self.ont_fasta.resolve()) if self.ont_fasta else None,
            'hifi_stats': self.hifi_stats,
            'ont_stats': self.ont_stats,
            'stats_sources': self.stats_sources,
            'seed_length': self._get_unified_seed_length(),
            'hifi_reads_part': str((self.output_dir / 'hifi_reads_part').resolve()) if (self.output_dir/'hifi_reads_part').is_dir() else None,
            'ont_reads_part': str((self.output_dir / 'ont_reads_part').resolve()) if (self.output_dir/'ont_reads_part').is_dir() else None,
            'output_dir': str(self.output_dir.resolve()),
            'processed_dir': str(self.processed_dir.resolve())
        }

        config_file = self.output_dir / 'preprocessing_config.json'
        atomic_json(config_file, config)

        print(f"  ✓ Configuration saved: {config_file}")


def main():
    """命令行接口（用于测试）"""
    import argparse

    parser = argparse.ArgumentParser(
        description='Preprocess reads for gap filling',
        epilog='''
Examples:
  # HiFi-only mode
  %(prog)s --hifi hifi_reads.fastq -o output

  # ONT-only mode
  %(prog)s --ont ont_reads.fastq -o output

  # Mixed mode (HiFi + ONT)
  %(prog)s --hifi hifi_reads.fastq --ont ont_reads.fastq -o output

Supported formats: .fa, .fasta, .fq, .fastq (with optional .gz compression)
        ''',
        formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument('--hifi', nargs='+', help='HiFi reads file(s) (FASTA/FASTQ, .gz supported; multiple files supported)')
    parser.add_argument('--ont', nargs='+', help='ONT reads file(s) (FASTA/FASTQ, .gz supported; multiple files supported)')
    parser.add_argument('--output', '-o', required=True, help='Output directory')
    ExternalReads.add_options(parser)
    from GapFillDefaults import add_options
    add_options(parser, parser, gapfill=True)
    parser.add_argument("--genome", "-g", dest="baseline", help="Whole-genome FASTA baseline")

    args = parser.parse_args()

    if not any((args.hifi, args.ont, args.prepared_hifi_fasta, args.prepared_ont_fasta)):
        print("Error: At least one of --hifi or --ont must be specified")
        parser.print_help()
        sys.exit(1)

    preprocessor = ReadsPreprocessor(args.output)
    result = preprocessor.process(args.hifi, args.ont, routing=vars(args), **ExternalReads.options(args))

    print("\nPreprocessing result:")
    print(json.dumps(result, indent=2, default=str))


if __name__ == '__main__':
    main()

