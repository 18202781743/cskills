#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

import requests

import evidence
import pmsforms
import pmslib
import pmspr

# 解决 Bug 的字段默认值（含义与选择规则见 references/specs.md §1）
RESOLVE_DEFAULTS = {
    "resolution": "fixed",          # 集成状态：已解决（最常用）
    "resolvedBuild": "trunk",       # 解决版本：主干
    "repair": "代码",                # 修复点：代码（最常用）
    "exttype": "功能/类/对象",         # 类型
    "symbol": "丢失",                # 限定符：代码类多是「丢失」，逻辑错误才「错误」
    "source": "内部开发",              # 来源
    "analysis": "当前版本需求新增引入",     # 引入分析（非必填）
}
# 字段名的中文显示（部分表单项在 PMS 里没有 label）
RESOLVE_DISPLAY = {"resolution": "集成状态", "resolvedBuild": "解决版本", "buildProject": "解决版本项目",
                   "resolvedDate": "解决日期", "repair": "修复点", "exttype": "类型",
                   "symbol": "限定符", "age": "引入阶段", "analysis": "引入分析", "source": "来源"}
# 修复点 → 允许的限定符（其余组合不强制，只提示）
REPAIR_SYMBOL = {"需求": {"丢失"}, "不涉及": {"不涉及"}}
SELFTEST_KEY = "【自测结果截图/视频】"
RESOLVE_KEYS = ("【版本号】", "【自测环境镜像版本】", "【代码地址】", "【根因分析】",
                "【影响范围】", SELFTEST_KEY, "【自测架构】")
RESOLVE_SUBSTANTIVE = {"【根因分析】": 8, "【影响范围】": 4}
# 备注里有常见默认值的项：未指定时按此值补齐（语义见 references/specs.md §1）
RELEASE_FILES = (
    (Path("/etc/os-release"), "PRETTY_NAME"),
    (Path("/etc/lsb-release"), "DISTRIB_DESCRIPTION"),
    (Path("/etc/deepin-version"), "Version"),
)
RESOLVE_COMMENT_DEFAULTS = {"【自测架构】": "amd64"}
SEE_NOTE_KEYS = {"【自测环境镜像版本】", SELFTEST_KEY}

DROP_FIELDS = {"files[]", "labels[]", "createBuild", "title", "steps"}
# 附件：表单声明单个文件不超过 50M
FILE_MAX = 50 * 1024 * 1024
# 每次页面加载都会变的字段（KindEditor 的 kuid），不计入计划指纹
VOLATILE_FIELDS = {"uid", "resolvedDate"}


# ---------------------------------------------------------------- 公共

def current_image_version() -> str:
    """读取当前系统环境版本；无法识别时保留“见备注”。"""
    for path, key in RELEASE_FILES:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        match = re.search(rf"(?m)^\s*{re.escape(key)}\s*=\s*(.*?)\s*$", text)
        if not match:
            continue
        value = match.group(1).strip().strip("\"'").strip()
        if value:
            return value
    return "见备注"


def read_text(source: str) -> str:
    if source == "-":
        return sys.stdin.read()
    path = Path(source)
    if not path.exists():
        raise pmslib.PmsError(f"备注文件不存在：{source}")
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise pmslib.PmsError(f"无法读取 UTF-8 备注文件：{source}") from error


def load_form(session, base_url: str, path: str) -> dict:
    response = session.get(base_url + path, timeout=40, allow_redirects=False)
    if response.status_code >= 400:
        raise pmslib.PmsError(f"无法读取解决表单，HTTP {response.status_code}")
    if response.is_redirect:
        raise pmslib.PmsError(f"表单被重定向（{response.headers.get('Location', '')}），请检查 ID/权限")
    pmslib.ensure_logged_in(response)
    form = pmsforms.parse(response.text)
    if not form["fields"]:
        raise pmslib.PmsError("页面里没有找到表单字段（ID 不存在／无权限／PMS 结构已变化）")
    return form


