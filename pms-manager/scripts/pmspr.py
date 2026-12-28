"""从 GitHub PR 和对应提交的 Debian 包元数据提取解决备注。"""
from __future__ import annotations

import html
import re

import requests

import pmslib


_PULL = re.compile(
    r"https?://github\.com/([a-z0-9-]+)/([a-z0-9_-][a-z0-9_.-]*)/pull/([1-9][0-9]*)(?![a-z0-9_-])",
    re.I | re.ASCII,
)


def extract_urls(text: str) -> list[str]:
    urls = {}
    for owner, repo, number in _PULL.findall(html.unescape(text)):
        url = f"https://github.com/{owner}/{repo}/pull/{number}"
        urls.setdefault(url.lower(), url)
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
        raise pmslib.PmsError(f"GitHub 返回 HTTP {response.status_code}，请确认 PR 和访问权限")
    return response.content.decode("utf-8") if optional else response.json()


def _package(session, repo: str, pr: dict) -> tuple[str, str]:
    if pr.get("merged_at"):
        tip = pr["merge_commit_sha"]
        commit = _get(session, f"https://api.github.com/repos/{repo}/commits/{tip}")
        base = commit["parents"][0]["sha"]
    else:
        base = pr["base"]["sha"]
        tip = pr["head"]["sha"]

    def read(ref, file):
        return _get(session, f"https://raw.githubusercontent.com/{repo}/{ref}/debian/{file}", optional=True)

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
        name != source, name != repo.split("/")[1], source not in name, not name.startswith("lib"), len(name)))
    return f"{package}-{predicted}", basis


def defaults(urls: list[str]) -> tuple[dict[str, str], list[str]]:
    """多个 PR 仅合并来源完整的字段。绝不把 PMS 会话带入 GitHub。"""
    if not urls:
        return {}, []
    if any(not _PULL.fullmatch(url) for url in urls):
        raise pmslib.PmsError("请提供 GitHub PR 链接")
    urls = extract_urls("\n".join(urls))
    rows, notes = [], []
    with requests.Session() as session:
        session.trust_env = False
        for url in urls:
            owner, name, number = _PULL.fullmatch(url).groups()
            repo = f"{owner}/{name}"
            try:
                pr = _get(session, f"https://api.github.com/repos/{repo}/pulls/{number}")
                if not isinstance(pr, dict):
                    raise pmslib.PmsError(f"GitHub PR 数据格式异常：{url}")
                version, basis = _package(session, repo, pr)
                notes.append(f"{url} → {version}（{basis}）")
                rows.append({"【代码地址】": url, "【版本号】": version,
                             **_sections(pr.get("body") or "")})
            except (requests.RequestException, ValueError, TypeError, KeyError, IndexError) as exc:
                raise pmslib.PmsError(f"读取 PR 或包信息失败：{url}（{type(exc).__name__}）") from exc
    return {key: "；".join(dict.fromkeys(item for row in rows for item in row[key].split("；") if item))
            for key in rows[0] if all(row.get(key) for row in rows)}, notes
