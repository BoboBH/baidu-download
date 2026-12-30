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
        s = make_settings(tmp_path, monkeypatch)
        assert s.us_dividend_share_link == 'https://pan.baidu.com/s/1xmQKoCAye2OAl5vbC0aTWw'
        assert s.us_dividend_share_code == 'ku6b'
        assert s.us_split_share_link == 'https://pan.baidu.com/s/1ZDMEE4gwP6-Rdt7lxv819Q'
        assert s.us_split_share_code == 'qcc7'
        assert s.us_dividend_temp_dir == '/temp_us_dividend'
        assert s.us_split_temp_dir == '/temp_us_split'
        # 每个pipeline独立SFTP配置：缺省回落到主SFTP_*凭据
        assert s.us_dividend_sftp_host == '192.168.0.122'
        assert s.us_dividend_sftp_port == 22
        assert s.us_dividend_sftp_username == 'sftp01'
        assert s.us_dividend_sftp_password == '123456'
        assert s.us_dividend_sftp_remote_path == '/sftp01/us_equity'
        assert s.us_split_sftp_host == '192.168.0.122'
        assert s.us_split_sftp_port == 22
        assert s.us_split_sftp_username == 'sftp01'
        assert s.us_split_sftp_password == '123456'
        assert s.us_split_sftp_remote_path == '/sftp01/us_equity'
        assert s.us_window_past_months == 2
        assert s.us_window_future_months == 2

    def test_env_overrides(self, tmp_path, monkeypatch):
        """dividend覆盖SFTP不影响split（两pipeline独立）"""
        s = make_settings(tmp_path, monkeypatch, extra={
            'US_DIVIDEND_SFTP_HOST': 'other.host',
            'US_DIVIDEND_SFTP_PORT': '2222',
            'US_DIVIDEND_SFTP_REMOTE_PATH': '/other/path',
        })
        assert s.us_dividend_sftp_host == 'other.host'
        assert s.us_dividend_sftp_port == 2222
        assert s.us_dividend_sftp_remote_path == '/other/path'
        assert s.us_split_sftp_host == '192.168.0.122'
        assert s.us_split_sftp_port == 22
        assert s.us_split_sftp_remote_path == '/sftp01/us_equity'

    def test_invalid_window_months_rejected(self, tmp_path, monkeypatch):
        with pytest.raises(ConfigError):
            make_settings(tmp_path, monkeypatch, extra={'US_WINDOW_PAST_MONTHS': '13'})


@pytest.mark.unit
class TestEmptyValueFallback:
    def test_empty_sftp_keys_fall_back(self, tmp_path, monkeypatch):
        """SFTP键留空（如从配置清单粘贴'US_DIVIDEND_SFTP_PORT='）必须回落主凭据，不得崩溃"""
        s = make_settings(tmp_path, monkeypatch, extra={
            'US_DIVIDEND_SFTP_HOST': '',
            'US_DIVIDEND_SFTP_PORT': '',
            'US_DIVIDEND_SFTP_USERNAME': '',
            'US_DIVIDEND_SFTP_PASSWORD': '',
            'US_DIVIDEND_SFTP_REMOTE_PATH': '',
            'US_SPLIT_SFTP_HOST': '',
            'US_SPLIT_SFTP_PORT': '',
            'US_SPLIT_SFTP_USERNAME': '',
            'US_SPLIT_SFTP_PASSWORD': '',
            'US_SPLIT_SFTP_REMOTE_PATH': '',
        })
        assert s.us_dividend_sftp_host == '192.168.0.122'
        assert s.us_dividend_sftp_port == 22
        assert s.us_dividend_sftp_username == 'sftp01'
        assert s.us_dividend_sftp_password == '123456'
        assert s.us_dividend_sftp_remote_path == '/sftp01/us_equity'
        assert s.us_split_sftp_port == 22
        assert s.us_split_sftp_remote_path == '/sftp01/us_equity'
