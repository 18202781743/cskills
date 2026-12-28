#!/usr/bin/env python3

from __future__ import annotations

import argparse
import html
import os
from pathlib import Path
import secrets
import socket
import sys
sys.dont_write_bytecode = True  # 别在 skill 目录里留 __pycache__
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import requests

import pmslib
import pmswrite
from pmslib import PmsAuthError, PmsError

TOKEN_TTL = 600  # 链接有效期默认值，实际取 --timeout
MAX_ATTEMPTS = 5


def emit(payload: dict, as_json: bool = True) -> None:
    if as_json:
        import json
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for key, value in payload.items():
            print(f"{key}: {value}")


# ---------------------------------------------------------------- auth status

def cmd_status(args) -> int:
    try:
        session, source, account, base_url = pmslib.open_session()
    except (PmsAuthError, PmsError) as error:
        emit({"ok": False, "reason": str(error)} if args.json else {"状态": "未登录", "原因": str(error)}, args.json)
        return 1
    try:
        data = pmslib.profile(session, base_url)
    except (PmsAuthError, PmsError) as error:
        emit({"ok": False, "source": source, "account": pmslib.mask(account), "reason": str(error)} if args.json
             else {"状态": "会话无效", "来源": source, "账号": account, "原因": str(error)}, args.json)
        return 1
    user = data.get("user") if isinstance(data, dict) else {}
    user = user if isinstance(user, dict) else {}
    payload = {
        "ok": True,
        "source": source,
        "account": user.get("account") or account,
        "realname": user.get("realname") or "",
        "base_url": base_url,
    }
    if not args.json:
        payload = {"状态": "有效", "来源": source, "账号": payload["account"],
                   "姓名": payload["realname"], "站点": base_url}
    emit(payload, args.json)
    return 0


# ---------------------------------------------------------------- auth logout

def cmd_logout(args) -> int:
    removed = pmslib.clear_credentials(purge_key=args.purge)
    emit({"removed": removed} if args.json else {"已删除": "\n".join(removed) or "无配置文件"}, args.json)
    return 0


# ---------------------------------------------------------------- 浏览器录入

