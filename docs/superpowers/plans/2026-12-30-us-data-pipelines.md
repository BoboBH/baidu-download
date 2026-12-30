# 美股数据双 Pipeline（us_dividend / us_split）实现计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 两个独立 pipeline：转存百度网盘分享（us_dividend/us_split）到个人盘临时目录，下载 ±2 月窗口数据并按网盘结构上传 SFTP `/us_equity`，入口为 `main.py --us-dividend / --us-split`。

**Architecture:** 新增 `UsDataProcessor`（编排）+ 纯函数层（ls 解析/窗口筛选/SFTP 路径映射/下载配对），复用 `BaiduClient`（转存命令链/下载）、`SFTPClient`（custom_config）、`DingtalkNotifier`。转存沿用生产验证的"无条件 rm → mkdir → cd → transfer"命令链模式。

**Tech Stack:** Python 3.12 (venv: `./venv/Scripts/python.exe`)、BaiduPCS-Go v4.0.2（subprocess）、pysftp、pytest。

**Spec:** `docs/superpowers/specs/2026-12-30-us-data-pipelines-design.md`

**已实测的关键事实（写代码前必读）：**
- BaiduPCS-Go `ls` 不支持 `-R`，只列单层；输出行格式：
  目录行 `0             -  2026-12-30 09:39:25  day=30/`（大小列为 `-`，名字以 `/` 结尾）
  文件行 `0      2.08KB  2026-12-30 09:39:26  20261230.parquet`
- `download <目录>` 整目录下载，落盘结构 `<savedir>/<uid_用户名>/<目录basename>/...`（保留 basename 以下层级）——所以按"月目录"整目录下载（每月 1 次调用），本地 os.walk 配对映射，避免 ~100 次逐文件 ls/download
- `transfer` 失败时退出码仍为 0，必须解析输出文本（复用 `BaiduClient._classify_transfer_output`）
- 目录下载命令输出含 `下载完成`；本地落盘目录是成败的最终判据

---

### Task 1: 配置键（settings.py + .env.example）

**Files:**
- Modify: `src/config/settings.py`（`_load_config` 内微信配置块之后）
- Modify: `.env.example`（文件末尾追加）
- Test: `tests/test_us_settings.py`

- [ ] **Step 1: 写失败测试**（复用 `tests/test_wxchat_upload_target.py` 的 `make_settings` 模式，隔离本机 .env）

```python
"""US_* 美股数据pipeline配置的单元测试：默认值必须齐全（缺配置不报错）"""
import pytest
from src.config.settings import Settings, ConfigError

BASE_ENV = {
    'SFTP_HOST': '192.168.0.122',
    'SFTP_PORT': '22',
    'SFTP_USERNAME': 'sftp01',
    'SFTP_PASSWORD': '123456',
    'SFTP_REMOTE_PATH': '/sftp01/upload',
    'DB_HOST': '127.0.0.1',
    'DB_PORT': '3306',
    'DB_USER': 'user',
    'DB_PASSWORD': 'pwd',
    'DB_NAME': 'testdb',
}


def make_settings(tmp_path, monkeypatch, extra=None, remove=()):
    """用临时env文件构造Settings，隔离本机.env与已污染的os.environ"""
    env = dict(BASE_ENV)
    if extra:
        env.update(extra)
    for key in remove:
        env.pop(key, None)

    env['BAIDUPCS_GO_PATH'] = str(tmp_path / 'BaiduPCS-Go.exe')
    env['TEMP_DIR'] = str(tmp_path / 'temp')
    (tmp_path / 'BaiduPCS-Go.exe').write_text('dummy', encoding='utf-8')

    for key, value in env.items():
        monkeypatch.setenv(key, value)
    for key in remove:
        monkeypatch.delenv(key, raising=False)

    env_file = tmp_path / 'test.env'
    env_file.write_text('\n'.join(f'{k}={v}' for k, v in env.items()), encoding='utf-8')
    return Settings(env_file=str(env_file))


@pytest.mark.unit
class TestUsSettingsDefaults:
    def test_all_defaults_present(self, tmp_path, monkeypatch):
        """9个US_*键全部有默认值：.env完全未配置时也不报错"""
        s = make_settings(tmp_path, monkeypatch, remove=[k for k in BASE_ENV if k.startswith('US_')])
        assert s.us_dividend_share_link == 'https://pan.baidu.com/s/1xmQKoCAye2OAl5vbC0aTWw'
        assert s.us_dividend_share_code == 'ku6b'
        assert s.us_split_share_link == 'https://pan.baidu.com/s/1ZDMEE4gwP6-Rdt7lxv819Q'
        assert s.us_split_share_code == 'qcc7'
        assert s.us_dividend_temp_dir == '/temp_us_dividend'
        assert s.us_split_temp_dir == '/temp_us_split'
        assert s.us_sftp_remote_path == '/us_equity'
        assert s.us_window_past_months == 2
        assert s.us_window_future_months == 2

    def test_env_overrides(self, tmp_path, monkeypatch):
        s = make_settings(tmp_path, monkeypatch, extra={'US_SFTP_REMOTE_PATH': '/other'})
        assert s.us_sftp_remote_path == '/other'

    def test_invalid_window_months_rejected(self, tmp_path, monkeypatch):
        with pytest.raises(ConfigError):
            make_settings(tmp_path, monkeypatch, extra={'US_WINDOW_PAST_MONTHS': '13'})
```

- [ ] **Step 2: 跑测试确认失败**

Run: `./venv/Scripts/python.exe -m pytest tests/test_us_settings.py -v`
Expected: FAIL — `AttributeError: ... no attribute 'us_dividend_share_link'`

- [ ] **Step 3: 实现 settings.py**

在 `settings.py` 的 `_load_config` 中「外部SFTP配置」块之后插入：

