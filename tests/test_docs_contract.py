"""文档即契约（M5）回归 — README 接口表与真实路由互相对齐（零网络零外部依赖）

借对方的做法：文档里写的接口必须和实现一致，不一致测试就红。管三件事：

1. README「API 概览」表里每一行的路径/方法都对应真实路由（`[x]` 可选段、
   `X/*` 匹配子路径）；
2. 每条真实路由要么出现在表里，要么在下面的 `EXEMPT` 里且写了原因；
3. README 里反引号引用的仓库路径必须存在、JSON 代码块必须能解析。

只读仓库文件，不启动服务、不连数据库。
"""

import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

README = ROOT / "README.md"

# 不在 README 表里的路由 → 原因。**新增接口要么写进 README，要么在这里写原因。**
EXEMPT: dict[tuple[str, str], str] = {
    ("/", "GET"): "根路径返回前端 SPA（app.mount 之外的回退路由）",
    ("/{full_path:path}", "GET"): "SPA 前端路由回退，不对外暴露 API",
    ("/docs", "GET"): "FastAPI 自动生成的接口文档",
    ("/docs/oauth2-redirect", "GET"): "FastAPI 自动生成的 OAuth 回调页",
    ("/openapi.json", "GET"): "FastAPI 自动生成的 OpenAPI 描述",
    ("/redoc", "GET"): "FastAPI 自动生成的 ReDoc 页面",
    ("/api/weekly-report/reports/{week_end}", "GET"):
        "README 用 `/api/weekly-report/reports[/{week}]` 合并写在一行",
    ("/api/system/error-logs", "POST"): "README 与 GET/DELETE 合并写在一行",
}

# README 表里按前缀合并写的行（`X/*`）在路由侧没有对应的具体路径
_METHOD_ORDER = ("GET", "POST", "PUT", "PATCH", "DELETE")


def _readme_api_rows() -> list[tuple[str, str]]:
    """解析 README「API 概览」表 → [(路径模板, 方法)]

    路径里的 `[x]` 是可选的路径段（如 `reports[/{week}]`），这里保留两种写法；
    方法列按 `/` 切分（`GET/POST` → GET、POST）。
    """
    text = README.read_text(encoding="utf-8")
    try:
        section = text.split("## API 概览", 1)[1].split("\n## ", 1)[0]
    except IndexError:  # pragma: no cover - README 结构被改没了
        pytest.fail("README 缺少「API 概览」小节")
    rows: list[tuple[str, str]] = []
    for line in section.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 2 or not cells[0].startswith("`/"):
            continue
        path = cells[0].strip("`")
        for method in re.split(r"[/\s]+", cells[1]):
            if method:
                rows.append((path, method.upper()))
    return rows


def _expand(path: str) -> list[str]:
    """`a[/b]` → ["a", "a/b"]；其余原样"""
    m = re.fullmatch(r"(.*)\[([^\]]+)\]", path)
    if not m:
        return [path]
    return [m.group(1), m.group(1) + m.group(2)]


def _real_routes() -> list[tuple[str, str]]:
    from backend.main import app

    out = []
    for r in app.routes:
        methods = getattr(r, "methods", None)
        if not methods:
            continue
        for m in methods:
            if m in ("HEAD", "OPTIONS"):
                continue
            out.append((getattr(r, "path", ""), m))
    return out


def _matches(template: str, path: str) -> bool:
    """模板匹配：`X/*` 匹配 `X` 及其子路径；`{x}` 匹配一段"""
    if template.endswith("*"):
        prefix = template[:-1].rstrip("/")
        return path == prefix or path.startswith(prefix + "/")
    if template == path:
        return True
    pat = re.sub(r"\{[^}]+\}", r"[^/]+", re.escape(template).replace(r"\{", "{").replace(r"\}", "}"))
    pat = re.sub(r"\{[^}]+\}", r"[^/]+", pat)
    return re.fullmatch(pat, path) is not None


