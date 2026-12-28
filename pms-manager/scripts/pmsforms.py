#!/usr/bin/env python3
"""PMS 表单解析：从真实页面提取字段名/中文标签/控件类型/必填项/枚举值/默认值。

必填项的权威来源是 PMS 页面内嵌 JS 里的 `"requiredFields":"a,b,c"`，不是 HTML 的 required 属性
（后者只在部分控件上存在）。
"""

from __future__ import annotations

import re
from html.parser import HTMLParser

VOID = {"input", "br", "img", "hr", "meta", "link"}
SKIP_INPUT_TYPES = {"submit", "button", "image", "reset"}


class _FormParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[dict] = []
        self._form: dict | None = None
        self._row_label: str | None = None
        self._label_used = False
        self._in_th = False
        self._th_text: list[str] = []
        self._select: dict | None = None
        self._option: dict | None = None
        self._option_text: list[str] = []
        self._textarea: dict | None = None
        self._textarea_text: list[str] = []

    # -- helpers
    def _push(self, field: dict) -> None:
        assert self._form is not None
        # 中文标签只给同一行第一个可见控件，避免隐藏域/附属控件串标签
        if self._label_used or field["input_type"] == "hidden":
            field["label"] = ""
        else:
            field["label"] = self._row_label or ""
            self._label_used = True
        field["required_attr"] = "required" in field.pop("_attrs", {})
        self._form["fields"].append(field)

    # -- HTMLParser hooks
    def handle_starttag(self, tag, attrs):
        attrs = {k: (v if v is not None else "") for k, v in attrs}
        if tag == "form":
            self._form = {"attrs": attrs, "fields": []}
            self.forms.append(self._form)
            self._row_label = None
            return
        if tag == "tr":
            self._row_label = None
            self._label_used = False
            return
        if tag == "th":
            self._in_th = True
            self._th_text = []
            self._label_used = False
            return
        if self._form is None:
            return
        if tag == "input":
            name = attrs.get("name")
            if not name:
                return
            input_type = (attrs.get("type") or "text").lower()
            if input_type in SKIP_INPUT_TYPES:
                return
            field = {"name": name, "kind": "input", "input_type": input_type,
                     "value": attrs.get("value", ""), "disabled": "disabled" in attrs,
                     "_attrs": attrs}
            if input_type in ("checkbox", "radio"):
                field["checked"] = "checked" in attrs
            self._push(field)
        elif tag == "select":
            name = attrs.get("name")
            if not name:
                return
            self._select = {"name": name, "kind": "select", "input_type": "select",
                            "disabled": "disabled" in attrs, "options": [], "_attrs": attrs}
        elif tag == "option" and self._select is not None:
            self._option = {"value": attrs.get("value", ""), "selected": "selected" in attrs,
                            "disabled": "disabled" in attrs}
            self._option_text = []
        elif tag == "textarea":
            name = attrs.get("name")
            if not name:
                return
            self._textarea = {"name": name, "kind": "textarea", "input_type": "textarea",
                              "disabled": "disabled" in attrs, "_attrs": attrs}
            self._textarea_text = []

    def handle_endtag(self, tag):
        if tag == "th" and self._in_th:
            self._in_th = False
            text = re.sub(r"\s+", " ", "".join(self._th_text)).strip().strip("*＊").strip()
            self._row_label = text or None
        elif tag == "option" and self._select is not None and self._option is not None:
            label = "".join(self._option_text).strip()
            self._option["label"] = label
            self._select["options"].append(self._option)
            self._option = None
        elif tag == "select" and self._select is not None:
            options = self._select["options"]
            selected = next((o["value"] for o in options if o["selected"]), None)
            self._select["value"] = selected if selected is not None else (
                options[0]["value"] if options else "")
            self._select["options_count"] = len(options)
            self._push(self._select)
            self._select = None
        elif tag == "textarea" and self._textarea is not None:
            self._textarea["value"] = "".join(self._textarea_text)
            self._push(self._textarea)
            self._textarea = None
        elif tag == "form":
            self._form = None

    def handle_data(self, data):
        if self._in_th:
            self._th_text.append(data)
        elif self._option is not None:
            self._option_text.append(data)
        elif self._textarea is not None:
            self._textarea_text.append(data)


def parse(html: str) -> dict:
    parser = _FormParser()
    parser.feed(html)
    forms = [f for f in parser.forms if f["fields"]]
    chosen = next((f for f in forms if f["attrs"].get("id") == "dataform"), None)
    if chosen is None and forms:
        chosen = max(forms, key=lambda f: len(f["fields"]))

    required_list = []
    match = re.search(r'"requiredFields"\s*:\s*"([^"]*)"', html)
    if match:
        required_list = [x for x in match.group(1).split(",") if x]
    required = set(required_list) | {f["name"] for f in (chosen or {}).get("fields", [])
                                     if f.get("required_attr")}

    uid = ""
    match = re.search(r"var\s+kuid\s*=\s*['\"]([a-zA-Z0-9]+)['\"]", html)
    if match:
        uid = match.group(1)

    fields = []
    for field in (chosen or {}).get("fields", []):
        field["required"] = field["name"] in required
        field.pop("required_attr", None)
        if field["kind"] == "select":
            field["options"] = field.get("options", [])
        fields.append(field)

    return {
        "action": (chosen or {}).get("attrs", {}).get("action", ""),
        "method": ((chosen or {}).get("attrs", {}).get("method") or "post").lower(),
        "enctype": (chosen or {}).get("attrs", {}).get("enctype", ""),
        "has_attachments": any(f["name"] == "files[]" for f in fields),
        "required_from_pms": required_list,
        "editable_hidden_uid": uid,
        "fields": fields,
    }