```python
        # 美股数据pipeline配置 (us_dividend / us_split)
        self.us_dividend_share_link = os.getenv('US_DIVIDEND_SHARE_LINK', 'https://pan.baidu.com/s/1xmQKoCAye2OAl5vbC0aTWw')
        self.us_dividend_share_code = os.getenv('US_DIVIDEND_SHARE_CODE', 'ku6b')
        self.us_split_share_link = os.getenv('US_SPLIT_SHARE_LINK', 'https://pan.baidu.com/s/1ZDMEE4gwP6-Rdt7lxv819Q')
        self.us_split_share_code = os.getenv('US_SPLIT_SHARE_CODE', 'qcc7')
        self.us_dividend_temp_dir = os.getenv('US_DIVIDEND_TEMP_DIR', '/temp_us_dividend')
        self.us_split_temp_dir = os.getenv('US_SPLIT_TEMP_DIR', '/temp_us_split')
        self.us_sftp_remote_path = os.getenv('US_SFTP_REMOTE_PATH', '/us_equity')
        self.us_window_past_months = self._get_int_env('US_WINDOW_PAST_MONTHS', default=2)
        self.us_window_future_months = self._get_int_env('US_WINDOW_FUTURE_MONTHS', default=2)
```

在 `_validate_config` 末尾（`# 验证微信文章上传目标` 块之后）插入：

```python
        # 验证美股数据窗口月数
        if not (0 <= self.us_window_past_months <= 12) or not (0 <= self.us_window_future_months <= 12):
            raise ConfigError('US_WINDOW_PAST_MONTHS / US_WINDOW_FUTURE_MONTHS must be in [0, 12]')
```

- [ ] **Step 4: 跑测试确认通过**

Run: `./venv/Scripts/python.exe -m pytest tests/test_us_settings.py -v`
Expected: 3 passed

- [ ] **Step 5: .env.example 末尾追加**

```bash
cat >> .env.example << 'EOF'

# ===== 美股数据pipeline配置 (us_dividend / us_split) =====
# SFTP凭据复用上方 SFTP_HOST/SFTP_PORT/SFTP_USERNAME/SFTP_PASSWORD，无需重复配置
# 所有键均有默认值，缺省不报错；配置后覆盖默认值
US_DIVIDEND_SHARE_LINK=https://pan.baidu.com/s/1xmQKoCAye2OAl5vbC0aTWw
US_DIVIDEND_SHARE_CODE=ku6b
US_SPLIT_SHARE_LINK=https://pan.baidu.com/s/1ZDMEE4gwP6-Rdt7lxv819Q
US_SPLIT_SHARE_CODE=qcc7
US_DIVIDEND_TEMP_DIR=/temp_us_dividend
US_SPLIT_TEMP_DIR=/temp_us_split
US_SFTP_REMOTE_PATH=/us_equity
US_WINDOW_PAST_MONTHS=2               # 默认: 2, [范围: 0-12]
US_WINDOW_FUTURE_MONTHS=2             # 默认: 2, [范围: 0-12]
EOF
```

- [ ] **Step 6: 提交**

```bash
git add src/config/settings.py .env.example tests/test_us_settings.py
git commit -m "feat: 美股数据pipeline US_*配置键（默认值含分享链接与提取码）"
```

---

### Task 2: ls 输出解析器（纯函数）

**Files:**
- Create: `src/processor/us_data_processor.py`
- Test: `tests/test_us_data_processor.py`

- [ ] **Step 1: 写失败测试**

```python
"""美股数据pipeline单元测试（纯函数层，不碰网络）"""
import os
from datetime import datetime
import pytest

from src.processor.us_data_processor import (
    parse_ls_entries, _parse_size, month_in_window, window_months,
    map_sftp_path, build_transfer_chain, pair_files, locate_downloaded_dir,
)


@pytest.mark.unit
class TestParseLsEntries:
    def test_mixed_entries(self):
        """真实ls输出格式（2026-12-30实测）：目录行大小列为-且名字带/，文件行带大小"""
        output = """当前目录: /us_split/year=2026/month=12
----
  #    文件大小         修改日期               文件(目录)
----
  0             -  2026-12-30 09:39:25  day=30/
  0             -  2026-12-30 09:39:25  day=31/
  0      2.08KB  2026-12-30 09:39:26  20261230.parquet
  0      1.20MB  2026-12-30 09:39:26  big_file.parquet"""
        entries = parse_ls_entries(output)
        dirs = [e for e in entries if e['isdir']]
        files = [e for e in entries if not e['isdir']]
        assert [d['name'] for d in dirs] == ['day=30', 'day=31']
        assert dirs[0]['size'] == 0
        assert files == [
            {'name': '20261230.parquet', 'isdir': False, 'size': 2 * 1024 + 81},
            {'name': 'big_file.parquet', 'isdir': False, 'size': int(1.20 * 1024 * 1024)},
        ]

    def test_empty_and_garbage_lines(self):
        assert parse_ls_entries('') == []
        assert parse_ls_entries('获取目录下的文件列表: 遇到错误') == []
        assert parse_ls_entries(None) == []

    def test_header_only(self):
        output = "----\n  #    文件大小  修改日期  文件(目录)\n----\n"
        assert parse_ls_entries(output) == []
```

（文件大小 2.08KB=2129 字节：浮点换算 `int(2.08*1024)`=2129；断言用 `int(2.08*1024)` 写法与实现一致，避免手算错误）

修正后文件行断言写法：

```python
        assert files[0] == {'name': '20261230.parquet', 'isdir': False, 'size': int(2.08 * 1024)}
        assert files[1] == {'name': 'big_file.parquet', 'isdir': False, 'size': int(1.20 * 1024 * 1024)}
```

- [ ] **Step 2: 跑测试确认失败**

Run: `./venv/Scripts/python.exe -m pytest tests/test_us_data_processor.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'src.processor.us_data_processor'`

- [ ] **Step 3: 实现（模块骨架 + 解析器）**

创建 `src/processor/us_data_processor.py`：

```python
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
```

- [ ] **Step 4: 跑测试确认通过**

Run: `./venv/Scripts/python.exe -m pytest tests/test_us_data_processor.py -v`
Expected: 3 passed

- [ ] **Step 5: 提交**

```bash
git add src/processor/us_data_processor.py tests/test_us_data_processor.py
git commit -m "feat: ls输出解析器（parse_ls_entries，目录/文件/大小解析）"
```

---

### Task 3: 窗口筛选（纯函数，含跨年边界）

