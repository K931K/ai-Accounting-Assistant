# 后端镜像。数据库是 SQLite：Python 标准库自带，无需装驱动、无需外部数据库服务。
# 数据库文件位置由环境变量 DB_PATH 决定，容器内默认 /app/data/ledger.db；
# 用数据卷挂载即可持久化：docker run -v ledger-data:/app/data -p 8000:8000 镜像名
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DB_PATH=/app/data/ledger.db

WORKDIR /app

# 依赖直接写在镜像里，仓库不再维护单独的依赖清单文件。
# 国内网络直连 PyPI 经常超时/断开，默认走清华镜像。
# 需要走官方源时：docker build --build-arg PIP_INDEX_URL=https://pypi.org/simple -t ...
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
RUN pip install --no-cache-dir -i "$PIP_INDEX_URL" \
    fastapi \
    "uvicorn[standard]" \
    cryptography \
    python-dotenv \
    httpx \
    python-multipart \
    pandas

# 数据目录：SQLite 文件写在这里，配合 -v 挂载不会随容器删除丢数据。
RUN mkdir -p /app/data

# 数据目录：SQLite 文件写在这里，配合 -v 挂载不会随容器删除丢数据。
RUN mkdir -p /app/data

COPY app ./app
# 建表脚本在运行时读取，必须一起进镜像。
COPY schema_sqlite.sql .

EXPOSE 8000

# --host 0.0.0.0 不能少，否则容器外访问不到。
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]