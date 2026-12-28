#!/usr/bin/env python3
"""离线自检：不联网、不写真实配置。python3 selftest.py"""

from __future__ import annotations

import json
import os
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import Mock, patch

import requests
import stat
import sys
sys.dont_write_bytecode = True  # 别在 skill 目录里留 __pycache__
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pmslib
import pms
import pmspr
import pmswrite

checks: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    checks.append((name, bool(ok), detail))


def auth_checks(tmp: Path) -> None:
    pmslib.SESSION_PATH = tmp / "session.json"
    pmslib.CONFIG_DIR = tmp
    pmslib.CONFIG_PATH = tmp / "config.json"
    pmslib.KEY_PATH = tmp / "key"
    pmslib.KEYRING_INDEX = tmp / "keyring.json"
    pmslib._keyring = lambda: None  # 不碰真实系统钥匙环

    # 1. 加密往返 + 文件权限 + 明文不落盘
    pmslib.save_credentials("developer", "s3cr3t-pa55", pmslib.BASE_URL)
    raw = pmslib.CONFIG_PATH.read_text()
    check("配置内不含明文密码", "s3cr3t-pa55" not in raw, raw[:40])
    check("配置权限 0600", stat.S_IMODE(pmslib.CONFIG_PATH.stat().st_mode) == 0o600)
    check("密钥权限 0600", stat.S_IMODE(pmslib.KEY_PATH.stat().st_mode) == 0o600)
    source, user, password, base = pmslib.resolve_credentials()
    check("凭据往返一致", (source, user, password) == ("config", "developer", "s3cr3t-pa55"),
          f"{source}/{user}")

    # 3. cookie 档
    os.environ["PMS_COOKIE"] = "zentaosid=abc123"
    check("cookie 档生效", pmslib.resolve_credentials()[0] == "cookie")
    session = pmslib.session_from_cookie("zentaosid=abc123")
    check("cookie 解析出 zentaosid", session.cookies.get("zentaosid") == "abc123")
    os.environ.pop("PMS_COOKIE")

    # 2b. 账号密码环境变量已废弃，不再生效
    os.environ["PMS_USERNAME"] = "env-user"; os.environ["PMS_PASSWORD"] = "x"
    check("账号密码环境变量不生效", pmslib.resolve_credentials()[0] == "config")
    os.environ.pop("PMS_USERNAME"); os.environ.pop("PMS_PASSWORD")

    # 3b. PMS_SESSION 最高优先级 + MULTICA 桥接 + 空值回退
    os.environ["PMS_SESSION"] = "sid1"
    check("PMS_SESSION 压过配置", pmslib.resolve_credentials()[0] == "session")
    os.environ.pop("PMS_SESSION")
    os.environ["MULTICA_PMS_SESSION"] = "sid2"
    check("MULTICA 桥接到 PMS_SESSION", pmslib.resolve_credentials()[0] == "session" and os.environ.get("PMS_SESSION") == "sid2")
    os.environ.pop("MULTICA_PMS_SESSION"); os.environ.pop("PMS_SESSION")
    os.environ["PMS_SESSION"] = "  "
    check("PMS_SESSION 为空回退配置", pmslib.resolve_credentials()[0] == "config")
    os.environ.pop("PMS_SESSION")

    # 3c. keyring：优先于配置、写入即清旧配置、过期失效、logout 清除
    class FakeKR:
        store = {}
        def set_password(self, s, u, v): self.store[(s, u)] = v
        def get_password(self, s, u): return self.store.get((s, u))
        def delete_password(self, s, u): self.store.pop((s, u), None)
    fake = FakeKR()
    pmslib._keyring = lambda: fake
    base0 = pmslib.BASE_URL
    check("有 keyring 时写 keyring", pmslib.save_credentials("kuser", "kpw", base0) == "keyring")
    check("写 keyring 后删除旧配置", not pmslib.CONFIG_PATH.exists())
    check("keyring 压过配置", pmslib.resolve_credentials()[:3] == ("keyring", "kuser", "kpw"))
    os.environ["PMS_SESSION"] = "sid3"
    check("PMS_SESSION 压过 keyring", pmslib.resolve_credentials()[0] == "session")
    os.environ.pop("PMS_SESSION")
    key = (pmslib.KEYRING_SERVICE, f"{base0}:kuser")
    data = json.loads(fake.store[key]); data["expires_at"] = "2000-01-01T00:00:00"
    fake.store[key] = json.dumps(data)
    check("keyring 过期视为无", pmslib.keyring_load(base0) == ("", ""))
    fake.store[key] = "legacy-plain"
    check("兼容 pms-cli 旧明文", pmslib.keyring_load(base0) == ("kuser", "legacy-plain"))
    pmslib.clear_credentials()
    check("logout 清 keyring", key not in fake.store and not pmslib.KEYRING_INDEX.exists())
    pmslib._keyring = lambda: None

    # 4. 脱敏
    text = pmslib.redact("pwd=s3cr3t-pa55 cookie=abc123", "s3cr3t-pa55", "abc123")
    check("脱敏生效", "s3cr3t-pa55" not in text and "abc123" not in text, text)

    # 5. 双层 JSON + md5 校验
    import hashlib
    inner = json.dumps({"user": {"account": "developer"}})
    good = {"status": "success", "data": inner, "md5": hashlib.md5(inner.encode()).hexdigest()}
    status, data = pmslib.decode_envelope(good)
    check("双层 JSON 解码", status == "success" and data["user"]["account"] == "developer")
    bad = dict(good, md5="0" * 32)
    try:
        pmslib.decode_envelope(bad)
        check("md5 不符时拒绝", False)
    except pmslib.PmsError:
        check("md5 不符时拒绝", True)

    # 6. 浏览器录入服务：token 校验 + 表单渲染（POST 会真登录，故不测）
    token = "t" * 24
    server = pms.AuthServer(("127.0.0.1", 0), token, "https://pms.example.com")
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
    try:
        def get(path: str) -> int:
            try:
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(f"http://127.0.0.1:{port}{path}", timeout=5) as response:
                    return response.status
            except urllib.error.HTTPError as error:
                return error.code

        check("无 token 拒绝", get("/setup") == 403)
        check("错 token 拒绝", get("/setup?t=wrong") == 403)
        check("对 token 返回表单", get(f"/setup?t={token}") == 200)
        check("未知路径 404", get("/nope?t=" + token) == 404)
    finally:
        server.shutdown()
        server.server_close()