**Files:**
- Modify: `src/processor/us_data_processor.py`
- Test: `tests/test_us_data_processor.py`

- [ ] **Step 1: 追加失败测试**

```python
@pytest.mark.unit
class TestWindowMonths:
    def test_dec2026_window(self):
        """2026-12-30, ±2月 → 2026-10 ~ 2027-02"""
        today = datetime(2026, 12, 30)
        assert window_months(today, 2, 2) == [
            (2026, 10), (2026, 11), (2026, 12), (2027, 1), (2027, 2)]

    def test_nov2026_cross_year(self):
        """2026-11-15, ±2月 → 2026-09 ~ 2027-01（跨年）"""
        today = datetime(2026, 11, 15)
        assert window_months(today, 2, 2) == [
            (2026, 9), (2026, 10), (2026, 11), (2026, 12), (2027, 1)]

    def test_zero_window(self):
        today = datetime(2026, 12, 30)
        assert window_months(today, 0, 0) == [(2026, 12)]

    def test_month_in_window_boundaries(self):
        today = datetime(2026, 12, 30)
        assert month_in_window(2026, 10, today, 2, 2) is True   # 窗口起点
        assert month_in_window(2027, 2, today, 2, 2) is True    # 窗口终点
        assert month_in_window(2026, 9, today, 2, 2) is False   # 窗口外
        assert month_in_window(2027, 3, today, 2, 2) is False
```

- [ ] **Step 2: 跑测试确认失败**

Run: `./venv/Scripts/python.exe -m pytest tests/test_us_data_processor.py -v -k TestWindowMonths`
Expected: FAIL — `ImportError: cannot import name 'month_in_window'`

- [ ] **Step 3: 实现**

```python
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
```

- [ ] **Step 4: 跑测试确认通过**

Run: `./venv/Scripts/python.exe -m pytest tests/test_us_data_processor.py -v`
Expected: 7 passed

- [ ] **Step 5: 提交**

```bash
git add src/processor/us_data_processor.py tests/test_us_data_processor.py
git commit -m "feat: ±N月窗口筛选（含跨年边界）"
```

---

### Task 4: SFTP 路径映射（纯函数）

**Files:**
- Modify: `src/processor/us_data_processor.py`
- Test: `tests/test_us_data_processor.py`

- [ ] **Step 1: 追加失败测试**

```python
@pytest.mark.unit
class TestMapSftpPath:
    def test_month_day_file(self):
        path = '/temp_us_dividend/us_dividend/year=2026/month=12/day=30/20261230.parquet'
        assert map_sftp_path(path, '/us_equity', 'us_dividend') == \
            '/us_equity/us_dividend/year=2026/month=12/day=30/20261230.parquet'

    def test_split_source(self):
        path = '/temp_us_split/us_split/year=2027/month=02/day=08/20270208.parquet'
        assert map_sftp_path(path, '/us_equity', 'us_split') == \
            '/us_equity/us_split/year=2027/month=02/day=08/20270208.parquet'

    def test_base_trailing_slash(self):
        path = '/temp_us_split/us_split/year=2027/month=02/day=08/f.parquet'
        assert map_sftp_path(path, '/us_equity/', 'us_split').startswith('/us_equity/us_split/')

    def test_missing_top_name_raises(self):
        with pytest.raises(ValueError):
            map_sftp_path('/unrelated/path/f.parquet', '/us_equity', 'us_dividend')
```

- [ ] **Step 2: 跑测试确认失败**

Run: `./venv/Scripts/python.exe -m pytest tests/test_us_data_processor.py -v -k TestMapSftpPath`
Expected: FAIL — `ImportError: cannot import name 'map_sftp_path'`

- [ ] **Step 3: 实现**

```python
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
```

- [ ] **Step 4: 跑测试确认通过**

Run: `./venv/Scripts/python.exe -m pytest tests/test_us_data_processor.py -v`
Expected: 11 passed

- [ ] **Step 5: 提交**

```bash
git add src/processor/us_data_processor.py tests/test_us_data_processor.py
git commit -m "feat: 网盘→SFTP路径映射（结构镜像，/us_equity顶层）"
```

---

### Task 5: 转存命令链（纯函数）

**Files:**
- Modify: `src/processor/us_data_processor.py`
- Test: `tests/test_us_data_processor.py`

- [ ] **Step 1: 追加失败测试**

```python
@pytest.mark.unit
class TestBuildTransferChain:
    def test_chain_with_code(self):
        chain = build_transfer_chain('/temp_us_dividend', 'https://pan.baidu.com/s/1xmQ', 'ku6b')
        assert chain == [
            ['cd', '/'],
            ['rm', '/temp_us_dividend'],
            ['mkdir', 'temp_us_dividend'],
            ['cd', '/temp_us_dividend'],
            ['transfer', 'https://pan.baidu.com/s/1xmQ', 'ku6b'],
        ]

    def test_chain_without_code(self):
        chain = build_transfer_chain('/temp_us_split', 'https://pan.baidu.com/s/1ZDM', '')
        assert chain[-1] == ['transfer', 'https://pan.baidu.com/s/1ZDM']

    def test_link_pwd_stripped(self):
        """带?pwd=的链接在链构建前必须被清洗（在processor中做）——此处验证链本身原样使用入参"""
        chain = build_transfer_chain('/t', 'https://pan.baidu.com/s/1AbC', 'abcd')
        assert chain[-1] == ['transfer', 'https://pan.baidu.com/s/1AbC', 'abcd']
```

- [ ] **Step 2: 跑测试确认失败**

Run: `./venv/Scripts/python.exe -m pytest tests/test_us_data_processor.py -v -k TestBuildTransferChain`
Expected: FAIL — `ImportError: cannot import name 'build_transfer_chain'`

- [ ] **Step 3: 实现**

```python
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
```

- [ ] **Step 4: 跑测试确认通过**

Run: `./venv/Scripts/python.exe -m pytest tests/test_us_data_processor.py -v`
Expected: 14 passed

- [ ] **Step 5: 提交**

```bash
git add src/processor/us_data_processor.py tests/test_us_data_processor.py
git commit -m "feat: 转存命令链构建（无条件rm前置，重跑安全）"
```

---

