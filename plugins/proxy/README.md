# 代理池插件扩展说明（ProxyProvider Plugin）

本项目已在主循环中预留标准化的代理池插件接口（[src/proxy_provider.py](../../src/proxy_provider.py)），后续引入住宅代理池、隧道代理或自建 API 提取代理池时，无需修改 `main.py` 业务代码。

> 完整选型评估、月度成本测算、**Cookie 防飘 IP 规范**、探测/录流分流架构与落地改造清单，见：[docs/proxy-pool-plan.md](../../docs/proxy-pool-plan.md)。

## 方式一：零代码接入按量短效动态代理 API（推荐，开箱支持巨量HTTP / 青果 / 快代理等）

在 Docker Compose 或 `.env` 中填入你的短效代理提取 API 地址即可自动启用（内置插件：[short_ttl_api.py](short_ttl_api.py)）：

```env
# 代理商后台生成的单次提取 1 个 IP 的 API 地址（注意保密，不要提交到 Git）
PROXY_API_URL=http://v2.api.juliangip.com/company/dynamic/getips?auto_white=1&num=1&pt=1&result_type=text&split=1&trade_no=你的订单号&sign=你的签名
# 强烈建议限定仅给易风控的国内平台开启（如快手直播）
PROXY_POOL_PLATFORMS=快手直播
# 缓存复用时长（秒）：5 分钟短效 IP 建议设为 240，留 60 秒余量
PROXY_API_TTL_SECONDS=240
# 每日最大提取上限保护（0 表示不限制，默认 300，防异常循环刷爆额度）
PROXY_API_MAX_DAILY_IPS=300
```

内置安全机制：
- **探测/录制自动分流**：短效 IP 仅用于轮询房间状态，开播后的 FFmpeg 录流自动走本机直连；
- **防 Cookie 飘 IP**：走短效代理探测时自动剥离用户登录态 Cookie（如需关闭可设 `PROXY_POOL_STRIP_COOKIES=0`）；
- **失败淘汰与降级**：节点触发风控自动淘汰并在最小间隔（默认 10s）后换新 IP；API 异常或达日上限自动冷却并平滑回退直连。

## 方式二：零代码启用固定节点轮询代理池（环境变量）

在 Docker Compose 或 `.env` 中配置即可启用多节点轮询 + 失败节点自动冷却：

```env
# 逗号分隔多个代理节点（支持 http / https / socks5）
PROXY_POOL_URLS=http://user:pass@ip1:port,http://user:pass@ip2:port
# 可选：限定仅对指定平台走代理池（留空则全部平台）
PROXY_POOL_PLATFORMS=快手直播,抖音直播
```

## 方式三：编写自定义代理池插件（对接任意代理商 API）

在此目录新建例如 `my_pool.py`，继承 `src.proxy_provider.ProxyProvider`：

```python
from typing import Optional
from src.proxy_provider import ProxyProvider


class MyApiProxyPool(ProxyProvider):
    name = "my-api-pool"

    def __init__(self, fallback: Optional[ProxyProvider] = None):
        self._fallback = fallback

    def get_proxy(self, platform: str, url: str) -> Optional[str]:
        if platform != "快手直播":
            return self._fallback.get_proxy(platform, url) if self._fallback else None
        # 在此处调用你的代理池 API 提取或轮换出口代理
        return "http://127.0.0.1:7890"

    def report_success(self, platform: str, proxy_addr: Optional[str]) -> None:
        pass

    def report_failure(self, platform: str, proxy_addr: Optional[str], reason: str = "") -> None:
        # 触发限流/滑块时淘汰或切换该代理节点
        pass
```

然后在 `.env` 中指定插件入口并重启容器即可生效：

```env
PROXY_PROVIDER_PLUGIN=/app/plugins/proxy/my_pool.py:MyApiProxyPool
```