BASE = "https://pms.example.org"
FORM_URL = BASE + "/bug-resolve-123.html"
OLD_PR = "https://github.com/example/project/pull/1"
NEW_PR = "https://github.com/example/project/pull/2"
FORM = """<script>var config = {"requiredFields":"comment,repair,exttype,symbol,age,source,resolution"};
var kuid = 'abcd1234';</script>
<form id="dataform" method="post" enctype="multipart/form-data">
<select name="assignedTo">
<option value="ut123456" selected>Ut123456:测试人员</option>
<option value="ut000965">Ut000965:默认人员</option>
</select>
<select name="resolution"><option value="fixed">已解决</option></select>
<select name="age"><option value="当前版本新增引入">当前版本新增引入</option><option value="历史版本引入">历史版本引入</option></select>
<select name="repair"><option value="代码">代码</option></select>
<select name="exttype"><option value="功能/类/对象">功能/类/对象</option></select>
<select name="symbol"><option value="丢失">丢失</option></select>
<select name="source"><option value="内部开发">内部开发</option></select>
<select name="resolvedBuild"><option value="trunk">主干</option></select>
<input type="hidden" name="status" value="resolved">
<textarea name="comment"></textarea><input type="file" name="files[]">
</form>"""


class ForbiddenBug(dict):
    """提交前只允许使用 actions 中的备注。"""

    def __getitem__(self, key, *args):
        raise AssertionError(f"门禁读取了 Bug 字段 {key}")

    get = __getitem__