### Task 6: BaiduClient.list_directory 方法

**Files:**
- Modify: `src/downloader/baidu_client.py`（`list_pdf_files` 方法之前插入）
- Test: `tests/test_us_data_processor.py`

- [ ] **Step 1: 追加失败测试**（monkeypatch `_run_command`，不碰网络；构造真实 BaiduClient 需要 env，用 Task 1 的 make_settings）

```python
@pytest.mark.unit
class TestBaiduClientListDirectory:
    def test_list_directory_parses_entries(self, tmp_path, monkeypatch):
        from src.downloader.baidu_client import BaiduClient
        s = make_settings(tmp_path, monkeypatch)
        client = BaiduClient.__new__(BaiduClient)  # 跳过__init__避免依赖真实Settings
        canned = {'stdout': """当前目录: /us_split
----
  #    文件大小         修改日期               文件(目录)
----
  0             -  2026-12-30 09:39:25  year=2026/
  0             -  2026-12-30 09:39:25  year=2027/
  0      2.08KB  2026-12-30 09:39:26  九章量化官方渠道公告.docx
""", 'stderr': '', 'returncode': 0}
        calls = []

        def fake_run(args):
            calls.append(args)
            return canned

        monkeypatch.setattr(client, '_run_command', fake_run)
        entries = client.list_directory('/us_split')
        assert len(calls) == 1 and calls[0] == ['ls', '/us_split']
        dirs = [e['name'] for e in entries if e['isdir']]
        assert dirs == ['year=2026', 'year=2027']
        files = [e['name'] for e in entries if not e['isdir']]
        assert files == ['九章量化官方渠道公告.docx']

    def test_list_directory_error_returns_empty(self, tmp_path, monkeypatch):
        from src.downloader.baidu_client import BaiduClient
        s = make_settings(tmp_path, monkeypatch)
        client = BaiduClient.__new__(BaiduClient)
        canned = {'stdout': '获取目录下的文件列表: 遇到错误, 代码: -7', 'stderr': '', 'returncode': 1}
        monkeypatch.setattr(client, '_run_command', lambda args: canned)
        assert client.list_directory('/nope') == []
```

- [ ] **Step 2: 跑测试确认失败**

Run: `./venv/Scripts/python.exe -m pytest tests/test_us_data_processor.py -v -k TestBaiduClientListDirectory`
Expected: FAIL — `AttributeError: 'BaiduClient' object has no attribute 'list_directory'`

- [ ] **Step 3: 实现**（`baidu_client.py` 中 `list_pdf_files` 之前）

```python
    def list_directory(self, path: str) -> List[Dict[str, any]]:
        """
        列出目录内容（目录+文件），返回 [{name, isdir, size}] 条目

        Args:
            path: 网盘目录路径（如 /us_split/year=2026）

        Returns:
            条目列表；失败（目录不存在/风控等）返回空列表
        """
        try:
            result = self._run_command(['ls', path])
            if result['returncode'] != 0:
                logger.error(f"List directory failed: {path} -> {result.get('stderr', '')[:200]}")
                return []
            from src.processor.us_data_processor import parse_ls_entries
            entries = parse_ls_entries(result['stdout'])
            logger.debug(f"list_directory({path}): {len(entries)} entries")
            return entries
        except Exception as e:
            logger.error(f"List directory exception: {path}, {e}")
            return []
```

- [ ] **Step 4: 跑测试确认通过**

Run: `./venv/Scripts/python.exe -m pytest tests/test_us_data_processor.py -v`
Expected: 16 passed

- [ ] **Step 5: 提交**

```bash
git add src/downloader/baidu_client.py tests/test_us_data_processor.py
git commit -m "feat: BaiduClient.list_directory（ls+结构化解析）"
```

---

### Task 7: 下载定位与文件配对（纯函数，本地文件系统）

**Files:**
- Modify: `src/processor/us_data_processor.py`
- Test: `tests/test_us_data_processor.py`

- [ ] **Step 1: 追加失败测试**

```python
@pytest.mark.unit
class TestDownloadPairing:
    def test_locate_downloaded_dir(self, tmp_path):
        """复刻BaiduPCS-Go落盘结构: <savedir>/<uid_用户名>/<目录basename>/..."""
        month_root = tmp_path / '901741041_Bobo_Huang123' / 'month=12' / 'day=30'
        month_root.mkdir(parents=True)
        (month_root / '20261230.parquet').write_bytes(b'x')
        found = locate_downloaded_dir(str(tmp_path), 'month=12')
        assert found is not None
        assert os.path.basename(found) == 'month=12'

    def test_locate_missing_returns_none(self, tmp_path):
        assert locate_downloaded_dir(str(tmp_path), 'month=99') is None

    def test_pair_files(self, tmp_path):
        month_root = tmp_path / 'month=02' / 'day=08'
        month_root.mkdir(parents=True)
        (month_root / '20270208.parquet').write_bytes(b'x')
        (tmp_path / 'month=02' / 'day=09').mkdir()
        (tmp_path / 'month=02' / 'day=09' / '20270209.parquet').write_bytes(b'y')
        pairs = pair_files(str(tmp_path / 'month=02'), '/temp_us_split/us_split/year=2027/month=02')
        normalized = sorted((local, netdisk) for local, netdisk in pairs)
        assert normalized == [
            (os.path.join(str(tmp_path), 'month=02', 'day=08', '20270208.parquet'),
             '/temp_us_split/us_split/year=2027/month=02/day=08/20270208.parquet'),
            (os.path.join(str(tmp_path), 'month=02', 'day=09', '20270209.parquet'),
             '/temp_us_split/us_split/year=2027/month=02/day=09/20270209.parquet'),
        ]
```

- [ ] **Step 2: 跑测试确认失败**

Run: `./venv/Scripts/python.exe -m pytest tests/test_us_data_processor.py -v -k TestDownloadPairing`
Expected: FAIL — `ImportError: cannot import name 'locate_downloaded_dir'`

- [ ] **Step 3: 实现**

```python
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
```

- [ ] **Step 4: 跑测试确认通过**

Run: `./venv/Scripts/python.exe -m pytest tests/test_us_data_processor.py -v`
Expected: 19 passed

