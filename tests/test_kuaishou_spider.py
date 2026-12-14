import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

from src import spider, stream


class KuaishouSpiderProbeTests(unittest.TestCase):
    def test_profile_public_live_when_living_flags_are_false(self) -> None:
        """Real Kuaishou profile/public payload sets living=False even while live."""
        payload = {
            "data": {
                "result": 1,
                "live": {
                    "id": "R_sDpOP-Ul4",
                    "living": False,
                    "author": {
                        "id": "CZ0110110111",
                        "name": "陈州工作室",
                        "living": False,
                    },
                    "playUrls": [
                        {
                            "adaptationSet": {
                                "representation": [
                                    {
                                        "id": 0,
                                        "url": "https://tx-origin.pull.yximgs.com/gifshow/test.flv",
                                        "bitrate": 2000,
                                        "name": "超清",
                                    }
                                ]
                            }
                        }
                    ],
                },
                "list": [],
            }
        }
        mock_req = AsyncMock(return_value=json.dumps(payload, ensure_ascii=False))
        with patch.object(spider, "async_req", mock_req):
            res = asyncio.run(
                spider.get_kuaishou_stream_data(
                    "https://live.kuaishou.com/u/CZ0110110111",
                    cookies="did=web_test; kuaishou.live.web_st=abc",
                )
            )
            self.assertEqual(mock_req.await_count, 1)
            self.assertTrue(res["is_live"])
            self.assertEqual(res["anchor_name"], "陈州工作室")
            self.assertEqual(len(res["flv_url_list"]), 1)

            stream_res = asyncio.run(stream.get_kuaishou_stream_url(res, "OD"))
            self.assertTrue(stream_res["is_live"])
            self.assertEqual(
                stream_res["record_url"],
                "https://tx-origin.pull.yximgs.com/gifshow/test.flv",
            )

    def test_profile_public_live_with_dict_h264_play_urls(self) -> None:
        payload = {
            "data": {
                "result": 1,
                "live": {
                    "id": "stream-123",
                    "living": False,
                    "author": {"name": "主播A", "living": False},
                    "playUrls": {
                        "h264": {
                            "adaptationSet": {
                                "representation": [
                                    {"url": "https://cdn.example/live.flv", "bitrate": 4000}
                                ]
                            }
                        }
                    },
                },
            }
        }
        mock_req = AsyncMock(return_value=json.dumps(payload, ensure_ascii=False))
        with patch.object(spider, "async_req", mock_req):
            res = asyncio.run(
                spider.get_kuaishou_stream_data(
                    "https://live.kuaishou.com/u/test_anchor",
                    cookies="did=web_test",
                )
            )
            self.assertEqual(mock_req.await_count, 1)
            self.assertTrue(res["is_live"])
            self.assertEqual(res["anchor_name"], "主播A")
            self.assertEqual(res["flv_url_list"][0]["url"], "https://cdn.example/live.flv")

    def test_profile_public_offline_skips_ssr_html(self) -> None:
        payload = {
            "data": {
                "result": 1,
                "live": {
                    "living": False,
                    "playUrls": [],
                    "author": {"living": False},
                },
                "list": [
                    {"author": {"name": "讲者陈州"}},
                ],
            }
        }
        mock_req = AsyncMock(return_value=json.dumps(payload, ensure_ascii=False))
        with patch.object(spider, "async_req", mock_req):
            res = asyncio.run(
                spider.get_kuaishou_stream_data(
                    "https://live.kuaishou.com/u/CZ011011011",
                    cookies="did=web_test",
                )
            )
            self.assertEqual(mock_req.await_count, 1)
            self.assertFalse(res["is_live"])
            self.assertEqual(res["anchor_name"], "讲者陈州")

    def test_profile_public_with_live_id_but_empty_play_urls_falls_back_to_html(self) -> None:
        profile_payload = {
            "data": {
                "result": 1,
                "live": {
                    "id": "R_live_no_urls",
                    "living": False,
                    "playUrls": [],
                    "author": {"name": "陈州工作室", "living": False},
                },
            }
        }
        ssr_state = {
            "liveroom": {
                "playList": [
                    {
                        "liveStream": {
                            "id": "R_live_no_urls",
                            "playUrls": {
                                "h264": {
                                    "adaptationSet": {
                                        "representation": [
                                            {"url": "https://cdn.example/fallback.flv", "bitrate": 2000}
                                        ]
                                    }
                                }
                            },
                        },
                        "author": {"name": "陈州工作室"},
                    }
                ]
            }
        }
        ssr_html = f"<script>window.__INITIAL_STATE__={json.dumps(ssr_state, ensure_ascii=False)};(function(){{var s;</script>"
        mock_req = AsyncMock(side_effect=[json.dumps(profile_payload, ensure_ascii=False), ssr_html])
        with patch.object(spider, "async_req", mock_req):
            res = asyncio.run(
                spider.get_kuaishou_stream_data(
                    "https://live.kuaishou.com/u/CZ0110110111",
                    cookies="did=web_test",
                )
            )
            self.assertEqual(mock_req.await_count, 2)
            self.assertTrue(res["is_live"])
            self.assertEqual(res["flv_url_list"][0]["url"], "https://cdn.example/fallback.flv")


if __name__ == "__main__":
    unittest.main()
