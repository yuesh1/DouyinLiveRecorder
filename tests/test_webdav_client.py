# -*- coding: utf-8 -*-
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from src.webdav_client import (
    build_remote_path,
    build_remote_url,
    expand_output_files,
    get_relative_record_path,
)


class WebDavClientUnitTest(unittest.TestCase):
    def test_build_remote_path_and_url_encoding(self) -> None:
        self.assertEqual(
            build_remote_path("抖音直播/主播A/视频 1.mp4", "/live/rec/"),
            "live/rec/抖音直播/主播A/视频 1.mp4",
        )
        # 过滤 .. 与 . 路径穿越段
        self.assertEqual(
            build_remote_path("../secret/./a.mp4", "root"),
            "root/secret/a.mp4",
        )
        url = build_remote_url("live/抖音/测试 1.mp4", "http://nas.local:5005/")
        self.assertEqual(
            url,
            "http://nas.local:5005/live/%E6%8A%96%E9%9F%B3/%E6%B5%8B%E8%AF%95%201.mp4",
        )
        self.assertTrue(build_remote_url("live/dir", "http://nas.local:5005", is_dir=True).endswith("/"))

    def test_expand_output_files_and_relative_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sub = root / "douyin"
            sub.mkdir()
            f1 = sub / "clip_000.mp4"
            f2 = sub / "clip_001.mp4"
            f1.write_bytes(b"1")
            f2.write_bytes(b"2")

            expanded = expand_output_files(str(sub / "clip_%03d.mp4"))
            self.assertEqual(expanded, [str(f1), str(f2)])
            self.assertEqual(get_relative_record_path(str(f1), str(root)), "douyin/clip_000.mp4")
            self.assertEqual(get_relative_record_path("/outside/other.mp4", str(root)), "other.mp4")


if __name__ == "__main__":
    unittest.main()