- [ ] **Step 5: 提交**

```bash
git add src/processor/us_data_processor.py tests/test_us_data_processor.py
git commit -m "feat: 下载目录定位与本地/网盘文件配对"
```

---

### Task 8: UsDataProcessor 编排（转存→列窗口→下载→上传→报告）

**Files:**
- Modify: `src/processor/us_data_processor.py`（追加 dataclass 与类）
- Test: `tests/test_us_data_processor.py`

- [ ] **Step 1: 追加失败测试**（全 fake，不碰网络）

```python
class FakeBaiduClient:
    """接口面: _run_command(args) / _run_command_chain(commands) / _classify_transfer_output(output)"""

    def __init__(self, ls_map=None, chain_result=None, download_ok=True):
        self.ls_map = ls_map or {}
        self.chain_result = chain_result or {'stdout': '分享链接转存到网盘成功, 保存了us_dividend到当前目录',
                                            'stderr': '', 'returncode': 0}
        self.download_ok = download_ok
        self.commands = []

    def _run_command(self, args):
        self.commands.append(args)
        if args[0] == 'ls':
            return {'stdout': self.ls_map.get(args[1], ''), 'stderr': '', 'returncode': 0}
        if args[0] == 'download':
            if not self.download_ok:
                return {'stdout': '下载失败', 'stderr': 'err', 'returncode': 1}
            return {'stdout': '[1] 下载完成\n下载结束', 'stderr': '', 'returncode': 0}
        if args[0] == 'config':
            return {'stdout': '', 'stderr': '', 'returncode': 0}
        return {'stdout': '', 'stderr': '', 'returncode': 0}

    def _run_command_chain(self, commands):
        self.commands.append(['CHAIN'] + [c[0] for c in commands])
        return self.chain_result

    def _classify_transfer_output(self, output):
        from src.downloader.baidu_client import BaiduClient
        return BaiduClient._classify_transfer_output(FakeBaiduClient, output)


class FakeSFTP:
    def __init__(self):
        self.uploads = []
        self.dirs = []
        self.connected = False

    def connect(self):
        self.connected = True
        return True

    def disconnect(self):
        self.connected = False

    def create_directory(self, path):
        self.dirs.append(path)
        return True

    def upload_file(self, local, remote):
        self.uploads.append((local, remote))
        return True


class FakeNotifier:
    def __init__(self):
        self.sent = []

    def send_notification(self, title, content):
        self.sent.append((title, content))
        return True


def make_processor(tmp_path, monkeypatch, source='dividend', client=None, sftp=None,
                   notifier=None, download_tree=None):
    """组装 UsDataProcessor：fake client/sftp/notifier；download_tree 描述下载后本地树"""
    s = make_settings(tmp_path, monkeypatch)
    client = client or FakeBaiduClient(ls_map={
        '/temp_us_dividend/us_dividend': '  0             -  2026-12-30 09:39:25  year=2026/\n  0             -  2026-12-30 09:39:25  year=2027/\n',
        '/temp_us_dividend/us_dividend/year=2026': '  0             -  2026-12-30 09:39:25  month=10/\n  0             -  2026-12-30 09:39:25  month=11/\n  0             -  2026-12-30 09:39:25  month=12/\n',
        '/temp_us_dividend/us_dividend/year=2027': '  0             -  2026-12-30 09:39:25  month=01/\n  0             -  2026-12-30 09:39:25  month=02/\n',
    })
    if download_tree:
        # monkeypatch locate/pair：下载命令后按 download_tree 生成真实本地文件
        orig_locate = us_data_processor_module.locate_downloaded_dir

        def fake_download(args):
            if args[0] == 'download':
                month_base = args[1].rsplit('/', 1)[-1]
                for rel in download_tree:
                    p = tmp_path / 'dl' / month_base / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(b'x')
                client._created_root = str(tmp_path / 'dl')
            return {'stdout': '[1] 下载完成', 'stderr': '', 'returncode': 0}

        orig_run = client._run_command

        def run_with_dl(args):
            if args[0] == 'download' and download_tree:
                return fake_download(args)
            return orig_run(args)

        client._run_command = run_with_dl
        monkeypatch.setattr(us_data_processor_module, 'locate_downloaded_dir',
                            lambda root, base: str(tmp_path / 'dl' / base))
    proc = UsDataProcessor(s, source=source, client=client,
                           sftp_factory=(lambda: sftp) if sftp else None,
                           notifier=notifier or FakeNotifier())
    return proc, client, sftp
```

核心编排断言：

```python
@pytest.mark.unit
class TestUsDataProcessorOrchestration:
    def test_happy_path(self, tmp_path, monkeypatch):
        """转存→窗口5个月(2026-10~2027-02)→下载→上传→报告"""
        proc, client, sftp = make_processor(
            tmp_path, monkeypatch, source='dividend',
            sftp=FakeSFTP(), notifier=FakeNotifier(),
            download_tree={'day=30/20261230.parquet': 1}.keys())
        result = proc.process()
        assert result.transferred is True
        assert result.month_count == 5
        assert result.window_desc == '2026-10 ~ 2027-02'
        assert result.success_files == 5
        assert result.failed_files == 0
        # SFTP路径结构镜像
        remotes = [r for _l, r in sftp.uploads]
        assert all(r.startswith('/us_equity/us_dividend/year=') for r in remotes)
        assert any('/year=2027/month=01/' in r for r in remotes)
        # 本地临时下载目录已清理
        leftovers = [d for d in os.listdir(str(tmp_path / 'temp')) if d.startswith('us_dl_')]
        assert leftovers == []

    def test_transfer_failed_fast(self, tmp_path, monkeypatch):
        bad = FakeBaiduClient(chain_result={'stdout': '分享链接转存到网盘失败: 分享链接已失效',
                                           'stderr': '', 'returncode': 0})
        proc, _c, _s = make_processor(tmp_path, monkeypatch, source='split', client=bad)
        result = proc.process()
        assert result.transferred is False
        assert result.failed_files == 0
        assert any('转存失败' in e for e in result.errors)

    def test_no_window_months_errors(self, tmp_path, monkeypatch):
        empty = FakeBaiduClient(ls_map={'/temp_us_dividend/us_dividend': ''})
        proc, _c, _s = make_processor(tmp_path, monkeypatch, source='dividend', client=empty)
        result = proc.process()
        assert result.transferred is True
        assert result.total_files == 0
        assert any('月分区' in e for e in result.errors)

    def test_invalid_source_rejected(self, tmp_path, monkeypatch):
        s = make_settings(tmp_path, monkeypatch)
        with pytest.raises(ValueError):
            UsDataProcessor(s, source='bogus')
```