class TestReadmeToRoutes:
    def test_every_documented_path_exists(self):
        """README 里写的每个路径都能在真实路由里找到（否则是过期文档）"""
        real = _real_routes()
        bad = []
        for template, method in _readme_api_rows():
            for expanded in _expand(template):
                hit = any(_matches(expanded, path) and m == method for path, m in real)
                if not hit:
                    bad.append(f"{method} {template}")
        assert bad == [], "README 写了但路由里没有：" + "；".join(bad)

    def test_table_has_methods_from_known_set(self):
        for _path, method in _readme_api_rows():
            assert method in _METHOD_ORDER, method

    def test_table_is_not_empty(self):
        rows = _readme_api_rows()
        assert len(rows) > 80, f"只解析出 {len(rows)} 行，表格结构可能被改坏了"


class TestRoutesToReadme:
    def test_every_route_is_documented_or_exempt(self):
        """新增接口不写进 README 就红；豁免必须在上面的 EXEMPT 里写原因"""
        rows = _readme_api_rows()
        missing = []
        for path, method in _real_routes():
            if (path, method) in EXEMPT:
                continue
            if any(m == method and _matches(exp, path)
                   for template, m in rows for exp in _expand(template)):
                continue
            missing.append(f"{method} {path}")
        assert missing == [], (
            "这些路由没有写进 README「API 概览」，也没有在 EXEMPT 里写原因：" + "；".join(missing))

    def test_exemptions_are_still_real(self):
        """豁免清单不能挂空：路由删了要同步删豁免"""
        real = set(_real_routes())
        stale = [f"{m} {p}" for (p, m) in EXEMPT if (p, m) not in real]
        assert stale == [], "豁免清单里有不存在的路由：" + "；".join(stale)

    def test_exemptions_have_reasons(self):
        assert all(reason.strip() for reason in EXEMPT.values())


class TestBacktickedPaths:
    _PATH = re.compile(
        r"`((?:backend|tests|frontend/src|scripts|docs|docker|\.github)/[^`\s]+?)`")

    def _exists(self, part: str) -> bool:
        # `file.py:33-36` / `file.py::test_x`：只看冒号前的文件
        part = part.split(":", 1)[0]
        if "*" in part or "{" in part:
            return (ROOT / part).parent.exists()
        if (ROOT / part).exists():
            return True
        # `backend/utils/stats.percentile_rank_inclusive` 这种「模块.函数」写法：
        # 文件按最后一段去掉后的 .py 算，属性名再用 AST 核一遍
        p = Path(part)
        if "." in p.name:
            module = ROOT / p.parent / (p.name.rsplit(".", 1)[0] + ".py")
            if module.exists():
                attr = p.name.rsplit(".", 1)[1]
                return self._defines(module, attr)
        return False

    @staticmethod
    def _defines(module: Path, attr: str) -> bool:
        import ast

        try:
            tree = ast.parse(module.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):  # pragma: no cover - 文件坏掉时另有测试兜
            return False
        return any(
            isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and n.name == attr
            for n in tree.body
        )

    def test_repo_paths_exist(self):
        """README 里反引号引用的仓库路径必须存在

        `a / b` 这种并列写法拆开逐个查；`:行号`、`::测试名`、`*` 通配按规则归一。
        """
        text = README.read_text(encoding="utf-8")
        bad = []
        for raw in self._PATH.findall(text):
            for part in re.split(r"\s+/\s+|、", raw):
                part = part.strip().rstrip(".,;")
                if part and not self._exists(part):
                    bad.append(part)
        assert bad == [], "README 引用了不存在的路径：" + "；".join(sorted(set(bad)))


class TestJsonBlocks:
    def test_json_blocks_parse(self):
        """README 里的 JSON 代码块必须能解析（用户会照着复制）"""
        text = README.read_text(encoding="utf-8")
        blocks = re.findall(r"```json\n(.*?)```", text, re.S)
        assert blocks, "README 里没有 JSON 示例"
        for i, body in enumerate(blocks):
            try:
                json.loads(body)
            except json.JSONDecodeError as e:  # pragma: no cover - 失败时给出块号
                pytest.fail(f"README 第 {i + 1} 个 JSON 块解析失败: {e}")
