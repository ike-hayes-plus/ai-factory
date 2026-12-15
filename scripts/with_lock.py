#!/usr/bin/env python3
"""拿到锁再执行命令，输出写进日志文件。项目门禁脚本用它给构建排队：

    python3 .ai-factory/scripts/with_lock.py <锁文件> <日志文件> <命令> [参数 ...]

在项目根目录执行。排队的起止时间记进 .ai-factory/runtime/lock-wait/，引擎据此把排队时间从工单时限里扣掉。
"""
import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path

lock_path, log_path, cmd = Path(sys.argv[1]).expanduser(), sys.argv[2], sys.argv[3:]
lock_path.parent.mkdir(parents=True, exist_ok=True)
with open(lock_path, "w") as lock, open(log_path, "w") as log:
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        start = time.time()
        mark = Path(".ai-factory/runtime/lock-wait") / f"{start:.3f}-{os.getpid()}.json"
        mark.parent.mkdir(parents=True, exist_ok=True)
        mark.write_text(json.dumps({"pid": os.getpid(), "start": start}))
        fcntl.flock(lock, fcntl.LOCK_EX)
        mark.write_text(json.dumps({"pid": os.getpid(), "start": start, "end": time.time()}))
    sys.exit(subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT).returncode)