（注：`test_happy_path` 中 download_tree 让 5 个月目录各落 1 个文件 → success=5；`make_processor` 里 `download_tree` 传 dict_keys 或 list of 相对路径字符串均可）

- [ ] **Step 2: 跑测试确认失败**

Run: `./venv/Scripts/python.exe -m pytest tests/test_us_data_processor.py -v -k TestUsDataProcessor`
Expected: FAIL — `ImportError: cannot import name 'UsDataProcessor'`

- [ ] **Step 3: 实现**（追加到 us_data_processor.py；真实联调所需导入也在本步完成）

```python
@dataclass
class UsPipelineResult:
    source: str
    transferred: bool
    window_desc: str
    month_count: int
    total_files: int
    success_files: int
    failed_files: int
    errors: List[str] = field(default_factory=list)
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None


SOURCES = {
    'dividend': {'top_name': 'us_dividend'},
    'split': {'top_name': 'us_split'},
}

YEAR_DIR_RE = re.compile(r'^year=(\d{4})$')
MONTH_DIR_RE = re.compile(r'^month=(\d{2})$')


class UsDataProcessor:
    """美股数据 pipeline：转存→窗口筛选→按月下载→SFTP上传→钉钉报告"""

    def __init__(self, settings: Settings, source: str, client=None,
                 sftp_factory=None, notifier=None):
        if source not in SOURCES:
            raise ValueError(f"未知数据源: {source}（可选: dividend / split）")
        self.settings = settings
        self.source = source
        self.top_name = SOURCES[source]['top_name']
        self.share_link = getattr(settings, f'us_{source}_share_link')
        self.share_code = getattr(settings, f'us_{source}_share_code')
        self.temp_dir_name = getattr(settings, f'us_{source}_temp_dir').strip().lstrip('/')
        self.client = client if client is not None else BaiduClient()
        self._sftp_factory = sftp_factory
        self._notifier = notifier
        self._dl_roots: List[str] = []
        logger.info(f"UsDataProcessor[{self.source}] 初始化: temp=/{self.temp_dir_name}, "
                    f"link={self.share_link[:60]}...")

    # ---- 依赖构造（可注入，便于测试）----
    def _make_sftp(self):
        if self._sftp_factory:
            return self._sftp_factory()
        from src.uploader.sftp_client import SFTPClient
        return SFTPClient(custom_config={
            'host': self.settings.sftp_host,
            'port': self.settings.sftp_port,
            'username': self.settings.sftp_username,
            'password': self.settings.sftp_password,
            'remote_path': self.settings.us_sftp_remote_path,
        })

    def _get_notifier(self):
        if self._notifier is not None:
            return self._notifier
        from src.notification.dingtalk_notifier import DingtalkNotifier
        return DingtalkNotifier(self.settings)

    # ---- 主流程 ----
    def process(self) -> UsPipelineResult:
        result = UsPipelineResult(source=self.source, transferred=False, window_desc='',
                                  month_count=0, total_files=0, success_files=0, failed_files=0,
                                  start_time=datetime.now())
        try:
            # 1. 转存
            result.transferred = self._transfer_share()
            if not result.transferred:
                result.errors.append('转存失败（详见日志）')
                return result

            # 2. 列窗口月分区
            month_dirs = self._list_window_month_dirs()
            result.month_count = len(month_dirs)
            today = datetime.now()
            wm = window_months(today, self.settings.us_window_past_months,
                               self.settings.us_window_future_months)
            result.window_desc = f"{wm[0][0]}-{wm[0][1]:02d} ~ {wm[-1][0]}-{wm[-1][1]:02d}"
            if not month_dirs:
                result.errors.append(
                    f'窗口 {result.window_desc} 内未发现任何月分区目录（数据源结构变化?）')
                return result
            logger.info(f"[{self.source}] 窗口 {result.window_desc}: {result.month_count} 个月分区")

            # 3. 按月整目录下载
            pairs: List[Tuple[str, str]] = []
            for month_dir in month_dirs:
                got = self._download_month_dir(month_dir)
                if not got:
                    result.errors.append(f'月目录下载为空: {month_dir}')
                pairs.extend(got)
            result.total_files = len(pairs)
            if not pairs:
                return result

            # 4. SFTP 上传
            result.success_files, result.failed_files, upload_errors = self._upload_pairs(pairs)
            result.errors.extend(upload_errors)
            return result
        except Exception as e:
            logger.error(f"[{self.source}] pipeline异常: {e}", exc_info=True)
            result.errors.append(str(e))
            return result
        finally:
            self._cleanup_dl_roots()
            result.end_time = datetime.now()
            self._notify(result)

    # ---- 转存 ----
    def _transfer_share(self) -> bool:
        clean_link = (self.share_link or '').split('?pwd=')[0]
        chain = build_transfer_chain(self.temp_dir_name, clean_link, self.share_code)
        attempts = max(1, int(self.settings.max_retries or 1))
        for attempt in range(1, attempts + 1):
            logger.info(f"🔄 [{self.source}] 转存尝试 {attempt}/{attempts}")
            try:
                res = self.client._run_command_chain(chain)
            except Exception as e:
                logger.error(f"[{self.source}] 转存命令链异常: {e}")
                res = {'stdout': '', 'stderr': str(e), 'returncode': 1}
            output = (res.get('stdout') or '') + '\n' + (res.get('stderr') or '')
            ok, err, retryable = self.client._classify_transfer_output(output)
            if ok and self._verify_transferred():
                logger.info(f"✅ [{self.source}] 转存成功")
                return True
            logger.error(f"❌ [{self.source}] 转存失败(尝试{attempt}/{attempts}): {err} (retryable={retryable})")
            if not retryable or attempt == attempts:
                break
            delay = min(10 * attempt, 60)
            logger.info(f"⏳ [{self.source}] {delay}s 后重试...")
            time.sleep(delay)
        return False

    def _verify_transferred(self) -> bool:
        """转存后确认 <temp>/<top_name> 目录存在"""
        time.sleep(3)
        base = f'/{self.temp_dir_name}/{self.top_name}'
        entries = self.client.list_directory(base)
        if entries:
            return True
        # 顶层再确认一次（目录刚建可能未就绪）
        entries = self.client.list_directory(f'/{self.temp_dir_name}')
        return any(e['isdir'] and e['name'] == self.top_name for e in entries)

    # ---- 列窗口 ----
    def _list_window_month_dirs(self) -> List[str]:
        today = datetime.now()
        past = self.settings.us_window_past_months
        future = self.settings.us_window_future_months
        years_needed = {y for y, _m in window_months(today, past, future)}
        base = f'/{self.temp_dir_name}/{self.top_name}'
        out = []
        for e in self.client.list_directory(base):
            if not e['isdir']:
                continue
            ym = YEAR_DIR_RE.match(e['name'])
            if not ym or int(ym.group(1)) not in years_needed:
                continue
            year_dir = f'{base}/{e["name"]}'
            for me in self.client.list_directory(year_dir):
                mm = MONTH_DIR_RE.match(me['name'])
                if me['isdir'] and mm and month_in_window(
                        int(ym.group(1)), int(mm.group(1)), today, past, future):
                    out.append(f'{year_dir}/{me["name"]}')
        return sorted(out)

    # ---- 按月下载 ----
    def _download_month_dir(self, netdisk_month_dir: str) -> List[Tuple[str, str]]:
        basename = netdisk_month_dir.rsplit('/', 1)[-1]  # 如 month=12
        dl_root = os.path.join(self.settings.temp_dir, f'us_dl_{self.source}_{uuid.uuid4().hex[:8]}')
        os.makedirs(dl_root, exist_ok=True)
        self._dl_roots.append(dl_root)
        cfg = self.client._run_command(['config', 'set', '-savedir', dl_root])
        if cfg.get('returncode') != 0:
            logger.error(f"[{self.source}] 设置savedir失败: {cfg.get('stderr', '')[:200]}")
            return []
        res = self.client._run_command(['download', netdisk_month_dir])
        if res.get('returncode') != 0:
            logger.error(f"[{self.source}] 下载失败 {netdisk_month_dir}: "
                         f"{(res.get('stderr') or '')[:200]}")
            return []
        local_root = locate_downloaded_dir(dl_root, basename)
        if not local_root:
            logger.error(f"[{self.source}] 下载后未找到本地目录 {basename}: {dl_root}")
            return []
        pairs = pair_files(local_root, netdisk_month_dir)
        logger.info(f"[{self.source}] {basename}: 下载 {len(pairs)} 个文件")
        return pairs

    # ---- 上传 ----
    def _upload_pairs(self, pairs: List[Tuple[str, str]]) -> Tuple[int, int, List[str]]:
        success = failed = 0
        errors: List[str] = []
        sftp = self._make_sftp()
        if not sftp.connect():
            return 0, len(pairs), ['SFTP连接失败']
        try:
            for local_path, netdisk_path in pairs:
                try:
                    remote_path = map_sftp_path(netdisk_path, self.settings.us_sftp_remote_path,
                                                self.top_name)
                    remote_dir = os.path.dirname(remote_path)
                    if not sftp.create_directory(remote_dir):
                        failed += 1
                        errors.append(f'建目录失败: {remote_dir}')
                        continue
                    if sftp.upload_file(local_path, remote_path):
                        success += 1
                        logger.debug(f"✅ 上传: {os.path.basename(local_path)} -> {remote_path}")
                    else:
                        failed += 1
                        errors.append(f'上传失败: {remote_path}')
                except Exception as e:
                    failed += 1
                    errors.append(f'上传异常 {netdisk_path}: {e}')
        finally:
            try:
                sftp.disconnect()
            except Exception:
                pass
        return success, failed, errors

    def _cleanup_dl_roots(self):
        for d in self._dl_roots:
            shutil.rmtree(d, ignore_errors=True)
        self._dl_roots = []

    # ---- 报告 ----
    def _notify(self, result: UsPipelineResult):
        try:
            lines = [
                f"## 📈 美股数据pipeline报告 - {self.source}",
                "",
                f"- **转存**: {'✅ 成功' if result.transferred else '❌ 失败'}",
                f"- **窗口**: {result.window_desc or 'N/A'}（{result.month_count} 个月分区）",
                f"- **文件总数**: {result.total_files}",
                f"- **✅ 上传成功**: {result.success_files}",
                f"- **❌ 上传失败**: {result.failed_files}",
            ]
            if result.start_time and result.end_time:
                dur = (result.end_time - result.start_time).total_seconds()
                lines.append(f"- **耗时**: {dur:.1f} 秒")
            if result.errors:
                lines.append("")
                lines.append(f"### ⚠️ 错误 ({len(result.errors)} 个)")
                for e in result.errors[:5]:
                    lines.append(f"- {e}")
                if len(result.errors) > 5:
                    lines.append(f"- ... 还有 {len(result.errors) - 5} 个")
            if result.failed_files == 0 and not result.errors:
                lines.append("")
                lines.append("### 🎉 全部成功")
            self._get_notifier().send_notification(
                f"美股数据pipeline - {self.source}", "\n".join(lines))
        except Exception as e:
            logger.warning(f"[{self.source}] 钉钉报告发送失败: {e}")
```

