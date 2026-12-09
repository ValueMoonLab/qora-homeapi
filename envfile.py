"""HomeAPI 配置加载：读取仓库根目录 .env，不覆盖已设置的环境变量。"""
import os
from pathlib import Path


def load_env(path=None):
    env_file = Path(path) if path is not None else Path(__file__).with_name(".env")
    try:
        # Windows 记事本/GBK 编辑器保存的 .env 不是 UTF-8：回退 GBK，避免导入期崩溃
        try:
            lines = env_file.read_text(encoding="utf-8-sig").splitlines()
        except UnicodeDecodeError:
            lines = env_file.read_text(encoding="gbk", errors="replace").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        name = name.strip()
        value = value.strip().strip('"').strip("'")
        if name and name not in os.environ:
            os.environ[name] = value


def path_from_env(name, default):
    return Path(os.path.expanduser(os.environ.get(name) or str(default)))
