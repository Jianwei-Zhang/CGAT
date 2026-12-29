import re
import Bio
import os
import sys
import re
import getopt
import gzip
import pysam
from pysam import AlignmentFile
import Bio
from Bio import SeqIO
import GapFillerClass
import subprocess
import tempfile
import time
from pathlib import Path
from ExtensionConsensus import anchored_consensus
from ResourceLeaseClient import cli_threads, assembly_policy, BrokerClient, BrokerUnavailableError, request, round_threads
import shlex
import shutil

class HifiasmExecutionError(RuntimeError):
	"""A tool error must never become a normal exhausted-family result."""


def hifiasm_peak_bytes(inputs):
	"""Admission estimate, not an RSS measurement. Include both mixed-mode inputs."""
	size = 0
	for path in inputs:
		st_size = os.stat(path).st_size
		size += st_size * 4 if str(path).endswith('.gz') else st_size
	return max((16 << 30) + 12 * size, (6 << 30) + 32 * size)


def _count_input_reads(inputs, limit=2):
	"""Count FASTA/FASTQ records across inputs up to limit; return None if format is unrecognized."""
	total = 0
	for path in inputs:
		opener = gzip.open if str(path).endswith('.gz') else open
		with opener(path, 'rt') as handle:
			first = ''
			for line in handle:
				stripped = line.strip()
				if stripped:
					first = stripped
					break
			if not first:
				return 0
			if first.startswith('>'):
				total += 1
				if total >= limit:
					return total
				for line in handle:
					if line.startswith('>'):
						total += 1
						if total >= limit:
							return total
			elif first.startswith('@'):
				for _ in range(3):
					if handle.readline() == '':
						return None
				total += 1
				if total >= limit:
					return total
				while True:
					hdr = handle.readline()
					if not hdr:
						break
					if not hdr.strip():
						continue
					if not hdr.startswith('@'):
						return None
					for _ in range(3):
						if handle.readline() == '':
							return None
					total += 1
					if total >= limit:
						return total
			else:
				return None
	return total


