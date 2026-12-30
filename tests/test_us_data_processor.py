"""美股数据pipeline单元测试（纯函数层，不碰网络）"""
import os
from datetime import datetime
import pytest

from src.processor.us_data_processor import parse_ls_entries, month_in_window, window_months, map_sftp_path, build_transfer_chain, pair_files, locate_downloaded_dir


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


@pytest.mark.unit
class TestBaiduClientListDirectory:
    def test_list_directory_parses_entries(self, tmp_path, monkeypatch):
        from src.downloader.baidu_client import BaiduClient
        from tests.test_us_settings import make_settings
        make_settings(tmp_path, monkeypatch)  # 设置隔离env（本测试用__new__跳过init，仅保持env干净）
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
        from tests.test_us_settings import make_settings
        make_settings(tmp_path, monkeypatch)
        client = BaiduClient.__new__(BaiduClient)
        canned = {'stdout': '获取目录下的文件列表: 遇到错误, 代码: -7', 'stderr': '', 'returncode': 1}
        monkeypatch.setattr(client, '_run_command', lambda args: canned)
        assert client.list_directory('/nope') == []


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


import src.processor.us_data_processor as us_data_processor_module
from src.processor.us_data_processor import UsDataProcessor


class FakeBaiduClient:
    """接口面: _run_command(args) / _run_command_chain(commands) / _classify_transfer_output(output) / list_directory(path)"""

    def __init__(self, ls_map=None, chain_result=None):
        self.ls_map = ls_map or {}
        self.chain_result = chain_result or {
            'stdout': '分享链接转存到网盘成功, 保存了us_dividend到当前目录',
            'stderr': '', 'returncode': 0}

    def _run_command(self, args):
        if args[0] == 'ls':
            return {'stdout': self.ls_map.get(args[1], ''), 'stderr': '', 'returncode': 0}
        return {'stdout': '', 'stderr': '', 'returncode': 0}

    def _run_command_chain(self, commands):
        return self.chain_result

    def list_directory(self, path):
        from src.processor.us_data_processor import parse_ls_entries
        if path in self.ls_map:
            return parse_ls_entries(self.ls_map[path])
        return []

    def _classify_transfer_output(self, output):
        text = output or ''
        if '分享链接转存到网盘失败' in text:
            retryable = '分享链接已失效' not in text
            return (False, '转存失败', retryable)
        if '分享链接转存到网盘成功' in text:
            return (True, None, False)
        return (False, 'no-transfer-result-in-output', True)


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


def make_processor(tmp_path, monkeypatch, source='dividend', client=None,
                   sftp=None, notifier=None, download_tree=None):
    """组装 UsDataProcessor：fake client/sftp/notifier；download_tree 为本地下载树相对路径列表"""
    from tests.test_us_settings import make_settings
    s = make_settings(tmp_path, monkeypatch)
    client = client or FakeBaiduClient(ls_map={
        '/temp_us_dividend/us_dividend':
            '  0             -  2026-12-30 09:39:25  year=2026/\n'
            '  0             -  2026-12-30 09:39:25  year=2027/\n',
        '/temp_us_dividend/us_dividend/year=2026':
            '  0             -  2026-12-30 09:39:25  month=10/\n'
            '  0             -  2026-12-30 09:39:25  month=11/\n'
            '  0             -  2026-12-30 09:39:25  month=12/\n',
        '/temp_us_dividend/us_dividend/year=2027':
            '  0             -  2026-12-30 09:39:25  month=01/\n'
            '  0             -  2026-12-30 09:39:25  month=02/\n',
    })
    if download_tree is not None:
        orig_run = client._run_command

        def run_with_dl(args):
            if args[0] == 'download':
                month_base = args[1].rsplit('/', 1)[-1]
                for rel in download_tree:
                    p = tmp_path / 'dl' / month_base / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_bytes(b'x')
                return {'stdout': '[1] 下载完成', 'stderr': '', 'returncode': 0}
            return orig_run(args)

        client._run_command = run_with_dl
        monkeypatch.setattr(us_data_processor_module, 'locate_downloaded_dir',
                            lambda root, base: str(tmp_path / 'dl' / base))

    monkeypatch.setattr(us_data_processor_module.UsDataProcessor, 'VERIFY_DELAY_SECONDS', 0)
    proc = UsDataProcessor(s, source=source, client=client,
                           sftp_factory=(lambda: sftp) if sftp else None,
                           notifier=notifier or FakeNotifier())
    return proc, client, sftp


