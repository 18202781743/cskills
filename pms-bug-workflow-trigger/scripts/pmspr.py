"""从 GitHub PR、Gerrit 变更、GitLab MR 和对应提交的 Debian 包元数据提取解决备注。"""
from __future__ import annotations

import base64
import html
import json
import re
from urllib.parse import quote, urlsplit

import requests

import pmslib


_PULL = re.compile(
    r"https?://github\.com/([a-z0-9-]+)/([a-z0-9_-][a-z0-9_.-]*)/pull/([1-9][0-9]*)(?![a-z0-9_-])",
    re.I | re.ASCII,
)


_REVIEW = re.compile(
    r"https?://(?P<host>[a-z0-9.-]+(?::[0-9]+)?)"
    r"(?:(?P<prefix>/[a-z0-9_.-]+)?/(?:#/?)?(?:c/(?:[a-z0-9_./+-]+/\+/)?|changes/)"
    r"|/(?P<project>[a-z0-9_.-]+(?:/[a-z0-9_.-]+)+?)/(?:-/)?merge_requests/"
    r"|/)(?P<number>[1-9][0-9]*)(?![a-z0-9_-])", re.I | re.ASCII)
_LINK = re.compile(f"(?:{_PULL.pattern}|{_REVIEW.pattern})", re.I | re.ASCII)


def extract_urls(text: str) -> list[str]:
    urls = {}
    for match in _LINK.finditer(html.unescape(text)):
        url = match[0]
        if match[1]:
            url = f"https://github.com/{match[1]}/{match[2]}/pull/{match[3]}"
            key = url.lower()
        else:
            parsed = urlsplit(url)
            if parsed.path[1:].isdigit() and not parsed.fragment and "gerrit" not in parsed.netloc.lower():
                continue
            key = (parsed.scheme, parsed.netloc.lower(), parsed.path, parsed.fragment)
        urls.setdefault(key, url)
    return list(urls.values())


def _sections(body: str) -> dict[str, str]:
    """仅采用明确标注的段落，兼容行内内容、Markdown 标题和列表。"""
    sections = {}
    active = None
    for raw in re.sub(r"<!--.*?-->", "", body, flags=re.S).splitlines():
        line = re.sub(r"^(?:#+\s*|[-*+]\s+|\d+[.)、]\s*)", "", raw.strip()).replace("**", "")
        match = re.fullmatch(
            r"【?(root[ _-]?cause|根因分析(?:（Bug）)?|根因|问题原因|influence|impact|影响范围|测试点)】?"
            r"\s*(?:[:：]\s*(.*))?", line, re.I)
        if match:
            active = ("【影响范围】" if match[1].lower() in ("influence", "impact", "影响范围", "测试点")
                      else "【根因分析】")
            line = match[2] or ""
        elif raw.lstrip().startswith("#") or re.match(
                r"^(?:[a-zA-Z][\w -]*(?:\([^)]+\))?|解决方案|修复方案|修改说明|自测结果|关联问题)[:：]", line):
            active = None
        if active and line.strip() and line.strip() not in ("---", "无", "待补充", "N/A"):
            sections.setdefault(active, []).append(line.strip())
    return {key: "；".join(dict.fromkeys(lines)) for key, lines in sections.items()}


def _get(session, url: str, *, optional=False):
    response = session.get(url, timeout=20, allow_redirects=False)
    if optional and response.status_code == 404:
        return ""
    if response.status_code != 200:
        raise pmslib.PmsError(f"代码平台返回 HTTP {response.status_code}，请确认 PR 和访问权限")
    text = response.content.decode("utf-8")
    if optional:
        return text
    # Gerrit 在 JSON 前加防劫持前缀。
    return json.loads(text.removeprefix(")]}'"))


def _github(session, link, row):
    owner, name, number = _PULL.fullmatch(link).groups()
    repo = f"{owner}/{name}"
    pr = _get(session, f"https://api.github.com/repos/{repo}/pulls/{number}")
    row.update(_sections(pr.get("body") or ""))
    row["【目标分支】"] = pr["base"]["ref"]
    if pr.get("merged_at"):
        tip = pr["merge_commit_sha"]
        commit = _get(session, f"https://api.github.com/repos/{repo}/commits/{tip}")
        base = commit["parents"][0]["sha"]
    else:
        base = pr["base"]["sha"]
        tip = pr["head"]["sha"]

    def read(ref, file):
        return _get(session, f"https://raw.githubusercontent.com/{repo}/{ref}/debian/{file}", optional=True)

    return _package(repo, base, tip, read)


