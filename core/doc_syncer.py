# -*- coding: utf-8 -*-
"""
腾讯云 IM 官方文档结构化解析与异步/批量同步引擎
"""

import concurrent.futures
from datetime import datetime, timezone, timedelta
import gzip
import html
import json
import os
import random
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Optional

from core.file_storage import atomic_write_json
from core.runtime_paths import package_docs_dir, runtime_docs_dir
from core.sync_task_manager import SyncTaskCancelled, SyncTaskManager

# 存储目录
STORAGE_DIR = str(runtime_docs_dir())
os.makedirs(STORAGE_DIR, mode=0o700, exist_ok=True)
try:
    os.chmod(STORAGE_DIR, 0o700)
except OSError:
    pass

BEIJING_TZ = timezone(timedelta(hours=8))


def get_current_time_str() -> str:
    return datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")


def get_doc_path(doc_id: int) -> str:
    return os.path.join(STORAGE_DIR, f"{doc_id}.json")


def get_existing_doc_path(doc_id: int) -> str | None:
    """Return the first available runtime or package document cache."""

    candidates = (
        get_doc_path(doc_id),
        os.path.join(str(package_docs_dir()), f"{doc_id}.json"),
    )
    for candidate in candidates:
        if os.path.exists(candidate):
            return candidate
    return None


def clean_json_str(raw: str) -> str:
    """尝试将带注释或特殊字符的 JSON 文本清洗为格式化标准 JSON，失败则保留原字符串"""
    if not raw:
        return ""
    # 1. 尝试直接标准 JSON 解析
    try:
        parsed = json.loads(raw.strip(), strict=False)
        return json.dumps(parsed, ensure_ascii=False, indent=2)
    except Exception:
        pass

    # 2. 若包含 HTTP 头或包装文本，截取第一个 { 或 [ 到最后一个 } 或 ] 之间的内容
    s_obj = raw.find("{")
    s_arr = raw.find("[")
    s_idx = -1
    if s_obj != -1 and s_arr != -1:
        s_idx = min(s_obj, s_arr)
    elif s_obj != -1:
        s_idx = s_obj
    elif s_arr != -1:
        s_idx = s_arr

    e_idx = max(raw.rfind("}"), raw.rfind("]"))
    target = raw[s_idx:e_idx + 1] if s_idx != -1 and e_idx > s_idx else raw

    try:
        parsed = json.loads(target, strict=False)
        return json.dumps(parsed, ensure_ascii=False, indent=2)
    except Exception:
        pass

    # 3. 容错清洗：移除单行与多行注释（排除 http:// 与 https:// 中的 //），移除末尾逗号和省略号
    no_comments = re.sub(r"(?<!:)\s*//[^\n]*", "", target)
    no_comments = re.sub(r"/\*.*?\*/", "", no_comments, flags=re.DOTALL)
    no_trailing = re.sub(r",\s*([\}\]])", r"\1", no_comments)
    no_dots = re.sub(r"\.\.\.+", "", no_trailing)
    try:
        parsed = json.loads(no_dots, strict=False)
        return json.dumps(parsed, ensure_ascii=False, indent=2)
    except Exception:
        return raw.strip()


def parse_url_to_body(raw_text: str) -> dict:
    """从 HTTP GET / 拼接参数 URL 中提取业务入参字典（用于腾讯云 API 3.0 输入示例解析）"""
    text = raw_text.replace("\n&", "&").replace("\n", "").strip()
    if "?" in text:
        qs = text.split("?", 1)[1]
    else:
        qs = text
    # 剥除占位标记如 <公共请求参数>
    qs = re.sub(r"&?<[^>]+>&?", "&", qs).strip("&")
    parsed = urllib.parse.parse_qs(qs, keep_blank_values=True)
    body = {}
    common_params = {
        "Action", "Version", "Region", "Timestamp", "Nonce", "Signature",
        "SignatureMethod", "Token", "<公共请求参数>"
    }
    for k, v in parsed.items():
        if k in common_params:
            continue
        val = v[0] if len(v) == 1 else v
        value_text = str(val)
        if value_text.isdigit():
            val = int(value_text)
        elif value_text.lower() == "true":
            val = True
        elif str(val).lower() == "false":
            val = False

        if "." in k:
            base_k, idx = k.split(".", 1)
            if idx == "N" or idx.isdigit():
                if base_k not in body:
                    body[base_k] = []
                if isinstance(val, str) and (val.startswith("[") or val.startswith('"')):
                    try:
                        inner = json.loads(val)
                        if isinstance(inner, list):
                            body[base_k].extend(inner)
                        else:
                            body[base_k].append(inner)
                        continue
                    except Exception:
                        pass
                body[base_k].append(val)
                continue
        body[k] = val
    return body


