"""美股数据pipeline单元测试（纯函数层，不碰网络）"""
import os
from datetime import datetime
import pytest

from src.processor.us_data_processor import parse_ls_entries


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
        assert files[0] == {'name': '20261230.parquet', 'isdir': False, 'size': int(2.08 * 1024)}
        assert files[1] == {'name': 'big_file.parquet', 'isdir': False, 'size': int(1.20 * 1024 * 1024)}

    def test_empty_and_garbage_lines(self):
        assert parse_ls_entries('') == []
        assert parse_ls_entries('获取目录下的文件列表: 遇到错误') == []
        assert parse_ls_entries(None) == []

    def test_header_only(self):
        output = "----\n  #    文件大小  修改日期  文件(目录)\n----\n"
        assert parse_ls_entries(output) == []