def _gerrit(session, origin, match, row):
    root = origin + (match["prefix"] or "")
    change = _get(session, f"{root}/changes/{match['number']}/detail?o=CURRENT_REVISION&o=CURRENT_COMMIT")
    row["【目标分支】"] = change["branch"]
    tip = change["current_revision"]
    commit = change["revisions"][tip]["commit"]
    row.update(_sections(commit["message"]))
    base = commit["parents"][0]["commit"]
    project = change["project"]

    def read(ref, file):
        url = (f"{root}/projects/{quote(project, safe='')}/commits/{quote(ref, safe='')}"
               f"/files/debian%2F{file}/content")
        return base64.b64decode(_get(session, url, optional=True)).decode("utf-8")

    return _package(project, base, tip, read)


def _gitlab(session, origin, match, row):
    project = match["project"]
    root = f"{origin}/api/v4/projects/{quote(project, safe='')}"
    mr = _get(session, f"{root}/merge_requests/{match['number']}")
    row.update(_sections(mr.get("description") or ""))
    row["【目标分支】"] = mr["target_branch"]
    refs = mr["diff_refs"]

    def read(ref, file):
        url = f"{root}/repository/files/debian%2F{file}/raw?ref={quote(ref, safe='')}"
        return _get(session, url, optional=True)

    return _package(project, refs["base_sha"], refs["head_sha"], read)


def _package(repo, base, tip, read):
    def changelog(ref):
        return re.match(r"([a-z0-9.+-]+)\s+\(((?:\d+:)?\d+\.\d+\.\d+)(?:-[^)]+)?\)\s+[^;]+;",
                        read(ref, "changelog").lstrip())

    old = changelog(base)
    if not old:
        return "", "缺少可解析的基线版本"
    source, version = old.groups()
    prefix, patch = version.rsplit(".", 1)
    predicted = f"{prefix}.{int(patch) + 1}"
    basis = f"基线 {version}，补丁号加一推算"
    new = changelog(tip)
    if new and new[1] == source:
        def parts(value):
            epoch, _, upstream = value.rpartition(":")
            return (int(epoch or 0), *map(int, upstream.split(".")))
        if parts(new[2]) > parts(version):
            predicted = new[2]
            basis = "PR 已更新 changelog"

    packages = re.findall(r"^Package:\s*([a-z0-9.+-]+)\s*$", read(base, "control"), re.M)
    binaries = [name for name in packages if not name.endswith(("-dev", "-doc", "-dbg", "-dbgsym"))]
    package = min(binaries, default=source, key=lambda name: (
        name != source, name != repo.rsplit("/", 1)[-1], source not in name, not name.startswith("lib"), len(name)))
    return f"{package} >= {predicted}", basis


def defaults(urls: list[str], trusted_hosts=()) -> tuple[dict[str, str], list[str]]:
    """非 GitHub 地址仅访问明确授权的 HTTPS 主机。单项缺失时保留代码地址供手填。"""
    if not urls:
        return {}, []
    if any(extract_urls(url) != [url] for url in urls):
        raise pmslib.PmsError("请提供 GitHub PR、Gerrit 变更或 GitLab MR 链接")
    trusted = {host.lower() for host in trusted_hosts}
    rows, notes = [], []
    for url in extract_urls("\n".join(urls)):
        row = {"【代码地址】": url}
        rows.append(row)
        parsed = urlsplit(url)
        review = _REVIEW.fullmatch(url)
        if review and (parsed.scheme != "https" or parsed.netloc.lower() not in trusted):
            notes.append(f"{url} → 仅保留链接，请手填缺项或指定可信 HTTPS 主机")
            continue
        try:
            with requests.Session() as session:
                session.trust_env = False
                if review:
                    fetch = _gitlab if review["project"] else _gerrit
                    version, basis = fetch(session, f"https://{parsed.netloc}", review, row)
                else:
                    version, basis = _github(session, url, row)
                row["【版本号】"] = version
                notes.append(f"{url} → {version}（{basis}）")
        except (requests.RequestException, pmslib.PmsError, ValueError, TypeError,
                AttributeError, KeyError, IndexError) as exc:
            notes.append(f"{url} → 读取失败（{type(exc).__name__}），请手填缺项")
    versions = [row.get("【版本号】", "") for row in rows]
    if all(versions):
        packages = [item.split(" >= ", 1)[0] for item in versions]
        for row, package in zip(rows, packages):
            if packages.count(package) > 1:
                row["【版本号】"] = row["【版本号】"].replace(
                    package, f"{package}({row['【目标分支】']})", 1)
    return {key: "；".join(dict.fromkeys(item for row in rows for item in row[key].split("；") if item))
            for key in rows[0] if key != "【目标分支】" and all(row.get(key) for row in rows)}, notes
