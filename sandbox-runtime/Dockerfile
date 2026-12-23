FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# 安装中文字体（防 matplotlib 中文图表乱码）与最小运行时依赖
RUN apt-get update && apt-get install -y --no-install-recommends \
        fonts-wqy-zenhei \
        fontconfig \
    && fc-cache -fv \
    && rm -rf /var/lib/apt/lists/*

# 创建无特权运行用户（UID/GID 1000）
RUN groupadd -g 1000 sandbox && useradd -u 1000 -g 1000 -m -s /usr/sbin/nologin sandbox

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY audit_runner.py /app/audit_runner.py
COPY server.py /app/server.py

# 只读权限，防止运行时被篡改
RUN chmod 0555 /app /app/audit_runner.py /app/server.py \
    && chmod 0444 /app/requirements.txt

USER 1000:1000

EXPOSE 8096

CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8096", "--log-level", "warning"]