def base_payload(form: dict) -> dict:
    """按表单控件默认值组装提交载荷；补上 KindEditor 的 kuid（PMS 用它挂富文本）。"""
    payload = {}
    for field in form["fields"]:
        name = field["name"]
        if field["input_type"] == "file" or name in DROP_FIELDS:
            continue
        if field["input_type"] == "checkbox":
            # 未勾选则不提交（浏览器行为）；发空串会被 PMS 拒（如 ishardWare『应当是数字』）
            if field.get("checked"):
                payload[name] = str(field.get("value", ""))
        else:
            payload[name] = str(field.get("value", ""))
    if form.get("editable_hidden_uid") and "uid" not in payload:
        payload["uid"] = form["editable_hidden_uid"]
    return payload


def field_meta(form: dict) -> dict[str, dict]:
    return {f["name"]: f for f in form["fields"]}


def comment_value(text: str, key: str) -> str:
    """取 `【key】：值` 或 `key：值` 后面的值。"""
    for line in text.splitlines():
        stripped = line.strip()
        for form in (f"【{key.strip('【】')}】", key.strip("【】")):
            if stripped.startswith(form):
                return stripped[len(form):].lstrip("：: ").strip()
    return ""


def check_comment(text: str, keys, substantive: dict, label: str) -> list[dict]:
    """keys 为必出现项；substantive 为 {项: 最少字数}，防模板话/空话。"""
    missing = [k for k in keys if not comment_value(text, k)]
    weak = [f"{k}(<{n}字)" for k, n in substantive.items() if len(comment_value(text, k)) < n]
    return [{"name": f"{label}必填项齐全（{len(keys)} 项）", "ok": not missing,
             "detail": "缺：" + "、".join(missing) if missing else "齐全"},
            {"name": "实质内容不为空", "ok": not weak,
             "detail": "空或过短：" + "、".join(weak) if weak else ""}]


def read_files(paths) -> list[tuple[str, bytes]]:
    """附件上传：表单声明单个不超过 50M，这里先卡住，避免传到一半被 PMS 丢。

    附件标题就是文件名（labels[]），重名会撞车，所以重名追加序号。
    """
    out, seen = [], {}
    for source in paths or []:
        path = Path(source)
        if not path.is_file():
            raise pmslib.PmsError(f"附件不存在：{source}")
        if path.stat().st_size > FILE_MAX:
            raise pmslib.PmsError(f"附件超过 50M：{source}")
        data = path.read_bytes()
        name = path.name
        if name in seen:
            seen[name] += 1
            stem, dot, ext = name.rpartition(".")
            name = f"{stem}-{seen[name]}.{ext}" if dot else f"{name}-{seen[name]}"
        else:
            seen[name] = 1
        out.append((name, data))
    return out


def files_meta(files) -> list[list]:
    return [[name, len(data), hashlib.md5(data).hexdigest()[:8]] for name, data in files]


def plan_hash(action: str, url: str, payload: dict, files=()) -> str:
    stable = {k: v for k, v in payload.items() if k not in VOLATILE_FIELDS}
    raw = json.dumps({"action": action, "url": url, "payload": dict(sorted(stable.items())),
                      "files": files_meta(files)}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:12]


def make_plan(action: str, url: str, payload: dict, defaults: dict, checks: list[dict],
              note: str = "", method: str = "POST", files=()) -> dict:
    changes = {k: v for k, v in payload.items() if defaults.get(k) != v}
    return {"action": action, "method": method, "url": url, "changes": changes,
            "files": files_meta(files),
            "unchanged": len([k for k in payload if defaults.get(k) == payload[k]]),
            "checks": checks, "checks_ok": all(c["ok"] for c in checks),
            "post_count": 1, "note": note,
            "hash": plan_hash(action, url, payload, files)}


