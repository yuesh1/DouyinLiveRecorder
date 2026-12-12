# 代理池插件扩展说明（ProxyProvider Plugin）

本项目已在主循环中预留标准化的代理池插件接口（[src/proxy_provider.py](../../src/proxy_provider.py)），后续引入住宅代理池、隧道代理或自建 API 提取代理池时，无需修改 `main.py` 业务代码。

## 方式一：零代码启用内置轮询代理池（环境变量）

在 Docker Compose 或 `.env` 中配置即可启用多节点轮询 + 失败节点自动冷却：

```env
# 逗号分隔多个代理节点（支持 http / https / socks5）
PROXY_POOL_URLS=http://user:pass@ip1:port,http://user:pass@ip2:port
# 可选：限定仅对指定平台走代理池（留空则全部平台）
PROXY_POOL_PLATFORMS=快手直播,抖音直播
```

## 方式二：编写自定义代理池插件（对接任意代理商 API）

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
