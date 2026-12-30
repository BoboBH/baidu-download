#!/usr/bin/env python3
"""美股数据（us_dividend / us_split）双pipeline处理器

流程: temp目录命令链转存 → ls列分区 → ±N月窗口筛选 → 按月整目录下载
     → SFTP按网盘结构上传 → 钉钉报告
"""
import os
import re
import time
import uuid
import shutil
from datetime import datetime
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from src.config.settings import Settings
from src.utils.logger import get_logger

logger = get_logger(__name__)

# ls 输出行: 序号 大小 日期 时间 文件名（大小列可能为'-'表示目录）
LS_LINE_RE = re.compile(r'^(\d+)\s+(\S+)\s+(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2})\s+(.+)$')


def _parse_size(size_str: str) -> int:
    """'2.08KB' → 字节数；'-'（目录占位）→ 0；无法解析 → 0"""
    s = (size_str or '').strip()
    try:
        u = s.upper()
        if u in ('-', ''):
            return 0
        if u.endswith('KB'):
            return int(float(s[:-2]) * 1024)
        if u.endswith('MB'):
            return int(float(s[:-2]) * 1024 * 1024)
        if u.endswith('GB'):
            return int(float(s[:-2]) * 1024 ** 3)
        if u.endswith('B'):
            return int(float(s[:-1]))
        return int(float(s))
    except (ValueError, TypeError):
        return 0


def parse_ls_entries(ls_output: str) -> List[Dict]:
    """解析 BaiduPCS-Go ls 输出为 [{name, isdir, size}] 条目列表"""
    entries = []
    for line in (ls_output or '').split('\n'):
        line = line.strip()
        if not line or line.startswith('#') or '----' in line \
                or '当前目录' in line or '当前路径' in line:
            continue
        m = LS_LINE_RE.match(line)
        if not m:
            continue
        size_str, name = m.group(2), m.group(5).strip()
        if name.endswith('/'):
            entries.append({'name': name.rstrip('/'), 'isdir': True, 'size': 0})
        else:
            entries.append({'name': name, 'isdir': False, 'size': _parse_size(size_str)})
    return entries