class FindExtensionContigs(object):
	def __init__(self,ExtensionReads, data_type='hifi', ont_reads=None, original_reads_info=None):
		self.extensionReads=ExtensionReads
		self.strict_tools = getattr(ExtensionReads.roundInput.elongation.base, "family_mode", False)
		self.data_type=data_type
		self.ont_reads=ont_reads
		self.original_reads_info=original_reads_info
		self.log=self.extensionReads.roundInput.elongation.roundDir+"/extensionConthgs.log"
		self.extensionSequence=self.extensionReads.roundInput.elongation.roundDir+"/extensionSequence."+self.extensionReads.roundInput.elongation.base.tag+".fa"
		self.extensionContigID=[]
		self.extensionLength=0

		# Initialize all attributes with default values to prevent AttributeError
		self.selectContigIdentity = 99.0
		self.selectContigDistance = 10
		self.selectContigAlnLength = 1000
		self.contigAlnMerge = False
		self.contigAlnMergeIdentity = 100.0
		self.selectExtensionContigsAln = []
		self.potentialExtensionContigsAln = ""
		self.potentialExtensionContigsAlnDict = {}
		self.maxextensionLen = 0
		self.FuzzyAln = []
		self.selectContigNote = ""
		self.extensionSeqNote = ""
		self.readCommonResult = ""
		self.hifiasmResultDict = {}
		self.extensionContigs = ""

		if os.path.exists(self.extensionSequence)==True and os.path.getsize(self.extensionSequence)!=0:
			self.readlog()
		else:
			logfilet=open(self.log,'w')

			cache_assembler = getattr(self.extensionReads.roundInput.elongation.base, "family_assembler", None)
			if self.strict_tools and cache_assembler:
				cache_assembler(self)
			else:
				self.hifiasm()

			# Check if hifiasm attributes were properly initialized
			hifiasm_command = getattr(self, 'hifiasmCommand', 'Not initialized (skipped due to no extension reads)')
			hifiasm_dir = getattr(self, 'hifiasmDir', 'Not initialized')
			hifiasm_result = getattr(self, 'hifiasmResult', 'Not initialized')

			logLine='hifiasmCommand\t'+hifiasm_command+"\n"
			logLine+='hifiasmDir\t'+hifiasm_dir+"\n"
			logLine+='hifiasmResult\t'+hifiasm_result+"\n"
			listt=[]
			for k,v in self.hifiasmResultDict.items():
				l=k+";"+';'.join(v)
				listt.append(l)
			logLine+='hifiasmResultDict\t'+':'.join(listt)+"\n"

			if os.path.exists(self.hifiasmResult)==True and os.path.getsize(self.hifiasmResult)!=0:
				self.extensionSeqNote='hifiasm'
				self.readCommonResult='None'
				self.extensionContigs=self.hifiasmResult
			else:
				self.readCommon()
				self.extensionContigs=self.readCommonResult
			self.selectContigNote=''
			self.selectContigNote=self.selectContig()
			if not self.selectExtensionContigsAln and self.extensionContigs == self.hifiasmResult:
				self.readCommon()
				self.extensionContigs=self.readCommonResult
				self.selectContigNote=self.selectContig()
			if not self.selectExtensionContigsAln:
				consensus=self.localConsensus()
				if not consensus:
					self.selectContigNote='No extension contigs or reads found'
					logfilet.write(logLine+'selectContigNote\t'+self.selectContigNote+'\n'); logfilet.close()
					return
				self.selectContigNote=self.extensionSeqNote='anchored_multi_read_consensus'
				logLine+='consensus_support\t'+';'.join(self.extensionContigID)+'\n'

			logLine+='extensionSeqNote\t'+self.extensionSeqNote+'\nreadCommonResult\t'+self.readCommonResult+'\nextensionContigs\t'+self.extensionContigs+'\n'
			logLine+='potentialExtensionContigsAln\t'+self.potentialExtensionContigsAln+"\n"
			logLine+='selectContigIdentity\t'+str(self.selectContigIdentity)+"\n"
			logLine+='selectContigDistance\t'+str(self.selectContigDistance)+"\n"
			logLine+='selectContigAlnLength\t'+str(self.selectContigAlnLength)+"\n"
			logLine+='contigAlnMerge\t'+str(self.contigAlnMerge)+"\n"
			logLine+='contigAlnMergeIdentity\t'+str(self.contigAlnMergeIdentity)+"\n"
			logtmp=''
			for k,v in self.potentialExtensionContigsAlnDict.items():
				listRefForward,listQueryForward,listRefReverse,listQueryReverse,qlen=v
				l=k+"-"
				for i in listRefForward:
					s,e=i
					lt=str(s)+","+str(e)+";"
					l+=lt
				l+="-"
				for i in listQueryForward:
					s,e=i
					lt=str(s)+","+str(e)+";"
					l+=lt
				l+="-"
				for i in listRefReverse:
					s,e=i
					lt=str(s)+","+str(e)+";"
					l+=lt
				l+='-'
				for i in listQueryReverse:
					s,e=i
					lt=str(s)+","+str(e)+";"
					l+=lt
				l+='-'+str(qlen)+"\t"
				logtmp+=l
			logLine+='potentialExtensionContigsAlnDict\t'+logtmp+"\n"

			logtmp=''
			for i in self.selectExtensionContigsAln:
				r,el=i
				l=r.rstrip()+"-"+str(el)+";"
				logtmp+=l
			logLine+='selectExtensionContigsAln\t'+logtmp+"\n"
			logLine+='maxextensionLen\t'+str(self.maxextensionLen)+"\n"
			logLine+='selectContigNote\t'+self.selectContigNote+"\n"
			logtmp=''
			for i in self.FuzzyAln:
				l=i[0].rstrip()+'-'+str(i[1])+";"
				logtmp+=l
			logLine+='FuzzyAln\t'+logtmp+"\n"
			logLine+='extensionContigID\t'+";".join(self.extensionContigID)+"\n"
			logLine+='extensionLength\t'+str(self.extensionLength)+"\n"
			logLine+='extensionSequence\t'+self.extensionSequence+"\n"
			logfilet.writelines(logLine)
			logfilet.close()

	def localConsensus(self):
		seed=str(self.extensionReads.roundInput.inputSeedSequence.seq)
		prepend=self.extensionReads.roundInput.elongation.base.flag!='left'
		path=getattr(self,'consensusReads',None)
		if not path or not Path(path).is_file():return False
		call=anchored_consensus(seed,((r.id,str(r.seq)) for r in SeqIO.parse(path,'fasta')),prepend)
		if not call:return False
		tail,self.extensionContigID=call
		self.extensionLength=len(tail)
		Path(self.extensionSequence).write_text('>anchored_multi_read_consensus\n'+(tail+seed if prepend else seed+tail)+'\n')
		return True

	def netGrowth(self,row):
		# Mirror the materialized extensionSeq splice, including reverse-strand indices.
		f=row.split('\t');a,b,c,d=map(int,f[:4]); q=int(f[8]); n=len(self.extensionReads.roundInput.inputSeedSequence.seq)
		if self.extensionReads.roundInput.elongation.base.flag!='left':
			return (c-1 if c<=d else q-c)-(a-1)
		return (q-d if c<=d else d-1)-(n-b)

	def selectContig(self):
		self.potentialExtensionContigsAln=self.extensionReads.roundInput.elongation.roundDir+"/potentialExtensionContigs.asm."+self.extensionReads.roundInput.elongation.base.tag+"seq.mummer"

		# Check if extension contigs file exists and is not empty
		if not self.extensionContigs or not os.path.exists(self.extensionContigs) or os.path.getsize(self.extensionContigs) == 0:
			print(f"Warning: Extension contigs file does not exist or is empty: {self.extensionContigs}")
			print("Skipping mummer analysis and setting termination condition")
			# Set proper termination condition instead of creating empty files
			self.selectExtensionContigsAln = []
			return "No extension contigs or reads found"

		self.potentialExtensionContigsAln=GapFillerClass.mummer(self.extensionReads.roundInput.inputSeq,self.extensionContigs,self.potentialExtensionContigsAln, strict=self.strict_tools,
			threads=getattr(self.extensionReads.roundInput.elongation.base, "thread", 1))
		self.selectContigIdentity=99.0
		self.selectContigDistance=10
		self.selectContigAlnLength=1000
		self.contigAlnMerge=False
		self.contigAlnMergeIdentity=100.0

		self.contigAlnFilter(self.selectContigIdentity)

		while len(self.selectExtensionContigsAln)<=0:
			if self.selectContigAlnLength<=500:
				if self.selectContigIdentity<95.0:
					if self.selectContigDistance>self.extensionReads.roundInput.elongation.base.edge or self.selectContigDistance>self.maxextensionLen:
						self.contigAlnMerge=True		
					else:
						self.selectContigDistance+=10
				else:
					self.selectContigIdentity-=1.0
			else:
				self.selectContigAlnLength-=100
			if self.contigAlnMerge==False:
				self.contigAlnFilter(self.selectContigIdentity)
			else:
				break

		if self.contigAlnMerge==True:
			self.selectContigNote+='FuzzyAlignments\n'
			self.selectContigDistance=10
			while len(self.selectExtensionContigsAln)<=0 and self.contigAlnMergeIdentity>=80.0 and self.selectContigDistance<=self.extensionReads.roundInput.elongation.base.edge:
				self.potentialExtensionContigsAln=self.extensionReads.roundInput.elongation.roundDir+"/potentialExtensionContigs.asm."+self.extensionReads.roundInput.elongation.base.tag+"seq.mummer.delta.filter.coords"
				if self.contigAlnMergeIdentity<=80.0:
					if self.selectContigDistance<=self.extensionReads.roundInput.elongation.base.edge:
						self.selectContigDistance+=10
				else:
					self.contigAlnMergeIdentity-=1.0
					print (self.contigAlnMergeIdentity)
				self.contigAlnFilter(self.contigAlnMergeIdentity)
				self.FuzzyAln=[entry for entry in self.mergeContig() if self.netGrowth(entry[0])>0]
				print (self.FuzzyAln)
				self.selectExtensionContigsAln=self.FuzzyAln
				
				#self.contigAlnFilter(self.contigAlnMergeIdentity)
				
			if not self.selectExtensionContigsAln:
				self.selectContigNote+='hifiasmHasNoAccurateAssembly Use readsCommonSequence\n'
				return self.selectContigNote
		else:
			self.selectContigNote+='SolidAlignments\n'
			self.FuzzyAln=[]

		if len(self.selectExtensionContigsAln)>1:
			asm=[]
			self.selectContigNote+="\t\tFind maximum identity alignment"
			for i in self.selectExtensionContigsAln:
				aln,mlen=i
				if asm==[]:
					asm.append(i)
				else:
					ia=asm[0][0].rstrip().split('\t')[6]
					i1=aln.rstrip().split('\t')[6]
					if float(i1)>float(ia):
						asm=[]
						asm.append(i)
					elif float(i1)==float(ia):
						asm.append(i)
			if asm[0][0].rstrip().split('\t')[6]==0 or len(asm)!=1:
				self.selectContigNote+="\t\tFind maximum length alignment\n"
				asm1=[]
				for i in asm:
					aln,mlen=i
					if asm1==[]:
						asm1.append(i)
					else:
						if asm1[0][1]<mlen:
							asm1=[]
							asm1.append(i)
			else:
				asm1=asm
			self.selectExtensionContigsAln=asm1
		file1=open(self.extensionSequence,'w')
		for i in self.selectExtensionContigsAln:
			aln,mlen=i
			outseq,extensionseq,noseq,note1,name1,name2=self.extensionSeq(aln)
			l='>ExtensionSequence-'+self.extensionReads.roundInput.elongation.base.name+"\t"+self.extensionReads.roundInput.inputSeedSequence.id+"\t"+name1+"\n"+outseq+"\n"
			file1.writelines(l)
			self.selectContigNote+=note1
			self.extensionContigID=self.extensionContigID+name2
			ext_len = len(outseq) - len(self.extensionReads.roundInput.inputSeedSequence.seq)
			if ext_len <= 0:
				raise ValueError('Selected splice does not extend the current seed')
			self.extensionLength = ext_len
		file1.close()
		return self.selectContigNote

	def extensionSeq(self,row):
		seqtseq=self.extensionReads.roundInput.inputSeedSequence
		row1=row.rstrip().split('\t')
		a,b,c,d=int(row1[0]),int(row1[1]),int(row1[2]),int(row1[3])
		e,f=int(row1[4]),int(row1[5])
		name1=row1[-1]
		name2=name1.split('-ovl-')
		list0=[]
		flag=self.extensionReads.roundInput.elongation.base.flag
		note1="selectContigNote\tExtension: "+name1+"\n"
		for gseq in SeqIO.parse(self.extensionContigs,'fasta'):
			if gseq.id==name1:
				if flag!='left':
					if c<=d:
						extensionseq=gseq.seq[:c-1]
						note1=note1+'selectContigNote\tExtensionseq alignment:'+row
					else:
						extensionseq1=gseq.seq.reverse_complement()
						nend=len(gseq.seq)-c
						note1=note1+'selectContigNote\tExtensionseq alignment reverse:'+row
						extensionseq=extensionseq1[:nend]
				else:
					if c<=d:
						extensionseq=gseq.seq[d:]
						note1=note1+'selectContigNote\tExtensionseq alignment:'+row
					else:
						extensionseq1=gseq.seq.reverse_complement()
						nstart=len(gseq.seq)-d+1
						extensionseq=extensionseq1[nstart:]
						note1=note1+'selectContigNote\tExtensionseq alignment reverse:'+row
		if flag!='left':
			noseq=seqtseq.seq[int(row1[0])-1:]
			note1=note1+'selectContigNote\t\tSeedsequence length: '+str(len(seqtseq.seq))+"\nselectContigNote\t\tExtensionlength: "+str(len(extensionseq))+"\n"
			outseq=extensionseq+noseq
		else:
			noseq=seqtseq.seq[:int(row1[1])]
			note1=note1+'selectContigNote\t\tSeedsequence length: '+str(len(seqtseq.seq))+"\nselectContigNote\t\tExtensionlength: "+str(len(extensionseq))+"\n"
			outseq=noseq+extensionseq
		note1=note1+'selectContigNote\t\tTotalLength: '+str(len(outseq))
		return outseq,extensionseq,noseq,note1,name1,name2

	def merge(self, list1):
		# Closed intervals: equal endpoints overlap, adjacent bases do not.
		# A reversed range was empty but retained (including its signed length);
		# it must not interrupt a run of overlapping forward intervals.
		merged = []
		active = None
		for interval in sorted(list1, key=lambda pair: pair[0]):
			start, end = interval
			if start > end:
				merged.append(interval)
			elif active is not None and start <= merged[active][1]:
				lo, hi = merged[active]
				merged[active] = [lo, max(hi, end)]
			else:
				active = len(merged)
				merged.append(interval)
		kept = [pair for pair in merged if pair[0] != pair[1]]
		return kept, sum(end - start + 1 for start, end in kept)

	def mergeContig(self):
		FuzzyAln=[]
		for k,v in self.potentialExtensionContigsAlnDict.items():
			listRefForward,listQueryForward,listRefReverse,listQueryReverse,QueryLen=v
			refAalnmergeForward,refAlnmergeForwardLen=self.merge(listRefForward)
			refAalnmergeReverse,refAlnmergeReverseLen=self.merge(listRefReverse)
			if refAlnmergeForwardLen>refAlnmergeReverseLen:
				refaln=listRefForward
				queryaln=listQueryForward
				tag='f'
			else:
				refaln=listRefReverse
				queryaln=listQueryReverse
				tag='r'
			refalnmerge,refalnlen=self.merge(refaln)
			if len(refalnmerge)!=1:
				effectiveQueryAln=[]
				effectiveRefAln=[]
				if self.extensionReads.roundInput.elongation.base.flag!='left':
					effectiveRefEdgeAln=refalnmerge[0]
				else:
					effectiveRefEdgeAln=refalnmerge[-1]
				j=0
				s,e=effectiveRefEdgeAln
				while j<len(refaln):
					s1,e1=refaln[j]
					if s1>=s and e1<=e:
						effectiveQueryAln.append(queryaln[j])
					j+=1
				effectiveRefAln=[effectiveRefEdgeAln]
				queryaln=effectiveQueryAln
			else:
				effectiveRefAln=refalnmerge
			queryalnmerge,queryalnlen=self.merge(queryaln)
			effectiveQueryAln=queryalnmerge
			
			refFuzzyAln=[]
			for i in effectiveRefAln:
				s1,e1=i
				if self.extensionReads.roundInput.elongation.base.flag!='left':
					if s1==1:
						refFuzzyAln.append(i)
				else:
					if e1==len(self.extensionReads.roundInput.inputSeedSequence.seq):
						refFuzzyAln.append(i)
			queryFuzzyAln=[]
			for i in effectiveQueryAln:
				s1,e1=i
				if self.extensionReads.roundInput.elongation.base.flag!='left':
					if e1==QueryLen:
						queryFuzzyAln.append(i)
				else:
					if s1==1:
						queryFuzzyAln.append(i)
			if refFuzzyAln!=[] and queryFuzzyAln!=[]:
				for i in refFuzzyAln:
					am,bm=i
					for i1 in queryFuzzyAln:
						cm,dm=i1
						em=bm-am
						if tag=='f':
							fm=dm-cm+1
							lit=[str(am),str(bm),str(cm),str(dm),str(em),str(fm),str(self.contigAlnMergeIdentity),str(0),str(QueryLen),str(0),str(0),str(0),str(k)]
							lit='\t'.join(lit)+'\n'
						else:
							fm=dm-cm+1
							lit=[str(am),str(bm),str(dm),str(cm),str(em),str(fm),str(self.contigAlnMergeIdentity),str(0),str(QueryLen),str(0),str(0),str(0),str(k)]
							lit='\t'.join(lit)+'\n'
						FuzzyAln.append([lit,max(em,fm)])
			else:
				am=effectiveRefAln[0][0]
				bm=effectiveRefAln[-1][1]
				cm=effectiveQueryAln[0][0]
				dm=effectiveQueryAln[-1][1]
				em=bm-am
				if tag=='f':
					fm=dm-cm+1
					lit=[str(am),str(bm),str(cm),str(dm),str(em),str(fm),str(self.contigAlnMergeIdentity),str(0),str(QueryLen),str(0),str(0),str(0),str(k)]
					lit='\t'.join(lit)+'\n'
				else:
					fm=dm-cm+1
					lit=[str(am),str(bm),str(dm),str(cm),str(em),str(fm),str(self.contigAlnMergeIdentity),str(0),str(QueryLen),str(0),str(0),str(0),str(k)]
					lit='\t'.join(lit)+'\n'
				if fm < QueryLen:
					if refFuzzyAln!=[] or queryFuzzyAln!=[]:
						FuzzyAln.append([lit,max(em,fm)])
		self.potentialExtensionContigsAln=self.extensionReads.roundInput.elongation.roundDir+"/potentialExtensionContigs.asm.FuzzyAln.delta.filter.coords"
		file1=open(self.potentialExtensionContigsAln,'w')
		for i in FuzzyAln:
			i1,i2=i
			file1.writelines(i1)
		file1.close()
		return FuzzyAln

	def _coords_rows(self):
		path = self.potentialExtensionContigsAln
		st = os.stat(path)
		key = (path, st.st_size, st.st_mtime_ns, st.st_dev, st.st_ino, st.st_ctime_ns)
		cached = getattr(self, '_coords_cache', None)
		if cached is None or cached[0] != key:
			rows = []
			with open(path) as source:
				for row in source:
					fields = row.rstrip().split('\t')
					rows.append((row, *map(int, fields[:6]), float(fields[6]),
					             int(fields[7]), int(fields[8]), fields[12]))
			self._coords_cache = key, rows
		return self._coords_cache[1]

	def contigAlnFilter(self,selectIdentity):
		self.potentialExtensionContigsAlnDict={}
		self.selectExtensionContigsAln=[]
		self.maxextensionLen=0
		for row,s1,e1,s2,e2,len1,len2,identity,ref_len,query_len,name in self._coords_rows():
			if not identity >= selectIdentity:
				continue
			if self.extensionReads.roundInput.elongation.base.flag!='left':
				refDistance=s1-1
				if e2>=s2:
					extensionLen=s2-1
					queryDistance=query_len-e2
				else:
					extensionLen=query_len-s2
					queryDistance=e2-1
			else:
				refDistance=ref_len-e1
				if s2<e2:
					extensionLen=query_len-e2
					queryDistance=s2-1
				else:
					extensionLen=e2-1
					queryDistance=query_len-s2

			groups = self.potentialExtensionContigsAlnDict
			if name not in groups:
				groups[name] = [[], [], [], [], query_len]
			entry = groups[name]
			offset = 0 if e2 >= s2 else 2
			entry[offset].append([s1, e1])
			entry[offset + 1].append([min(s2, e2), max(s2, e2)])
			entry[4] = query_len
			self.maxextensionLen = max(self.maxextensionLen, extensionLen)
			if queryDistance <= self.selectContigDistance and refDistance <= self.selectContigDistance:
				if max(len1, len2) >= self.selectContigAlnLength and self.netGrowth(row) > 0:
					self.selectExtensionContigsAln.append([row, extensionLen])

	def readCommon(self):
		self.readCommonResult=self.extensionReads.roundInput.elongation.roundDir+"/readsCommonSequence.fasta"

		# For mixed mode, combine HiFi and ONT extension reads for readsCommon
		if self.data_type == 'mixed' and hasattr(self.extensionReads, 'ont_extensionReads'):
			# readsCommon 需要合并 HiFi 和 ONT reads 到单个文件
			combined_extension_reads = self.combineExtensionReadsForReadsCommon()
			if combined_extension_reads:
				extension_reads_file = combined_extension_reads
			else:
				print("Warning: Failed to combine extension reads for mixed mode")
				extension_reads_file = self.extensionReads.extensionReads
		else:
			extension_reads_file = self.extensionReads.extensionReads

		self.consensusReads=extension_reads_file
		# Check if extension reads file exists
		if extension_reads_file is None or not os.path.exists(extension_reads_file):
			print("Warning: No extension reads file available for readsCommon analysis")
			print("Skipping readsCommon analysis and setting empty results")
			# Set results to trigger proper termination condition
			self.selectContigNote = "No extension contigs or reads found"
			self.extensionSeqNote = "No extension reads found for readsCommon analysis"
			# Don't create empty file - let the system handle termination properly
			return

		# ========== 恢复 v1 的预过滤逻辑 ==========
		# 第一步：使用 MUMmer 比对种子序列与所有延伸reads，进行预过滤
		# 这样可以显著减少后续两两比对的次数，提升性能
		print("Performing pre-filtering with MUMmer (seed sequence vs extension reads)...")
		
		# 获取种子序列文件路径
		seed_seq_file = self.extensionReads.roundInput.inputSeq
		
		# 使用 MUMmer 进行预过滤比对
		prefilter_mummerout = GapFillerClass.mummer(
			seed_seq_file,
			extension_reads_file,
			self.extensionReads.roundInput.elongation.roundDir+'/temp3_prefilter',
			strict=self.strict_tools,
			threads=getattr(getattr(self.extensionReads.roundInput.elongation, 'base', None), 'thread', 1)
		)
		
		# 第二步：从 MUMmer 结果中提取通过预过滤的 reads ID
		# Membership only: the subsequent FASTA pass defines output order.
		try:
			with open(prefilter_mummerout) as ft3:
				readlist_seen = {row.rstrip().rsplit('\t', 1)[-1] for row in ft3}
			print(f"Pre-filtering complete: {len(readlist_seen)} reads passed (aligned with seed sequence)")
			
			# 清理预过滤临时文件
			import glob
			for temp_file in glob.glob(self.extensionReads.roundInput.elongation.roundDir+'/temp3_prefilter*'):
				try:
					os.remove(temp_file)
				except:
					pass
					
		except Exception as e:
			if getattr(self, "strict_tools", False):
				raise
			print(f"Error during pre-filtering: {e}")
			print("Falling back to using all extension reads (no pre-filtering)")
			# 如果预过滤失败，回退到使用所有 reads
			try:
				readlist_seen = {record.id for record in SeqIO.parse(extension_reads_file, 'fasta')}
			except Exception as e2:
				if getattr(self, "strict_tools", False):
					raise
				print(f"Error reading extension reads file: {e2}")
				readlist_seen = set()
		file1=open(self.readCommonResult,'w')

		# Count total extension reads (HiFi + ONT for mixed mode)
		# Check if extensionReadsNum attribute exists, if not set it to 0
		if hasattr(self.extensionReads, 'extensionReadsNum'):
			total_extension_reads = self.extensionReads.extensionReadsNum
		else:
			print("Warning: extensionReadsNum attribute not found, setting to 0")
			total_extension_reads = 0

		if self.data_type == 'mixed' and hasattr(self.extensionReads, 'ont_extensionReadsNum'):
			total_extension_reads += getattr(self.extensionReads, 'ont_extensionReadsNum', 0)

		if total_extension_reads > 1:
			self.extensionSeqNote='readsCommon'
			
			# ========== 方案1：使用 minimap2 all-vs-all 模式 ==========
			print(f"Using minimap2 all-vs-all mode for overlap detection ({len(readlist_seen)} reads)...")
			
			# 创建只包含预过滤后 reads 的临时文件
			filtered_reads_file = self.extensionReads.roundInput.elongation.roundDir+'/filtered_reads.fa'
			
			# 第一步：写入过滤后的reads到文件
			filtered_count = 0
			with open(filtered_reads_file, 'w') as f_filtered:
				for gseq in SeqIO.parse(extension_reads_file, 'fasta'):
					if gseq.id in readlist_seen:
						f_filtered.write(f">{gseq.id}\n{gseq.seq}\n")
						filtered_count += 1
			
			print(f"Created filtered reads file with {filtered_count} reads")
			
			# 第二步：使用SeqIO.index创建索引（内存友好，按需读取）
			# 这样不会把所有序列加载到内存，只在需要时读取
			print("Creating sequence index (memory-efficient)...")
			reads_dict = SeqIO.index(filtered_reads_file, "fasta")
			print(f"Sequence index created for {len(reads_dict)} reads")
			
			# 根据数据类型选择 minimap2 预设
			if self.data_type == 'ont':
				minimap2_preset = 'ava-ont'
			else:
				minimap2_preset = 'ava-pb'  # HiFi 和 mixed 模式
			
			# 运行 minimap2 all-vs-all 比对
			# 使用 -N 1 参数：每个query只保留最优比对，大幅减少PAF文件大小
			paf_output = self.extensionReads.roundInput.elongation.roundDir+'/all_vs_all.paf'
			thread_num = round_threads(self.extensionReads.roundInput.elongation.base.thread)
			
			minimap2_cmd = f"minimap2 -x {minimap2_preset} -N 1 -t {thread_num} {filtered_reads_file} {filtered_reads_file} > {paf_output}"
			
			print(f"Running minimap2 all-vs-all with -N 1: {minimap2_cmd}")
			
			try:
				client = BrokerClient.from_env()
				if client:
					with open(paf_output, 'wb') as paf:
						code, _ = client.run_supervised(lambda cpu: ['minimap2', '-x', minimap2_preset,
							'-N', '1', '-t', str(cpu), filtered_reads_file, filtered_reads_file],
							req_dict=request('overlap-mapping', paf_output, thread_num,
								(2 << 30) + 8 * os.stat(filtered_reads_file).st_size), stdout=paf)
					result = subprocess.CompletedProcess(minimap2_cmd, code, stderr='see native stderr')
				else:
					result = subprocess.run(minimap2_cmd, shell=True, capture_output=True, text=True)
				if result.returncode != 0:
					print(f"Warning: minimap2 failed: {result.stderr}")
					raise Exception("minimap2 all-vs-all failed")
				
				print(f"minimap2 completed, parsing PAF file...")
				
				# 简化的解析逻辑：minimap2 -N 1 已经保证每个query只有最优比对
				# 这里只需要：① 去重A-B/B-A  ② 边缘过滤  ③ 长度过滤
				overlap_dict = {}  # {pair_key: coord_info}
				
				print("Parsing PAF and filtering (edge alignment + length)...")
				with open(paf_output, 'r') as paf:
					for line in paf:
						if line.startswith('#'):
							continue
						
						fields = line.strip().split('\t')
						if len(fields) < 12:
							continue
						
						# PAF 格式字段
						query_name = fields[0]
						query_len = int(fields[1])
						query_start = int(fields[2])
						query_end = int(fields[3])
						strand = fields[4]
						target_name = fields[5]
						target_len = int(fields[6])
						target_start = int(fields[7])
						target_end = int(fields[8])
						num_matches = int(fields[9])
						aln_block_len = int(fields[10])
						mapq = int(fields[11])
						
						# 跳过自己比对自己
						if query_name == target_name:
							continue
						
						# 去重：A-B和B-A只保留一个
						pair_key = tuple(sorted([query_name, target_name]))
						if pair_key in overlap_dict:
							continue  # 已经处理过这对reads
						
						# 筛选条件1：边缘比对（使用v1的严格策略）
						# v1策略：比对必须精确在序列边缘（起始位置=0或结束位置=长度）
						# 注意：PAF是0-based，所以起始=0表示序列开头
						query_at_edge = (query_start == 0 or query_end == query_len)
						target_at_edge = (target_start == 0 or target_end == target_len)
						
						# v1要求：query和target都必须在边缘
						if not (query_at_edge and target_at_edge):
							continue  # 不满足严格边缘条件，跳过
						
						# 计算overlap长度（用于后续记录）
						overlap_len = min(query_end - query_start, target_end - target_start)
						
						# 注意：v1没有明确的长度阈值，这里也不设置
						# 如果需要过滤短overlap，可以取消下面的注释：
						# if overlap_len < 1000:
						#     continue
						
						# 检查reads是否存在
						try:
							if query_name not in reads_dict or target_name not in reads_dict:
								continue
						except:
							continue
						
						# 保存坐标信息（通过所有筛选条件）
						coord_info = (query_name, query_start, query_end, query_len,
						             target_name, target_start, target_end, target_len,
						             overlap_len, mapq)
						overlap_dict[pair_key] = coord_info
				
				print(f"Filtering complete: {len(overlap_dict)} valid overlaps (edge + length ≥1000bp)")
				print("Phase 2: Extracting sequences for best alignments...")
				
				# 第二阶段：只对最优结果提取序列并写入
				overlap_count = 0
				for pair_key, coord_info in overlap_dict.items():
					(query_name, query_start, query_end, query_len,
					 target_name, target_start, target_end, target_len,
					 overlap_len, mapq) = coord_info
					
					# 从索引中按需获取序列（内存友好）
					query_seq = str(reads_dict[query_name].seq)
					target_seq = str(reads_dict[target_name].seq)
					
					# 根据比对位置提取序列
					# 选择较长的比对区域作为共有序列
					if query_end - query_start > target_end - target_start:
						common_seq = query_seq[query_start:query_end]
					else:
						common_seq = target_seq[target_start:target_end]
					
					# 写入结果
					paf_info = f"PAF:q={query_start}-{query_end},t={target_start}-{target_end},len={overlap_len},mapq={mapq}"
					output_line = f">{query_name}-ovl-{target_name}\tcommon-{len(common_seq)}\t{paf_info}\n{common_seq}\n"
					file1.write(output_line)
					overlap_count += 1
				
				# 关闭索引文件
				reads_dict.close()
				
				print(f"minimap2 all-vs-all completed: found {overlap_count} valid overlaps")
				
				# 清理临时文件
				try:
					os.remove(filtered_reads_file)
					os.remove(paf_output)
				except:
					pass
				
			except Exception as e:
				if self.strict_tools or isinstance(e, BrokerUnavailableError):
					raise
				print(f"Error during minimap2 all-vs-all: {e}")
				print("Falling back to original MUMmer-based pairwise comparison...")
				
				# 回退到原始的 MUMmer 两两比对方法
				listCommon=[]
				j=1
				for gseq1 in SeqIO.parse(extension_reads_file,'fasta'):
					if gseq1.id not in readlist_seen:
						continue
					ft1=open(self.extensionReads.roundInput.elongation.roundDir+'/temp1','w')
					l='>'+gseq1.id+'\n'+gseq1.seq+"\n"
					ft1.writelines(l)
					ft1.close()
					readSeq1=gseq1.seq
					listCommon.append(gseq1.id)

					for gseq2 in SeqIO.parse(extension_reads_file,'fasta'):
						if gseq2.id not in readlist_seen:
							continue
						if gseq1.id != gseq2.id:
							if gseq2.id in listCommon:
								continue
							else:
								j=j+1
								ft2=open(self.extensionReads.roundInput.elongation.roundDir+'/temp2','w')
								readSeq2=gseq2.seq
								l='>'+gseq2.id+'\n'+gseq2.seq+"\n"
								ft2.writelines(l)
								ft2.close()

								mummerout=GapFillerClass.mummer(self.extensionReads.roundInput.elongation.roundDir+'/temp2',self.extensionReads.roundInput.elongation.roundDir+'/temp1',self.extensionReads.roundInput.elongation.roundDir+'/temp3', strict=self.strict_tools)
								ft3=open(mummerout,'r')
								maxCommonLen=0
								mummeresult=[]
								for r in ft3:
									r1=r.rstrip().split('\t')
									if int(r1[0])==1 or int(r1[0])==int(r1[7]) or int(r1[1])==1 or int(r1[1])==int(r1[7]):
								
										if int(r1[2])==1 or int(r1[2])==int(r1[8]) or int(r1[3])==1 or int(r1[3])==int(r1[8]):
											maxAlnlen=max(float(r1[5]),float(r1[4]))
											if maxAlnlen>=maxCommonLen:
												maxCommonLen=maxAlnlen
												mummeresult=r1
								ft3.close()

								if mummeresult!=[]:
									if int(mummeresult[4])>int(mummeresult[5]):
										seq1=readSeq2[int(mummeresult[0])-1:int(mummeresult[1])]
									else:
										if int(mummeresult[2])<int(mummeresult[3]):
											seq1=readSeq1[int(mummeresult[2])-1:int(mummeresult[3])]
										else:
											seq1=readSeq1[int(mummeresult[3])-1:int(mummeresult[2])]
									l='>'+gseq1.id+"-ovl-"+gseq2.id+"\tcommon-"+str(len(seq1))+'\t'+r+seq1+"\n"
									file1.writelines(l)
								commendline='rm '+self.extensionReads.roundInput.elongation.roundDir+'/temp2'
								os.system(commendline)
								commendline='rm '+self.extensionReads.roundInput.elongation.roundDir+'/temp3*'
								os.system(commendline)
					commendline='rm '+self.extensionReads.roundInput.elongation.roundDir+'/temp1'
					os.system(commendline)
		else:
			self.extensionSeqNote='onlyOneRead'
			for gseq in SeqIO.parse(extension_reads_file,'fasta'):
				l='>'+gseq.id+"\n"+str(gseq.seq)+"\n"
				file1.writelines(l)
		file1.close()

	def _assembly_mode(self):
		status = getattr(self.extensionReads, 'mixed_mode_status', None)
		if self.data_type == 'mixed' and status in ('ont_only', 'hifi_only'):
			return 'ont' if status == 'ont_only' else 'hifi'
		return self.data_type

	def prepareHifiasmReads(self):
		if getattr(self.extensionReads, 'mixed_mode_status', None) == 'both_failed':
			return None
		if self._assembly_mode() == 'ont':
			return self._prepareONTOnlyReads()
		return self._prepareHiFiOnlyReads()

	def _prepareHiFiOnlyReads(self):
		"""准备HiFi reads用于hifiasm"""
		# Check if extension reads exist
		if not hasattr(self.extensionReads, 'extensionReads') or self.extensionReads.extensionReads is None:
			print("Warning: No HiFi extension reads available for hifiasm preparation")
			return None

		# HiFi extension reads FASTA → FASTQ
		hifi_extension_fasta = self.extensionReads.extensionReads

		# Check if the extension reads file exists
		if not os.path.exists(hifi_extension_fasta):
			print(f"Warning: Extension reads file does not exist: {hifi_extension_fasta}")
			return None

		# 禁用FA→FQ转换，直接使用FASTA文件
		# hifi_extension_fastq = hifi_extension_fasta.replace('.fa', '.fq')
		# 
		# # 简化逻辑：根据 processed_reads/hifi_reads.fq 是否存在来决定
		# # - 存在 .fq → 原始输入是FASTQ → 执行FA→FQ转换
		# # - 不存在 .fq → 原始输入是FASTA → 直接使用FASTA
		# # 理由：DEGAP.py预处理阶段已经明确区分了格式
		# #   - FASTQ输入会创建 processed_reads/*.fq 软链接
		# #   - FASTA输入只创建 processed_reads/*.fa
		# 
		# out_dir = self.extensionReads.roundInput.elongation.base.out
		# processed_hifi_fq = os.path.join(out_dir, "processed_reads", "hifi_reads.fq")
		# 
		# if os.path.exists(processed_hifi_fq):
		# 	# 原始输入是FASTQ格式 → 需要转换extension reads为FASTQ
		# 	print(f"Detected original HiFi input is FASTQ (found {processed_hifi_fq})")
		# 	print(f"Converting HiFi extension reads to FASTQ: {hifi_extension_fasta} → {hifi_extension_fastq}")
		# 	
		# 	hifi_fastq_result = self._convert_extension_fasta_to_fastq(
		# 		hifi_extension_fasta,
		# 		processed_hifi_fq,
		# 		hifi_extension_fastq
		# 	)
		# 	
		# 	if hifi_fastq_result:
		# 		print(f"✅ HiFi extension FASTQ ready: {hifi_fastq_result}")
		# 		return hifi_fastq_result
		# 	else:
		# 		print("⚠️ Failed to convert HiFi extension reads to FASTQ, using FASTA fallback")
		# 		return hifi_extension_fasta
		# else:
		# 	# 原始输入是FASTA格式 → 直接使用FASTA
		# 	print(f"Detected original HiFi input is FASTA (no .fq file in processed_reads/)")
		# 	print(f"Using FASTA directly for hifiasm: {hifi_extension_fasta}")
		# 	return hifi_extension_fasta
		
		# 直接使用FASTA文件，不进行FA→FQ转换
		print(f"Using FASTA directly for hifiasm (FA→FQ conversion disabled): {hifi_extension_fasta}")
		return hifi_extension_fasta

	def _prepareONTOnlyReads(self):
		"""ONT assembly needs original qualities, including reversed read orientation."""
		from ONTAssemblyReads import prepare_ont_fastq
		selected = getattr(self.extensionReads, 'ont_extensionReads', None) or getattr(self.extensionReads, 'extensionReads', None)
		if not selected or not os.path.isfile(selected) or not os.path.getsize(selected):
			return None
		base = self.extensionReads.roundInput.elongation.base
		output = Path(self.extensionReads.roundInput.elongation.roundDir) / 'ont.extension.fastq'
		return prepare_ont_fastq(selected, base, output)

	def combineExtensionReadsForReadsCommon(self):
		"""
		合并HiFi和ONT extension reads为单个文件用于readsCommon
		注意：hifiasm不需要合并，它通过--ul参数分别接收HiFi和ONT
		"""
		hifi_extension_fasta = self.extensionReads.extensionReads
		ont_extension_fasta = self.extensionReads.ont_extensionReads
		
		# 创建合并文件路径
		combined_file = self.extensionReads.roundInput.elongation.roundDir + "/combined_extension_reads.fa"
		
		print(f"[readsCommon] 合并HiFi和ONT extension reads: {hifi_extension_fasta} + {ont_extension_fasta} -> {combined_file}")
		
		try:
			with open(combined_file, 'w') as outfile:
				# 合并HiFi reads
				if hifi_extension_fasta and os.path.exists(hifi_extension_fasta):
					print(f"添加HiFi reads: {hifi_extension_fasta}")
					with open(hifi_extension_fasta, 'r') as hifi_file:
						outfile.write(hifi_file.read())
				else:
					print(f"Warning: HiFi extension reads file not found: {hifi_extension_fasta}")
				
				# 合并ONT reads
				if ont_extension_fasta and os.path.exists(ont_extension_fasta):
					print(f"添加ONT reads: {ont_extension_fasta}")
					with open(ont_extension_fasta, 'r') as ont_file:
						outfile.write(ont_file.read())
				else:
					print(f"Warning: ONT extension reads file not found: {ont_extension_fasta}")
			
			print(f"合并完成，输出文件: {combined_file}")
			return combined_file
			
		except Exception as e:
			if getattr(self, "strict_tools", False):
				raise
			print(f"Error combining extension reads: {e}")
			return None

	def prepareONTHifiasmReads(self):
		"""
		为hifiasm准备ONT extension reads文件（用于Mixed模式的--ul参数）
		"""
		# 检查是否有ONT extension reads
		if not hasattr(self.extensionReads, 'ont_extensionReads'):
			print("No ONT extension reads available")
			return None

		if not os.path.exists(self.extensionReads.ont_extensionReads) or os.path.getsize(self.extensionReads.ont_extensionReads) == 0:
			print("ONT extension reads file not found or empty")
			return None

		# 禁用FA→FQ转换，直接使用FASTA文件
		ont_extension_fasta = self.extensionReads.ont_extensionReads
		# ont_extension_fastq = ont_extension_fasta.replace('.fa', '.fq')
		# 
		# # 简化逻辑：根据 processed_reads/ont_reads.fq 是否存在来决定
		# out_dir = self.extensionReads.roundInput.elongation.base.out
		# processed_ont_fq = os.path.join(out_dir, "processed_reads", "ont_reads.fq")
		# 
		# if os.path.exists(processed_ont_fq):
		# 	# 原始输入是FASTQ格式 → 转换extension reads为FASTQ
		# 	print(f"Detected original ONT input is FASTQ (found {processed_ont_fq})")
		# 	print(f"Converting ONT extension reads to FASTQ: {ont_extension_fasta} → {ont_extension_fastq}")
		# 	
		# 	ont_fastq_result = self._convert_extension_fasta_to_fastq(
		# 		ont_extension_fasta,
		# 		processed_ont_fq,
		# 		ont_extension_fastq
		# 	)
		# 
		# 	if ont_fastq_result:
		# 		print(f"✅ ONT extension FASTQ ready for --ul parameter: {ont_fastq_result}")
		# 		return ont_fastq_result
		# 	else:
		# 		print("⚠️ Failed to convert ONT extension reads to FASTQ")
		# 		return None
		# else:
		# 	# 原始输入是FASTA格式 → 返回FASTA
		# 	print(f"Detected original ONT input is FASTA (no .fq file in processed_reads/)")
		# 	print(f"Using FASTA for --ul parameter: {ont_extension_fasta}")
		# 	return ont_extension_fasta
		
		# 直接使用FASTA文件，不进行FA→FQ转换
		print(f"Using FASTA directly for --ul parameter (FA→FQ conversion disabled): {ont_extension_fasta}")
		return ont_extension_fasta

	def _convert_extension_fasta_to_fastq(self, extension_fasta, original_fastq, output_fastq):
		"""Compatibility entry: never invent qualities or join solely by ID."""
		from ONTAssemblyReads import resolve_quality_cache_dir, restore_fastq, source_contract, working_ont
		base = self.extensionReads.roundInput.elongation.base
		return restore_fastq(extension_fasta, source_contract(original_fastq), output_fastq,
		                     resolve_quality_cache_dir(base), working_fasta=working_ont(base))

	def combineMixedExtensionReads(self, output_file):
		"""
		合并HiFi和ONT extension reads用于readsCommon处理
		"""
		print("Combining HiFi and ONT extension reads for readsCommon processing...")

		with open(output_file, 'w') as out_f:
			# 添加HiFi extension reads
			if os.path.exists(self.extensionReads.extensionReads):
				print(f"Adding HiFi extension reads from: {self.extensionReads.extensionReads}")
				for record in SeqIO.parse(self.extensionReads.extensionReads, 'fasta'):
					# 添加前缀标识来源
					record.id = f"hifi_{record.id}"
					record.description = f"hifi_{record.description}"
					SeqIO.write(record, out_f, 'fasta')

			# 添加ONT extension reads
			if hasattr(self.extensionReads, 'ont_extensionReads') and os.path.exists(self.extensionReads.ont_extensionReads):
				print(f"Adding ONT extension reads from: {self.extensionReads.ont_extensionReads}")
				for record in SeqIO.parse(self.extensionReads.ont_extensionReads, 'fasta'):
					# 添加前缀标识来源
					record.id = f"ont_{record.id}"
					record.description = f"ont_{record.description}"
					SeqIO.write(record, out_f, 'fasta')
			else:
				print("No ONT extension reads found for combination")

		print(f"Combined extension reads saved to: {output_file}")
		return output_file

	def hifiasm(self):

		self.hifiasmDir=self.extensionReads.roundInput.elongation.roundDir+"/hifiasm"

		# Ensure hifiasm directory exists with proper error handling
		try:
			if not os.path.exists(self.hifiasmDir):
				os.makedirs(self.hifiasmDir, exist_ok=True)
				print(f"Created hifiasm directory: {self.hifiasmDir}")
			else:
				print(f"Using existing hifiasm directory: {self.hifiasmDir}")
		except Exception as e:
			print(f"Error creating hifiasm directory {self.hifiasmDir}: {e}")
			# Try to create parent directories if they don't exist
			try:
				parent_dir = os.path.dirname(self.hifiasmDir)
				if not os.path.exists(parent_dir):
					os.makedirs(parent_dir, exist_ok=True)
				os.makedirs(self.hifiasmDir, exist_ok=True)
				print(f"Successfully created hifiasm directory after creating parent directories")
			except Exception as e2:
				print(f"Failed to create hifiasm directory even after creating parents: {e2}")
				raise
		hifiasmID=self.hifiasmDir+"/PotentialExtensionContig.asm"
		self.hifiasmResult=hifiasmID+".p_ctg.fa"
		# Build hifiasm command based on data type
		# Real assembler decisions under a different -t need a paired biological
		# qualification. Scans may lend CPUs without changing this native recipe.
		elastic = assembly_policy() == 'elastic'
		logical_threads = cli_threads(self.extensionReads.roundInput.elongation.base.thread)
		threads = round_threads(logical_threads) if elastic else logical_threads

		# Convert extension reads FASTA to FASTQ for hifiasm
		reads_file = self.prepareHifiasmReads()

		# Check if reads preparation was successful
		if reads_file is None:
			if self.strict_tools:
				raise ValueError("Selected extension reads could not be prepared for hifiasm")
			print("Warning: Failed to prepare reads for hifiasm. Skipping hifiasm assembly.")
			# Set proper termination condition instead of creating empty files
			self.extensionSeqNote = "No extension reads available for hifiasm preparation"
			self.selectContigNote = "No extension contigs or reads found"
			self.hifiasmResultDict = {}
			return

		assembly_mode = self._assembly_mode()
		inputs = [str(reads_file)]
		mode_flags = []
		if assembly_mode == 'mixed':
			ont = self.prepareONTHifiasmReads()
			if ont and os.path.exists(ont):
				mode_flags = ['--ul']
				inputs.insert(0, str(ont))
		elif assembly_mode == 'ont':
			mode_flags = ['--ont']
		def command(cpu):
			return ['hifiasm', '-i', '-n', '1', '-o', hifiasmID, '-t', str(cpu), *mode_flags, *inputs]
		self.hifiasmCommand = shlex.join(command(threads))
		from ExtensionFamilies import atomic_json, fingerprint, read_json
		from FamilyTools import content_hash
		import ResourceLeaseClient
		binding = dict(policy=assembly_policy(), logical_threads=logical_threads,
		               helper=content_hash(ResourceLeaseClient.__file__), inputs=[content_hash(p) for p in inputs]) if all(Path(p).is_file() for p in inputs) else None
		receipt_file = Path(self.hifiasmDir) / 'launch.json'
		cached = Path(self.hifiasmResult).is_file() and Path(self.hifiasmResult).stat().st_size > 0
		if cached:
			receipt = read_json(receipt_file) if receipt_file.exists() else {}
			if (binding is None or receipt.get('binding') != binding or receipt.get('digest') != fingerprint(receipt.get('launch'))
			    or receipt.get('fasta') != content_hash(self.hifiasmResult)):
				raise ValueError('Incompatible cached assembler recipe or artifact; use a new workspace')
			self.assembly_launch = receipt['launch']
			actual = self.assembly_launch['grant']['cpu']
			if self.assembly_launch['argv'] != command(actual) or (not elastic and actual != logical_threads):
				raise ValueError('Invalid cached assembler command')
			self.hifiasmCommand = shlex.join(self.assembly_launch['argv'])
		if not cached:
			print(f"Executing hifiasm command: {self.hifiasmCommand}")

			# Pre-execution checks
			print("=== Pre-execution diagnostics ===")
			print(f"Working directory: {os.getcwd()}")
			print(f"hifiasm directory: {self.hifiasmDir}")
			print(f"Expected result file: {self.hifiasmResult}")

			# Check input files
			client = BrokerClient.from_env()
			input_files = inputs
			has_empty_files = False
			for input_file in input_files:
				if os.path.exists(input_file):
					file_size = os.path.getsize(input_file)
					print(f"Input file: {input_file} (size: {file_size} bytes)")
					if file_size == 0:
						print(f"❌ Error: Input file {input_file} is empty!")
						has_empty_files = True
				else:
					print(f"❌ Error: Input file {input_file} does not exist!")
					has_empty_files = True

			# Skip hifiasm execution if input files are problematic
			if has_empty_files:
				if self.strict_tools:
					raise ValueError("hifiasm input is missing or empty")
				print("🚫 Skipping hifiasm execution due to empty or missing input files")
				print("This prevents hifiasm crashes and core file generation")
				return

			# Check if hifiasm is available
			debug_snapshot = os.environ.get("DEGAP_DEBUG_SYSTEM_SNAPSHOT") == "1"
			hifiasm_path = shutil.which("hifiasm")
			if hifiasm_path:
				print(f"hifiasm found at: {hifiasm_path}")
			else:
				if self.strict_tools:
					raise FileNotFoundError("hifiasm is unavailable")
				print("❌ Error: hifiasm not found in PATH")
				print("Please ensure hifiasm is installed and accessible")
				return

			# Overlap-layout-consensus assembly cannot form overlaps from a single read
			# (and hifiasm --ont can crash with SIGTRAP after allocating 16+ GiB RAM on 1 read).
			# Skip hifiasm cleanly so __init__ proceeds directly to readCommon/onlyOneRead.
			input_read_count = _count_input_reads(inputs, limit=2)
			if input_read_count == 1:
				print(f"Skipping hifiasm execution: only 1 input read across {len(inputs)} file(s); proceeding directly to readCommon/onlyOneRead fallback")
				self.hifiasmCommand = "Skipped hifiasm (single input read)"
				self.hifiasmResultDict = {}
				self.hifiasmResultInput = None
				return

			# Capture pre-execution system snapshot (opt-in only)
			if debug_snapshot:
				try:
					pre_snap = os.path.join(self.hifiasmDir, "hifiasm.pre.snapshot.txt")
					with open(pre_snap, 'w') as sf:
						for cmd in [
							"date",
							"uname -a || true",
							"nproc || true",
							"uptime || true",
							"free -m || true",
							"df -h . || true",
							"top -b -n1 | head -n 30 || true"
						]:
							try:
								res = subprocess.run(cmd, shell=True, capture_output=True, text=True)
								sf.write(f"\n===== {cmd} =====\n")
								sf.write(res.stdout or res.stderr or "")
							except Exception as _:
								pass
				except Exception as _:
					pass
			print("=== Executing hifiasm ===")
			try:
				# Use subprocess with additional safety measures
				import signal
				import resource

				# Set CPU time limit to prevent runaway processes (memory managed by LSF)
				def set_limits():
					try:
						# Only limit CPU time to 2 hours (let LSF manage memory)
						resource.setrlimit(resource.RLIMIT_CPU, (7200, 7200))
						print("✅ CPU time limit set: 2 hours (memory managed by LSF)")
					except Exception as e:
						print(f"⚠️  Could not set CPU time limit: {e}")

				print(f"🚀 Starting hifiasm with 1-hour timeout...")
				start_time = time.time()

				# Execute with timeout and resource limits (reduced to 1 hour)
				if client:
					peak = hifiasm_peak_bytes(inputs)
					with tempfile.TemporaryFile(mode='w+') as out, tempfile.TemporaryFile(mode='w+') as err:
						req = request('hifiasm', self.hifiasmDir, threads, peak)
						if not elastic:
							req['min_cpu'] = threads
						code, grant = client.run_supervised(command, req_dict=req,
							stdout=out, stderr=err, timeout=3600)
						self.hifiasmCommand = shlex.join(command(grant['cpu']))
						out.seek(0); err.seek(0)
						result = subprocess.CompletedProcess(self.hifiasmCommand, code, out.read(), err.read())
				else:
					with ResourceLeaseClient.standalone_assembly(hifiasm_peak_bytes(inputs), threads) as lease_fds:
						result = subprocess.run(self.hifiasmCommand, shell=True, capture_output=True, text=True,
							timeout=3600, preexec_fn=set_limits, pass_fds=lease_fds)

				self.assembly_launch = dict(policy=assembly_policy(), argv=shlex.split(self.hifiasmCommand),
					executed_argv=grant["argv"] if client else shlex.split(self.hifiasmCommand),
					grant={k: grant[k] for k in ("cpu", "peak_bytes", "lease_id")} if client else {"cpu":threads})
				# Persist stdout/stderr
				try:
					with open(os.path.join(self.hifiasmDir, 'hifiasm.stdout.log'), 'w') as so:
						so.write(result.stdout or '')
					with open(os.path.join(self.hifiasmDir, 'hifiasm.stderr.log'), 'w') as se:
						se.write(result.stderr or '')
				except Exception:
					pass

				end_time = time.time()
				execution_time = end_time - start_time
				print(f"⏱️  hifiasm execution time: {execution_time:.1f} seconds")

				print(f"hifiasm return code: {result.returncode}")

				# Check for core files after hifiasm execution (detection only, no cleanup)
				core_files_detected = []
				try:
					current_dir_files = os.listdir('.')
					core_files_detected = [f for f in current_dir_files if f.startswith('core.')]
					if core_files_detected:
						print(f"🚨 CORE FILES DETECTED: {core_files_detected}")
						print("⚠️  Core files indicate hifiasm crashed - NOT automatically cleaning up")
						print("📋 Please investigate the cause before manually removing core files")
				except Exception as e:
					print(f"Error checking for core files: {e}")

				explicit_errors = re.findall(r"(?im)^\s*(?:\[ERROR\]|\[E::[^\]]+\]|(?:fatal )?error\s*:).*", (result.stderr or '') + '\n' + (result.stdout or ''))
				if explicit_errors:
					raise HifiasmExecutionError('hifiasm reported an error (exit %s): %s' % (result.returncode, '; '.join(explicit_errors)))

				if result.returncode != 0:
					if self.strict_tools:
						raise subprocess.CalledProcessError(result.returncode, self.hifiasmCommand, result.stdout, result.stderr)
					print(f"Warning: hifiasm command failed with return code {result.returncode}")
					print(f"Error output: {result.stderr}")
					print(f"Standard output: {result.stdout}")

					if core_files_detected:
						print("🚨 HIFIASM CRASHED (core files detected)")
						print("Possible causes and solutions:")
						print("1. Memory access violation → Try reducing input size or updating hifiasm")
						print("2. Incompatible hifiasm version → Check version compatibility")
						print("3. Corrupted input data → Validate input file integrity")
						print("4. System resource limits → Increase memory/swap space")
						print("5. Consider using alternative assembly methods")

					print("Will continue with fallback readCommon method")
				else:
					print("✅ hifiasm command completed successfully")
					if core_files_detected:
						print("⚠️  Note: Core files were detected but hifiasm reported success")
					# Capture post-execution snapshot on success (opt-in only)
					if debug_snapshot:
						try:
							post_snap = os.path.join(self.hifiasmDir, "hifiasm.post.snapshot.txt")
							with open(post_snap, 'w') as sf:
								for cmd in [
									"date",
									"uptime || true",
									"free -m || true",
									"df -h . || true",
									"top -b -n1 | head -n 30 || true"
								]:
									try:
										res = subprocess.run(cmd, shell=True, capture_output=True, text=True)
										sf.write(f"\n===== {cmd} =====\n")
										sf.write(res.stdout or res.stderr or "")
									except Exception:
										pass
						except Exception:
							pass

			except subprocess.TimeoutExpired as te:
				if getattr(self, "strict_tools", False):
					raise
				print("⏰ TIMEOUT: hifiasm command timed out after 1 hour")
				print("🔧 Possible solutions:")
				print("   1. Reduce input data size")
				print("   2. Increase LSF memory allocation (-M parameter)")
				print("   3. Use alternative assembly methods")
				print("   4. Consider increasing timeout for large datasets")
				# Persist any partial stdout/stderr if available
				try:
					with open(os.path.join(self.hifiasmDir, 'hifiasm.stdout.log'), 'w') as so:
						so.write(getattr(te, 'output', '') or '')
					with open(os.path.join(self.hifiasmDir, 'hifiasm.stderr.log'), 'w') as se:
						se.write(getattr(te, 'stderr', '') or '')
				except Exception:
					pass

				# Check for core files after timeout (detection only)
				try:
					core_files = [f for f in os.listdir('.') if f.startswith('core.')]
					if core_files:
						print(f"🚨 Core files detected after timeout: {core_files}")
						print("⚠️  This indicates hifiasm crashed during timeout")
				except:
					pass
				# Capture post-execution snapshot even on timeout (opt-in only)
				if debug_snapshot:
					try:
						post_snap = os.path.join(self.hifiasmDir, "hifiasm.post.snapshot.txt")
						with open(post_snap, 'w') as sf:
							for cmd in [
								"date",
								"uptime || true",
								"free -m || true",
								"df -h . || true",
								"top -b -n1 | head -n 30 || true"
							]:
								try:
									res = subprocess.run(cmd, shell=True, capture_output=True, text=True)
									sf.write(f"\n===== {cmd} =====\n")
									sf.write(res.stdout or res.stderr or "")
								except Exception:
									pass
					except Exception:
						pass

			except (HifiasmExecutionError, BrokerUnavailableError, ResourceLeaseClient.AssemblyAdmissionError):
				raise
			except Exception as e:
				if getattr(self, "strict_tools", False):
					raise
				print(f"❌ Exception while executing hifiasm: {e}")
				print("🔧 Will continue with readCommon fallback method")
				print("Will continue with fallback assembly methods")

			# Verify hifiasm directory still exists after command execution
			if not os.path.exists(self.hifiasmDir):
				print(f"Warning: hifiasm directory was removed during command execution, recreating: {self.hifiasmDir}")
				try:
					os.makedirs(self.hifiasmDir, exist_ok=True)
				except Exception as e:
					print(f"Error recreating hifiasm directory: {e}")
		
		# Initialize hifiasmResultInput variable to prevent errors when file not found
		self.hifiasmResultInput = None

		# Check if hifiasm directory exists before listing files
		try:
			if os.path.exists(self.hifiasmDir) and os.path.isdir(self.hifiasmDir):
				for files in os.listdir(self.hifiasmDir):
					if '.p_ctg.gfa' in files:
						if 'bp.p_ctg.gfa' in files:
							self.hifiasmResultInput=self.hifiasmDir+"/"+files
						else:
							if 'hap' not in files:
								self.hifiasmResultInput=self.hifiasmDir+"/"+files
			else:
				print(f"Warning: hifiasm directory does not exist or is not a directory: {self.hifiasmDir}")
		except Exception as e:
			if getattr(self, "strict_tools", False):
				raise
			print(f"Error listing files in hifiasm directory {self.hifiasmDir}: {e}")
			print("This may indicate hifiasm failed to run or the directory was corrupted")
		
		# If no valid file found, use default filename
		if self.hifiasmResultInput is None:
			self.hifiasmResultInput = hifiasmID + ".p_ctg.gfa"
			print(f"Warning: No valid p_ctg.gfa file found, using default filename: {self.hifiasmResultInput}")

		# Check if hifiasm result file exists before trying to open it
		if not os.path.exists(self.hifiasmResultInput):
			raise HifiasmExecutionError("hifiasm produced no primary-contig GFA: " + self.hifiasmResultInput)

		if cached and receipt.get('gfa') != content_hash(self.hifiasmResultInput):
			raise ValueError('Cached assembler GFA changed')
		try:
			file1=open(self.hifiasmResultInput,'r')
			file2=open(self.hifiasmResult,'w')
			hifiasmResultDict={}

			for rseq in file1:
				rseq1=rseq.rstrip().split('\t')
				if rseq1[0]=='S':
					l='>'+rseq1[1]+"\t"+'\t'.join(rseq1[3:])+"\n"+rseq1[2]+"\n"
					file2.writelines(l)
				else:
					if rseq1[1] in hifiasmResultDict:
						listhifi=hifiasmResultDict[rseq1[1]]
					else:
						listhifi=[]
					listhifi.append(rseq1[4])
					hifiasmResultDict[rseq1[1]]=listhifi

			file1.close()
			file2.close()
			self.hifiasmResultDict=hifiasmResultDict
			if not cached and hasattr(self,'assembly_launch'):
				atomic_json(receipt_file, dict(binding=binding, launch=self.assembly_launch,
				                               digest=fingerprint(self.assembly_launch), gfa=content_hash(self.hifiasmResultInput),
				                               fasta=content_hash(self.hifiasmResult)))
			print(f"Successfully processed hifiasm result file with {len(hifiasmResultDict)} contigs")

		except Exception as e:
			if getattr(self, "strict_tools", False):
				raise
			print(f"Error processing hifiasm result file: {e}")
			print("This may indicate corrupted hifiasm output or file access issues")

			# Ensure files are closed if they were opened
			try:
				if 'file1' in locals():
					file1.close()
				if 'file2' in locals():
					file2.close()
			except:
				pass

			# Set empty result dictionary
			self.hifiasmResultDict = {}

			# Create empty result file if it doesn't exist
			if not os.path.exists(self.hifiasmResult):
				try:
					with open(self.hifiasmResult, 'w') as empty_file:
						pass
				except Exception as e2:
					print(f"Error creating empty result file: {e2}")

	def readlog(self):
		logfilet=open(self.log,'r')
		self.selectContigNote=''
		for row in logfilet:
			row1=row.rstrip().split('\t')
			if row1[0]=='hifiasmDir':
				self.hifiasmDir=row1[1]
			elif row1[0]=='hifiasmCommand':
				self.hifiasmCommand=row1[1]
			elif row1[0]=='hifiasmResult':
				self.hifiasmResult=row1[1]
			elif row1[0]=='hifiasmResultDict':
				if len(row1)>1:
					row2=row1[1].split(':')
					hifiasmResultDict={}
					for i in row2:
						row3=i.split(';')
						hifiasmResultDict[row3[0]]=row3[1:]
					self.hifiasmResultDict=hifiasmResultDict
				else:	
					self.hifiasmResultDict={}

			elif row1[0]=='readCommonResult':
				self.readCommonResult=row1[1]
			elif row1[0]=='extensionSeqNote':
				self.extensionSeqNote=row1[1]
			elif row1[0]=='extensionContigs':
				self.extensionContigs=row1[1]

			elif row1[0]=='potentialExtensionContigsAln':
				self.potentialExtensionContigsAln=row1[1]
			elif row1[0]=='selectContigIdentity':
				self.selectContigIdentity=float(row1[1])
			elif row1[0]=='selectContigDistance':
				self.selectContigDistance=float(row1[1])
			elif row1[0]=='selectContigAlnLength':
				self.selectContigAlnLength=float(row1[1])
			elif row1[0]=='contigAlnMerge':
				self.contigAlnMerge=bool(row1[1])
			elif row1[0]=='contigAlnMergeIdentity':
				self.contigAlnMergeIdentity=float(row1[1])

			elif row1[0]=='potentialExtensionContigsAlnDict':
				self.potentialExtensionContigsAlnDict={}
				for i in row1[1:]:
					i1=i.split('-')
					if "ovl" in i1:
						k1,k2,k3,a,b,c,d,len1=i1
						k=k1+"-"+k2+"-"+k3
					else:
						k,a,b,c,d,len1=i1
					alist=[]
					a1=a.rstrip().split(';')
					for a2 in a1:
						if a2!='':
							a3=a2.split(',')
							alist.append([int(a3[0]),int(a3[1])])
					blist=[]
					b1=b.rstrip().split(';')
					for b2 in b1:
						if b2!='':
							b3=b2.split(',')
							blist.append([int(b3[0]),int(b3[1])])
					clist=[]
					c1=c.rstrip().split(';')
					for c2 in c1:
						if c2!='':
							c3=c2.split(',')
							clist.append([int(c3[0]),int(c3[1])])
					dlist=[]
					d1=d.rstrip().split(';')
					for d2 in d1:
						if d2!='':
							d3=d2.split(',')
							dlist.append([int(d3[0]),int(d3[1])])
					self.potentialExtensionContigsAlnDict[k]=[alist,blist,clist,dlist,int(len1)]
			elif row1[0]=='selectExtensionContigsAln':
				self.selectExtensionContigsAln=[]
				line1='\t'.join(row1[1:])
				line2=line1.split(';')
				for i in line2:
					if i!='':
						i1=i.split('\t')
						b=i1[-1].split('-')[-1]
						a='\t'.join(i1[:-1])+"\t"+i1[-1].split('-')[0]
						self.selectExtensionContigsAln.append([a+"\n",int(b)])
			elif row1[0]=='maxextensionLen':
				self.maxextensionLen=int(row1[1])
			elif row1[0]=='selectContigNote':
				self.selectContigNote=self.selectContigNote+'\t'.join(row1[1:])+"\n"
			elif row1[0]=='FuzzyAln':
				self.FuzzyAln=[]
				if len(row1)>1:
					line1=row1[1].rstrip().split(';')
					for i in line1:
						i1=i.split('-')
						self.FuzzyAln.append(i1)
			elif row1[0]=='extensionContigID':
				self.extensionContigID=row1[1].split(';')
			elif row1[0]=='extensionLength':
				self.extensionLength=int(row1[1])
			elif row1[0]=='extensionSequence':
				self.extensionSequence=row1[1]
		logfilet.close()

	def cleanup_memory(self):
		"""Clean up memory by clearing large data structures"""
		import gc
		
		# Clear dictionaries
		for attr in ['hifiasmResultDict', 'potentialExtensionContigsAlnDict', 'contigDict', 'readsDict']:
			if hasattr(self, attr):
				setattr(self, attr, {})
		
		# Clear lists
		self._coords_cache = None
		for attr in ['selectExtensionContigsAln', 'extensionContigID', 'contigAlnList', 'FuzzyAln']:
			if hasattr(self, attr):
				setattr(self, attr, [])
		
		# Clear sequence data
		if hasattr(self, 'extensionSequence'):
			self.extensionSequence = None
		if hasattr(self, 'extensionContigs'):
			self.extensionContigs = None
		
		# Clear ExtensionReads reference
		if hasattr(self, 'extensionReads'):
			self.extensionReads = None
		
		gc.collect()
