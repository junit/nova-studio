"""Safe XML parser, serializer, and cloud error extractor (anti-XXE)."""

from __future__ import annotations

import re
from typing import Any
from xml.etree import ElementTree as ET

_UNSAFE_XML_DECL_RE = re.compile(r"<!\s*(DOCTYPE|ENTITY)\b", re.IGNORECASE)


def _ensure_safe_xml(text: str) -> None:
    if _UNSAFE_XML_DECL_RE.search(text):
        raise ValueError("拒绝包含 DOCTYPE/ENTITY 的不安全 XML")


def _strip_ns(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _element_to_value(elem: ET.Element) -> Any:
    children = list(elem)
    text = (elem.text or "").strip()
    if not children:
        if elem.attrib:
            out: dict[str, Any] = {f"@{_strip_ns(k)}": v for k, v in elem.attrib.items()}
            if text:
                out["#text"] = text
            return out
        return text

    grouped: dict[str, Any] = {}
    if elem.attrib:
        for k, v in elem.attrib.items():
            grouped[f"@{_strip_ns(k)}"] = v
    for child in children:
        cname = _strip_ns(child.tag)
        cval = _element_to_value(child)
        if cname in grouped:
            existing = grouped[cname]
            if isinstance(existing, list):
                existing.append(cval)
            else:
                grouped[cname] = [existing, cval]
        else:
            grouped[cname] = cval
    if text:
        grouped["#text"] = text
    return grouped


def parse_xml_to_dict(raw_bytes: bytes) -> dict[str, Any]:
    """Decode XML bytes into a namespace-stripped dictionary, rejecting DOCTYPE/ENTITY."""
    text = (raw_bytes or b"").decode("utf-8", errors="replace").strip()
    if not text:
        return {}
    _ensure_safe_xml(text)
    root = ET.fromstring(text)
    return {_strip_ns(root.tag): _element_to_value(root)}


def _build_xml_element(parent: ET.Element, tag: str, value: Any) -> None:
    if isinstance(value, dict):
        el = ET.SubElement(parent, tag)
        for k, v in value.items():
            if k == "#text":
                el.text = str(v)
            elif str(k).startswith("@"):
                el.set(str(k)[1:], str(v))
            elif isinstance(v, list):
                for item in v:
                    _build_xml_element(el, str(k), item)
            elif v is not None:
                _build_xml_element(el, str(k), v)
    elif isinstance(value, list):
        for item in value:
            _build_xml_element(parent, tag, item)
    else:
        el = ET.SubElement(parent, tag)
        if value is not None:
            el.text = "true" if isinstance(value, bool) and value else ("false" if isinstance(value, bool) else str(value))


def encode_dict_to_xml(root_tag: str, data: Any) -> bytes:
    """Serialize a Python dict/list/scalar into UTF-8 XML bytes."""
    clean_root = re.sub(r"[^A-Za-z0-9_.:-]", "", str(root_tag or "Request").strip()) or "Request"
    root = ET.Element(clean_root)
    if isinstance(data, dict):
        for k, v in data.items():
            if k == "#text":
                root.text = str(v)
            elif str(k).startswith("@"):
                root.set(str(k)[1:], str(v))
            elif isinstance(v, list):
                for item in v:
                    _build_xml_element(root, str(k), item)
            elif v is not None:
                _build_xml_element(root, str(k), v)
    elif data is not None:
        root.text = str(data)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def extract_xml_cloud_error(raw_bytes: bytes) -> tuple[str, str, str] | None:
    """Extract ``(code, message, request_id)`` from AWS Query/EC2/S3 XML error payloads."""
    try:
        parsed = parse_xml_to_dict(raw_bytes)
    except Exception:
        return None
    if not parsed:
        return None

    # AWS Query/IAM/STS: <ErrorResponse><Error><Code>..</Code><Message>..</Message></Error><RequestId>..</RequestId></ErrorResponse>
    if isinstance(parsed.get("ErrorResponse"), dict):
        resp = parsed["ErrorResponse"]
        err = resp.get("Error")
        if isinstance(err, list) and err:
            err = err[0]
        if isinstance(err, dict):
            code = str(err.get("Code") or "")
            msg = str(err.get("Message") or "")
            req_id = str(resp.get("RequestId") or resp.get("RequestID") or "")
            if code or msg:
                return code, msg, req_id

    # AWS S3: <Error><Code>..</Code><Message>..</Message><RequestId>..</RequestId></Error>
    if isinstance(parsed.get("Error"), dict):
        err = parsed["Error"]
        code = str(err.get("Code") or "")
        msg = str(err.get("Message") or "")
        req_id = str(err.get("RequestId") or err.get("RequestID") or "")
        if code or msg:
            return code, msg, req_id

    # AWS EC2: <Response><Errors><Error><Code>..</Code><Message>..</Message></Error></Errors><RequestID>..</RequestID></Response>
    if isinstance(parsed.get("Response"), dict):
        resp = parsed["Response"]
        errors = resp.get("Errors")
        err = errors.get("Error") if isinstance(errors, dict) else None
        if isinstance(err, list) and err:
            err = err[0]
        if isinstance(err, dict):
            code = str(err.get("Code") or "")
            msg = str(err.get("Message") or "")
            req_id = str(resp.get("RequestID") or resp.get("RequestId") or "")
            if code or msg:
                return code, msg, req_id

    return None
