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


def _month_index(year: int, month: int) -> int:
    return year * 12 + (month - 1)


def month_in_window(year: int, month: int, today, past_months: int, future_months: int) -> bool:
    """给定年月是否落在 [today-past月, today+future月] 闭合区间"""
    cur = _month_index(today.year, today.month)
    mi = _month_index(year, month)
    return (cur - past_months) <= mi <= (cur + future_months)


def window_months(today, past_months: int, future_months: int) -> List[Tuple[int, int]]:
    """窗口内全部 (year, month) 列表，升序"""
    cur = _month_index(today.year, today.month)
    return [(i // 12, i % 12 + 1)
            for i in range(cur - past_months, cur + future_months + 1)]


def map_sftp_path(netdisk_path: str, sftp_base: str, top_name: str) -> str:
    """网盘路径 → SFTP路径：截取 top_name 起的相对路径拼到 sftp_base 下
    例: /temp_us_dividend/us_dividend/year=2026/month=12/day=30/x.parquet
        → /us_equity/us_dividend/year=2026/month=12/day=30/x.parquet
    """
    marker = f'/{top_name}/'
    idx = netdisk_path.find(marker)
    if idx < 0:
        raise ValueError(f'路径不含 {marker}: {netdisk_path}')
    rel = netdisk_path[idx + len(marker):]
    return f"{sftp_base.rstrip('/')}/{top_name}/{rel}"


def build_transfer_chain(temp_dir_name: str, clean_link: str, code: str) -> List[List[str]]:
    """转存命令链（复刻生产 transfer_to_temp_and_get_folders 模式）
    链内第一步无条件 rm，保证重跑安全；temp_dir_name 传入带/或不带/均可
    """
    name = temp_dir_name.strip().lstrip('/')
    chain = [
        ['cd', '/'],
        ['rm', f'/{name}'],
        ['mkdir', name],
        ['cd', f'/{name}'],
    ]
    if code and code.strip():
        chain.append(['transfer', clean_link, code])
    else:
        chain.append(['transfer', clean_link])
    return chain


def locate_downloaded_dir(dl_root: str, dir_basename: str) -> Optional[str]:
    """在下载落盘目录中定位名为 dir_basename 的目录
    BaiduPCS-Go 整目录下载落盘为 <savedir>/<uid_用户名>/<目录basename>/...
    """
    if not os.path.isdir(dl_root):
        return None
    for root, _dirs, _files in os.walk(dl_root):
        if os.path.basename(root.rstrip('\\/')) == dir_basename:
            return root
    return None


def pair_files(local_month_root: str, netdisk_month_dir: str) -> List[Tuple[str, str]]:
    """本地月目录树 → [(本地文件路径, 对应网盘文件路径)]，结构与网盘一致"""
    pairs = []
    for root, _dirs, files in os.walk(local_month_root):
        for f in files:
            local_path = os.path.join(root, f)
            rel = os.path.relpath(local_path, local_month_root).replace('\\', '/')
            pairs.append((local_path, f"{netdisk_month_dir.rstrip('/')}/{rel}"))
    return pairs