def render_plan(plan: dict, preview_fields: dict, comment: str = "") -> None:
    print(f"动作: {plan['action']}")
    print(f"方法: {plan['method']} {plan['url']}")
    print(f"\n将提交字段（覆盖表单默认值的部分）:")
    for key, value in plan["changes"].items():
        default = preview_fields.get(key, "")
        shown = value if len(str(value)) <= 70 else str(value)[:70] + "…"
        print(f"  {key:<22}{shown}   (默认: {str(default)[:28]!r})")
    print(f"  其余 {plan['unchanged']} 个字段沿用表单默认值/隐藏值")
    if plan.get("files"):
        print("\n附件（随本次 POST 上传）:")
        for name, size, md5 in plan["files"]:
            print(f"  {name}  {size}B  md5:{md5}")
    print(f"\n校验:")
    for check in plan["checks"]:
        # 通过项也带出 detail：状态提示/已关联数这类信息只在 detail 里
        print(f"  {'✔' if check['ok'] else '✖'} {check['name']}"
              + (f"  — {check['detail']}" if check["detail"] else ""))
    if comment:
        print(f"\n备注内容:\n{comment}")
    if plan["note"]:
        print(f"\n说明: {plan['note']}")
    print(f"\n计划指纹: plan={plan['hash']}")
    if plan["checks_ok"]:
        print(f"确认无误后执行：在命令后加 --commit --expect {plan['hash']}（只会提交一次）")
    else:
        print("校验未通过，拒绝提交。请修正后重跑（--commit 也不会提交）。")


def submit(session, plan, payload, files):
    headers = {"Referer": plan["url"], "X-Requested-With": "XMLHttpRequest"}
    parts = [(k, (None, v)) for k, v in payload.items()]
    parts += [("labels[]", (None, name)) for name, _ in files]
    parts += [("files[]", (name, data, "application/octet-stream")) for name, data in files]
    response = session.post(plan["url"], files=parts, headers=headers, timeout=120,
                            allow_redirects=False)
    pmslib.ensure_logged_in(response)
    if response.status_code >= 400:
        raise pmslib.PmsError(f"PMS 返回 HTTP {response.status_code}")


def gate(args, session, plan, payload, verify, files):
    if not plan["checks_ok"]:
        # 带上失败项：模型跳过预览时也能一次知道要补什么，不必重跑一轮预览
        bad = [f"{c['name']}（{c['detail']}）" if c.get("detail") else c["name"]
               for c in plan["checks"] if not c["ok"]]
        raise pmslib.PmsError("校验未通过，拒绝提交：" + "；".join(bad))
    # --expect 可选：给了就校验指纹，不给则直接提交（校验门禁仍生效）
    if args.expect and args.expect.strip() != plan["hash"]:
        raise pmslib.PmsError(
            f"计划指纹不匹配（预览 {args.expect} ≠ 当前 {plan['hash']}），说明字段已变化，请重新预览")
    # 写请求可能已生效但响应丢失（超时/断连）：先不判定失败，用回读结果定论，绝不再发第二次
    uncertain = ""
    try:
        submit(session, plan, payload, files)
    except (requests.RequestException, pmslib.PmsError) as error:
        uncertain = f"{type(error).__name__}: {error}"
    try:
        verified, detail = verify()
    except (requests.RequestException, pmslib.PmsError) as error:
        raise pmslib.PmsError(
            f"提交后回读失败（{type(error).__name__}），结果不确定：{uncertain or '-'}；"
            f"请到 PMS 核对该单据，切勿重试") from None
    if uncertain and verified:
        detail = {"note": f"响应异常但回读确认已生效（{uncertain}）", **detail}
    elif uncertain:
        raise pmslib.PmsError(
            f"提交结果不确定：{uncertain}；回读也未能确认。请到 PMS 人工核对，切勿重试")
    out = {"committed": True, "verified": verified, "action": plan["action"],
           "plan": plan["hash"], **detail}
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(f"\n已提交一次：{plan['action']}")
        for key, value in detail.items():
            print(f"  {key}: {value}")
        if not verified:
            print("  ⚠ 回读核验未通过 → 结果不确定，请到 PMS 人工确认，切勿重复提交")
    return 0 if verified else 3


def normalize_choice(meta: dict, key: str, value: str) -> str:
    """下拉框既接受 value（如 fixed / 外来/无关）也接受 label（如 已解决 / 无关）。"""
    field = meta.get(key)
    if not field or not value:
        return value
    for option in field.get("options", []):
        if not option.get("value"):
            continue
        if value in (option["value"], option["label"]):
            return option["value"]
    return value


