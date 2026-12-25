"""Lightweight zero-Node HTML/JSON/XML/Markdown content extractor for web_fetch.

Uses already-installed ``lxml.html`` (with a stdlib ``HTMLParser`` fallback) to
strip navigation/boilerplate chrome, detect JS-only SPA shells, extract
metadata (title, author, published_at, description), and convert the main
content into compact Markdown for LLMs.
"""

from __future__ import annotations

import io
import json
import re
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin
from xml.etree import ElementTree as ET

_NOISE_TAGS = frozenset(
    {
        "script",
        "style",
        "noscript",
        "template",
        "svg",
        "canvas",
        "iframe",
        "object",
        "embed",
        "form",
        "input",
        "select",
        "textarea",
        "button",
        "head",
    }
)
_LANDMARK_NOISE_TAGS = frozenset({"nav", "footer", "aside"})
_LANDMARK_NOISE_ROLES = frozenset({"navigation", "banner", "contentinfo", "complementary", "search"})
_NOISE_HINT_RE = re.compile(
    r"(?:^|[\s_-])(?:sidebar|sidenav|breadcrumb|cookie|consent|gdpr|advert|adsense|"
    r"banner|newsletter|share-buttons|social-share|related-posts|comment-list|comments|"
    r"popup|modal|header-nav|footer-nav|toc-wrapper|skip-link)(?:$|[\s_-])",
    re.IGNORECASE,
)
_SPA_ROOT_IDS = frozenset({"root", "app", "__next", "__nuxt", "gatsby-focus-wrapper"})
_JS_REQUIRED_RE = re.compile(
    r"(?:enable\s+javascript|javascript\s+(?:is\s+)?required|need\s+to\s+enable\s+javascript|"
    r"please\s+turn\s+on\s+javascript|请开启\s*javascript|需要启用\s*javascript|浏览器不支持\s*javascript)",
    re.IGNORECASE,
)
_BLANK_LINES_RE = re.compile(r"\n{3,}")
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")
_SAFE_LINK_SCHEMES = ("https://", "http://", "mailto:")


