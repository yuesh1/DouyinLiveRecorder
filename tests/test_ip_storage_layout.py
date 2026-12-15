# -*- coding: utf-8 -*-
from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path

from src.dashboard import DashboardServer, DashboardState
from src.nas_archive import NasArchive
from src.storage_layout import (
    LAYOUT_IP_FIRST,
    LAYOUT_PLATFORM_FIRST,
    build_recording_dir,
    format_room_line,
    normalize_platform_folder,
    parse_recording_path,
    parse_room_line,
    validate_ip_name,
)
from src.webdav_client import build_remote_path, get_relative_record_path


class IpStorageLayoutUnitTest(unittest.TestCase):
    def test_platform_folder_normalization(self) -> None:
        self.assertEqual(normalize_platform_folder("抖音直播"), "抖音")
        self.assertEqual(normalize_platform_folder("douyin"), "抖音")
        self.assertEqual(normalize_platform_folder("快手直播"), "快手")
        self.assertEqual(normalize_platform_folder("kuaishou"), "快手")
        self.assertEqual(normalize_platform_folder("小红书直播"), "小红书")
        self.assertEqual(normalize_platform_folder("xhs"), "小红书")
        self.assertEqual(normalize_platform_folder("wxchannels"), "视频号")
        self.assertEqual(normalize_platform_folder("微信视频号"), "视频号")
        self.assertEqual(normalize_platform_folder("B站直播"), "B站")
        self.assertEqual(normalize_platform_folder("花椒直播"), "花椒")

    def test_build_recording_dir_ip_first_and_webdav_mapping(self) -> None:
        base = "/app/downloads"
        # 同一 IP 下多个平台与大小号归入同一个 IP 目录
        d_dy_main = build_recording_dir(base, "抖音直播", "罗天行", ip_name="", layout=LAYOUT_IP_FIRST)
        d_dy_alt = build_recording_dir(base, "抖音直播", "罗天行-给个面子", ip_name="罗天行", layout=LAYOUT_IP_FIRST)
        d_ks = build_recording_dir(base, "快手直播", "罗天行快手", ip_name="罗天行", layout=LAYOUT_IP_FIRST)
        d_xhs = build_recording_dir(base, "小红书直播", "罗天行小红书", ip_name="罗天行", layout=LAYOUT_IP_FIRST)
        d_wx = build_recording_dir(base, "wxchannels", "罗天行视频号", ip_name="罗天行", layout=LAYOUT_IP_FIRST)

        self.assertEqual(d_dy_main, "/app/downloads/罗天行/抖音")
        self.assertEqual(d_dy_alt, "/app/downloads/罗天行/抖音")
        self.assertEqual(d_ks, "/app/downloads/罗天行/快手")
        self.assertEqual(d_xhs, "/app/downloads/罗天行/小红书")
        self.assertEqual(d_wx, "/app/downloads/罗天行/视频号")

        # WebDAV 远端路径按 IP 层分发
        sample_file = f"{d_dy_alt}/罗天行-给个面子_2026-12-15_21-30-00.mp4"
        rel = get_relative_record_path(sample_file, base)
        self.assertEqual(rel, "罗天行/抖音/罗天行-给个面子_2026-12-15_21-30-00.mp4")
        self.assertEqual(
            build_remote_path(rel, "/团队文件-live-record/"),
            "团队文件-live-record/罗天行/抖音/罗天行-给个面子_2026-12-15_21-30-00.mp4",
        )

        # 开启按日期分子目录
        d_with_date = build_recording_dir(
            base,
            "小红书直播",
            "罗天行小红书",
            ip_name="罗天行",
            layout=LAYOUT_IP_FIRST,
            folder_by_time=True,
            date_str="2026-12-15",
        )
        self.assertEqual(d_with_date, "/app/downloads/罗天行/小红书/2026-12-15")

        # 兼容旧版平台优先模式
        d_legacy = build_recording_dir(
            base,
            "抖音直播",
            "罗天行-给个面子",
            ip_name="罗天行",
            layout=LAYOUT_PLATFORM_FIRST,
        )
        self.assertEqual(d_legacy, "/app/downloads/抖音直播/罗天行")

    def test_parse_and_format_room_line_with_optional_ip(self) -> None:
        self.assertEqual(
            parse_room_line("https://live.douyin.com/WelcomeManzuo,主播: 罗天行"),
            ("原画", "https://live.douyin.com/WelcomeManzuo", "罗天行", ""),
        )
        self.assertEqual(
            parse_room_line("原画,https://live.douyin.com/Givemeface,主播: 罗天行-给个面子,IP: 罗天行"),
            ("原画", "https://live.douyin.com/Givemeface", "罗天行-给个面子", "罗天行"),
        )
        self.assertEqual(
            parse_room_line("https://live.kuaishou.com/u/demo,IP：罗天行,主播：罗天行快手"),
            ("原画", "https://live.kuaishou.com/u/demo", "罗天行快手", "罗天行"),
        )
        self.assertEqual(
            parse_room_line("https://live.douyin.com/123,IP: 罗天行"),
            ("原画", "https://live.douyin.com/123", "", "罗天行"),
        )
        self.assertEqual(
            parse_room_line("https://live.douyin.com/123,主播: A,B,IP: 罗天行"),
            ("原画", "https://live.douyin.com/123", "A,B", "罗天行"),
        )
        self.assertEqual(
            format_room_line("原画", "https://live.douyin.com/123", "罗天行-小号", "罗天行"),
            "原画,https://live.douyin.com/123,主播: 罗天行-小号,IP: 罗天行\n",
        )
        self.assertEqual(
            format_room_line("原画", "https://live.douyin.com/123", "罗天行", ""),
            "原画,https://live.douyin.com/123,主播: 罗天行\n",
        )

    def test_validate_ip_name_rejects_invalid_paths(self) -> None:
        self.assertEqual(validate_ip_name(""), "")
        self.assertEqual(validate_ip_name("  罗天行  "), "罗天行")
        for bad in ("../etc", "a/b", "a\\b", "a,b", "a，b", "a:b", "a\nb", ".hidden", "x" * 81):
            with self.assertRaises(ValueError, msg=f"expected ValueError for {bad!r}"):
                validate_ip_name(bad)

    def test_parse_recording_path_supports_both_new_and_legacy_layouts(self) -> None:
        # 新版 IP 优先（无日期 / 有日期 / 带 NAS output_folder）
        self.assertEqual(parse_recording_path("罗天行/抖音/clip.mp4"), ("抖音", "罗天行"))
        self.assertEqual(parse_recording_path("罗天行/快手/2026-12-15/clip.mp4"), ("快手", "罗天行"))
        self.assertEqual(parse_recording_path("batch1/罗天行/视频号/2026-12-15/clip.mp4", has_nas_archive=True), ("视频号", "罗天行"))

        # 旧版平台优先（无日期 / 有日期 / 带 NAS output_folder）
        self.assertEqual(parse_recording_path("抖音直播/主播A/clip.mp4"), ("抖音直播", "主播A"))
        self.assertEqual(parse_recording_path("douyin/anchor1/2026-12-15/clip.mp4"), ("douyin", "anchor1"))
        self.assertEqual(parse_recording_path("batch1/wxchannels/主播B/2026-12-15/clip.mp4", has_nas_archive=True), ("wxchannels", "主播B"))

    def test_nas_archive_relative_path_layouts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive_default = NasArchive(root / "legacy", {}, upload_enabled=False)
            self.assertEqual(
                archive_default._relative_path("douyin", "罗天行-小号", "2026-12-15", "demo.mp4", "id1", ip="罗天行"),
                "douyin/罗天行-小号/2026-12-15/demo-id1.mp4",
            )
            archive_ip = NasArchive(root / "ip_mode", {}, upload_enabled=False, layout=LAYOUT_IP_FIRST)
            self.assertEqual(
                archive_ip._relative_path("wxchannels", "罗天行视频号", "2026-12-15", "demo.mp4", "id2", ip="罗天行"),
                "罗天行/视频号/2026-12-15/demo-id2.mp4",
            )


class IpGroupingDashboardApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.config_path = self.root / "config.ini"
        self.url_config_path = self.root / "URL_config.ini"
        self.download_dir = self.root / "downloads"
        self.static_dir = self.root / "static"
        self.download_dir.mkdir()
        self.static_dir.mkdir()
        (self.static_dir / "index.html").write_text("<html>ok</html>", encoding="utf-8")

        self.config_path.write_text(
            "[录制设置]\n"
            "# 保留注释\n"
            "保存目录结构(ip优先/平台优先) = ip优先\n"
            "保存文件夹是否以时间区分 = 否\n"
            "循环时间(秒) = 600\n",
            encoding="utf-8-sig",
        )
        self.url_config_path.write_text(
            "https://live.douyin.com/WelcomeManzuo,主播: 罗天行\n"
            "原画,https://live.douyin.com/Givemeface,主播: 罗天行-给个面子,IP: 罗天行\n",
            encoding="utf-8-sig",
        )

        self.state = DashboardState(
            config_path=str(self.config_path),
            url_config_path=str(self.url_config_path),
            encoding="utf-8-sig",
            url_file_lock=threading.Lock(),
            recording_lock=threading.Lock(),
            recording_sessions_lock=threading.Lock(),
            recording_state=set(),
            recording_time={},
            recording_sessions={},
            monitoring_getter=lambda: 2,
            default_quality_getter=lambda: "原画",
            logger=None,
            download_dir=str(self.download_dir),
        )
        self.server = DashboardServer(self.state, "127.0.0.1", 0, self.static_dir)
        self.server.start()
        self.port = self.server._httpd.server_address[1]

    def tearDown(self) -> None:
        self.server.stop()
        self.tmpdir.cleanup()

    def _req(self, method: str, path: str, body: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {}
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=raw, headers=headers)
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8"))
        conn.close()
        return resp.status, data

    def test_rooms_api_ip_crud_and_batch_import(self) -> None:
        status, data = self._req("GET", "/api/rooms")
        self.assertEqual(status, 200)
        by_url = {r["url"]: r for r in data["rooms"]}
        self.assertEqual(by_url["https://live.douyin.com/WelcomeManzuo"]["ip"], "")
        self.assertEqual(by_url["https://live.douyin.com/WelcomeManzuo"]["effective_ip"], "罗天行")
        self.assertEqual(by_url["https://live.douyin.com/WelcomeManzuo"]["platform_folder"], "抖音")
        self.assertEqual(by_url["https://live.douyin.com/Givemeface"]["ip"], "罗天行")
        self.assertEqual(by_url["https://live.douyin.com/Givemeface"]["effective_ip"], "罗天行")

        # 新增跨平台账号并指定 IP
        status, added = self._req("POST", "/api/rooms", {
            "url": "https://live.kuaishou.com/u/ltx888",
            "anchor": "罗天行快手号",
            "ip": "罗天行",
            "quality": "原画",
        })
        self.assertEqual(status, 200)
        self.assertEqual(added["room"]["ip"], "罗天行")
        self.assertEqual(added["room"]["effective_ip"], "罗天行")

        # 非法 IP 拒绝
        status, _ = self._req("POST", "/api/rooms", {
            "url": "https://live.douyin.com/badip",
            "anchor": "测试",
            "ip": "../evil",
        })
        self.assertEqual(status, 400)

        # update_room 未传 ip 时保留原 ip
        status, upd = self._req("POST", "/api/rooms/update", {
            "url": "https://live.kuaishou.com/u/ltx888",
            "anchor": "罗天行快手新名",
            "quality": "超清",
        })
        self.assertEqual(status, 200)
        self.assertEqual(upd["result"]["ip"], "罗天行")

        # update_room 传空字符串清除显式 ip（回落为主播名）
        status, upd2 = self._req("POST", "/api/rooms/update", {
            "url": "https://live.kuaishou.com/u/ltx888",
            "anchor": "罗天行快手新名",
            "ip": "",
            "quality": "超清",
        })
        self.assertEqual(status, 200)
        self.assertEqual(upd2["result"]["ip"], "")
        self.assertEqual(upd2["result"]["effective_ip"], "罗天行快手新名")

        # 批量导入支持统一 IP + 行内覆盖 IP
        status, imp = self._req("POST", "/api/rooms/batch/import", {
            "quality": "原画",
            "ip": "罗天行",
            "text": (
                "https://www.xiaohongshu.com/user/profile/abc123,主播: 罗天行小红书\n"
                "超清,https://live.kuaishou.com/u/other,主播: 别的主播,IP: 独立IP\n"
            ),
        })
        self.assertEqual(status, 200)
        self.assertEqual(imp["result"]["added_count"], 2)
        _, rooms_after = self._req("GET", "/api/rooms")
        after_map = {r["url"]: r for r in rooms_after["rooms"]}
        self.assertEqual(after_map["https://www.xiaohongshu.com/user/profile/abc123"]["ip"], "罗天行")
        self.assertEqual(after_map["https://www.xiaohongshu.com/user/profile/abc123"]["platform_folder"], "小红书")
        self.assertEqual(after_map["https://live.kuaishou.com/u/other"]["ip"], "独立IP")

    def test_recordings_and_stats_aggregate_ip_across_platforms(self) -> None:
        (self.download_dir / "罗天行" / "抖音").mkdir(parents=True)
        (self.download_dir / "罗天行" / "快手").mkdir(parents=True)
        (self.download_dir / "罗天行" / "小红书" / "2026-12-15").mkdir(parents=True)
        (self.download_dir / "抖音直播" / "历史主播").mkdir(parents=True)

        (self.download_dir / "罗天行" / "抖音" / "罗天行_1.mp4").write_bytes(b"0" * 1024)
        (self.download_dir / "罗天行" / "快手" / "罗天行快手_2.mp4").write_bytes(b"0" * 2048)
        (self.download_dir / "罗天行" / "小红书" / "2026-12-15" / "罗天行小红书_3.mp4").write_bytes(b"0" * 4096)
        (self.download_dir / "抖音直播" / "历史主播" / "old.mp4").write_bytes(b"0" * 512)

        status, rec_data = self._req("GET", "/api/recordings")
        self.assertEqual(status, 200)
        recs = {r["filename"]: r for r in rec_data["recordings"]}
        self.assertEqual((recs["罗天行_1.mp4"]["ip"], recs["罗天行_1.mp4"]["platform"]), ("罗天行", "抖音"))
        self.assertEqual((recs["罗天行快手_2.mp4"]["ip"], recs["罗天行快手_2.mp4"]["platform"]), ("罗天行", "快手"))
        self.assertEqual((recs["罗天行小红书_3.mp4"]["ip"], recs["罗天行小红书_3.mp4"]["platform"]), ("罗天行", "小红书"))
        self.assertEqual((recs["old.mp4"]["ip"], recs["old.mp4"]["platform"]), ("历史主播", "抖音直播"))

        status, stats_data = self._req("GET", "/api/stats")
        self.assertEqual(status, 200)
        top = stats_data["stats"]["top_anchors"]
        self.assertEqual(top[0]["anchor"], "罗天行")
        self.assertEqual(top[0]["count"], 3)

    def test_basic_settings_folder_layout_and_by_time_hot_update(self) -> None:
        status, data = self._req("GET", "/api/settings/basic")
        self.assertEqual(status, 200)
        self.assertEqual(data["settings"]["folder_layout"], LAYOUT_IP_FIRST)
        self.assertFalse(data["settings"]["folder_by_time"])

        status, upd = self._req("POST", "/api/settings/basic", {
            "folder_layout": LAYOUT_PLATFORM_FIRST,
            "folder_by_time": True,
        })
        self.assertEqual(status, 200)
        self.assertEqual(upd["settings"]["folder_layout"], LAYOUT_PLATFORM_FIRST)
        self.assertTrue(upd["settings"]["folder_by_time"])
        raw_cfg = self.config_path.read_text(encoding="utf-8-sig")
        self.assertIn("# 保留注释", raw_cfg)
        self.assertIn("保存目录结构(ip优先/平台优先) = 平台优先", raw_cfg)
        self.assertIn("保存文件夹是否以时间区分 = 是", raw_cfg)

        status, _ = self._req("POST", "/api/settings/basic", {"folder_layout": "invalid_mode"})
        self.assertEqual(status, 400)


if __name__ == "__main__":
    unittest.main()