def resolve_values(args, meta: dict) -> dict:
    """命令行取值 → 表单字段值（未给的用默认值）。"""
    given = {"resolvedBuild": args.version,
             "buildProject": args.build_project, "resolvedDate": args.resolved_date,
             "repair": args.repair, "exttype": args.type, "symbol": args.symbol,
             "age": args.stage, "analysis": args.analysis, "source": args.source}
    values = dict(RESOLVE_DEFAULTS)
    for key, value in given.items():
        if value:
            values[key] = normalize_choice(meta, key, str(value))
    return {k: v for k, v in values.items() if k in meta}


def resolve_checks(values: dict, meta: dict) -> list[dict]:
    """解决 Bug 的字段级硬校验（纯函数，便于离线断言）。"""
    checks = [{"name": "引入阶段", "ok": bool(values.get("age")), "detail": values.get("age", "表单缺少引入阶段")}]
    for key, value in values.items():
        field = meta.get(key)
        if not field or field.get("kind") != "select" or not value:
            continue
        valid = {o["value"]: o["label"] for o in field["options"] if o.get("value")}
        if not valid:
            continue
        ok = value in valid
        checks.append({"name": f"{field.get('label') or RESOLVE_DISPLAY.get(key, key)}（{key}）取值合法", "ok": ok,
                       "detail": "" if ok else f"'{value}' 不在选项内；可选：" + "、".join(
                           f"{v}={label}" for v, label in list(valid.items())[:10])})
    repair, symbol = values.get("repair"), values.get("symbol")
    allowed = REPAIR_SYMBOL.get(repair or "")
    if allowed:
        checks.append({"name": f"限定符与修复点匹配（{repair} → {'/'.join(sorted(allowed))}）",
                       "ok": symbol in allowed, "detail": "" if symbol in allowed else f"当前：{symbol}"})
    date = str(values.get("resolvedDate", ""))
    if date:
        checks.append({"name": "解决日期格式（YYYY-MM-DD[ HH:MM:SS]）",
                       "ok": bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}( \d{2}:\d{2}:\d{2})?", date)),
                       "detail": date})
    return checks


def resolve_assignee(value, account, options):
    value = value.strip()
    if value.lower() == "me":
        value = account
    accounts = {o["value"] for o in options if o["value"] and o["value"].lower() == value.lower()}
    if not accounts and value:
        accounts = {o["value"] for o in options if o["value"]
                    and re.split("[:：]", o["label"], maxsplit=1)[-1].strip() == value}
    if len(accounts) != 1:
        raise pmslib.PmsError("指派人不在表单中或存在重名，请指定唯一的 PMS 账号")
    return accounts.pop()


def comments(data):
    actions = data.get("actions") if isinstance(data, dict) else None
    if isinstance(actions, list):
        if any(not isinstance(a, dict) or "id" not in a for a in actions):
            raise pmslib.PmsError("备注缺少记录编号")
        actions = {str(a["id"]): a for a in actions}
    if not isinstance(actions, dict) or any(not isinstance(a, dict) for a in actions.values()):
        raise pmslib.PmsError("无法获取备注列表")
    return {str(item.get("id") or key): str(item.get("comment") or "") for key, item in actions.items()}


def prepare_comment(args, history, files):
    text = read_text(args.comment_file) if args.comment_file else ""
    fields = {key: comment_value(text, key) for key in RESOLVE_KEYS}
    fields = {k: "" if v in ("待补充", "待填写") or (v == "见备注" and k not in SEE_NOTE_KEYS) else v
              for k, v in fields.items()}
    if args.pr:
        urls = []
        for link in args.pr:
            found = pmspr.extract_urls(link)
            if len(found) != 1:
                raise pmslib.PmsError("--pr 每次需要一个有效的代码评审链接")
            urls.extend(found)
        urls = list(dict.fromkeys(urls))
    elif fields["【代码地址】"]:
        urls = pmspr.extract_urls(fields["【代码地址】"])
    else:
        urls = pmspr.extract_urls("\n".join(history.values()))

    notes = []
    defaults = dict(RESOLVE_COMMENT_DEFAULTS)
    defaults["【自测环境镜像版本】"] = current_image_version()
    if args.motion is False:
        defaults[SELFTEST_KEY] = "通过"
    elif args.motion:
        defaults[SELFTEST_KEY] = "见备注"
    if urls:
        hosts = set(args.review_host)
        if args.pr:
            hosts.update(urlsplit(url).netloc for url in urls)
        derived, notes = pmspr.defaults(urls, trusted_hosts=hosts)
        defaults.update(derived)
        fields["【代码地址】"] = "；".join(urls)
    if files:
        result = fields[SELFTEST_KEY] or defaults.get(SELFTEST_KEY, "")
        names = "、".join(name for name, _ in files)
        fields[SELFTEST_KEY] = f"{result}（附件：{names}）"
    comment = "\n".join(f"{key}：{value or defaults.get(key, '')}" for key, value in fields.items())
    return comment + "\n", notes