class DocFetchError(RuntimeError):
    """Structured error raised during official documentation fetching/parsing."""

    def __init__(
        self,
        message: str,
        *,
        category: str = "unknown",
        status_code: int | None = None,
        hint: str = "",
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.category = category
        self.status_code = status_code
        self.hint = hint
        self.retryable = retryable


def classify_doc_sync_error(exc: Exception) -> dict[str, Any]:
    """Classify a document sync exception into structured diagnostics for UI & retry logic."""
    msg = str(exc or type(exc).__name__).strip()
    if isinstance(exc, DocFetchError):
        return {
            "category": exc.category,
            "error_code": f"HTTP_{exc.status_code}" if exc.status_code else exc.category.upper(),
            "message": msg[:500],
            "hint": exc.hint,
            "retryable": exc.retryable,
        }

    status_code: int | None = None
    if isinstance(exc, urllib.error.HTTPError):
        status_code = int(exc.code)
    else:
        m = re.search(r"HTTP\s+Error\s+(\d{3})", msg, re.IGNORECASE)
        if m:
            status_code = int(m.group(1))

    if status_code in (429, 567) or (
        status_code is None and re.search(r"\b(567|429)\b", msg) and "HTTP" in msg.upper()
    ):
        code = status_code or (567 if "567" in msg else 429)
        return {
            "category": "rate_limited",
            "error_code": f"HTTP_{code}",
            "message": msg[:500],
            "hint": "触发腾讯云文档站点频控 (EdgeOne/WAF)，建议降低并发为 1 线程并稍后重试失败项",
            "retryable": True,
        }
    if status_code == 404:
        return {
            "category": "not_found",
            "error_code": "HTTP_404",
            "message": msg[:500],
            "hint": "官方可能已移动或下线该文档，建议先执行「同步目录」更新 Doc ID",
            "retryable": False,
        }
    if status_code is not None and 500 <= status_code < 600:
        return {
            "category": "server_error",
            "error_code": f"HTTP_{status_code}",
            "message": msg[:500],
            "hint": "腾讯云文档服务临时异常，建议稍后重试",
            "retryable": True,
        }
    if isinstance(exc, (TimeoutError, socket.timeout)) or "timed out" in msg.lower():
        return {
            "category": "timeout",
            "error_code": "TIMEOUT",
            "message": msg[:500],
            "hint": "连接腾讯云文档站点超时，建议稍后重试或检查网络/代理",
            "retryable": True,
        }
    if isinstance(exc, (urllib.error.URLError, OSError)):
        return {
            "category": "network",
            "error_code": "NETWORK",
            "message": msg[:500],
            "hint": "网络连接中断或代理异常，请检查网络后重试",
            "retryable": True,
        }
    if "未返回有效文档正文" in msg or "正文为空" in msg or "解析" in msg:
        return {
            "category": "parse_error",
            "error_code": "PARSE_ERROR",
            "message": msg[:500],
            "hint": "返回页面缺少有效文档正文，可尝试切换数据源模式（HTML / API）",
            "retryable": False,
        }
    return {
        "category": "unknown",
        "error_code": type(exc).__name__.upper(),
        "message": msg[:500],
        "hint": "请查看详细错误信息，必要时降低并发或切换数据源模式重试",
        "retryable": False,
    }


class _AdaptiveDocPacer:
    """Thread-safe adaptive pacer with global cooldown on HTTP 567/429 responses."""

    COOLDOWN_STEPS_SEC = (3.0, 6.0, 12.0, 20.0)

    def __init__(
        self,
        base_interval: float = 0.35,
        max_interval: float = 2.0,
        *,
        cooldown_steps: tuple[float, ...] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self.base_interval = max(0.0, float(base_interval))
        self.current_interval = self.base_interval
        self.max_interval = max(self.base_interval, float(max_interval))
        self._cooldown_steps = cooldown_steps or self.COOLDOWN_STEPS_SEC
        self._next_slot_mono = 0.0
        self._cooldown_until_mono = 0.0
        self._consecutive_success = 0
        self.rate_limit_hits = 0

    def cooldown_remaining(self) -> float:
        with self._lock:
            return max(0.0, self._cooldown_until_mono - time.monotonic())

    def trigger_cooldown(self, attempt: int = 0) -> float:
        idx = max(0, min(len(self._cooldown_steps) - 1, int(attempt)))
        base_cd = self._cooldown_steps[idx]
        jitter = random.uniform(0.0, min(1.0, base_cd * 0.25))
        delay = base_cd + jitter
        with self._lock:
            now = time.monotonic()
            self._cooldown_until_mono = max(self._cooldown_until_mono, now + delay)
            if self.current_interval <= 0:
                self.current_interval = min(self.max_interval, 0.25)
            else:
                self.current_interval = min(self.max_interval, round(self.current_interval * 2.0, 4))
            self._consecutive_success = 0
            self.rate_limit_hits += 1
            return max(0.0, self._cooldown_until_mono - now)

    def record_success(self) -> None:
        with self._lock:
            self._consecutive_success += 1
            if self._consecutive_success >= 10:
                self._consecutive_success = 0
                self.current_interval = max(
                    self.base_interval,
                    round(self.current_interval * 0.85, 4),
                )

    def wait_turn(
        self,
        cancelled_fn: Callable[[], bool],
        on_cooldown_tick: Callable[[bool, float], None] | None = None,
    ) -> bool:
        """Sleep interruptibly until global cooldown and pacing slot elapse."""
        entered_cooldown = False
        last_tick_mono = 0.0
        while True:
            if cancelled_fn():
                if entered_cooldown and on_cooldown_tick is not None:
                    on_cooldown_tick(False, 0.0)
                return False
            with self._lock:
                now = time.monotonic()
                cd_rem = self._cooldown_until_mono - now
                if cd_rem <= 0:
                    slot_wait = self._next_slot_mono - now
                    if slot_wait <= 0:
                        self._next_slot_mono = now + self.current_interval
                        break
                    wait_for = min(0.2, slot_wait)
                else:
                    wait_for = min(0.2, cd_rem)
            if cd_rem > 0:
                entered_cooldown = True
                now_tick = time.monotonic()
                if on_cooldown_tick is not None and now_tick - last_tick_mono >= 1.0:
                    on_cooldown_tick(True, round(cd_rem, 1))
                    last_tick_mono = now_tick
            time.sleep(max(0.005, wait_for))
        if entered_cooldown and on_cooldown_tick is not None:
            on_cooldown_tick(False, 0.0)
        return True


def parse_official_doc(
    doc_id: int,
    api_id: str = "",
    doc_url: str = "",
    mode: str = "auto",  # 'auto' | 'html' | 'api'
) -> dict:
    """
    抓取腾讯云 IM 官方文档并结构化解析为标准数据模型：
    - mode='auto': 优先通过官方 getDocPageDetail 接口拉取结构化正文，若失败或受限优雅回退至原生网页 HTML 抓取；
    - mode='html': 纯净抓取官方原生网页 HTML 解析（防封防限频，不调用动态 CGI 接口）；
    - mode='api': 纯净调用官方 getDocPageDetail 接口（极小数据量快速提取）。
    """
    if not doc_url:
        doc_url = f"https://cloud.tencent.com/document/product/269/{doc_id}"

    text = ""
    title = ""
    overview = ""
    actual_source = "html"

    # 1. 若为 auto 或 api 模式，优先尝试官方 getDocPageDetail 接口（单次快速尝试，遇 429/567 立即交由全局冷却退避）
    detail = None
    if mode in ("auto", "api"):
        try:
            from core.tree_syncer import fetch_doc_detail_api
            detail = fetch_doc_detail_api(doc_id, max_retries=1, raise_on_rate_limit=True)
            if detail and detail.get("body"):
                text = detail.get("body", "")
                title = detail.get("title", "")
                actual_source = "api"
        except urllib.error.HTTPError as e:
            if e.code in (429, 567):
                # Do NOT immediately fall back to HTML during an active rate-limit window,
                # which doubles/quadruples WAF pressure. Let the batch pacer cool down globally.
                raise
            if mode == "api":
                raise RuntimeError(f"动态接口 (getDocPageDetail) 获取失败: {e}") from e
            print(f"[DEBUG] getDocPageDetail fallback to html for {doc_id}: {e}")
        except Exception as e:
            if mode == "api":
                raise RuntimeError(f"动态接口 (getDocPageDetail) 获取失败: {e}") from e
            print(f"[DEBUG] getDocPageDetail fallback to html for {doc_id}: {e}")

    # 2. 若正文仍为空且允许 html 抓取（auto 回退或明确指定 html 模式）
    if not text:
        if mode == "api":
            raise DocFetchError(
                f"动态接口 (getDocPageDetail) 未返回有效文档正文 (doc_id={doc_id})",
                category="parse_error",
                hint="可尝试切换为静态网页抓取 (HTML) 模式",
                retryable=False,
            )

        actual_source = "html"
        req = urllib.request.Request(
            doc_url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                ),
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9",
                "Referer": "https://cloud.tencent.com/document/",
                "Accept-Encoding": "gzip, deflate",
            },
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            raw_bytes = resp.read()
            try:
                decompressed = gzip.decompress(raw_bytes)
            except Exception:
                decompressed = raw_bytes
            text = decompressed.decode("utf-8", errors="ignore")
        if not text.strip():
            raise DocFetchError(
                f"官方文档页面正文为空 (doc_id={doc_id})",
                category="parse_error",
                hint="可尝试切换为动态接口 (API) 模式重试",
                retryable=False,
            )

    # 3. 提取/补充标题
    if not title:
        title_m = re.search(r"<h[1-2][^>]*>(.*?)</h[1-2]>", text, re.DOTALL)
        title = html.unescape(re.sub(r"<[^>]+>", "", title_m.group(1))).strip() if title_m else ""

    # 4. 提取功能说明 (真实正文内容，逐项解析)
    desc_m = re.search(r"<h[1-6][^>]*>(?:(?!</h[1-6]>).)*?(?:功能说明|接口说明|接口描述).*?</h[1-6]>(.*?)(?:<h[1-6]|\Z)", text, re.DOTALL)
    if desc_m:
        d = re.sub(r"</?(p|div|br|li|ul|ol)[^>]*>", "\n", desc_m.group(1))
        d_clean = html.unescape(re.sub(r"<[^>]+>", " ", d)).strip()
        raw_lines = [
            re.sub(r"^[•\-\*\s]+", "", line.strip())
            for line in d_clean.split("\n")
            if line.strip()
            and not line.strip().startswith("!function")
            and line.strip() not in ("功能说明", "接口说明", "接口描述")
            and not line.strip().startswith(("以下视频", "﻿"))
        ]
        merged_lines = []
        skip_next = False
        for idx, line in enumerate(raw_lines):
            if skip_next:
                skip_next = False
                continue
            if line in ("注意", "注意：", "说明", "说明：", "提示", "提示：") and idx + 1 < len(raw_lines):
                tag = line.rstrip("：:")
                merged_lines.append(f"{tag}：{raw_lines[idx + 1].lstrip('：:')}")
                skip_next = True
            else:
                merged_lines.append(line)
        overview = "\n".join(merged_lines)

    # 兜底：若正文中无功能说明标题，使用 API description 作为备用
    if not overview and detail and detail.get("description"):
        overview = detail.get("description", "")

    # 3. 频率限制
    rate_limit = ""
    rate_m = re.search(r"<h[1-6][^>]*>(?:(?!</h[1-6]>).)*?(?:频率|限频|最高调用).*?</h[1-6]>(.*?)(?:<h[1-6]|\Z)", text, re.DOTALL)
    if rate_m:
        r_clean = html.unescape(re.sub(r"<[^>]+>", " ", rate_m.group(1))).strip()
        rate_limit = " ".join(r_clean.split())

    # 4. 遍历文档节点序列：Heading、Table、Pre Code
    elem_pattern = re.compile(
        r"(<h[2-5][^>]*>(.*?)</h[2-5]>)|(<table[^>]*>(.*?)</table>)|(<pre[^>]*>(.*?)</pre>)",
        re.DOTALL,
    )

    current_major_section = ""
    current_sub_heading = ""
    url_sample = ""
    url_params = []
    req_fields = []
    resp_fields = []
    err_codes = []
    req_examples = []
    resp_examples = []
    callbacks = []
    notes = []
    last_pre_end = 0

    for m in elem_pattern.finditer(text):
        if m.group(1):
            h_text = html.unescape(re.sub(r"<[^>]+>", "", m.group(2))).strip()
            current_sub_heading = h_text
            if any(k in h_text for k in [
                "请求包", "请求示例", "请求 URL", "请求参数", "最高调用频率",
                "功能说明", "应答包", "错误码", "回调", "输入参数", "输出参数",
                "输入示例", "输出示例", "示例"
            ]):
                current_major_section = h_text
        elif m.group(3):
            # 表格解析
            tbl_html = m.group(4)
            rows = re.findall(r"<tr[^>]*>(.*?)</tr>", tbl_html, re.DOTALL)
            if not rows:
                continue

            headers = []
            parsed_rows = []
            for r_idx, row in enumerate(rows):
                cells = re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", row, re.DOTALL)
                clean_cells = [
                    html.unescape(re.sub(r"<[^>]+>", "", c)).strip().replace("\n", " ")
                    for c in cells
                ]
                if r_idx == 0:
                    headers = clean_cells
                else:
                    if len(clean_cells) == len(headers):
                        parsed_rows.append(dict(zip(headers, clean_cells)))
                    else:
                        parsed_rows.append({f"col_{i}": c for i, c in enumerate(clean_cells)})

            def get_cell(row_dict, *aliases):
                for a in aliases:
                    if a in row_dict and row_dict[a] is not None:
                        val = str(row_dict[a]).strip()
                        if val:
                            return val
                for k, v in row_dict.items():
                    for a in aliases:
                        if a in k and v is not None:
                            val = str(v).strip()
                            if val:
                                return val
                return ""

            h_str = " ".join(headers)
            heading_ctx = f"{current_major_section} {current_sub_heading}"

            has_err = any(k in h_str for k in ["错误码", "ErrorCode", "code", "Code"])
            has_field = any(k in h_str for k in ["字段", "参数", "属性名", "名称", "Field", "Name", "key"])
            has_type = any(k in h_str for k in ["类型", "数据类型", "Type"])
            has_req = any(k in h_str for k in ["属性", "必填", "必选", "是否必填", "Required"])

            if has_err:
                for r in parsed_rows:
                    code = get_cell(r, "错误码", "ErrorCode", "code")
                    desc = get_cell(r, "含义说明", "描述", "说明", "含义")
                    sol = get_cell(r, "处理建议", "解决建议", "排查建议", "建议")
                    if code and code != "错误码":
                        err_codes.append({"code": code, "description": desc, "solution": sol})
            elif ("URL" in heading_ctx or "请求参数" in heading_ctx or "参数说明" in heading_ctx) and not has_type and (len(headers) <= 2 or "参数" in h_str):
                for r in parsed_rows:
                    name = get_cell(r, "参数", "参数名", "字段", "字段名")
                    desc = get_cell(r, "说明", "描述", "含义")
                    if name and name not in ("参数", "字段", "参数名", "字段名"):
                        url_params.append({"name": name, "description": desc})
            elif has_field or has_type:
                is_resp = any(k in heading_ctx for k in ["输出参数", "输出", "应答", "回包", "返回", "响应", "Response", "response"])
                is_req = any(k in heading_ctx for k in ["输入参数", "输入", "请求包", "请求字段", "请求参数", "Request", "request"])

                if is_resp or (not is_req and not has_req and len(req_fields) > 0):
                    for r in parsed_rows:
                        name = get_cell(r, "字段名", "字段", "参数名", "参数", "属性名", "名称", "参数名称")
                        typ = get_cell(r, "类型", "数据类型", "Type")
                        desc = get_cell(r, "说明", "描述", "含义", "含义说明")
                        if name and name not in ("字段", "字段名", "参数", "参数名", "参数名称"):
                            clean_name = name[:-2] if name.endswith(".N") else name
                            resp_fields.append({"name": clean_name, "type": typ, "description": desc})
                else:
                    for r in parsed_rows:
                        name = get_cell(r, "字段名", "字段", "参数名", "参数", "属性名", "名称", "参数名称")
                        typ = get_cell(r, "类型", "数据类型", "Type")
                        req_val = get_cell(r, "必填", "是否必填", "属性", "必选", "Required")
                        desc = get_cell(r, "说明", "描述", "含义", "含义说明")
                        if req_val in ("是", "true", "True", "Y", "YES"):
                            req_val = "必填"
                        elif req_val in ("否", "false", "False", "N", "NO"):
                            req_val = "选填"
                        if name in ("Action", "Version", "Region") or "公共参数" in desc:
                            req_val = "公共参数"
                        if name and name not in ("字段", "字段名", "参数", "参数名", "参数名称"):
                            clean_name = name[:-2] if name.endswith(".N") else name
                            field_item: dict[str, Any] = {"name": clean_name, "type": typ, "required": req_val, "description": desc}
                            if name != clean_name:
                                field_item["aliases"] = [name]
                            req_fields.append(field_item)
        elif m.group(5):
            # Pre 代码块
            pr_html = m.group(6)
            p_clean = re.sub(r"</?(div|p|br|li|tr)[^>]*>", "\n", pr_html)
            clean = html.unescape(re.sub(r"<[^>]+>", "", p_clean)).strip()
            if not clean:
                continue

            # 智能提取当前代码块的所属场景标题（分析与上一个代码块之间的文本）
            pre_start = m.start()
            between = text[last_pre_end:pre_start]
            last_pre_end = m.end()

            candidate_tags = re.findall(r"<(h[2-6]|b|strong)[^>]*>(.*?)</\1>", between, re.DOTALL)
            context_title = ""
            for tag_name, content in candidate_tags:
                clean_t = html.unescape(re.sub(r"<[^>]+>", "", content)).strip()
                clean_t = re.sub(r"^[0-9一二三四五六七八九十\.\、\s\-\*]+", "", clean_t).strip().rstrip("：:")
                # 排除通用章节和提示性标题
                if (
                    clean_t
                    and len(clean_t) <= 80
                    and clean_t not in (
                        "注意", "说明", "提示", "请求包示例", "请求包", "应答包",
                        "应答包示例", "JSON", "HTTP", "请求 URL 示例", "请求参数说明",
                        "请求频率限制", "请求包字段说明", "适用的群组类型", "功能说明",
                        "接口调用说明", "参数说明", "示例说明", "回包字段说明", "返回结果",
                        "调用频率限制", "最高调用频率", "频率限制", "调用频率"
                    )
                    and not clean_t.startswith(("http", "https", "curl", "{", "["))
                ):
                    context_title = clean_t

            ctx = f"{current_major_section} {current_sub_heading}"
            is_resp_block = (
                any(k in ctx for k in ["输出示例", "输出", "应答", "回包", "返回", "Response", "response"])
                or "\"Response\":" in clean or "'Response':" in clean
                or "\"RequestId\":" in clean or "'RequestId':" in clean
                or any(k in clean for k in ("ActionStatus", "ErrorCode", "ErrorInfo"))
            ) and not any(k in current_sub_heading for k in ["输入示例", "输入参数", "请求包", "请求示例"])

            if is_resp_block:
                title_ex = context_title or (
                    current_sub_heading if any(k in current_sub_heading for k in ["输出", "应答", "回包"]) else "官方输出示例"
                )
                if not context_title:
                    if "FAIL" in clean or ("ErrorCode" in clean and '"ErrorCode": 0' not in clean):
                        title_ex = "失败应答示例"
                    elif "OK" in clean or '"ErrorCode": 0' in clean or '"RequestId":' in clean:
                        title_ex = "成功应答示例"
                resp_examples.append({
                    "title": title_ex,
                    "content": clean,
                    "clean_json": clean_json_str(clean)
                })
            else:
                if clean.startswith("http") and "?" in clean:
                    url_sample = clean
                    body_from_url = parse_url_to_body(clean)
                    if body_from_url:
                        req_examples.append({
                            "title": context_title or current_sub_heading or "官方基础请求参数",
                            "content": clean,
                            "clean_json": json.dumps(body_from_url, ensure_ascii=False, indent=2)
                        })
                else:
                    title_ex = context_title or (
                        current_sub_heading if current_sub_heading not in ("请求包示例", "请求包", "输入示例") else f"示例 {len(req_examples) + 1}"
                    )
                    req_examples.append({
                        "title": title_ex,
                        "content": clean,
                        "clean_json": clean_json_str(clean)
                    })

    # 提取回调列表
    cb_m = re.search(r"<h[1-6][^>]*>(?:(?!</h[1-6]>).)*?(?:回调).*?</h[1-6]>(.*?)(?:<h[1-6]|\Z)", text, re.DOTALL)
    if cb_m:
        cb_links = re.findall(r"<a[^>]*>(.*?)</a>", cb_m.group(1))
        for cl in cb_links:
            clean_l = html.unescape(re.sub(r"<[^>]+>", "", cl)).strip()
            if clean_l and "回调" in clean_l and clean_l not in callbacks:
                callbacks.append(clean_l)

    return {
        "doc_id": doc_id,
        "api_id": api_id,
        "title": title,
        "doc_url": doc_url,
        "sync_time": get_current_time_str(),
        "status": "synced",
        "source_mode": actual_source,  # 'html' | 'api'
        "requested_mode": mode,        # 'auto' | 'html' | 'api'
        "overview": overview,
        "rate_limit": rate_limit,
        "request_url_sample": url_sample,
        "url_params": url_params,
        "request_body_fields": req_fields,
        "request_examples": req_examples,
        "response_body_fields": resp_fields,
        "response_examples": resp_examples,
        "error_codes": err_codes,
        "callbacks": callbacks,
        "notes": notes,
    }


def save_doc(doc_data: dict) -> str:
    doc_id = doc_data.get("doc_id")
    if not doc_id:
        raise ValueError("Missing doc_id in doc_data")
    filepath = get_doc_path(doc_id)
    atomic_write_json(filepath, doc_data, mode=0o600)
    return filepath


def get_doc_by_id(doc_id: int) -> Optional[dict]:
    candidates = (
        get_doc_path(doc_id),
        os.path.join(str(package_docs_dir()), f"{doc_id}.json"),
    )
    for filepath in candidates:
        if not os.path.exists(filepath):
            continue
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            continue
    return None


class DocSyncManager:
    """官方文档同步管理器。

    文档正文继续是可重建的文件缓存；同步任务本身使用 ``sync_jobs`` 保存
    任务句柄、租约、进度和取消标志。因此两个 Uvicorn 进程查询到的是同一
    状态，进程重启后也不会把另一个进程的任务误报成空闲。
    """

    KIND = "docs_batch"

    def __init__(self, task_manager: SyncTaskManager | None = None):
        self._task_manager = task_manager or SyncTaskManager(persistent=True)
        self._owner_id = "local"

    @classmethod
    def _kind_for_service(cls, service: str | None = None) -> str:
        clean = str(service or "").strip().lower()
        if clean and clean != "all":
            return f"{cls.KIND}:{clean}"
        return cls.KIND

    @staticmethod
    def _empty_status(service: str | None = None) -> dict[str, Any]:
        return {
            "task_id": None,
            "status": "IDLE",
            "is_running": False,
            "mode": "auto",
            "service": service or None,
            "concurrency": 2,
            "total": 0,
            "completed": 0,
            "success_count": 0,
            "skipped_count": 0,
            "retried_count": 0,
            "error_count": 0,
            "rate_limit_hits": 0,
            "is_cooling_down": False,
            "cooldown_sec": 0.0,
            "percent": 0,
            "current_name": "",
            "current_doc_id": 0,
            "start_time": None,
            "end_time": None,
            "error_summary": {},
            "failed_api_ids": [],
            "errors": [],
            "cancel_requested": False,
        }

    def get_status(
        self,
        *,
        service: str | None = None,
        owner_id: str | None = None,
        issuer: str = "",
        tenant_id: str = "",
        is_admin: bool | None = None,
    ) -> dict[str, Any]:
        resolved_owner = self._owner_id if owner_id is None else owner_id
        resolved_admin = bool(is_admin) if is_admin is not None else (owner_id is None and not issuer and not tenant_id)
        kind = self._kind_for_service(service)
        durable = self._task_manager.get_status(
            kind,
            owner_id=resolved_owner,
            issuer=issuer,
            tenant_id=tenant_id,
            is_admin=resolved_admin,
        )
        if not durable.get("task_id"):
            return self._empty_status(service=service)
        progress = durable.get("progress") or {}
        is_running = bool(durable.get("is_running"))
        final_result = durable.get("result") if (not is_running and isinstance(durable.get("result"), dict)) else None
        source = final_result if final_result is not None else progress
        return {
            "task_id": durable.get("task_id"),
            "status": durable.get("status"),
            "is_running": is_running,
            "mode": source.get("mode") or progress.get("mode") or "auto",
            "service": source.get("service") or progress.get("service") or service,
            "concurrency": int(source.get("concurrency") or progress.get("concurrency") or 2),
            "total": int(source.get("total") or progress.get("total") or 0),
            "completed": int(source.get("completed") or progress.get("completed") or 0),
            "success_count": int(source.get("success_count") or progress.get("success_count") or 0),
            "skipped_count": int(source.get("skipped_count") or progress.get("skipped_count") or 0),
            "retried_count": int(source.get("retried_count") or progress.get("retried_count") or 0),
            "error_count": int(source.get("error_count") or progress.get("error_count") or 0),
            "rate_limit_hits": int(source.get("rate_limit_hits") or progress.get("rate_limit_hits") or 0),
            "is_cooling_down": bool(is_running and progress.get("is_cooling_down")),
            "cooldown_sec": float(progress.get("cooldown_sec") or 0.0) if is_running else 0.0,
            "percent": int(source.get("percent") or progress.get("percent") or 0),
            "current_name": source.get("current_name") or progress.get("current_name") or "",
            "current_doc_id": source.get("current_doc_id") or progress.get("current_doc_id") or 0,
            "start_time": source.get("start_time") or progress.get("start_time") or durable.get("started_at"),
            "end_time": source.get("end_time") or progress.get("end_time") or durable.get("finished_at"),
            "error_summary": dict(source.get("error_summary") or progress.get("error_summary") or {}),
            "failed_api_ids": list(source.get("failed_api_ids") or progress.get("failed_api_ids") or []),
            "errors": list(source.get("errors") or progress.get("errors") or []),
            "cancel_requested": bool(
                durable.get("cancel_requested")
                or progress.get("cancel_requested")
            ),
            "result": durable.get("result"),
            "error": durable.get("error"),
            "attempt": int(durable.get("attempt") or 0),
        }

    def get_doc_for_api(self, api_meta: dict) -> dict:
        """读取本地文档缓存，未同步时返回可用的参数骨架。"""

        doc_id = api_meta.get("doc_id")
        api_id = str(api_meta.get("api_id") or "")
        name = api_meta.get("name", "")
        doc_url = api_meta.get("doc_url", "")
        desc = api_meta.get("description", "")
        sample_payload = api_meta.get("sample_payload", {})
        fields = api_meta.get("fields", [])

        if doc_id:
            saved = get_doc_by_id(doc_id)
            if saved:
                saved["api_id"] = api_id
                return saved

        req_fields = [
            {
                "name": f.get("name"),
                "type": f.get("type", "string"),
                "required": "必填" if f.get("required") else "选填",
                "description": f.get("help_text") or f.get("label") or "",
            }
            for f in fields
        ]
        req_examples = []
        if sample_payload:
            payload_str = json.dumps(sample_payload, ensure_ascii=False, indent=2)
            req_examples.append({
                "title": "官方基础示例",
                "content": payload_str,
                "clean_json": payload_str,
            })

        service_type = api_meta.get("service_type", "im") or "im"
        raw_proto = str(api_meta.get("protocol_id") or api_meta.get("protocol") or "").strip().lower()
        proto_id = {
            "openapi": "openapi_http",
            "openapi_http": "openapi_http",
            "custom_http_rpc": "openapi_http",
            "rest": "tc_im_v4",
            "tc_im_v4": "tc_im_v4",
            "api3": "tc_api3",
            "tc_api3": "tc_api3",
            "aliyun": "aliyun_acs3",
            "aliyun_acs3": "aliyun_acs3",
        }.get(raw_proto) or ("tc_im_v4" if service_type == "im" else "tc_api3")

        if proto_id == "openapi_http":
            import re

            http_method = str(api_meta.get("http_method") or "POST").strip().upper() or "POST"
            raw_path = str(api_meta.get("path_template") or api_meta.get("command") or "/").strip()
            if " " in raw_path and not raw_path.startswith("/"):
                raw_path = raw_path.split(" ", 1)[1].strip()
            if not raw_path.startswith("/"):
                raw_path = "/" + raw_path
            endpoint = str(api_meta.get("endpoint") or "").strip().rstrip("/")
            param_locations = dict(api_meta.get("param_locations") or {})
            template_vars = set(re.findall(r"\{([^{}]+)\}", raw_path))
            bodyless_method = http_method in {"GET", "HEAD", "OPTIONS", "DELETE"}

            url_params = []
            seen_param_names: set[str] = set()
            openapi_body_fields = []

            for f in fields:
                fname = f.get("name") or ""
                loc = str(param_locations.get(fname) or f.get("location") or "").lower()
                if not loc:
                    if fname in template_vars:
                        loc = "path"
                    elif bodyless_method:
                        loc = "query"
                    else:
                        loc = "body"
                if loc in {"path", "query", "header", "cookie"}:
                    seen_param_names.add(fname)
                    req_tag = "必填" if (f.get("required") or loc == "path") else "选填"
                    desc_text = f.get("help_text") or f.get("label") or ""
                    enum_vals = f.get("enum")
                    if isinstance(enum_vals, list) and enum_vals:
                        desc_text = f"{desc_text}（可选值: {', '.join(str(x) for x in enum_vals)}）".strip()
                    url_params.append({
                        "name": fname,
                        "description": f"[{loc.upper()} · {req_tag}] {desc_text}".strip(),
                    })
                else:
                    desc_text = f.get("help_text") or f.get("label") or ""
                    enum_vals = f.get("enum")
                    if isinstance(enum_vals, list) and enum_vals:
                        desc_text = f"{desc_text}（可选值: {', '.join(str(x) for x in enum_vals)}）".strip()
                    openapi_body_fields.append({
                        "name": fname,
                        "type": f.get("type", "string"),
                        "required": "必填" if f.get("required") else "选填",
                        "description": desc_text,
                    })

            if not openapi_body_fields and api_meta.get("request_body_mode") == "binary":
                openapi_body_fields.append({
                    "name": "<binary>",
                    "type": "binary",
                    "required": "必填",
                    "description": f"二进制文件流（{api_meta.get('request_content_type') or 'application/octet-stream'}）",
                })
            elif not openapi_body_fields and api_meta.get("request_body_schema_type") == "array":
                openapi_body_fields.append({
                    "name": "<array>",
                    "type": "array",
                    "required": "必填",
                    "description": f"JSON 数组请求体（{api_meta.get('request_content_type') or 'application/json'}）",
                })

            for tv in template_vars:
                if tv not in seen_param_names:
                    url_params.insert(0, {
                        "name": tv,
                        "description": f"[PATH · 必填] URL 路径参数 {{{tv}}}",
                    })

            openapi_req_examples = []
            example_source = api_meta.get("request_body_sample") if api_meta.get("request_body_sample") is not None else sample_payload
            if example_source:
                payload_str = (
                    example_source
                    if isinstance(example_source, str)
                    else json.dumps(example_source, ensure_ascii=False, indent=2)
                )
                openapi_req_examples.append({
                    "title": f"OpenAPI 请求示例（{api_meta.get('request_content_type') or 'JSON'}）",
                    "content": payload_str,
                    "clean_json": payload_str if not isinstance(example_source, str) else "",
                })

            response_specs = api_meta.get("response_specs") or []
            openapi_resp_fields = []
            openapi_resp_examples = []
            declared_error_codes = []

            primary_resp = next(
                (rs for rs in response_specs if isinstance(rs, dict) and str(rs.get("status_code") or "").startswith("2")),
                next((rs for rs in response_specs if isinstance(rs, dict) and str(rs.get("status_code") or "") == "default"), None),
            )
            if isinstance(primary_resp, dict):
                for rf in primary_resp.get("fields") or []:
                    if not isinstance(rf, dict):
                        continue
                    openapi_resp_fields.append({
                        "name": rf.get("name", ""),
                        "type": rf.get("type", "string"),
                        "required": "必填" if rf.get("required") else "选填",
                        "description": rf.get("help_text") or rf.get("label") or "",
                    })

            for rs in response_specs:
                if not isinstance(rs, dict):
                    continue
                r_code = str(rs.get("status_code") or "").strip()
                r_desc = str(rs.get("description") or "").strip()
                r_sample = rs.get("sample")
                if r_sample is not None:
                    sample_str = (
                        r_sample
                        if isinstance(r_sample, str)
                        else json.dumps(r_sample, ensure_ascii=False, indent=2)
                    )
                    openapi_resp_examples.append({
                        "title": f"HTTP {r_code}" + (f" · {r_desc}" if r_desc else ""),
                        "content": sample_str,
                        "clean_json": sample_str if not isinstance(r_sample, str) else "",
                    })
                if r_code and not r_code.startswith("2"):
                    declared_error_codes.append({
                        "code": r_code,
                        "description": r_desc or f"HTTP {r_code}",
                        "solution": "请核对请求参数、鉴权配置或服务端返回详情",
                    })

            fallback_error_codes = [
                {"code": "200 / 201 / 204", "description": "HTTP 请求成功", "solution": "目标服务已正常返回结果"},
                {"code": "400", "description": "Bad Request（请求参数或格式错误）", "solution": "核对 Path / Query 参数与 JSON Body 字段类型"},
                {"code": "401 / 403", "description": "Unauthorized / Forbidden（鉴权失败或无权限）", "solution": "检查当前服务环境的鉴权配置（Bearer / API Key / Basic / Headers）"},
                {"code": "404", "description": "Not Found（接口路径或资源不存在）", "solution": "核对环境 Base URL、路径模板与 Path 参数取值"},
                {"code": "422", "description": "Unprocessable Entity（语义校验未通过）", "solution": "检查目标服务端返回体中的字段校验错误详情"},
                {"code": "429", "description": "Too Many Requests（触发目标服务限流）", "solution": "降低并发或稍后重试"},
                {"code": "500 / 502 / 504", "description": "服务端内部异常或网关超时", "solution": "查看目标服务日志或确认网络连通性"},
            ]

            return {
                "doc_id": doc_id or 0,
                "api_id": api_id,
                "title": name,
                "doc_url": doc_url,
                "sync_time": "OpenAPI Schema",
                "status": "synced",
                "source_mode": "openapi",
                "overview": desc,
                "rate_limit": "",
                "request_url_sample": f"{http_method} {endpoint}{raw_path}".strip(),
                "url_params": url_params,
                "request_body_fields": openapi_body_fields,
                "request_examples": openapi_req_examples,
                "response_body_fields": openapi_resp_fields,
                "response_examples": openapi_resp_examples,
                "error_codes": declared_error_codes or fallback_error_codes,
                "callbacks": [],
                "notes": [],
            }

        if proto_id == "aliyun_acs3":
            http_method = str(api_meta.get("http_method") or "POST").strip().upper() or "POST"
            raw_path = str(api_meta.get("path_template") or "/").strip()
            if not raw_path.startswith("/"):
                raw_path = "/" + raw_path
            endpoint = str(api_meta.get("endpoint") or f"{service_type}.aliyuncs.com").strip().rstrip("/")
            action_name = api_meta.get("action") or api_meta.get("command") or ""
            version_val = api_meta.get("version") or ""
            acs_url_params = [
                {"name": "x-acs-action", "description": f"阿里云接口 Action 名称 (如 {action_name})"},
                {"name": "x-acs-version", "description": f"阿里云 API 版本号 (如 {version_val})"},
                {"name": "x-acs-date", "description": "UTC 时间戳 (YYYY-MM-DDTHH:MM:SSZ)"},
                {"name": "x-acs-signature-nonce", "description": "防重放随机唯一字符串"},
                {"name": "x-acs-content-sha256", "description": "请求体 SHA-256 小写摘要"},
                {"name": "Authorization", "description": "ACS3-HMAC-SHA256 签名串（含 Credential/SignedHeaders/Signature）"},
            ]
            param_locations = dict(api_meta.get("param_locations") or {})
            acs_body_fields = []
            for f in fields:
                fname = f.get("name") or ""
                loc = str(param_locations.get(fname) or f.get("location") or "").lower()
                if loc in {"path", "query", "header"}:
                    acs_url_params.append({
                        "name": fname,
                        "description": f"[{loc.upper()}] {f.get('help_text') or f.get('label') or ''}".strip(),
                    })
                else:
                    acs_body_fields.append({
                        "name": fname,
                        "type": f.get("type", "string"),
                        "required": "必填" if f.get("required") else "选填",
                        "description": f.get("help_text") or f.get("label") or "",
                    })
            return {
                "doc_id": doc_id or 0,
                "api_id": api_id,
                "title": name,
                "doc_url": doc_url,
                "sync_time": "Aliyun OpenAPI Meta",
                "status": "synced",
                "source_mode": "aliyun_acs3",
                "overview": desc,
                "rate_limit": "",
                "request_url_sample": f"{http_method} https://{endpoint}{raw_path}".strip(),
                "url_params": acs_url_params,
                "request_body_fields": acs_body_fields,
                "request_examples": req_examples,
                "response_body_fields": [
                    {"name": "RequestId", "type": "String", "description": "阿里云唯一请求 ID，用于工单与日志排查"},
                ],
                "response_examples": [{
                    "title": "标准阿里云 ACS3 成功响应示例",
                    "content": '{\n  "RequestId": "4C467B38-3910-447D-87BC-AC049166F216"\n}',
                    "clean_json": '{\n  "RequestId": "4C467B38-3910-447D-87BC-AC049166F216"\n}',
                }],
                "error_codes": [
                    {"code": "Throttling / Throttling.User", "description": "触发阿里云接口流控限流", "solution": "降低并发或开启退避重试"},
                    {"code": "InvalidAccessKeyId.NotFound", "description": "AccessKeyId 不存在或已禁用", "solution": "核对阿里云凭据档案配置"},
                    {"code": "SignatureDoesNotMatch", "description": "ACS3-HMAC-SHA256 签名不匹配", "solution": "检查 AccessKeySecret、Endpoint 与参数编码"},
                    {"code": "Forbidden.RAM", "description": "RAM 子账号缺少对应接口授权策略", "solution": "在阿里云 RAM 控制台授予所需 Action 权限"},
                ],
                "callbacks": [],
                "notes": [],
            }

        if proto_id == "tc_im_v4":
            default_url_params = [
                {"name": "sdkappid", "description": "创建应用时分配的 SDKAppID"},
                {"name": "identifier", "description": "必须为 App 管理员账号"},
                {"name": "usersig", "description": "管理员 UserSig 签名"},
                {"name": "random", "description": "32位无符号整数随机数"},
                {"name": "contenttype", "description": "固定为 json"},
            ]
            default_resp_fields = [
                {"name": "ActionStatus", "type": "String", "description": "请求处理结果：OK 或 FAIL"},
                {"name": "ErrorCode", "type": "Integer", "description": "错误码：0为成功，非0为失败"},
                {"name": "ErrorInfo", "type": "String", "description": "详细错误信息"},
            ]
            default_resp_examples = [{
                "title": "标准成功响应",
                "content": '{\n  "ActionStatus": "OK",\n  "ErrorCode": 0,\n  "ErrorInfo": ""\n}',
                "clean_json": '{\n  "ActionStatus": "OK",\n  "ErrorCode": 0,\n  "ErrorInfo": ""\n}',
            }]
            default_err_codes = [
                {"code": "0", "description": "操作成功", "solution": "无需处理"},
                {"code": "60002", "description": "UserSig 签名过期或无效", "solution": "请重新生成管理员 UserSig"},
                {"code": "70001", "description": "SecretKey 不匹配或应用未配置", "solution": "核对控制台密钥配置"},
                {"code": "90001", "description": "请求频率超限 (触发 QPS 限制)", "solution": "降低调用速率或联系腾讯云提频"},
            ]
        else:
            from .service_registry import default_version_for_service

            action_name = api_meta.get("action") or api_meta.get("command") or ""
            version_val = api_meta.get("version") or default_version_for_service(
                api_meta.get("service_name") or api_meta.get("service_type")
            )
            default_url_params = [
                {"name": "X-TC-Action", "description": f"接口 Action 名称 (如 {action_name})"},
                {"name": "X-TC-Version", "description": f"接口版本号 (如 {version_val})"},
                {"name": "X-TC-Timestamp", "description": "当前 UNIX 时间戳 (秒)"},
                {"name": "Authorization", "description": "TC3-HMAC-SHA256 签名凭据串"},
                {"name": "X-TC-Region", "description": "地域参数 (如 ap-guangzhou)"},
            ]
            default_resp_fields = [
                {"name": "Response.RequestId", "type": "String", "description": "唯一请求 ID，每次请求都会返回"},
                {"name": "Response.Error", "type": "Object", "description": "调用失败时的错误信息对象"},
                {"name": "Response.Error.Code", "type": "String", "description": "错误码，如 FailedOperation"},
                {"name": "Response.Error.Message", "type": "String", "description": "错误信息描述"},
            ]
            default_resp_examples = [{
                "title": "标准 API 3.0 成功响应示例",
                "content": '{\n  "Response": {\n    "RequestId": "d98129a0-8113-41c3-bb02-c322b918731f"\n  }\n}',
                "clean_json": '{\n  "Response": {\n    "RequestId": "d98129a0-8113-41c3-bb02-c322b918731f"\n  }\n}',
            }]
            default_err_codes = [
                {"code": "InvalidParameter", "description": "参数错误，请检查入参类型与取值", "solution": "核对入参字段"},
                {"code": "AuthFailure.SignatureFailure", "description": "签名失败，SecretId 或 SecretKey 不匹配", "solution": "检查环境配置中的 API 3.0 密钥"},
                {"code": "RequestLimitExceeded", "description": "请求频次超限 (触发 QPS 限制)", "solution": "降低并发频率或申请提频"},
            ]

        return {
            "doc_id": doc_id or 0,
            "api_id": api_id,
            "title": name,
            "doc_url": doc_url,
            "sync_time": None,
            "status": "not_synced",
            "overview": desc,
            "rate_limit": "",
            "request_url_sample": "",
            "url_params": default_url_params,
            "request_body_fields": req_fields,
            "request_examples": req_examples,
            "response_body_fields": default_resp_fields,
            "response_examples": default_resp_examples,
            "error_codes": default_err_codes,
            "callbacks": [],
            "notes": [],
        }

    def sync_single(
        self,
        doc_id: int,
        api_id: str = "",
        doc_url: str = "",
        mode: str = "auto",
    ) -> dict:
        parsed = parse_official_doc(doc_id, api_id, doc_url, mode=mode)
        save_doc(parsed)
        return parsed

    def start_batch_sync(
        self,
        apis_list: list[dict],
        force: bool = False,
        mode: str = "auto",
        *,
        service: str | None = None,
        concurrency: int = 2,
        max_item_retries: int = 3,
        base_interval_sec: float | None = None,
        owner_id: str | None = None,
        issuer: str = "",
        tenant_id: str = "",
        is_admin: bool | None = None,
    ) -> dict:
        total_items = len(apis_list)
        eff_concurrency = max(1, min(3, int(concurrency or 2)))
        eff_retries = max(0, min(5, int(max_item_retries)))
        if base_interval_sec is None:
            eff_interval = 0.45 if eff_concurrency == 1 else (0.35 if eff_concurrency == 2 else 0.25)
        else:
            eff_interval = max(0.0, float(base_interval_sec))
        kind = self._kind_for_service(service)

        initial_progress: dict[str, Any] = {
            "total": total_items,
            "mode": mode,
            "service": str(service or "").strip().lower() or None,
            "concurrency": eff_concurrency,
            "completed": 0,
            "success_count": 0,
            "skipped_count": 0,
            "retried_count": 0,
            "error_count": 0,
            "rate_limit_hits": 0,
            "is_cooling_down": False,
            "cooldown_sec": 0.0,
            "percent": 0,
            "current_name": "准备中...",
            "current_doc_id": 0,
            "start_time": get_current_time_str(),
            "end_time": None,
            "error_summary": {},
            "failed_api_ids": [],
            "errors": [],
            "cancel_requested": False,
        }

        def operation_factory(task_id: str):
            def operation() -> dict[str, Any]:
                progress_lock = threading.Lock()
                pacer = _AdaptiveDocPacer(base_interval=eff_interval, max_interval=2.0)
                state: dict[str, Any] = dict(initial_progress)
                state["errors"] = []
                state["error_summary"] = {}
                state["failed_api_ids"] = []

                def publish() -> None:
                    with progress_lock:
                        snapshot = dict(state)
                        # Keep live progress_json well under the 64 KiB cap; full errors
                        # (up to 500) and all failed_api_ids are persisted in terminal result.
                        snapshot["errors"] = list(state["errors"][-40:])
                        snapshot["failed_api_ids"] = list(state["failed_api_ids"][-200:])
                        snapshot["error_summary"] = dict(state["error_summary"])
                    self._task_manager.update_progress(task_id, snapshot)

                def cancelled() -> bool:
                    return self._task_manager.is_cancel_requested(task_id)

                def on_cooldown_tick(cooling: bool, rem_sec: float) -> None:
                    with progress_lock:
                        state["is_cooling_down"] = cooling
                        state["cooldown_sec"] = rem_sec
                        state["rate_limit_hits"] = pacer.rate_limit_hits
                    publish()

                publish()

                def process_item(item: dict[str, Any]) -> None:
                    if cancelled():
                        return
                    doc_id = item.get("doc_id")
                    api_id = str(item.get("api_id") or "")
                    name = str(item.get("name") or api_id)
                    doc_url = str(item.get("doc_url") or "")
                    service_type = str(item.get("service_type") or service or "").strip().lower()
                    if not doc_id:
                        with progress_lock:
                            state["completed"] += 1
                            state["skipped_count"] += 1
                            state["percent"] = int(
                                state["completed"] / total_items * 100
                            ) if total_items else 100
                        publish()
                        return

                    if not force and get_existing_doc_path(doc_id):
                        with progress_lock:
                            state["completed"] += 1
                            state["success_count"] += 1
                            state["skipped_count"] += 1
                            state["current_name"] = f"{name} (已跳过本地已有)"
                            state["current_doc_id"] = doc_id
                            state["percent"] = int(
                                state["completed"] / total_items * 100
                            ) if total_items else 100
                        publish()
                        return

                    with progress_lock:
                        state["current_name"] = name
                        state["current_doc_id"] = doc_id
                    publish()

                    last_err_info: dict[str, Any] | None = None
                    attempts_used = 0
                    succeeded = False

                    for attempt in range(eff_retries + 1):
                        if cancelled():
                            return
                        if not pacer.wait_turn(cancelled, on_cooldown_tick=on_cooldown_tick):
                            return
                        attempts_used = attempt + 1
                        try:
                            parsed = parse_official_doc(
                                doc_id,
                                api_id,
                                doc_url,
                                mode=mode,
                            )
                            save_doc(parsed)
                            pacer.record_success()
                            succeeded = True
                            break
                        except Exception as exc:  # noqa: BLE001 - task reports item error
                            info = classify_doc_sync_error(exc)
                            last_err_info = info
                            if info["category"] == "rate_limited":
                                cd_sec = pacer.trigger_cooldown(attempt)
                                with progress_lock:
                                    state["rate_limit_hits"] = pacer.rate_limit_hits
                                    state["is_cooling_down"] = True
                                    state["cooldown_sec"] = round(cd_sec, 1)
                                publish()
                            if info["retryable"] and attempt < eff_retries and not cancelled():
                                if info["category"] != "rate_limited":
                                    backoff = min(1.5 * (attempt + 1), 5.0)
                                    end_mono = time.monotonic() + backoff
                                    while time.monotonic() < end_mono:
                                        if cancelled():
                                            return
                                        time.sleep(min(0.2, end_mono - time.monotonic()))
                                continue
                            break

                    if cancelled():
                        return

                    with progress_lock:
                        state["rate_limit_hits"] = pacer.rate_limit_hits
                        if succeeded:
                            state["success_count"] += 1
                            if attempts_used > 1:
                                state["retried_count"] += 1
                        else:
                            err_info = last_err_info or {
                                "category": "unknown",
                                "error_code": "UNKNOWN",
                                "message": "同步失败",
                                "hint": "",
                            }
                            cat = str(err_info.get("category") or "unknown")
                            state["error_count"] += 1
                            state["error_summary"][cat] = int(state["error_summary"].get(cat, 0)) + 1
                            if api_id and api_id not in state["failed_api_ids"]:
                                state["failed_api_ids"].append(api_id)
                            state["errors"].append(
                                {
                                    "api_id": api_id,
                                    "doc_id": doc_id,
                                    "name": name,
                                    "service_type": service_type,
                                    "error_category": cat,
                                    "error_code": str(err_info.get("error_code") or ""),
                                    "error": str(err_info.get("message") or "")[:500],
                                    "hint": str(err_info.get("hint") or ""),
                                    "attempts": attempts_used,
                                }
                            )
                        state["completed"] += 1
                        state["percent"] = int(
                            state["completed"] / total_items * 100
                        ) if total_items else 100
                    publish()

                executor = concurrent.futures.ThreadPoolExecutor(max_workers=eff_concurrency)
                futures = [executor.submit(process_item, item) for item in apis_list]
                try:
                    for future in concurrent.futures.as_completed(futures):
                        future.result()
                        if cancelled():
                            break
                finally:
                    if cancelled():
                        for future in futures:
                            future.cancel()
                    executor.shutdown(wait=True, cancel_futures=True)

                with progress_lock:
                    state["is_cooling_down"] = False
                    state["cooldown_sec"] = 0.0
                    state["rate_limit_hits"] = pacer.rate_limit_hits
                    state["end_time"] = get_current_time_str()
                    state["current_name"] = "已取消" if cancelled() else "已完成"
                    if cancelled():
                        state["cancel_requested"] = True
                    # Bound terminal result errors to 500 items while keeping full counts & failed_api_ids
                    final_state = dict(state)
                    final_state["errors"] = list(state["errors"][:500])
                    final_state["failed_api_ids"] = list(state["failed_api_ids"])
                    final_state["error_summary"] = dict(state["error_summary"])
                publish()
                if cancelled():
                    raise SyncTaskCancelled(final_state)
                return final_state

            return operation

        resolved_owner = self._owner_id if owner_id is None else owner_id
        resolved_admin = bool(is_admin) if is_admin is not None else (owner_id is None and not issuer and not tenant_id)
        result = self._task_manager.start(
            kind,
            lambda: None,
            operation_factory=operation_factory,
            initial_progress=initial_progress,
            owner_id=resolved_owner,
            issuer=issuer,
            tenant_id=tenant_id,
            is_admin=resolved_admin,
        )
        result["sync_status"] = self.get_status(
            service=service,
            owner_id=resolved_owner,
            issuer=issuer,
            tenant_id=tenant_id,
            is_admin=resolved_admin,
        )
        if result.get("status") == "started":
            result["message"] = f"已启动 {total_items} 项文档异步后台同步任务"
        elif result.get("status") == "already_running":
            result["message"] = "批量同步任务正在后台运行中"
        return result

    def cancel_batch_sync(
        self,
        *,
        service: str | None = None,
        owner_id: str | None = None,
        issuer: str = "",
        tenant_id: str = "",
        is_admin: bool | None = None,
    ) -> dict:
        resolved_owner = self._owner_id if owner_id is None else owner_id
        resolved_admin = bool(is_admin) if is_admin is not None else (owner_id is None and not issuer and not tenant_id)
        kind = self._kind_for_service(service)
        result = self._task_manager.cancel(
            kind,
            owner_id=resolved_owner,
            issuer=issuer,
            tenant_id=tenant_id,
            is_admin=resolved_admin,
        )
        result["sync_status"] = self.get_status(
            service=service,
            owner_id=resolved_owner,
            issuer=issuer,
            tenant_id=tenant_id,
            is_admin=resolved_admin,
        )
        return result

    def get_summary(
        self,
        apis_list: list[dict],
        *,
        service: str | None = None,
        owner_id: str | None = None,
        issuer: str = "",
        tenant_id: str = "",
        is_admin: bool | None = None,
    ) -> dict:
        total = len(apis_list)
        synced_count = 0
        synced_api_ids: list[str] = []
        last_sync_time = None

        for item in apis_list:
            doc_id = item.get("doc_id")
            existing_path = get_existing_doc_path(doc_id) if doc_id else None
            if existing_path:
                synced_count += 1
                api_id = item.get("api_id")
                if api_id:
                    synced_api_ids.append(str(api_id))
                try:
                    mtime = datetime.fromtimestamp(
                        os.path.getmtime(existing_path),
                        tz=BEIJING_TZ,
                    )
                    mtime_str = mtime.strftime("%Y-%m-%d %H:%M:%S")
                    if not last_sync_time or mtime_str > last_sync_time:
                        last_sync_time = mtime_str
                except Exception:
                    pass

        return {
            "total_apis": total,
            "synced_count": synced_count,
            "not_synced_count": max(0, total - synced_count),
            "synced_percent": int((synced_count / total) * 100) if total > 0 else 0,
            "synced_api_ids": synced_api_ids,
            "last_sync_time": last_sync_time,
            "is_running": self.get_status(
                service=service,
                owner_id=owner_id,
                issuer=issuer,
                tenant_id=tenant_id,
                is_admin=is_admin,
            )["is_running"],
        }

doc_sync_manager = DocSyncManager()
