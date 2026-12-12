FROM python:3.11-slim

# 设置时区为东八区
ENV TZ=Asia/Shanghai
RUN ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone

# 使用国内镜像源加速
RUN sed -i 's/deb.debian.org/mirrors.tuna.tsinghua.edu.cn/g' /etc/apt/sources.list.d/debian.sources

# 录制、NAS 云盘分发与扫码登录中文显示所需系统工具
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg nodejs rclone fonts-wqy-zenhei && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

# 按需安装 Playwright + Chromium（用于抖音网页扫码自动获取 Cookie，平时不启动、零常驻内存）
ARG INSTALL_PLAYWRIGHT=true
RUN if [ "$INSTALL_PLAYWRIGHT" = "true" ]; then \
        pip install --no-cache-dir "playwright>=1.49.0" && \
        (PLAYWRIGHT_DOWNLOAD_HOST=https://npmmirror.com/mirrors/playwright playwright install --with-deps chromium || \
         playwright install --with-deps chromium) && \
        apt-get clean && rm -rf /var/lib/apt/lists/*; \
    fi
# 兼容非 root 容器用户（如 fnOS UID 1000）：将 Playwright 浏览器迁移至全局可读目录
RUN if [ -d /root/.cache/ms-playwright ]; then \
        mv /root/.cache/ms-playwright /ms-playwright && chmod -R a+rX /ms-playwright; \
    fi
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

COPY . /app

EXPOSE 8721

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8721/api/auth/status', timeout=3)" || exit 1

CMD ["python", "main.py"]
