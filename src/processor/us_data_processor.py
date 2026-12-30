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
from src.downloader.baidu_client import BaiduClient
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


@dataclass
class UsPipelineResult:
    """一次pipeline运行的结果统计"""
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

    # 转存后等待网盘服务端就绪的秒数（测试注入0跳过等待）
    VERIFY_DELAY_SECONDS = 3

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
        prefix = f'us_{self.source}_sftp_'
        return SFTPClient(custom_config={
            'host': getattr(self.settings, prefix + 'host'),
            'port': getattr(self.settings, prefix + 'port'),
            'username': getattr(self.settings, prefix + 'username'),
            'password': getattr(self.settings, prefix + 'password'),
            'remote_path': getattr(self.settings, prefix + 'remote_path'),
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
            logger.error(f"❌ [{self.source}] 转存失败(尝试{attempt}/{attempts}): "
                         f"{err} (retryable={retryable})")
            if not retryable or attempt == attempts:
                break
            delay = min(10 * attempt, 60)
            logger.info(f"⏳ [{self.source}] {delay}s 后重试...")
            time.sleep(delay)
        return False

    def _verify_transferred(self) -> bool:
        """转存后确认 <temp>/<top_name> 目录存在"""
        time.sleep(self.VERIFY_DELAY_SECONDS)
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
        dl_root = os.path.join(self.settings.temp_dir,
                               f'us_dl_{self.source}_{uuid.uuid4().hex[:8]}')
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
                    sftp_base = getattr(self.settings, f'us_{self.source}_sftp_remote_path')
                    remote_path = map_sftp_path(netdisk_path, sftp_base,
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
                f"## 📈 Foundry：美股数据pipeline报告 - {self.source}",
                "",
                f"- **转存**: {'✅ 成功' if result.transferred else '❌ 失败'}",
                f"- **窗口**: {result.window_desc or 'N/A'}（{result.month_count} 个月分区）",
                f"- **文件总数**: {result.total_files}",
                f"- **✅ 上传成功**: {result.success_files}",
            ]
            # 失败数为0时不显示失败行，避免扎眼的红X
            if result.failed_files > 0:
                lines.append(f"- **❌ 上传失败**: {result.failed_files}")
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
                f"Foundry：美股数据pipeline - {self.source}", "\n".join(lines))
        except Exception as e:
            logger.warning(f"[{self.source}] 钉钉报告发送失败: {e}")