注意：实现文件顶部 import 需补 `from src.downloader.baidu_client import BaiduClient`（放在函数内引用亦可，避免测试环境强依赖——按上面代码，`BaiduClient()` 仅在 client 未注入时构造，但模块顶层 import 仍会执行 `from src.downloader.baidu_client import BaiduClient`；baidu_client 模块顶层只 import settings/logger，安全）。因此在顶部补：

```python
from src.downloader.baidu_client import BaiduClient
```

同时测试文件顶部 import 更新为：

```python
import src.processor.us_data_processor as us_data_processor_module
from src.processor.us_data_processor import (
    parse_ls_entries, month_in_window, window_months,
    map_sftp_path, build_transfer_chain, pair_files, locate_downloaded_dir,
    UsDataProcessor,
)
```

- [ ] **Step 4: 跑全部测试确认通过**

Run: `./venv/Scripts/python.exe -m pytest tests/test_us_data_processor.py tests/test_us_settings.py -v`
Expected: 全部 passed（约 24 个）

- [ ] **Step 5: 提交**

```bash
git add src/processor/us_data_processor.py tests/test_us_data_processor.py
git commit -m "feat: UsDataProcessor编排（转存→窗口→按月下载→SFTP上传→钉钉报告）"
```

---

### Task 9: main.py 入口参数

