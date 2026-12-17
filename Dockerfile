FROM python:3.12-slim

# 构建版本（短 commit），由 GitHub Actions 通过 --build-arg 注入，/api/health 与页面页脚可见
ARG BUILD_VERSION=dev

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
    APP_VERSION=${BUILD_VERSION}

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY sql ./sql

RUN useradd -r -u 10001 appuser
USER appuser

EXPOSE 8787

CMD ["python", "-m", "app"]