@pytest.mark.unit
class TestUsDataProcessorOrchestration:
    def test_happy_path(self, tmp_path, monkeypatch):
        """转存→窗口5个月(2026-10~2027-02)→下载→上传→报告"""
        proc, client, sftp = make_processor(
            tmp_path, monkeypatch, source='dividend',
            sftp=FakeSFTP(), notifier=FakeNotifier(),
            download_tree=['day=30/20261230.parquet'])
        result = proc.process()
        assert result.transferred is True
        assert result.month_count == 5
        assert result.window_desc == '2026-10 ~ 2027-02'
        assert result.total_files == 5
        assert result.success_files == 5
        assert result.failed_files == 0
        remotes = [r for _l, r in sftp.uploads]
        assert all(r.startswith('/sftp01/us_equity/us_dividend/year=') for r in remotes)
        assert any('/year=2027/month=01/' in r for r in remotes)
        # 本地临时下载目录已清理
        leftovers = [d for d in os.listdir(str(tmp_path / 'temp')) if d.startswith('us_dl_')]
        assert leftovers == []

    def test_transfer_failed_fast(self, tmp_path, monkeypatch):
        bad = FakeBaiduClient(chain_result={
            'stdout': '分享链接转存到网盘失败: 分享链接已失效',
            'stderr': '', 'returncode': 0})
        proc, _c, _s = make_processor(tmp_path, monkeypatch, source='split', client=bad)
        result = proc.process()
        assert result.transferred is False
        assert result.failed_files == 0
        assert any('转存失败' in e for e in result.errors)

    def test_no_window_months_errors(self, tmp_path, monkeypatch):
        empty = FakeBaiduClient(ls_map={
            '/temp_us_dividend/us_dividend':
                '  0             -  2019-12-30 09:39:25  year=2019/\n'})
        proc, _c, _s = make_processor(tmp_path, monkeypatch, source='dividend', client=empty)
        result = proc.process()
        assert result.transferred is True
        assert result.total_files == 0
        assert any('月分区' in e for e in result.errors)

    def test_invalid_source_rejected(self, tmp_path, monkeypatch):
        from tests.test_us_settings import make_settings
        s = make_settings(tmp_path, monkeypatch)
        with pytest.raises(ValueError):
            UsDataProcessor(s, source='bogus')


@pytest.mark.unit
class TestNotifyFormatting:
    def test_zero_failed_no_red_x(self, tmp_path, monkeypatch):
        """失败数为0时保留'上传失败: 0'行但不显示红X"""
        notifier = FakeNotifier()
        proc, _c, _s = make_processor(
            tmp_path, monkeypatch, source='dividend',
            sftp=FakeSFTP(), notifier=notifier,
            download_tree=['day=30/20261230.parquet'])
        result = proc.process()
        assert result.failed_files == 0
        title, content = notifier.sent[0]
        assert '上传失败' in content
        assert '❌' not in content
        assert '上传成功' in content

    def test_failed_shows_failure_line(self, tmp_path, monkeypatch):
        """有失败时报告必须显示'上传失败'行"""
        class BrokenSFTP(FakeSFTP):
            def upload_file(self, local, remote):
                return False
        notifier = FakeNotifier()
        proc, _c, _s = make_processor(
            tmp_path, monkeypatch, source='dividend',
            sftp=BrokenSFTP(), notifier=notifier,
            download_tree=['day=30/20261230.parquet'])
        result = proc.process()
        assert result.failed_files == 5
        title, content = notifier.sent[0]
        assert '❌ 上传失败' in content