**Files:**
- Modify: `main.py`（参数区 `--crawler-wxchat-days` 之后 + 分支区爬虫块之后）

- [ ] **Step 1: argparse 追加（`parse_arguments` 内，`--crawler-wxchat-days` 参数之后）**

```python
    parser.add_argument(
        '--us-dividend',
        dest='us_dividend',
        action='store_true',
        help='美股数据-分红：转存us_dividend分享→窗口下载→上传SFTP /us_equity（独立pipeline）'
    )

    parser.add_argument(
        '--us-split',
        dest='us_split',
        action='store_true',
        help='美股数据-拆合股：转存us_split分享→窗口下载→上传SFTP /us_equity（独立pipeline）'
    )
```

- [ ] **Step 2: 分支处理（`main()` 内，`--crawler-wxchat` 块之后、`--receive-messages` 块之前插入）**

```python
        # 美股数据pipeline：us_dividend / us_split
        if args.us_dividend or args.us_split:
            source = 'dividend' if args.us_dividend else 'split'
            if args.us_dividend and args.us_split:
                logger.error("--us-dividend 与 --us-split 不能同时指定（两个独立pipeline，请分开运行）")
                return 1

            logger.info(f"美股数据pipeline[{source}] 启动...")
            try:
                from src.processor.us_data_processor import UsDataProcessor
                processor = UsDataProcessor(settings, source=source)
                result = processor.process()

                logger.info("=" * 60)
                logger.info(f"美股数据pipeline[{source}] 处理完成！")
                logger.info(f"转存: {'成功' if result.transferred else '失败'}")
                logger.info(f"窗口: {result.window_desc}（{result.month_count} 个月分区）")
                logger.info(f"文件: 总数 {result.total_files} / 成功 {result.success_files} / 失败 {result.failed_files}")
                if result.errors:
                    for e in result.errors[:5]:
                        logger.warning(f"  - {e}")
                if result.start_time and result.end_time:
                    logger.info(f"耗时: {(result.end_time - result.start_time).total_seconds():.1f} 秒")
                logger.info("=" * 60)
                return 0 if (result.transferred and result.failed_files == 0
                             and result.success_files == result.total_files
                             and not result.errors) else 1
            except Exception as e:
                logger.error(f"美股数据pipeline[{source}] 失败: {e}", exc_info=True)
                return 1
```

- [ ] **Step 3: 验证 help 输出与参数解析**

Run: `./venv/Scripts/python.exe main.py --help | grep -A1 "us-dividend\|us-split"`
Expected: 显示两个参数的 help 文本

Run: `./venv/Scripts/python.exe -c "import main; a = main.parse_arguments.__globals__['argparse']; import sys; sys.argv=['main.py','--us-dividend']; ns=main.parse_arguments(); print(ns.us_dividend, ns.us_split)"`
Expected: `True False`

- [ ] **Step 4: 全量回归**

Run: `./venv/Scripts/python.exe -m pytest tests/ -v --co -q | tail -3`
（只收集不执行，确认 import 无破坏）；再跑 `./venv/Scripts/python.exe -m pytest tests/test_us_data_processor.py tests/test_us_settings.py -v` 全绿

- [ ] **Step 5: 提交**

```bash
git add main.py
git commit -m "feat: main.py新增--us-dividend/--us-split入口"
```

---

### Task 10: 真实联调（两 pipeline 全流程）

**Files:** 无新文件（验证 + 修复）

- [ ] **Step 1: 真实跑 us_dividend**

Run: `./venv/Scripts/python.exe main.py --us-dividend`
Expected: 退出码 0；日志显示转存成功、窗口 2026-10 ~ 2027-02、5 个月分区、文件上传成功

- [ ] **Step 2: 核对 SFTP 结构**

Run: `./venv/Scripts/python.exe scripts/test_sftp_connection.py`（或用 paramiko 列 `/us_equity` 下的目录树）
Expected: `/us_equity/us_dividend/year=2026/month=12/day=XX/*.parquet` 等结构存在，与网盘一致

- [ ] **Step 3: 真实跑 us_split**

Run: `./venv/Scripts/python.exe main.py --us-split`
Expected: 退出码 0；`/us_equity/us_split/...` 结构正确

- [ ] **Step 4: 重跑幂等验证**

再跑一次 `--us-dividend`：Expected: 仍成功（rm 前置保证转存可重复；SFTP 同名覆盖）

- [ ] **Step 5: 修复发现的问题并提交**

```bash
git add -A
git commit -m "fix: 美股数据pipeline联调修复（如有）"
```

---

## Self-Review 记录

- Spec 覆盖：配置键(Task1)、ls解析(Task2/6)、窗口(Task3)、路径映射(Task4)、转存链(Task5)、编排(Task8)、入口(Task9)、通知(Task8)、联调(Task10)、单测不碰网络（全 fake）✓
- 类型一致性：`UsPipelineResult` 字段在 Task8 测试与实现一致；`make_settings` 签名与 Task1 定义一致；fake client 暴露 `_run_command/_run_command_chain/_classify_transfer_output/list_directory`（list_directory 在 Task6 已是 BaiduClient 方法，fake 不需要——processor 直接调 client.list_directory ✓）
- 已知取舍：Task8 测试通过 monkeypatch `locate_downloaded_dir` 绕过真实落盘定位（真实行为在 Task10 联调覆盖）
