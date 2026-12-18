配置 .env 变量来说明是只诊断，还是只修复，还是诊断到修复。


测试CTBench：
跳过诊断，从已有的诊断结果开始进行修复：
.venv/bin/python -u scripts/run_ctbench.py \
  --state-db .anthill/ctbench/20261129-205135/state.sqlite3

从诊断到修复，或者只有诊断，看  .env 配置
命令只有：.venv/bin/python -u scripts/run_ctbench.py

tar -czf ../anthill_source_audit_1213.1049.tar.gz \
  --exclude='__pycache__' \
  --exclude='.DS_Store' \
  --exclude='*.pyc' \
  src/anthill/
MAX_COST_USD=1000 QUESTION_TIMEOUT=$((60*60)) bash scripts/run_public_revision.sh random=10