class _FallbackTextParser(HTMLParser):
    def __init__(self, limit: int) -> None:
        super().__init__(convert_charrefs=True)
        self.limit = limit
        self.parts: list[str] = []
        self.length = 0
        self.title_parts: list[str] = []
        self.title_length = 0
        self.in_title = False
        self.hidden: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in _NOISE_TAGS or t in _LANDMARK_NOISE_TAGS:
            self.hidden.append(t)
            return
        if not self.hidden and t == "title":
            self.in_title = True
        if not self.hidden and t in {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "tr"}:
            self.handle_data("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self.hidden and t == self.hidden[-1]:
            self.hidden.pop()
        if t == "title":
            self.in_title = False

    def handle_data(self, data: str) -> None:
        if self.hidden:
            return
        if self.in_title:
            title = data[: max(0, 512 - self.title_length)]
            if title:
                self.title_parts.append(title)
                self.title_length += len(title)
        part = data[: max(0, self.limit + 1 - self.length)]
        if part:
            self.parts.append(part)
            self.length += len(part)


def _clean_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _safe_url(raw_href: str, base_url: str) -> str:
    href = str(raw_href or "").strip()
    if not href or href.startswith("#"):
        return ""
    resolved = urljoin(base_url, href) if base_url else href
    low = resolved.lower()
    if any(low.startswith(scheme) for scheme in _SAFE_LINK_SCHEMES):
        return resolved
    return ""


def _extract_meta(doc: Any) -> tuple[str, dict[str, str]]:
    title = ""
    meta: dict[str, str] = {}

    title_nodes = doc.xpath("//title")
    if title_nodes:
        title = _clean_whitespace(title_nodes[0].text_content())[:512]

    for node in doc.xpath("//meta"):
        name = (node.get("name") or node.get("property") or "").strip().lower()
        content = _clean_whitespace(node.get("content") or "")
        if not name or not content:
            continue
        if name in {"og:title", "twitter:title"} and not title:
            title = content[:512]
        elif name in {"author", "article:author"} and "author" not in meta:
            meta["author"] = content[:200]
        elif name in {"article:published_time", "og:published_time", "publishdate", "pubdate", "date"} and "published_at" not in meta:
            meta["published_at"] = content[:64]
        elif name in {"description", "og:description", "twitter:description"} and "description" not in meta:
            meta["description"] = content[:500]

    if "published_at" not in meta:
        time_nodes = doc.xpath("//time[@datetime]")
        if time_nodes:
            dt = _clean_whitespace(time_nodes[0].get("datetime") or "")
            if dt:
                meta["published_at"] = dt[:64]

    return title, meta


def _detect_js_required(doc: Any, visible_text_len: int) -> bool:
    if visible_text_len >= 120:
        return False
    has_spa_root = False
    for el in doc.xpath("//*[@id]"):
        if str(el.get("id") or "").strip().lower() in _SPA_ROOT_IDS:
            has_spa_root = True
            break
    noscript_text = " ".join(
        _clean_whitespace(n.text_content()) for n in doc.xpath("//noscript")
    )
    body_nodes = doc.xpath("//body")
    body_text = _clean_whitespace(body_nodes[0].text_content()) if body_nodes else ""
    combined = f"{noscript_text} {body_text}"
    if _JS_REQUIRED_RE.search(combined):
        return True
    script_count = len(doc.xpath("//script"))
    return has_spa_root and script_count >= 1 and visible_text_len < 60


def _contains_main_container(node: Any) -> bool:
    return bool(node.xpath(".//article | .//main | .//*[@role='main']"))


def _prune_noise(doc: Any) -> None:
    to_remove: list[Any] = []
    for el in doc.iter():
        if not isinstance(el.tag, str):
            continue
        tag = el.tag.lower()
        if tag in _NOISE_TAGS:
            if tag == "head" and el.xpath(
                ".//p | .//div | .//article | .//main | .//section | .//h1 | .//h2 | .//h3 | .//ul | .//ol | .//table"
            ):
                continue
            to_remove.append(el)
            continue
        if tag in {"html", "body", "main", "article"}:
            continue
        role = str(el.get("role") or "").strip().lower()
        if tag in _LANDMARK_NOISE_TAGS or role in _LANDMARK_NOISE_ROLES:
            if not _contains_main_container(el):
                to_remove.append(el)
                continue
        if el.get("hidden") is not None or str(el.get("aria-hidden") or "").lower() == "true":
            if not _contains_main_container(el):
                to_remove.append(el)
                continue
        marker = f"{el.get('class') or ''} {el.get('id') or ''}"
        if marker.strip() and _NOISE_HINT_RE.search(marker):
            if not _contains_main_container(el):
                to_remove.append(el)

    for el in to_remove:
        parent = el.getparent()
        if parent is not None:
            try:
                parent.remove(el)
            except ValueError:
                pass


def _text_len(node: Any) -> int:
    return len(_clean_whitespace(node.text_content()))


def _link_density(node: Any) -> float:
    total = _text_len(node)
    if total == 0:
        return 1.0
    link_chars = sum(_text_len(a) for a in node.xpath(".//a"))
    return min(1.0, link_chars / total)


_SENTENCE_PUNCT_RE = re.compile(r"[。！？；，,.!?;]")


def _select_main_node(doc: Any) -> Any:
    for xp in ("//article", "//main", "//*[@role='main']"):
        nodes = doc.xpath(xp)
        if nodes:
            best = max(nodes, key=_text_len)
            if _text_len(best) >= 80:
                return best

    body_nodes = doc.xpath("//body")
    root = body_nodes[0] if body_nodes else doc
    best_node = root
    best_score = 0.0

    for candidate in root.xpath(".//div | .//section"):
        tlen = _text_len(candidate)
        if tlen < 120:
            continue
        ld = _link_density(candidate)
        if ld > 0.60:
            continue
        raw_text = _clean_whitespace(candidate.text_content())
        p_count = len(candidate.xpath("./p | .//p"))
        punct_count = len(_SENTENCE_PUNCT_RE.findall(raw_text))
        heading_bonus = 35.0 if candidate.xpath(".//h1 | .//h2 | .//h3") else 0.0
        code_table_bonus = min(160.0, len(candidate.xpath(".//pre | .//table")) * 50.0)
        # Stronger link-density damping plus multi-feature prose signals (punctuation, p, headings, code/tables).
        score = (
            tlen * (1.0 - ld) ** 1.35
            + p_count * 45.0
            + min(300.0, punct_count * 12.0)
            + heading_bonus
            + code_table_bonus
        )
        if score > best_score:
            best_score = score
            best_node = candidate

    if best_node is not root and best_score >= 160:
        return best_node
    return root


def _table_to_markdown(table: Any, base_url: str) -> str:
    rows: list[list[str]] = []
    for tr in table.xpath(".//tr"):
        cells = tr.xpath("./th | ./td")
        if not cells:
            continue
        row = [_clean_whitespace(_render_inline(cell, base_url)).replace("|", "\\|") for cell in cells]
        if any(row):
            rows.append(row)
    if not rows:
        return ""
    col_count = max(len(r) for r in rows)
    norm = [r + [""] * (col_count - len(r)) for r in rows]
    lines = [
        "| " + " | ".join(norm[0]) + " |",
        "| " + " | ".join(["---"] * col_count) + " |",
    ]
    for r in norm[1:]:
        lines.append("| " + " | ".join(r) + " |")
    return "\n\n" + "\n".join(lines) + "\n\n"


def _render_inline(node: Any, base_url: str) -> str:
    parts: list[str] = []
    if node.text:
        parts.append(node.text)
    for child in node:
        if not isinstance(child.tag, str):
            if child.tail:
                parts.append(child.tail)
            continue
        tag = child.tag.lower()
        if tag in _NOISE_TAGS:
            pass
        elif tag == "br":
            parts.append("\n")
        elif tag == "code":
            code_text = _clean_whitespace(child.text_content())
            if code_text:
                parts.append(f"`{code_text}`")
        elif tag in {"strong", "b"}:
            inner = _clean_whitespace(_render_inline(child, base_url))
            if inner:
                parts.append(f"**{inner}**")
        elif tag in {"em", "i"}:
            inner = _clean_whitespace(_render_inline(child, base_url))
            if inner:
                parts.append(f"*{inner}*")
        elif tag == "a":
            label = _clean_whitespace(_render_inline(child, base_url))
            href = _safe_url(child.get("href") or "", base_url)
            if label and href:
                parts.append(f"[{label}]({href})")
            elif label:
                parts.append(label)
        elif tag == "img":
            alt = _clean_whitespace(child.get("alt") or "")
            if alt:
                parts.append(alt)
        else:
            parts.append(_render_inline(child, base_url))
        if child.tail:
            parts.append(child.tail)
    return "".join(parts)


def _node_to_markdown(node: Any, base_url: str, *, list_depth: int = 0) -> str:
    if not isinstance(node.tag, str):
        return ""
    tag = node.tag.lower()
    if tag in _NOISE_TAGS:
        return ""
    if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
        level = int(tag[1])
        text = _clean_whitespace(_render_inline(node, base_url))
        return f"\n\n{'#' * level} {text}\n\n" if text else ""
    if tag == "pre":
        code_nodes = node.xpath(".//code")
        code_text = (code_nodes[0].text_content() if code_nodes else node.text_content()).strip("\n")
        lang = ""
        if code_nodes:
            cls = str(code_nodes[0].get("class") or "")
            m = re.search(r"language-([a-zA-Z0-9_+-]+)", cls)
            if m:
                lang = m.group(1)
        return f"\n\n```{lang}\n{code_text}\n```\n\n" if code_text.strip() else ""
    if tag == "blockquote":
        inner = _node_children_to_markdown(node, base_url, list_depth=list_depth).strip()
        if not inner:
            return ""
        quoted = "\n".join(f"> {line}" if line.strip() else ">" for line in inner.splitlines())
        return f"\n\n{quoted}\n\n"
    if tag in {"ul", "ol"}:
        ordered = tag == "ol"
        lines: list[str] = []
        indent = "  " * list_depth
        idx = 1
        for child in node:
            if not isinstance(child.tag, str) or child.tag.lower() != "li":
                continue
            item_text = _node_children_to_markdown(child, base_url, list_depth=list_depth + 1).strip()
            if not item_text:
                continue
            marker = f"{idx}. " if ordered else "- "
            idx += 1
            item_lines = item_text.splitlines()
            lines.append(f"{indent}{marker}{item_lines[0]}")
            for extra in item_lines[1:]:
                if extra.strip():
                    lines.append(f"{indent}  {extra}")
        return ("\n" + "\n".join(lines) + "\n") if lines else ""
    if tag == "table":
        return _table_to_markdown(node, base_url)
    if tag == "p":
        text = _clean_whitespace(_render_inline(node, base_url))
        return f"\n\n{text}\n\n" if text else ""
    if tag == "hr":
        return "\n\n---\n\n"
    if tag == "br":
        return "\n"
    if tag == "a":
        label = _clean_whitespace(_render_inline(node, base_url))
        href = _safe_url(node.get("href") or "", base_url)
        return f"[{label}]({href})" if (label and href) else label
    if tag in {"span", "strong", "b", "em", "i", "code", "small", "time"}:
        return _render_inline(node, base_url)
    if tag == "title":
        return ""
    return _node_children_to_markdown(node, base_url, list_depth=list_depth)


def _node_children_to_markdown(node: Any, base_url: str, *, list_depth: int = 0) -> str:
    parts: list[str] = []
    if node.text and node.text.strip():
        parts.append(_clean_whitespace(node.text))
    for child in node:
        rendered = _node_to_markdown(child, base_url, list_depth=list_depth)
        if rendered:
            parts.append(rendered)
        if child.tail and child.tail.strip():
            parts.append(_clean_whitespace(child.tail))
    return " ".join(parts) if not any("\n" in p for p in parts) else "".join(parts)


def _normalize_markdown(text: str) -> str:
    in_fence = False
    cleaned: list[str] = []
    for raw in text.splitlines():
        if raw.strip().startswith("```"):
            in_fence = not in_fence
            cleaned.append(raw.rstrip())
        elif in_fence:
            cleaned.append(raw.rstrip())
        else:
            cleaned.append(_MULTI_SPACE_RE.sub(" ", raw).strip())
    return _BLANK_LINES_RE.sub("\n\n", "\n".join(cleaned)).strip()


def _extract_feed_markdown(raw_text: str) -> tuple[str, str]:
    root = ET.fromstring(raw_text)
    feed_title = ""
    items_md: list[str] = []

    def _strip_ns(tag: str) -> str:
        return tag.split("}", 1)[-1].lower() if "}" in tag else tag.lower()

    for elem in root.iter():
        t = _strip_ns(elem.tag)
        if t == "title" and not feed_title and elem.text:
            feed_title = _clean_whitespace(elem.text)[:256]
        if t in {"item", "entry"}:
            title = ""
            link = ""
            date = ""
            desc = ""
            for child in elem:
                ct = _strip_ns(child.tag)
                val = _clean_whitespace("".join(child.itertext()))
                if ct == "title" and not title:
                    title = val[:256]
                elif ct == "link" and not link:
                    link = (child.get("href") or val).strip()
                elif ct in {"pubdate", "published", "updated"} and not date:
                    date = val[:64]
                elif ct in {"description", "summary", "content"} and not desc:
                    desc = val[:400]
            heading = f"- **[{title}]({link})**" if (title and link) else f"- **{title or link or '(无标题)'}**"
            meta_suffix = f" ({date})" if date else ""
            body_suffix = f"\n  {desc}" if desc else ""
            items_md.append(f"{heading}{meta_suffix}{body_suffix}")
            if len(items_md) >= 50:
                break

    if items_md:
        header = f"# {feed_title}\n\n" if feed_title else ""
        return feed_title, (header + "\n".join(items_md)).strip()
    return feed_title, raw_text.strip()


def _extract_with_webxtract(raw_text: str, base_url: str) -> dict[str, Any] | None:
    """Run vendored MIT webxtract Tiny v9 GBDT extractor lazily on raw HTML."""
    try:
        from .webxtract_vendor.webxtract import extract as _webxtract_extract

        article = _webxtract_extract(raw_text, url=base_url or None)
    except Exception:
        return None
    body_text = (article.body_text or "").strip()
    return {
        "is_article": bool(article.is_article),
        "is_article_confidence": round(float(article.is_article_confidence or 0.0), 4),
        "title": _clean_whitespace(article.title or "")[:512],
        "title_confidence": round(float(article.title_confidence or 0.0), 4),
        "authors": [a.strip() for a in (article.authors or []) if isinstance(a, str) and a.strip()][:8],
        "published_at": _clean_whitespace(article.published_at or "")[:64],
        "published_at_confidence": round(float(article.published_at_confidence or 0.0), 4),
        "body_text": body_text,
        "body_confidence": round(float(article.body_confidence or 0.0), 4),
    }


def extract_web_content(
    raw_text: str,
    *,
    content_type: str,
    base_url: str = "",
    max_chars: int = 40_000,
) -> dict[str, Any]:
    """Extract clean Markdown/text and metadata from fetched web payloads."""
    mime = str(content_type or "text/plain").strip().lower()
    title = ""
    metadata: dict[str, str] = {}
    js_required = False
    output = raw_text

    if mime == "text/html":
        try:
            from lxml import html as lxml_html

            parser = lxml_html.HTMLParser(remove_comments=True, remove_pis=True, huge_tree=False)
            doc = lxml_html.fromstring(raw_text or "<html></html>", parser=parser)
            title, metadata = _extract_meta(doc)

            body_nodes = doc.xpath("//body")
            raw_visible = _clean_whitespace(body_nodes[0].text_content()) if body_nodes else _clean_whitespace(doc.text_content())
            js_required = _detect_js_required(doc, len(raw_visible))

            _prune_noise(doc)
            main_node = _select_main_node(doc)
            md = _normalize_markdown(_node_to_markdown(main_node, base_url))
            output = md or _clean_whitespace(main_node.text_content())
        except Exception:
            fb = _FallbackTextParser(max_chars)
            fb.feed(raw_text or "")
            fb.close()
            output = "".join(fb.parts).strip()
            title = "".join(fb.title_parts).strip()

        metadata["extractor"] = "dom-heuristic"
        if not js_required:
            gbdt = _extract_with_webxtract(raw_text or "", base_url)
            if gbdt is not None:
                metadata["gbdt_confidence"] = json.dumps(
                    {
                        "is_article": gbdt["is_article_confidence"],
                        "body": gbdt["body_confidence"],
                        "title": gbdt["title_confidence"],
                        "published_at": gbdt["published_at_confidence"],
                    },
                    ensure_ascii=False,
                )
                if gbdt["title"] and gbdt["title_confidence"] >= 0.35 and (not title or gbdt["title_confidence"] >= 0.65):
                    title = gbdt["title"]
                if gbdt["authors"] and "author" not in metadata:
                    metadata["author"] = ", ".join(gbdt["authors"])
                if gbdt["published_at"] and gbdt["published_at_confidence"] >= 0.35 and "published_at" not in metadata:
                    metadata["published_at"] = gbdt["published_at"]

                body_text = gbdt["body_text"]
                dom_has_rich_md = any(tok in output for tok in ("\n```", "\n| ", "\n## "))
                if (
                    len(body_text) >= 80
                    and gbdt["body_confidence"] >= 0.35
                    and not (dom_has_rich_md and len(output) >= len(body_text) * 0.9)
                ):
                    output = body_text
                    metadata["extractor"] = "webxtract-tiny-gbdt"
    elif mime == "application/json":
        try:
            parsed = json.loads(raw_text)
            output = json.dumps(parsed, ensure_ascii=False, indent=2)
        except ValueError:
            output = raw_text
    elif mime in {"application/rss+xml", "application/atom+xml", "application/xml", "text/xml"}:
        try:
            title, output = _extract_feed_markdown(raw_text)
        except ET.ParseError:
            output = raw_text
    else:
        # text/plain and text/markdown: keep verbatim so exact truncation contracts hold.
        output = raw_text

    truncated = len(output) > max_chars
    clipped = output[:max_chars]
    return {
        "title": title,
        "text": clipped,
        "markdown": clipped,
        "metadata": metadata,
        "js_required": js_required,
        "truncated": truncated,
    }


def extract_pdf_bytes(raw_bytes: bytes, *, max_chars: int = 40_000) -> dict[str, Any]:
    """Extract page-numbered text and title metadata from an online PDF payload."""
    if not raw_bytes or not raw_bytes.lstrip()[:8].startswith(b"%PDF-"):
        raise ValueError("响应声明为 PDF，但内容不是有效的 PDF 文件")
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise ValueError("当前环境未安装 pypdf，无法解析在线 PDF") from exc

    try:
        reader = PdfReader(io.BytesIO(raw_bytes))
    except Exception as exc:
        raise ValueError("在线 PDF 文件损坏或格式无效") from exc
    if getattr(reader, "is_encrypted", False):
        try:
            decrypted = reader.decrypt("")
        except Exception:
            decrypted = 0
        if not decrypted:
            raise ValueError("在线 PDF 已加密，无法自动抽取正文")

    title = ""
    meta_obj = getattr(reader, "metadata", None)
    if meta_obj is not None:
        raw_title = getattr(meta_obj, "title", None) or (
            meta_obj.get("/Title") if hasattr(meta_obj, "get") else ""
        )
        if raw_title:
            title = _clean_whitespace(str(raw_title))[:512]

    pages = list(getattr(reader, "pages", []) or [])
    total_pages = len(pages)
    chunks: list[str] = []
    total_chars = 0
    truncated = False

    for idx, page in enumerate(pages, start=1):
        try:
            page_text = (page.extract_text() or "").strip()
        except Exception:
            page_text = ""
        if not page_text:
            continue
        block = f"## [第 {idx} 页]\n\n{page_text}"
        if total_chars + len(block) > max_chars:
            remaining = max(0, max_chars - total_chars)
            if remaining > 0:
                chunks.append(block[:remaining])
            truncated = True
            break
        chunks.append(block)
        total_chars += len(block) + 2

    output = "\n\n".join(chunks).strip()
    clipped = output[:max_chars]
    return {
        "title": title,
        "text": clipped,
        "markdown": clipped,
        "metadata": {"pages": str(total_pages)},
        "js_required": False,
        "truncated": truncated or len(output) > max_chars,
    }


__all__ = ["extract_pdf_bytes", "extract_web_content"]
