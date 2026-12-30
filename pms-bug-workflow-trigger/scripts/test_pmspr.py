"""代码评审链接解析离线测试。"""
import base64
import json
import unittest
from unittest.mock import patch

import requests

import pmslib
import pmspr


PR = "https://github.com/org/demo/pull/12"
HOST = "review.example.com:8443"
CHANGE = f"https://{HOST}/c/org/demo/+/12"
MR = f"https://{HOST}/org/team/demo/-/merge_requests/12"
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
        body = '{"base":{"sha":"base","ref":"master"},"head":{"sha":"head"},"body":"Influence: 启动流程"}'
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
            "【版本号】": "libdemo2 >= 2:1.3.10", "【代码地址】": PR, "【影响范围】": "启动流程"})
        self.assertEqual(get.call_count, 4)
        self.assertTrue(all(not c.kwargs["allow_redirects"] for c in get.call_args_list))

    @patch("pmspr._github", side_effect=[
        ("dde-shell >= 6.3.3", "PR 已更新 changelog"),
        ("dde-control-center >= 6.3.2", "PR 已更新 changelog"),
    ])
    def test_versions_joined(self, github):
        fields, notes = pmspr.defaults([PR, PR[:-1] + "3"])
        self.assertEqual(fields["【版本号】"], "dde-shell >= 6.3.3；dde-control-center >= 6.3.2")
        self.assertEqual(len(notes), 2)

    def test_same_package_versions_include_target_branches(self):
        results = iter([
            ("master", "dde-shell >= 6.3.3", "基线 6.3.2，补丁号加一推算"),
            ("develop/2500u3", "dde-shell >= 6.2.6", "基线 6.2.5，补丁号加一推算"),
        ])

        def fetch(_session, _url, row):
            branch, version, basis = next(results)
            row["【目标分支】"] = branch
            return version, basis

        with patch("pmspr._github", side_effect=fetch):
            fields, _ = pmspr.defaults([PR, PR[:-1] + "3"])
        self.assertEqual(
            fields["【版本号】"],
            "dde-shell(master) >= 6.3.3；dde-shell(develop/2500u3) >= 6.2.6")

    @patch("pmspr._get", side_effect=[
        {"merged_at": "2026", "merge_commit_sha": "merge", "base": {"ref": "master"}, "body": BODY},
        {"parents": [{"sha": "before"}]},
        "demo (1.2.3) unstable; urgency=low", "demo (1.3.0) unstable; urgency=low", "",
    ])
    def test_merged(self, get):
        row, notes = pmspr.defaults([PR])
        self.assertIn("已更新", notes[0])
        self.assertEqual(row["【版本号】"], "demo >= 1.3.0")
        self.assertIn("/before/debian/changelog", get.call_args_list[2].args[1])
        self.assertIn("/merge/debian/changelog", get.call_args_list[3].args[1])

    @patch("pmspr._get", side_effect=[
        {"base": {"sha": "base", "ref": "master"}, "head": {"sha": "tip"}, "body": BODY},
        "demo (1.2.3) unstable; urgency=low", "", "",
        {"base": {"sha": "base", "ref": "develop/example"}, "head": {"sha": "tip"}, "body": "影响范围：启动流程"},
        "",
    ])
    def test_partial(self, get):
        other = PR + "3"
        self.assertEqual(pmspr.defaults([PR, other])[0], {
            "【代码地址】": PR + "；" + other, "【影响范围】": "启动流程；重启应用"})

    @patch("requests.Session.get", side_effect=requests.Timeout)
    def test_failure(self, get):
        fields, notes = pmspr.defaults([PR])
        self.assertEqual(fields, {"【代码地址】": PR})
        self.assertIn("读取失败", notes[0])

    def test_review_links(self):
        urls = [CHANGE, MR, "https://review.example.com/#/c/33",
                "https://gerrit.example.com/18", "https://review.example.com/changes/78"]
        self.assertEqual(pmspr.extract_urls("；".join(urls) + f' <a href="{CHANGE}/3">更改</a>'), urls)

    @patch("requests.Session.get")
    def test_trust(self, get):
        urls = [CHANGE, MR, CHANGE.replace("https:", "http:"), CHANGE.replace(HOST, "review.example.com.evil")]
        fields, notes = pmspr.defaults(urls, trusted_hosts=["review.example.com"])
        self.assertEqual(fields, {"【代码地址】": "；".join(urls)})
        self.assertEqual(len(notes), 4)
        get.assert_not_called()

    @patch("requests.Session.get")
    def test_gerrit(self, get):
        change = {"project": "org/demo", "branch": "master", "current_revision": "tip", "revisions": {
            "tip": {"commit": {"message": BODY, "parents": [{"commit": "base"}]}}}}
        def response(content):
            result = requests.Response()
            result.status_code = 200
            result._content = content
            return result
        get.side_effect = [response(b")]}'\n" + json.dumps(change).encode())] + [
            response(base64.b64encode(raw)) for raw in [
                b"demo (1.2.3) unstable; urgency=low", b"demo (1.2.4) unstable; urgency=low",
                b"Package: libdemo2"]]
        fields, notes = pmspr.defaults([CHANGE], trusted_hosts=[HOST])
        self.assertEqual(fields["【版本号】"], "libdemo2 >= 1.2.4")
        self.assertEqual(fields["【根因分析】"], "未初始化缓存导致启动失败")
        self.assertIn("已更新", notes[0])
        self.assertIn("/changes/12/detail?", get.call_args_list[0].args[0])
        self.assertIn("/projects/org%2Fdemo/commits/base/files/debian%2Fchangelog/content",
                      get.call_args_list[1].args[0])
        self.assertTrue(all(not c.kwargs["allow_redirects"] for c in get.call_args_list))

    @patch("pmspr._get", side_effect=[
        {"target_branch": "master", "diff_refs": {"base_sha": "before", "head_sha": "tip"}, "description": BODY},
        "demo (2.0.1) unstable; urgency=low", "", "Package: demo",
    ])
    def test_gitlab(self, get):
        fields, notes = pmspr.defaults([MR], trusted_hosts=[HOST])
        self.assertIn("/projects/org%2Fteam%2Fdemo/merge_requests/12", get.call_args_list[0].args[1])
        self.assertIn("changelog/raw?ref=before", get.call_args_list[1].args[1])
        self.assertEqual(fields["【版本号】"], "demo >= 2.0.2")
        self.assertEqual(fields["【影响范围】"], "启动流程；重启应用")

    @patch("requests.Session.get", side_effect=fake_get)
    def test_mixed_unavailable(self, get):
        fields, notes = pmspr.defaults([PR, CHANGE])
        self.assertEqual(fields, {"【代码地址】": PR + "；" + CHANGE})
        self.assertEqual(len(notes), 2)


if __name__ == "__main__":
    unittest.main()