PAGE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>PMS 登录 · pms-bug-workflow-trigger</title>
<style>
 body{{font-family:system-ui,-apple-system,"Noto Sans CJK SC",sans-serif;background:#f5f6f8;margin:0;
      display:flex;min-height:100vh;align-items:center;justify-content:center}}
 .card{{background:#fff;padding:28px 32px;border-radius:12px;box-shadow:0 4px 24px rgba(0,0,0,.08);width:min(92vw,380px)}}
 h1{{font-size:18px;margin:0 0 4px}} p.hint{{color:#6b7280;font-size:12px;margin:0 0 20px}}
 label{{display:block;font-size:13px;color:#374151;margin:12px 0 4px}}
 input{{width:100%;box-sizing:border-box;padding:9px 11px;border:1px solid #d1d5db;border-radius:8px;font-size:14px}}
 input:focus{{outline:2px solid #6366f1;border-color:transparent}}
 button{{margin-top:20px;width:100%;padding:10px;border:0;border-radius:8px;background:#4f46e5;color:#fff;
         font-size:14px;cursor:pointer}} button:disabled{{background:#9ca3af}}
 .err{{background:#fef2f2;color:#b91c1c;border:1px solid #fecaca;border-radius:8px;padding:9px 11px;
       font-size:13px;margin-bottom:8px;word-break:break-all}}
 .ok{{background:#f0fdf4;color:#166534;border:1px solid #bbf7d0;border-radius:8px;padding:12px;font-size:14px}}
 code{{font-size:12px;color:#6b7280}}
</style></head><body><div class="card">{body}</div></body></html>"""

FORM = """<h1>PMS 登录</h1>
<p class="hint">凭据仅保存在本机（系统 keyring；不可用时 0600 + 本机密钥加密），不回显、不写日志。</p>
{error}
<form method="post" action="{action}" autocomplete="off">
 <label for="account">PMS 账号</label>
 <input id="account" name="account" value="{account}" autocapitalize="off" spellcheck="false" required>
 <label for="password">密码</label>
 <input id="password" name="password" type="password" autocomplete="new-password" required>
 <button type="submit">登录并保存</button>
</form>
<p class="hint">站点 <code>{base_url}</code></p>"""

DONE = """<h1>已保存</h1>
<p class="ok">登录成功，账号 <b>{account}</b>。凭据已保存（系统 keyring 优先，不可用则本机加密配置），可以关闭此页面。</p>
<p class="hint">本页面与服务已停止，链接立即失效。</p>"""


class AuthServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr, token: str, base_url: str, ttl: int = TOKEN_TTL):
        super().__init__(addr, AuthHandler)
        self.token = token
        self.base_url = base_url
        self.ttl = ttl
        self.deadline = time.time() + ttl
        self.attempts = 0
        self.done = False
        self.reason = ""


class AuthHandler(BaseHTTPRequestHandler):
    server_version = "pms-bug-workflow-trigger"
    sys_version = ""

    def log_message(self, *args):  # 不记录任何请求内容（可能含密码）
        return

    # -- helpers
    def _send(self, code: int, body: str) -> None:
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(data)

    def _page(self, code: int, body: str) -> None:
        self._send(code, PAGE.format(body=body))

    def _token_ok(self, query: dict) -> bool:
        token = (query.get("t") or [""])[0]
        if self.server.done or time.time() > self.server.deadline:
            self._page(410, '<h1>链接已失效</h1><p class="hint">请在终端重新执行 <code>pms auth login</code>。</p>')
            return False
        if not secrets.compare_digest(token, self.server.token):
            self._page(403, '<h1>链接无效</h1><p class="hint">请使用终端打印的完整链接。</p>')
            return False
        return True

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path.rstrip("/") not in ("/setup", ""):
            self._page(404, '<h1>404</h1>')
            return
        if not self._token_ok(parse_qs(parsed.query)):
            return
        self._page(200, FORM.format(error="", action=self.path, account="", base_url=self.server.base_url))

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if not self._token_ok(parse_qs(parsed.query)):
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length > 4096:
            self._page(413, '<h1>内容过大</h1>')
            return
        fields = parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
        account = (fields.get("account") or [""])[0].strip()
        password = (fields.get("password") or [""])[0]

        self.server.attempts += 1
        if self.server.attempts > MAX_ATTEMPTS:
            self.server.done = True
            self._page(429, '<h1>尝试次数过多</h1><p class="hint">服务已停止，请在终端重新执行。</p>')
            threading.Timer(1.0, self.server.shutdown).start()
            return
        if not account or not password:
            self._page(400, FORM.format(error='<div class="err">账号和密码都必须填写</div>',
                                        action=self.path, account=html.escape(account),
                                        base_url=self.server.base_url))
            return
        try:
            session = pmslib.login(account, password, self.server.base_url)
            who = pmslib._account_of(session, self.server.base_url) or account
            pmslib.save_credentials(account, password, self.server.base_url)
        except (PmsAuthError, PmsError) as error:
            # 只回显业务原因，绝不回显密码
            self._page(401, FORM.format(error=f'<div class="err">{html.escape(str(error))}</div>',
                                        action=self.path, account=html.escape(account),
                                        base_url=self.server.base_url))
            return
        self.server.done = True
        self._page(200, DONE.format(account=html.escape(who)))
        print(f"登录成功：{who}（已写入 {pmslib.CONFIG_PATH}）", flush=True)
        threading.Timer(1.0, self.server.shutdown).start()


def lan_addresses() -> list[str]:
    found: set[str] = set()
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.connect(("223.5.5.5", 53))
        found.add(probe.getsockname()[0])
        probe.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.add(info[4][0])
    except OSError:
        pass
    found.discard("0.0.0.0")
    return sorted(found)


def cmd_login(args) -> int:
    token = secrets.token_urlsafe(24)
    server = AuthServer((args.host, args.port), token, args.base_url, ttl=args.timeout)
    port = server.server_address[1]
    hosts = ["127.0.0.1"] if args.host in ("127.0.0.1", "localhost") else lan_addresses()
    links = [f"http://{host}:{port}/setup?t={token}" for host in hosts] or \
            [f"http://127.0.0.1:{port}/setup?t={token}"]

    print("请在浏览器打开以下任一链接并输入 PMS 账号密码：", flush=True)
    for link in links:
        print(f"  {link}", flush=True)
    print(f"\n链接一次性有效，{args.timeout} 秒内未使用则失效；最多 {MAX_ATTEMPTS} 次尝试。", flush=True)
    if args.host not in ("127.0.0.1", "localhost"):
        print("提示：页面为 HTTP 明文经局域网传输，请确认同网段可信；"
              "更安全可用 --host 127.0.0.1 后本地访问或 ssh -L 转发。", flush=True)
    print("等待中……", flush=True)

    timer = threading.Timer(max(1, args.timeout), server.shutdown)
    timer.daemon = True
    timer.start()
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("已取消。", flush=True)
        return 130
    finally:
        timer.cancel()
        server.server_close()

    if server.done:
        return 0
    print("等待超时，未保存凭据。", flush=True)
    return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pms", description="pms-bug-workflow-trigger")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    sub = parser.add_subparsers(dest="command", required=True)

    auth = sub.add_parser("auth", help="登录状态与凭据管理")
    auth_sub = auth.add_subparsers(dest="action", required=True)
    status = auth_sub.add_parser("status", help="查看登录状态")
    status.add_argument("--json", action="store_true")
    status.set_defaults(func=cmd_status)

    login = auth_sub.add_parser("login", help="登录并保存凭据（默认走浏览器录入）")
    login.add_argument("--host", default="0.0.0.0", help="监听地址，默认 0.0.0.0（局域网可访问）")
    login.add_argument("--port", type=int, default=0, help="端口，默认随机空闲端口")
    login.add_argument("--timeout", type=int, default=600, help="服务存活秒数，默认 600")
    login.add_argument("--base-url", default=pmslib.BASE_URL)
    login.add_argument("--json", action="store_true")
    login.set_defaults(func=cmd_login)

    logout = auth_sub.add_parser("logout", help="删除本机保存的凭据")
    logout.add_argument("--purge", action="store_true", help="同时删除本机密钥")
    logout.add_argument("--json", action="store_true")
    logout.set_defaults(func=cmd_logout)

    resolve = sub.add_parser("resolve", help="解决 Bug（标准字段 + 7 项备注，硬门禁）")
    resolve.add_argument("id", type=int)
    resolve.add_argument("--assignee", default="ut000965", help="指派账号、姓名或 me，默认 ut000965")
    resolve.add_argument("--pr", action="append", default=[], help="GitHub PR、Gerrit 变更或 GitLab MR，可重复")
    resolve.add_argument("--review-host", action="append", default=[], help="允许从历史备注访问的评审主机名，可含端口，可重复")
    resolve.add_argument("--file", action="append", default=[], metavar="路径", help="修复文档、截图等附件，可重复，单件 ≤50 MiB")
    discovery = resolve.add_mutually_exclusive_group()
    discovery.add_argument("--work-dir", type=Path, default=Path.cwd(), help="查找本 Bug 附件的工作目录，默认当前目录")
    discovery.add_argument("--no-discover", dest="work_dir", action="store_const", const=None, help="仅上传显式指定的附件")
    motion = resolve.add_mutually_exclusive_group()
    motion.add_argument("--motion", dest="motion", action="store_true", default=None,
                        help="视觉类修复，有截图或录屏时上传，缺少结论时写「见备注」")
    motion.add_argument("--no-motion", dest="motion", action="store_false",
                        help="已判定不属于视觉类（逻辑/数据/崩溃/文案等）：自测结果默认「通过」")
    resolve.add_argument("--comment-file", help="备注文件，- 表示 stdin")
    resolve.add_argument("--version", help="PMS 解决版本，默认 trunk，可给构建 ID 或名称")
    resolve.add_argument("--build-project", help="解决版本的所属项目（buildProject），默认沿用表单")
    resolve.add_argument("--resolved-date", help="解决日期，默认表单当前时间")
    resolve.add_argument("--repair", help="修复点：代码(默认)/需求/设计/构建/帮助文档/国际化语言/不涉及")
    resolve.add_argument("--type", help="类型（exttype），默认 功能/类/对象")
    resolve.add_argument("--symbol", help="限定符：丢失(默认)/错误/无关(外来)/不涉及")
    resolve.add_argument("--stage", default="当前版本新增引入",
                         help="引入阶段（默认当前版本新增引入）：当前版本新增引入/当前版本修复引入/历史版本引入")
    resolve.add_argument("--analysis", help="引入分析，默认 当前版本需求新增引入")
    resolve.add_argument("--source", help="来源：内部开发(默认)/lib库调用/外包代码/代码移植/不涉及")
    resolve.add_argument("--commit", action="store_true")
    resolve.add_argument("--expect")
    resolve.add_argument("--json", action="store_true")
    resolve.set_defaults(func=pmswrite.cmd_resolve)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        return args.func(args)
    except PmsAuthError as error:
        if os.environ.get(pmslib.SESSION_ENV, "").strip() or os.environ.get("MULTICA_PMS_SESSION", "").strip():
            return pmslib.fail(
                f"{error}\n当前使用 PMS_SESSION 会话，已失效。请让用户选择：\n"
                "  1) 退出会话重试：更新 PMS_SESSION（或宿主的 MULTICA_PMS_SESSION）后重跑\n"
                "  2) 回退网页登录：env -u PMS_SESSION -u MULTICA_PMS_SESSION python3 pms.py auth login，"
                "之后同样用 env -u 去掉这两个变量运行")
        return pmslib.fail(str(error))
    except PmsError as error:
        return pmslib.fail(str(error))
    except requests.RequestException as error:
        return pmslib.fail(
            f"网络错误 {type(error).__name__}：写操作可能已生效，请到 PMS 核对，切勿直接重试")
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
