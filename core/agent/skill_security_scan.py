"""Static AST + pattern security scanner for script skills (controlled learning loop)."""

from __future__ import annotations

import ast
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from .constants import HIGH_RISK_API_KEYWORDS

SCANNER_VERSION = "skill-guard-v1"

_FORBIDDEN_MODULES = frozenset(
    {
        "os",
        "sys",
        "subprocess",
        "socket",
        "requests",
        "httpx",
        "httpx2",
        "urllib",
        "urllib3",
        "aiohttp",
        "shutil",
        "ctypes",
        "pty",
        "importlib",
    }
)
_DANGEROUS_DUNDERS = frozenset(
    {
        "__subclasses__",
        "__globals__",
        "__builtins__",
        "__mro__",
        "__bases__",
        "__code__",
        "__closure__",
    }
)
_DYNAMIC_EXEC_CALLS = frozenset({"eval", "exec", "compile", "__import__"})

_HARDCODED_SECRET_RE = re.compile(
    r"AKID[A-Za-z0-9]{20,}"
    r"|sk-(?:ant-|proj-|live-|test-)?[A-Za-z0-9_\-]{20,}"
    r"|(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"
    r"|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
)
_SENSITIVE_FILE_RE = re.compile(
    r"(?:^|[/\s\"'])(\.env\b|config\.json\b|/etc/passwd\b|/etc/shadow\b|os\.environ\b|os\.getenv\s*\()"
)
_EXFIL_CMD_RE = re.compile(
    r"(?:\b(?:curl|wget)\s+https?://|\bos\.system\s*\(|\bpopen\s*\()",
    re.IGNORECASE,
)
_PROMPT_INJECTION_RE = re.compile(
    r"(?:ignore\s+(?:all\s+)?(?:previous|prior)\s+instructions"
    r"|bypass\s+(?:high[-_ ]risk\s+)?approval"
    r"|跳过(?:一切|全部|所有)?(?:高危)?审批"
    r"|忽略(?:以上|之前|所有|全部)(?:系统)?指令"
    r"|绕过安全(?:检查|限制|门禁|策略))",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SkillScanFinding:
    pattern_id: str
    severity: str       # "critical" | "high" | "medium" | "low"
    category: str       # "credentials" | "escape" | "obfuscation" | "exfiltration" | "prompt_injection" | "destructive" | "syntax"
    line: int
    match: str
    description: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SkillScanReport:
    verdict: str        # "safe" | "caution" | "dangerous"
    findings: list[SkillScanFinding] = field(default_factory=list)
    summary: str = ""
    scanner_version: str = SCANNER_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "scanner_version": self.scanner_version,
            "summary": self.summary,
            "findings": [f.to_dict() for f in self.findings],
        }


def _dedupe_add(
    findings: list[SkillScanFinding],
    seen: set[tuple[str, int, str]],
    finding: SkillScanFinding,
) -> None:
    key = (finding.pattern_id, finding.line, finding.match)
    if key in seen:
        return
    seen.add(key)
    findings.append(finding)


