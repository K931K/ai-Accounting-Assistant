"""应用配置：读取 backend/.env，集中数据库参数与脚本路径。"""

import os
from pathlib import Path

from dotenv import load_dotenv

# 接口版本号，/health 与 OpenAPI 元数据共用。
API_VERSION = "0.1.0"

# 读 backend/.env：路径按文件位置推算，不受启动目录影响。
_DOTENV_PATH = Path(__file__).resolve().parents[2] / ".env"
load_dotenv(_DOTENV_PATH)

# 环境变量缺省值与本机开发环境一致；生产部署用环境变量覆盖。
_ROOT = Path(__file__).resolve().parents[2]
DB_PATH = os.getenv("DB_PATH", str(_ROOT / "ledger.db"))

# 建表脚本：backend/schema_sqlite.sql 是唯一的表结构来源，应用启动时读取并执行。
# 脚本全部是 CREATE ... IF NOT EXISTS，重复执行不会改动已有表和数据。
_SCHEMA_PATH = Path(__file__).resolve().parents[2] / "schema_sqlite.sql"