def cmd_resolve(args) -> int:
    session, _, account, base_url = pmslib.open_session()
    path = f"/bug-resolve-{args.id}.html"
    route = f"/bug-view-{args.id}.json"
    form = load_form(session, base_url, path)
    meta = field_meta(form)
    if not {"resolution", "assignedTo", "comment", "resolvedBuild"} <= meta.keys() or not meta["assignedTo"].get("options"):
        raise pmslib.PmsError("未找到完整的解决表单，请检查权限和 Bug 状态")
    assignee = resolve_assignee(args.assignee, account, meta["assignedTo"]["options"])
    history = comments(pmslib.query_json(session, base_url, route))
    paths = evidence.collect(args.id, args.file, args.work_dir)
    files = read_files(paths)
    comment, notes = prepare_comment(args, history, files)
    values = resolve_values(args, meta)
    defaults = base_payload(form)
    payload = dict(defaults, **values, assignedTo=assignee, status="resolved",
                   comment=comment, id=str(args.id))
    checks = resolve_checks(values, meta)
    required = set(form["required_from_pms"]) | {k for k, field in meta.items() if field["required"]}
    missing = sorted(k for k in required if not payload.get(k, "").strip())
    checks.append({"name": "PMS 必填项齐全", "ok": not missing, "detail": "、".join(missing)})
    checks += check_comment(comment, RESOLVE_KEYS, RESOLVE_SUBSTANTIVE, "备注")
    checks.append({"name": "视觉类判定", "ok": args.motion is not None,
                   "detail": "请指定 --motion 或 --no-motion" if args.motion is None else
                             ("视觉类" if args.motion else "非视觉类")})
    checks.append({"name": "附件", "ok": not files or form["has_attachments"],
                   "detail": f"{len(files)} 件" if form["has_attachments"] else "当前表单不支持附件"})
    checks.append({"name": "指派人", "ok": True, "detail": assignee})
    plan = make_plan(f"解决 Bug {args.id}", base_url + path, payload, defaults, checks,
                     note="\n".join(notes), files=files)
    if not args.commit:
        if args.json:
            print(json.dumps({**plan, "commit": False, "comment": comment,
                              "assignedTo": assignee}, ensure_ascii=False, indent=2))
        else:
            render_plan(plan, defaults, comment)
        return 0

    def verify():
        data = pmslib.query_json(session, base_url, route)
        after = comments(data)
        bug = data.get("bug") or {}
        if not isinstance(bug, dict):
            raise pmslib.PmsError("Bug 回读数据异常")
        matched = any("".join(pmslib.html_to_text(raw).split()) == "".join(comment.split())
                      for key, raw in after.items() if key not in history)
        expected = ("status", "assignedTo", "resolution", "resolvedBuild", "repair", "symbol",
                    "source", "age", "exttype")
        detail = {k: str(bug.get(k, "")) for k in expected if k in payload}
        ok = matched and all(value == payload[k] for k, value in detail.items())
        detail.update(comment_verified=matched, url=f"{base_url}/bug-view-{args.id}.html")
        if files:
            uploaded = bug.get("files") or {}
            items = uploaded.values() if isinstance(uploaded, dict) else uploaded
            names = [str(item.get("title", "")) for item in items
                     if isinstance(item, dict) and str(item.get("deleted", "0")) == "0"
                     and item.get("addedBy") == account]
            detail["attachments"] = sum(name in names or Path(name).stem in names for name, _ in files)
            ok = ok and detail["attachments"] == len(files)
        return ok, detail

    return gate(args, session, plan, payload, verify, files)