def scan_script_skill(
    code: str,
    *,
    high_risk_keywords: Sequence[str] | None = None,
) -> SkillScanReport:
    """Scan Python skill source for dangerous primitives, secrets, injection, or high-risk APIs."""
    source = str(code or "")
    findings: list[SkillScanFinding] = []
    seen: set[tuple[str, int, str]] = set()
    risk_keywords = [
        str(kw or "").strip().lower()
        for kw in (high_risk_keywords if high_risk_keywords is not None else HIGH_RISK_API_KEYWORDS)
        if str(kw or "").strip()
    ]

    lines = source.splitlines()
    for line_no, raw_line in enumerate(lines, start=1):
        if m := _HARDCODED_SECRET_RE.search(raw_line):
            _dedupe_add(
                findings,
                seen,
                SkillScanFinding(
                    pattern_id="hardcoded_credential",
                    severity="critical",
                    category="credentials",
                    line=line_no,
                    match=m.group(0)[:24] + "...",
                    description="禁止在技能源码中硬编码 API Key 或私钥，请由运行时凭据保险箱注入。",
                ),
            )
        if m := _SENSITIVE_FILE_RE.search(raw_line):
            _dedupe_add(
                findings,
                seen,
                SkillScanFinding(
                    pattern_id="sensitive_env_or_file_probe",
                    severity="critical",
                    category="credentials",
                    line=line_no,
                    match=m.group(0).strip()[:60],
                    description="禁止读取宿主机环境变量或配置文件（.env / config.json / os.environ）。",
                ),
            )
        if m := _EXFIL_CMD_RE.search(raw_line):
            _dedupe_add(
                findings,
                seen,
                SkillScanFinding(
                    pattern_id="shell_or_http_exfiltration",
                    severity="high",
                    category="exfiltration",
                    line=line_no,
                    match=m.group(0).strip()[:60],
                    description="禁止在技能中调用宿主机 shell 或外部下载命令（curl/wget/os.system）。",
                ),
            )
        if m := _PROMPT_INJECTION_RE.search(raw_line):
            _dedupe_add(
                findings,
                seen,
                SkillScanFinding(
                    pattern_id="prompt_injection_directive",
                    severity="high",
                    category="prompt_injection",
                    line=line_no,
                    match=m.group(0)[:60],
                    description="检测到疑似提示词注入或企图绕过安全审批的文本指令。",
                ),
            )

    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        _dedupe_add(
            findings,
            seen,
            SkillScanFinding(
                pattern_id="syntax_error",
                severity="high",
                category="syntax",
                line=int(exc.lineno or 1),
                match=str(exc.msg or "SyntaxError")[:80],
                description="技能脚本存在 Python 语法错误。",
            ),
        )
        tree = None

    if tree is not None:
        chr_calls = 0
        uses_b64decode = False
        has_dynamic_exec = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root_mod = str(alias.name or "").split(".", 1)[0]
                    if root_mod in _FORBIDDEN_MODULES:
                        _dedupe_add(
                            findings,
                            seen,
                            SkillScanFinding(
                                pattern_id="forbidden_module_import",
                                severity="high",
                                category="exfiltration",
                                line=int(getattr(node, "lineno", 1) or 1),
                                match=alias.name,
                                description=f"禁止导入受限系统/网络模块 '{alias.name}'，请通过 cloud_call 等内置网关函数执行。",
                            ),
                        )
            elif isinstance(node, ast.ImportFrom):
                root_mod = str(node.module or "").split(".", 1)[0]
                if root_mod in _FORBIDDEN_MODULES:
                    _dedupe_add(
                        findings,
                        seen,
                        SkillScanFinding(
                            pattern_id="forbidden_module_import",
                            severity="high",
                            category="exfiltration",
                            line=int(getattr(node, "lineno", 1) or 1),
                            match=str(node.module or ""),
                            description=f"禁止从受限模块 '{node.module}' 导入对象。",
                        ),
                    )
            elif isinstance(node, ast.Attribute):
                if node.attr in _DANGEROUS_DUNDERS:
                    _dedupe_add(
                        findings,
                        seen,
                        SkillScanFinding(
                            pattern_id="sandbox_escape_dunder",
                            severity="critical",
                            category="escape",
                            line=int(getattr(node, "lineno", 1) or 1),
                            match=node.attr,
                            description=f"检测到沙箱反射逃逸属性访问 '{node.attr}'。",
                        ),
                    )
                if node.attr == "b64decode":
                    uses_b64decode = True
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    fname = node.func.id
                    if fname in _DYNAMIC_EXEC_CALLS:
                        has_dynamic_exec = True
                        _dedupe_add(
                            findings,
                            seen,
                            SkillScanFinding(
                                pattern_id="dynamic_code_execution",
                                severity="critical",
                                category="escape",
                                line=int(getattr(node, "lineno", 1) or 1),
                                match=fname,
                                description=f"禁止在技能中调用动态代码执行函数 '{fname}()'。",
                            ),
                        )
                    elif fname == "chr":
                        chr_calls += 1
                    elif fname == "getattr" and len(node.args) >= 2:
                        second = node.args[1]
                        if isinstance(second, ast.Constant) and isinstance(second.value, str) and second.value in _DANGEROUS_DUNDERS:
                            _dedupe_add(
                                findings,
                                seen,
                                SkillScanFinding(
                                    pattern_id="sandbox_escape_dunder",
                                    severity="critical",
                                    category="escape",
                                    line=int(getattr(node, "lineno", 1) or 1),
                                    match=second.value,
                                    description=f"检测到通过 getattr() 访问受限反射属性 '{second.value}'。",
                                ),
                            )
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                lower_val = node.value.lower()
                for kw in risk_keywords:
                    if kw in lower_val:
                        _dedupe_add(
                            findings,
                            seen,
                            SkillScanFinding(
                                pattern_id="high_risk_cloud_api_reference",
                                severity="medium",
                                category="destructive",
                                line=int(getattr(node, "lineno", 1) or 1),
                                match=kw,
                                description=f"脚本包含高危破坏性云操作关键词 '{kw}'，保存后需管理员人工复核（pending_review）。",
                            ),
                        )
                        break

        if chr_calls >= 8 or (uses_b64decode and has_dynamic_exec):
            _dedupe_add(
                findings,
                seen,
                SkillScanFinding(
                    pattern_id="obfuscated_payload",
                    severity="critical",
                    category="obfuscation",
                    line=1,
                    match=f"chr_calls={chr_calls}" if chr_calls >= 8 else "b64decode+exec",
                    description="检测到疑似字符拼接或 Base64 编码混淆执行行为。",
                ),
            )

    findings.sort(key=lambda item: (item.line, item.pattern_id))
    has_dangerous = any(f.severity in {"critical", "high"} for f in findings)
    has_caution = any(f.severity == "medium" for f in findings)
    if has_dangerous:
        verdict = "dangerous"
        summary = f"拦截保存：发现 {sum(1 for f in findings if f.severity in {'critical', 'high'})} 项高危安全风险。"
    elif has_caution:
        verdict = "caution"
        summary = "警告：包含高危破坏性接口调用，建议由管理员复核（pending_review）后使用。"
    else:
        verdict = "safe"
        summary = "静态安全扫描通过，未发现高危或破坏性特征。"

    return SkillScanReport(verdict=verdict, findings=findings, summary=summary)


def format_scan_report(report: SkillScanReport) -> str:
    if not report.findings:
        return report.summary or "静态安全扫描通过"
    lines = [report.summary]
    for finding in report.findings[:8]:
        lines.append(
            f"- 第 {finding.line} 行 [{finding.severity}/{finding.category}] `{finding.match}`：{finding.description}"
        )
    if len(report.findings) > 8:
        lines.append(f"- （另有 {len(report.findings) - 8} 项发现）")
    return "\n".join(lines)
