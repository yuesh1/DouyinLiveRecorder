# -*- coding: utf-8 -*-
import http.client
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from src.dashboard import DashboardServer, DashboardState
from src.platform_guard import PlatformPolicy, PlatformRateLimiter, detect_platform
from src.proxy_provider import (
    RotatingListProxyProvider,
    StaticProxyProvider,
    load_proxy_provider,
)


class TestPlatformGuardAndProxyPlugin(unittest.TestCase):
    def test_detect_platform_canonical_names(self):
        cases = {
            "https://live.douyin.com/011011CZ": "抖音直播",
            "https://v.douyin.com/iQFeBnt/": "抖音直播",
            "https://live.kuaishou.com/u/CZ011011011": "快手直播",
            "https://live.bilibili.com/320": "B站直播",
            "http://xhslink.com/xpJpfM": "小红书直播",
            "https://www.huya.com/52333": "虎牙直播",
            "https://www.douyu.com/3637778": "斗鱼直播",
            "https://www.tiktok.com/@user/live": "TikTok直播",
            "https://www.youtube.com/watch?v=abc": "YouTube直播",
            "https://www.twitch.tv/gamer": "Twitch直播",
            "https://example.com/live/stream.m3u8": "自定义直链",
            "https://unknown.example.org/room/1": "其他平台",
        }
        for url, expected in cases.items():
            self.assertEqual(detect_platform(url), expected, url)

    def test_rate_limiter_serializes_same_platform_and_allows_cross_platform(self):
        limiter = PlatformRateLimiter(
            policies={
                "快手直播": PlatformPolicy(min_interval_seconds=0.12, jitter_seconds=0.0, backoff_base_seconds=1.0, backoff_max_seconds=4.0),
                "抖音直播": PlatformPolicy(min_interval_seconds=0.02, jitter_seconds=0.0),
            }
        )
        events = []
        lock = threading.Lock()

        def worker(plat, tag):
            with limiter.slot(plat) as ok:
                self.assertTrue(ok)
                with lock:
                    events.append((plat, tag, "enter", time.monotonic()))
                time.sleep(0.05)
                with lock:
                    events.append((plat, tag, "exit", time.monotonic()))

        t1 = threading.Thread(target=worker, args=("快手直播", 1))
        t2 = threading.Thread(target=worker, args=("快手直播", 2))
        t1.start()
        time.sleep(0.01)
        t2.start()
        t1.join(timeout=3)
        t2.join(timeout=3)

        ks_events = [e for e in events if e[0] == "快手直播"]
        self.assertEqual(len(ks_events), 4)
        # 第二个快手请求必须在第一个退出并等待完错峰间隔后才进入
        first_exit = ks_events[1][3]
        second_enter = ks_events[2][3]
        self.assertGreaterEqual(second_enter - first_exit, 0.10)

    def test_rate_limiter_exponential_backoff_and_interruptible_stop(self):
        now = {"t": 100.0}
        limiter = PlatformRateLimiter(
            policies={
                "快手直播": PlatformPolicy(min_interval_seconds=5.0, jitter_seconds=0.0, backoff_base_seconds=30.0, backoff_max_seconds=90.0),
            },
            clock=lambda: now["t"],
        )
        self.assertEqual(limiter.record_failure("快手直播"), 30.0)
        self.assertEqual(limiter.record_failure("快手直播"), 60.0)
        self.assertEqual(limiter.record_failure("快手直播"), 90.0)
        self.assertEqual(limiter.record_failure("快手直播"), 90.0)
        snap = limiter.snapshot()["快手直播"]
        self.assertEqual(snap["failure_streak"], 4)
        self.assertEqual(snap["cooldown_remaining_seconds"], 90.0)

        # 中途收到停止信号应立即中断等待并返回 None
        stopped_token = limiter.acquire("快手直播", wait_fn=lambda _sec: True)
        self.assertIsNone(stopped_token)

        limiter.record_success("快手直播")
        self.assertEqual(limiter.snapshot()["快手直播"]["failure_streak"], 0)

    def test_static_and_rotating_proxy_providers(self):
        static = StaticProxyProvider(
            proxy_addr_getter=lambda: "http://127.0.0.1:7890",
            proxy_addr_bak_getter=lambda: "http://127.0.0.1:7891",
            enable_platforms_getter=lambda: ["tiktok"],
            extra_platforms_getter=lambda: ["kuaishou"],
        )
        self.assertEqual(static.get_proxy("TikTok直播", "https://www.tiktok.com/@a/live"), "http://127.0.0.1:7890")
        self.assertEqual(static.get_proxy("快手直播", "https://live.kuaishou.com/u/1"), "http://127.0.0.1:7891")
        self.assertIsNone(static.get_proxy("抖音直播", "https://live.douyin.com/1"))

        now = {"t": 10.0}
        pool = RotatingListProxyProvider(
            ["http://u:secret@10.0.0.1:8080", "http://10.0.0.2:8080"],
            target_platforms=["快手直播"],
            cooldown_seconds=60.0,
            fallback=static,
            clock=lambda: now["t"],
        )
        # 非目标平台走 fallback
        self.assertEqual(pool.get_proxy("TikTok直播", "https://www.tiktok.com/@a/live"), "http://127.0.0.1:7890")
        # 目标平台轮询
        p1 = pool.get_proxy("快手直播", "https://live.kuaishou.com/u/1")
        p2 = pool.get_proxy("快手直播", "https://live.kuaishou.com/u/2")
        self.assertEqual(p1, "http://u:secret@10.0.0.1:8080")
        self.assertEqual(p2, "http://10.0.0.2:8080")

        # 节点 1 失败进入冷却后应自动跳过
        pool.report_failure("快手直播", p1, reason="rate-limited")
        self.assertEqual(pool.get_proxy("快手直播", "https://live.kuaishou.com/u/1"), p2)
        self.assertEqual(pool.get_proxy("快手直播", "https://live.kuaishou.com/u/2"), p2)

        # 健康快照必须脱敏账密
        snap = pool.health_snapshot()
        self.assertEqual(snap["healthy_nodes"], 1)
        self.assertNotIn("secret", json.dumps(snap))

        # 冷却到期后恢复可用
        now["t"] += 61.0
        self.assertEqual(pool.health_snapshot()["healthy_nodes"], 2)

    def test_load_external_proxy_plugin_file_and_safe_fallback(self):
        static = StaticProxyProvider(
            proxy_addr_getter=lambda: None,
            proxy_addr_bak_getter=lambda: None,
            enable_platforms_getter=lambda: (),
            extra_platforms_getter=lambda: (),
        )
        with tempfile.TemporaryDirectory() as tmp:
            plugin_file = Path(tmp) / "custom_pool.py"
            plugin_file.write_text(
                "from src.proxy_provider import ProxyProvider\n"
                "class DemoPool(ProxyProvider):\n"
                "    name = 'demo-plugin'\n"
                "    def __init__(self, fallback=None):\n"
                "        self.fallback = fallback\n"
                "    def get_proxy(self, platform, url):\n"
                "        return 'http://192.168.1.9:9000' if platform == '快手直播' else None\n",
                encoding="utf-8",
            )
            loaded = load_proxy_provider(fallback=static, plugin_spec=f"{plugin_file}:DemoPool")
            self.assertEqual(loaded.name, "demo-plugin")
            self.assertEqual(loaded.get_proxy("快手直播", "https://live.kuaishou.com/u/1"), "http://192.168.1.9:9000")
            self.assertIsNone(loaded.get_proxy("抖音直播", "https://live.douyin.com/1"))

            # 非法插件路径安全回退到 fallback
            fallback_loaded = load_proxy_provider(fallback=static, plugin_spec="/nonexistent/plugin.py:Bad")
            self.assertIs(fallback_loaded, static)

    def test_api_rooms_always_includes_platform_even_when_paused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "config.ini"
            urls = root / "URL_config.ini"
            static_dir = root / "dashboard"
            static_dir.mkdir()
            (static_dir / "index.html").write_text("<html>ok</html>", encoding="utf-8")
            cfg.write_text("[录制设置]\n视频保存格式 = ts\n", encoding="utf-8")
            urls.write_text(
                "原画,https://live.douyin.com/011011CZ,主播: 讲者陈州\n"
                "#原画,https://live.kuaishou.com/u/CZ011011011,主播: 讲者陈州\n",
                encoding="utf-8",
            )
            state = DashboardState(
                config_path=str(cfg),
                url_config_path=str(urls),
                encoding="utf-8",
                url_file_lock=threading.Lock(),
                recording_lock=threading.Lock(),
                recording_sessions_lock=threading.Lock(),
                recording_state=set(),
                recording_time={},
                recording_sessions={},
                monitoring_getter=lambda: 1,
                default_quality_getter=lambda: "原画",
                logger=None,
            )
            server = DashboardServer(state, "127.0.0.1", 0, static_dir)
            server.start()
            port = server._httpd.server_address[1]
            self.addCleanup(server.stop)

            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request("GET", "/api/rooms")
                resp = conn.getresponse()
                data = json.loads(resp.read().decode("utf-8"))
            finally:
                conn.close()

            self.assertEqual(resp.status, 200)
            self.assertEqual(data["rooms"][0]["platform"], "抖音直播")
            self.assertEqual(data["rooms"][1]["platform"], "快手直播")
            self.assertTrue(data["rooms"][1]["commented"])

    def test_kuaishou_offline_uses_profile_api_without_hitting_html(self):
        import asyncio
        from unittest.mock import patch
        from src import spider

        called_urls = []

        async def fake_async_req(url, **kwargs):
            called_urls.append(url)
            return json.dumps({
                "data": {
                    "result": 1,
                    "live": {"living": False, "author": {"living": False}},
                    "list": [{"author": {"name": "讲者陈州", "id": "CZ011011011"}}],
                }
            })

        with patch.object(spider, "async_req", side_effect=fake_async_req):
            res = asyncio.run(spider.get_kuaishou_stream_data("https://live.kuaishou.com/u/CZ011011011", cookies="did=1"))

        self.assertEqual(len(called_urls), 1)
        self.assertIn("live_api/profile/public", called_urls[0])
        self.assertEqual(res["anchor_name"], "讲者陈州")
        self.assertFalse(res["is_live"])

    def test_handle_proxy_addr_preserves_socks5_and_http_schemes(self):
        from src import utils

        self.assertIsNone(utils.handle_proxy_addr(None))
        self.assertIsNone(utils.handle_proxy_addr("   "))
        self.assertEqual(utils.handle_proxy_addr("127.0.0.1:7890"), "http://127.0.0.1:7890")
        self.assertEqual(utils.handle_proxy_addr("http://1.2.3.4:8080"), "http://1.2.3.4:8080")
        self.assertEqual(utils.handle_proxy_addr("https://1.2.3.4:8443"), "https://1.2.3.4:8443")
        self.assertEqual(utils.handle_proxy_addr("socks5://1.2.3.4:1080"), "socks5://1.2.3.4:1080")
        self.assertEqual(
            utils.handle_proxy_addr("socks5://u:p@1.2.3.4:1080"),
            "socks5://u:p@1.2.3.4:1080",
        )

    def test_rotating_pool_decouples_record_proxy_and_strips_cookies(self):
        static = StaticProxyProvider(
            proxy_addr_getter=lambda: "http://127.0.0.1:7890",
            proxy_addr_bak_getter=lambda: None,
            enable_platforms_getter=lambda: ["tiktok"],
            extra_platforms_getter=lambda: (),
        )
        pool = RotatingListProxyProvider(
            ["http://10.0.0.1:8080"],
            target_platforms=["快手直播"],
            fallback=static,
        )
        probe_ks = pool.get_proxy("快手直播", "https://live.kuaishou.com/u/1")
        self.assertEqual(probe_ks, "http://10.0.0.1:8080")
        # 录制侧必须分流直连，不得使用动态轮询池节点
        self.assertIsNone(pool.get_record_proxy("快手直播", "https://live.kuaishou.com/u/1"))
        self.assertTrue(pool.should_strip_cookies("快手直播", "https://live.kuaishou.com/u/1", probe_ks))

        # 海外静态代理平台（TikTok）保持探测与录制均走静态代理，不剥离 Cookie
        probe_tk = pool.get_proxy("TikTok直播", "https://www.tiktok.com/@a/live")
        self.assertEqual(probe_tk, "http://127.0.0.1:7890")
        self.assertEqual(pool.get_record_proxy("TikTok直播", "https://www.tiktok.com/@a/live"), "http://127.0.0.1:7890")
        self.assertFalse(pool.should_strip_cookies("TikTok直播", "https://www.tiktok.com/@a/live", probe_tk))

    def test_short_ttl_api_provider_caching_failover_quota_and_redaction(self):
        from plugins.proxy.short_ttl_api import ShortTTLApiProxyProvider, parse_proxy_api_response

        # 多种返回格式解析验证
        self.assertEqual(parse_proxy_api_response("14.152.70.40:50103\r\n"), ("http://14.152.70.40:50103", None))
        self.assertEqual(
            parse_proxy_api_response("14.152.70.40:50103,280"),
            ("http://14.152.70.40:50103", 280.0),
        )
        self.assertEqual(
            parse_proxy_api_response("14.152.70.40:50103:alice:pwd123"),
            ("http://alice:pwd123@14.152.70.40:50103", None),
        )
        self.assertEqual(
            parse_proxy_api_response('{"code":200,"data":{"proxy_list":["1.2.3.4:5678,120"]}}'),
            ("http://1.2.3.4:5678", 120.0),
        )
        with self.assertRaises(RuntimeError):
            parse_proxy_api_response('{"code":400,"msg":"提取频繁"}')

        static = StaticProxyProvider(
            proxy_addr_getter=lambda: "http://127.0.0.1:7890",
            proxy_addr_bak_getter=lambda: None,
            enable_platforms_getter=lambda: ["tiktok"],
            extra_platforms_getter=lambda: (),
        )
        now = {"t": 1000.0}
        day = {"d": "2026-12-13"}
        responses = iter([
            "14.152.70.40:50103\r\n",
            "14.152.70.41:50104\r\n",
            '{"code":400,"msg":"额度不足"}',
            "14.152.70.42:50105\r\n",
        ])
        calls = []

        def fake_fetch(url, timeout):
            calls.append(url)
            return next(responses)

        provider = ShortTTLApiProxyProvider(
            api_url="http://v2.api.juliangip.com/company/dynamic/getips?auto_white=1&trade_no=123456&sign=secret_sig_xyz",
            target_platforms=["快手直播"],
            ttl_seconds=240.0,
            min_fetch_interval_seconds=10.0,
            api_error_cooldown_seconds=60.0,
            max_daily_ips=2,
            fallback=static,
            fetcher=fake_fetch,
            clock=lambda: now["t"],
            date_provider=lambda: day["d"],
        )

        # 非目标平台不消耗 API 额度
        self.assertIsNone(provider.get_proxy("抖音直播", "https://live.douyin.com/1"))
        self.assertEqual(provider.get_proxy("TikTok直播", "https://www.tiktok.com/@a/live"), "http://127.0.0.1:7890")
        self.assertEqual(len(calls), 0)

        # 首次提取并缓存复用给同平台多个房间
        p1 = provider.get_proxy("快手直播", "https://live.kuaishou.com/u/room1")
        self.assertEqual(p1, "http://14.152.70.40:50103")
        now["t"] += 20.0
        p1_cached = provider.get_proxy("快手直播", "https://live.kuaishou.com/u/room2")
        self.assertEqual(p1_cached, p1)
        self.assertEqual(len(calls), 1)
        # 录流直连分流 & 探测剥离 Cookie
        self.assertIsNone(provider.get_record_proxy("快手直播", "https://live.kuaishou.com/u/room1"))
        self.assertTrue(provider.should_strip_cookies("快手直播", "https://live.kuaishou.com/u/room1", p1))

        # 失败淘汰后，若在最小间隔外会提取新 IP
        provider.report_failure("快手直播", p1, reason="rate-limited")
        p2 = provider.get_proxy("快手直播", "https://live.kuaishou.com/u/room1")
        self.assertEqual(p2, "http://14.152.70.41:50104")
        self.assertEqual(len(calls), 2)

        # 触发每日安全上限（max_daily_ips=2）后平滑回退直连，不再扣费
        provider.report_failure("快手直播", p2, reason="err")
        now["t"] += 20.0
        self.assertIsNone(provider.get_proxy("快手直播", "https://live.kuaishou.com/u/room1"))
        self.assertEqual(len(calls), 2)

        # 跨天后每日计数器重置，但若 API 报错则进入 60s 冷却并回退直连
        day["d"] = "2026-12-14"
        now["t"] += 20.0
        self.assertIsNone(provider.get_proxy("快手直播", "https://live.kuaishou.com/u/room1"))
        self.assertEqual(len(calls), 3)
        # 冷却期内不重复打 API
        now["t"] += 15.0
        self.assertIsNone(provider.get_proxy("快手直播", "https://live.kuaishou.com/u/room1"))
        self.assertEqual(len(calls), 3)
        # 冷却结束后恢复正常提取
        now["t"] += 50.0
        p3 = provider.get_proxy("快手直播", "https://live.kuaishou.com/u/room1")
        self.assertEqual(p3, "http://14.152.70.42:50105")

        # 健康快照必须脱敏 trade_no / sign
        snap = provider.health_snapshot()
        snap_text = json.dumps(snap, ensure_ascii=False)
        self.assertNotIn("secret_sig_xyz", snap_text)
        self.assertNotIn("123456", snap_text)

    def test_load_proxy_provider_auto_loads_short_ttl_api_from_env(self):
        static = StaticProxyProvider(
            proxy_addr_getter=lambda: None,
            proxy_addr_bak_getter=lambda: None,
            enable_platforms_getter=lambda: (),
            extra_platforms_getter=lambda: (),
        )
        loaded = load_proxy_provider(
            fallback=static,
            plugin_spec="",
            api_url_env="http://example.invalid/getips?sign=abc",
            pool_platforms_env="快手直播,抖音直播",
        )
        self.assertEqual(loaded.name, "short-ttl-api")
        self.assertIsNone(loaded.get_record_proxy("快手直播", "https://live.kuaishou.com/u/1"))


if __name__ == "__main__":
    unittest.main()