def resolve_checks(tmp: Path) -> None:
    parser = pms.build_parser()
    check("只暴露认证和解决", set(parser._subparsers._group_actions[0].choices) == {"auth", "resolve"})
    release = tmp / "os-release"
    release.write_text('PRETTY_NAME="Deepin 25"\n', encoding="utf-8")
    missing = tmp / "missing-release"
    with patch.object(pmswrite, "RELEASE_FILES", ((release, "PRETTY_NAME"), (missing, "PRETTY_NAME"))):
        check("默认镜像版本读取当前系统", pmswrite.current_image_version() == "Deepin 25")
    release.unlink()
    with patch.object(pmswrite, "RELEASE_FILES", ((missing, "PRETTY_NAME"),)):
        check("缺少系统版本信息时写见备注", pmswrite.current_image_version() == "见备注")
    path = tmp / "comment.txt"
    path.write_text("【自测环境镜像版本】：V25.ISO\n", encoding="utf-8")
    base = ["resolve", "123", "--comment-file", str(path), "--json", "--work-dir", str(tmp)]
    stage = ["--stage", "当前版本新增引入"]
    valid = [*stage, "--no-motion"]
    session = Mock()
    session.get.return_value = Mock(url=FORM_URL, text=FORM, status_code=200, is_redirect=False)
    session.post.return_value = Mock(url=FORM_URL, text='{"result":"success"}', status_code=200, is_redirect=False)
    old = {"1": {"id": "1", "comment": f'<a href="{OLD_PR}">修复代码</a>'}}

    def defaults(urls, trusted_hosts=()):
        return {"【版本号】": "example >= 1.2.3", "【代码地址】": " ".join(urls),
                "【根因分析】": "未判断缓存是否已经过期", "【影响范围】": "离线缓存加载"}, []

    def query(_session, _base, route):
        assert route == "/bug-view-123.json"
        if not session.post.called:
            return {"actions": dict(old), "bug": ForbiddenBug(title="禁止读取", steps="禁止读取")}
        # 用实际提交的字段生成独立的回读结果。
        parts = session.post.call_args.kwargs["files"]
        bug = {k: v[1] for k, v in parts}
        if "files[]" in bug:
            bug["files"] = {str(i): {"title": value[0], "addedBy": uploader}
                            for i, (key, value) in enumerate(parts) if key == "files[]"}
        actions = dict(old)
        if add_comment:
            actions["3"] = {"id": "3", "comment": bug["comment"].replace("\n", "<br>")}
        return {"actions": actions, "bug": bug}

    def run(*options):
        session.reset_mock()
        args = parser.parse_args([*(base[:-2] if "--no-discover" in options else base), *options])
        output = StringIO()
        with redirect_stdout(output):
            code = args.func(args)
        return code, json.loads(output.getvalue())

    with patch.object(pmslib, "open_session", return_value=(session, "mock", "developer", BASE)), \
            patch.object(pmslib, "query_json", side_effect=query), \
            patch.object(pmspr, "defaults", side_effect=defaults) as lookup, \
            patch.object(pmswrite, "current_image_version", return_value="Deepin 25"):
        code, plan = run(*valid)
        check("预览只读，表单及备注通过", code == 0 and plan["checks_ok"] and not session.post.called)
        lookup.assert_called_once_with([OLD_PR], trusted_hosts=set())
        comment = plan["comment"]
        check("从历史备注链接补全 PR 四项", all(v in comment for v in defaults([OLD_PR])[0].values()))
        check("非视觉类补自测和架构", "通过" in comment and "amd64" in comment)
        _, explicit = run(*valid, "--pr", NEW_PR)
        lookup.assert_called_with([NEW_PR], trusted_hosts={"github.com"})
        check("提示 PR 优先于历史备注", NEW_PR in explicit["comment"] and OLD_PR not in explicit["comment"])
        _, multiple = run(*valid, "--pr", NEW_PR, "--pr", OLD_PR)
        check("多条 PR 按指定顺序解析", lookup.call_args.args[0] == [NEW_PR, OLD_PR]
              and all(url in multiple["comment"] for url in [NEW_PR, OLD_PR]))
        _, named = run(*valid, "--assignee", "测试人员")
        check("按表单姓名解析指派", named["assignedTo"] == "ut123456")
        prior = old.pop("1")
        lookup.reset_mock()
        _, empty = run(*valid)
        check("无 PR 不猜测版本或影响", not lookup.called and not empty["checks_ok"]
              and "example >= 1.2.3" not in empty["comment"])
        old["1"] = prior
        _, undecided = run(*stage)
        check("未判定视觉类不填通过", not undecided["checks_ok"] and "通过" not in undecided["comment"])
        path.write_text("")
        _, visual_plan = run("--motion")
        check("缺少附件时视觉类仍可预览，默认阶段和备注生效", visual_plan["checks_ok"]
              and not visual_plan["files"]
              and "【自测环境镜像版本】：Deepin 25" in visual_plan["comment"]
              and "【自测结果截图/视频】：见备注" in visual_plan["comment"]
              and "未提供" not in visual_plan["comment"] and "通过" not in visual_plan["comment"])
        path.write_text("【自测环境镜像版本】：见备注\n【自测结果截图/视频】：见备注\n")
        _, note_plan = run("--no-motion")
        check("显式见备注不被默认值覆盖", note_plan["checks_ok"]
              and "【自测环境镜像版本】：见备注" in note_plan["comment"]
              and "【自测结果截图/视频】：见备注" in note_plan["comment"]
              and "通过" not in note_plan["comment"])
        _, overridden = run("--no-motion", "--stage", "历史版本引入")
        check("引入阶段可覆盖", overridden["changes"]["age"] == "历史版本引入")
        gerrit = "https://review.example.org/c/team/lib/+/12"
        _, review = run("--no-motion", "--pr", gerrit)
        lookup.assert_called_with([gerrit], trusted_hosts={"review.example.org"})
        check("Gerrit 覆盖旧 PR", gerrit in review["comment"] and OLD_PR not in review["comment"])
        old["1"]["comment"] = f'<a href="{gerrit}">review</a>'
        run("--motion", "--review-host", "review.example.org")
        lookup.assert_called_with([gerrit], trusted_hosts={"review.example.org"})
        check("历史 Gerrit 使用指定的评审主机", lookup.call_args.args[0] == [gerrit])
        old["1"]["comment"] = OLD_PR
        path.write_text("【自测环境镜像版本】：V25.ISO\n")
        for name, opts in [("无效引入阶段", ["--no-motion", "--stage", "无效"]),
                           ("无效 PR", [*valid, "--pr", "https://example.org/invalid"]),
                           ("无效指派人", [*valid, "--assignee", "ut999999"]),
                           ("非法枚举", [*valid, "--symbol", "不存在"]), ("未判定视觉类", stage),
                           ("计划指纹不匹配", [*valid, "--expect", "bad"])]:
            try:
                run(*opts, "--commit")
                check(name + "拒绝提交", False)
            except pmslib.PmsError:
                check(name + "拒绝提交", not session.post.called)
        add_comment = True
        code, result = run(*valid, "--commit", "--expect", plan["hash"])
        check("默认指派，单次提交并核验", code == 0 and result["verified"]
              and result["assignedTo"] == "ut000965" and session.post.call_count == 1)
        check("只 POST 到解决表单", session.post.call_args.args[0] == FORM_URL)
        fields = {key: part[1] for key, part in session.post.call_args.kwargs["files"]}
        check("提交解决状态及编辑器标识", fields["status"] == "resolved" and fields["resolution"] == "fixed"
              and fields["uid"] == "abcd1234")
        session.post.side_effect = requests.Timeout()
        code, result = run(*valid, "--assignee", "ut123456", "--commit")
        check("指定人员，超时仅回读不重试", code == 0 and result["verified"]
              and result["assignedTo"] == "ut123456" and session.post.call_count == 1)
        session.post.side_effect = None
        _, result = run("--motion", "--commit")
        check("无附件也能解决", result["verified"] and "attachments" not in result)
        fields = {key: part[1] for key, part in session.post.call_args.kwargs["files"]}
        check("默认引入阶段", fields["age"] == "当前版本新增引入")
        process = tmp / "bug-123-fix.md"
        process.write_text("test")
        _, with_doc = run("--motion")
        check("自动选择修复过程文档", with_doc["files"][0][0] == process.name and process.name in with_doc["comment"])
        _, without_doc = run("--motion", "--no-discover")
        check("可关闭自动发现", not without_doc["files"])
        uploader = "developer"
        _, doc_result = run("--motion", "--commit", "--expect", with_doc["hash"])
        check("自动发现的 Markdown 随解决请求上传", doc_result["verified"] and doc_result["attachments"] == 1
              and ("files[]", (process.name, b"test", "application/octet-stream")) in session.post.call_args.kwargs["files"])
        process.write_text("updated")
        try:
            run("--motion", "--commit", "--expect", with_doc["hash"])
            check("附件变动拒绝提交", False)
        except pmslib.PmsError:
            check("附件变动拒绝提交", not session.post.called)
        process.unlink()
        screenshot = tmp / "proof.png"
        screenshot.write_bytes(b"mock")
        path.write_text("【自测环境镜像版本】：V25.ISO\n【自测结果截图/视频】：已附截图\n")
        visual = [*stage, "--motion", "--file", str(screenshot), "--commit"]
        uploader = "developer"
        _, result = run(*visual)
        check("视觉类核对上传者与文件名", result["verified"] and result["attachments"] == 1)
        uploader = "other"
        _, result = run(*visual)
        check("他人同名附件不计入", not result["verified"] and result["attachments"] == 0)
        path.write_text("【自测环境镜像版本】：V25.ISO\n")
        old["2"] = {"id": "2", "comment": comment}
        add_comment = False
        code, result = run(*valid, "--commit")
        check("历史同文备注不能充当本次成功证据",
              code != 0 and not result["verified"] and session.post.call_count == 1)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="pms-selftest-") as tmp, patch.dict(os.environ, clear=True):
        auth_checks(Path(tmp))
        resolve_checks(Path(tmp))
    failed = [name for name, ok, _ in checks if not ok]
    for name, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail and not ok else ""))
    print(f"\n{len(checks) - len(failed)}/{len(checks)} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
