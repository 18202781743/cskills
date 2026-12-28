"""GitHub PR 解析离线测试。"""
import unittest
from unittest.mock import patch

import requests

import pmslib
import pmspr


PR = "https://github.com/org/demo/pull/12"
BODY = """## Root Cause
未初始化缓存导致启动失败
**Influence:** 启动流程
1. 重启应用
- 重启应用
PMS: internal
## Summary by Bot
其他内容"""


def fake_get(url, **kwargs):
    response = requests.Response()
    response.status_code = 200
    if "/pulls/" in url:
        body = '{"base":{"sha":"base"},"head":{"sha":"head"},"body":"Influence: 启动流程"}'
    elif "/base/debian/changelog" in url:
        body = "demo (2:1.3.9-1) unstable; urgency=medium"
    elif "/base/debian/control" in url:
        body = "Package: libdemo-dev\nPackage: libdemo2\n"
    elif "/head/debian/changelog" in url:
        body = "demo (2:1.3.9-1) unstable; urgency=medium"
    else:
        raise AssertionError(url)
    response._content = body.encode()
    return response


class PullTests(unittest.TestCase):
    def test_extract(self):
        text = f'<a href="{PR}/files#diff">链接</a> {PR.upper()}?a https://github.com/org/demo/pull/13。'
        self.assertEqual(pmspr.extract_urls(text), [PR, PR[:-1] + "3"])
        self.assertEqual(pmspr.extract_urls("https://github.com.invalid/org/demo/pull/33"), [])
        with self.assertRaises(pmslib.PmsError):
            pmspr.defaults(["https://example.com/org/demo/pull/12"])
        self.assertEqual(pmspr.defaults([]), ({}, []))

    def test_sections(self):
        self.assertEqual(pmspr._sections(BODY), {
            "【根因分析】": "未初始化缓存导致启动失败", "【影响范围】": "启动流程；重启应用"})
        self.assertEqual(pmspr._sections("根因分析：缺少初始化\n测试点：\n- 首次启动\nLog: xxxx"),
                         {"【根因分析】": "缺少初始化", "【影响范围】": "首次启动"})
        self.assertFalse(pmspr._sections("fix: 普通说明\n<!-- Influence: 模板 -->"))

    @patch("requests.Session.get", side_effect=fake_get)
    def test_open(self, get):
        fields, notes = pmspr.defaults([PR, PR])
        self.assertIn("推算", notes[0])
        self.assertEqual(fields, {
            "【版本号】": "libdemo2-2:1.3.10", "【代码地址】": PR, "【影响范围】": "启动流程"})
        self.assertEqual(get.call_count, 4)
        self.assertTrue(all(not c.kwargs["allow_redirects"] for c in get.call_args_list))

    @patch("pmspr._get", side_effect=[
        {"merged_at": "2026", "merge_commit_sha": "merge", "body": BODY},
        {"parents": [{"sha": "before"}]},
        "demo (1.2.3) unstable; urgency=low", "demo (1.3.0) unstable; urgency=low", "",
    ])
    def test_merged(self, get):
        row, notes = pmspr.defaults([PR])
        self.assertIn("已更新", notes[0])
        self.assertEqual(row["【版本号】"], "demo-1.3.0")
        self.assertIn("/before/debian/changelog", get.call_args_list[2].args[1])
        self.assertIn("/merge/debian/changelog", get.call_args_list[3].args[1])

    @patch("pmspr._get", side_effect=[
        {"base": {"sha": "base"}, "head": {"sha": "tip"}, "body": BODY},
        "demo (1.2.3) unstable; urgency=low", "", "",
        {"base": {"sha": "base"}, "head": {"sha": "tip"}, "body": "影响范围：启动流程"},
        "",
    ])
    def test_partial(self, get):
        other = PR + "3"
        self.assertEqual(pmspr.defaults([PR, other])[0], {
            "【代码地址】": PR + "；" + other, "【影响范围】": "启动流程；重启应用"})

    @patch("requests.Session.get", side_effect=requests.Timeout)
    def test_failure(self, get):
        with self.assertRaises(pmslib.PmsError):
            pmspr.defaults([PR])


if __name__ == "__main__":
    unittest.main()
