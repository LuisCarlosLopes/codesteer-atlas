"""
Resolvers heurísticos e plugáveis de frameworks para o grafo de código (v4.0).

Cada aresta emitida carrega `origin = FRAMEWORK_EDGE_ORIGIN` ("framework_heuristic")
para declarar explicitamente sua natureza heurística (Princípio II da Constitution).
Toda falha individual degrada com aviso em `stderr` sem interromper o build do grafo.
"""

from __future__ import annotations

import ast
import json
import posixpath
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Protocol, Sequence, Set, Tuple

from codesteer_atlas.config import FRAMEWORK_EDGE_ORIGIN, MAX_FILE_SIZE

_JS_TS_EXTS = (".tsx", ".jsx", ".ts", ".js")
_NEXT_ROUTE_ENTRY_STEMS = frozenset({"page", "route", "loading", "error", "not-found", "template"})
_NEXT_BOUNDARY_STEMS = frozenset({"loading", "error", "not-found", "template"})

_NEST_MODULE_RE = re.compile(r"@Module\s*\(\s*\{(.*?)\}\s*\)", re.DOTALL)
_NEST_ARRAY_KEY_RE = re.compile(
    r"\b(?:controllers|providers|imports|exports)\s*:\s*\[([^\]]*)\]",
    re.DOTALL,
)
_IDENT_RE = re.compile(r"\b([A-Za-z_$][A-Za-z0-9_$]*)\b")
_TS_CLASS_RE = re.compile(r"\bclass\s+([A-Za-z_$][A-Za-z0-9_$]*)\b")

_SPRING_BEAN_ANNOTATION_RE = re.compile(
    r"@(?:Service|Repository|Component|RestController|Controller)\b"
)
_SPRING_CLASS_RE = re.compile(
    r"(?:@(?:Service|Repository|Component|RestController|Controller)(?:\s*\([^)]*\))?\s*)+"
    r"(?:public\s+|internal\s+|open\s+|final\s+|abstract\s+)*"
    r"(?:class|interface|object)\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.DOTALL,
)
_SPRING_CONSUMER_ANNOTATION_RE = re.compile(r"@(?:RestController|Controller|Service|Component)\b")
_SPRING_AUTOWIRED_FIELD_RE = re.compile(
    r"@Autowired(?:\s*\([^)]*\))?\s+(?:private\s+|protected\s+|public\s+|final\s+|lateinit\s+var\s+|val\s+|var\s+)*"
    r"([A-Z][A-Za-z0-9_]*)(?:<[^>]*>)?\s+[A-Za-z_][A-Za-z0-9_]*",
    re.DOTALL,
)
_SPRING_KT_AUTOWIRED_RE = re.compile(
    r"@Autowired(?:\s*\([^)]*\))?\s+(?:lateinit\s+)?(?:private\s+|protected\s+|public\s+)*"
    r"(?:var|val)\s+[A-Za-z_][A-Za-z0-9_]*\s*:\s*([A-Z][A-Za-z0-9_]*)",
    re.DOTALL,
)
_SPRING_CONSTRUCTOR_PARAM_RE = re.compile(r"\b([A-Z][A-Za-z0-9_]*)(?:<[^>]*>)?\s+[a-z_][A-Za-z0-9_]*")
_SPRING_KT_PARAM_RE = re.compile(r"\b[a-z_][A-Za-z0-9_]*\s*:\s*([A-Z][A-Za-z0-9_]*)")


@dataclass(frozen=True)
class FrameworkEdge:
    """Aresta heurística produzida por um `FrameworkResolver`."""

    source: str
    target: str
    kind: str = "imports"
    origin: str = FRAMEWORK_EDGE_ORIGIN
    framework: str = ""


class FrameworkResolver(Protocol):
    """Contrato mínimo de um resolver de framework plugável."""

    name: str

    def detect(self, manifest_files: Set[str], workspace_root: Optional[Path]) -> bool:
        """Retorna `True` se houver sinais determinísticos do framework no workspace."""
        ...

    def resolve(
        self,
        manifest_files: Set[str],
        workspace_root: Optional[Path],
        nodes: Dict[str, dict],
    ) -> List[FrameworkEdge]:
        """Emite arestas heurísticas entre nós já existentes no grafo."""
        ...


def _read_workspace_file(workspace_root: Optional[Path], rel_path: str) -> Optional[str]:
    """Lê um arquivo relativo com guarda contra path traversal e tamanho excessivo."""
    if workspace_root is None:
        return None
    try:
        root_resolved = Path(workspace_root).resolve()
        candidate = (root_resolved / rel_path).resolve()
        candidate.relative_to(root_resolved)
        if not candidate.is_file() or candidate.stat().st_size > MAX_FILE_SIZE:
            return None
        return candidate.read_text(encoding="utf-8", errors="ignore")
    except (OSError, ValueError):
        return None


def _read_package_json_deps(workspace_root: Optional[Path]) -> Set[str]:
    """Retorna nomes de dependências declaradas no `package.json` raiz."""
    raw = _read_workspace_file(workspace_root, "package.json")
    if not raw:
        return set()
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return set()
    if not isinstance(data, dict):
        return set()
    deps: Set[str] = set()
    for section in ("dependencies", "devDependencies", "peerDependencies"):
        block = data.get(section)
        if isinstance(block, dict):
            deps.update(str(key) for key in block)
    return deps


def _index_symbols_by_name(
    nodes: Dict[str, dict], extensions: Tuple[str, ...]
) -> Dict[str, List[str]]:
    """Mapeia nome simples de símbolo (ex.: `UsersService`) → arquivos que o declaram."""
    by_name: Dict[str, List[str]] = {}
    for node in nodes.values():
        if node.get("kind") != "symbol":
            continue
        file_path = node.get("file_path") or ""
        if not file_path.lower().endswith(extensions):
            continue
        label = str(node.get("label") or "")
        if not label or "." in label:
            continue
        paths = by_name.setdefault(label, [])
        if file_path not in paths:
            paths.append(file_path)
    return {name: sorted(paths) for name, paths in by_name.items()}


def _is_next_app_dir_file(file_path: str) -> Optional[Tuple[str, str, str]]:
    """
    Se o arquivo pertence ao App Router (`app/...` ou `src/app/...`), retorna
    `(app_root, rel_dir, stem)`. Caso contrário, `None`.
    """
    base = posixpath.basename(file_path)
    stem, ext = posixpath.splitext(base)
    if ext.lower() not in _JS_TS_EXTS or stem not in _NEXT_ROUTE_ENTRY_STEMS | {"layout"}:
        return None
    parts = file_path.split("/")
    for idx, part in enumerate(parts[:-1]):
        if part == "app":
            app_root = "/".join(parts[: idx + 1])
            rel_dir = "/".join(parts[: -1])
            return app_root, rel_dir, stem
    return None


class ReactNextResolver:
    """Conecta rotas, layouts e boundaries do Next.js App Router."""

    name = "react_next"

    def detect(self, manifest_files: Set[str], workspace_root: Optional[Path]) -> bool:
        deps = _read_package_json_deps(workspace_root)
        if "next" in deps or "react" in deps:
            return True
        return any(_is_next_app_dir_file(path) is not None for path in manifest_files)

    def resolve(
        self,
        manifest_files: Set[str],
        workspace_root: Optional[Path],
        nodes: Dict[str, dict],
    ) -> List[FrameworkEdge]:
        del workspace_root, nodes
        layouts_by_dir: Dict[str, str] = {}
        boundaries_by_dir: Dict[str, List[str]] = {}
        entries: List[Tuple[str, str, str, str]] = []

        for file_path in sorted(manifest_files):
            info = _is_next_app_dir_file(file_path)
            if info is None:
                continue
            app_root, rel_dir, stem = info
            if stem == "layout":
                layouts_by_dir.setdefault(rel_dir, file_path)
            else:
                entries.append((app_root, rel_dir, stem, file_path))
                if stem in _NEXT_BOUNDARY_STEMS:
                    boundaries_by_dir.setdefault(rel_dir, []).append(file_path)

        edges: List[FrameworkEdge] = []
        for app_root, rel_dir, stem, file_path in entries:
            cursor = rel_dir
            while True:
                layout_path = layouts_by_dir.get(cursor)
                if layout_path and layout_path != file_path:
                    edges.append(
                        FrameworkEdge(
                            source=f"file:{layout_path}",
                            target=f"file:{file_path}",
                            kind="imports",
                            framework=self.name,
                        )
                    )
                    break
                if cursor == app_root or "/" not in cursor:
                    break
                cursor = posixpath.dirname(cursor)

            if stem == "page":
                for boundary in boundaries_by_dir.get(rel_dir, ()):
                    if boundary != file_path:
                        edges.append(
                            FrameworkEdge(
                                source=f"file:{file_path}",
                                target=f"file:{boundary}",
                                kind="imports",
                                framework=self.name,
                            )
                        )
        return edges


class NestJSResolver:
    """Conecta `@Module({ controllers, providers, imports, exports })` às classes do índice."""

    name = "nestjs"

    def detect(self, manifest_files: Set[str], workspace_root: Optional[Path]) -> bool:
        if "@nestjs/core" in _read_package_json_deps(workspace_root):
            return True
        if workspace_root is None:
            return False
        for file_path in sorted(manifest_files):
            if not file_path.lower().endswith((".ts", ".js")):
                continue
            if not file_path.endswith((".module.ts", ".module.js")):
                continue
            content = _read_workspace_file(workspace_root, file_path)
            if content and "@Module(" in content:
                return True
        return False

    def resolve(
        self,
        manifest_files: Set[str],
        workspace_root: Optional[Path],
        nodes: Dict[str, dict],
    ) -> List[FrameworkEdge]:
        if workspace_root is None:
            return []
        class_to_files = _index_symbols_by_name(nodes, (".ts", ".js"))
        ts_js_files = sorted(p for p in manifest_files if p.lower().endswith((".ts", ".js")))

        # Completa o mapa de classes a partir dos arquivos caso os símbolos ainda não tenham nó
        for file_path in ts_js_files:
            content = _read_workspace_file(workspace_root, file_path)
            if not content:
                continue
            for match in _TS_CLASS_RE.finditer(content):
                paths = class_to_files.setdefault(match.group(1), [])
                if file_path not in paths:
                    paths.append(file_path)

        edges: List[FrameworkEdge] = []
        for file_path in ts_js_files:
            content = _read_workspace_file(workspace_root, file_path)
            if not content or "@Module(" not in content:
                continue
            for mod_match in _NEST_MODULE_RE.finditer(content):
                body = mod_match.group(1)
                for arr_match in _NEST_ARRAY_KEY_RE.finditer(body):
                    for ident_match in _IDENT_RE.finditer(arr_match.group(1)):
                        symbol = ident_match.group(1)
                        for target_file in class_to_files.get(symbol, ()):
                            if target_file != file_path:
                                edges.append(
                                    FrameworkEdge(
                                        source=f"file:{file_path}",
                                        target=f"file:{target_file}",
                                        kind="imports",
                                        framework=self.name,
                                    )
                                )
        return edges


def _resolve_python_module_in_manifest(module: str, manifest_files: Set[str]) -> Optional[str]:
    """Resolve módulo pontuado Python em layouts raiz, `src/` ou `lib/`."""
    parts = [part for part in module.split(".") if part]
    while parts:
        joined = "/".join(parts)
        for prefix in ("", "src/", "lib/"):
            for candidate in (f"{prefix}{joined}.py", f"{prefix}{joined}/__init__.py"):
                normalized = posixpath.normpath(candidate)
                if normalized in manifest_files:
                    return normalized
        parts = parts[:-1]
    return None


def _python_import_aliases(tree: ast.AST, file_path: str, manifest_files: Set[str]) -> Dict[str, str]:
    """Mapeia nome local importado → arquivo `.py` presente no manifest."""
    aliases: Dict[str, str] = {}
    base_dir = posixpath.dirname(file_path)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                resolved = _resolve_python_module_in_manifest(alias.name, manifest_files)
                if resolved:
                    key = alias.asname or alias.name.split(".")[0]
                    aliases[key] = resolved
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                anchor = base_dir
                for _ in range(max(node.level - 1, 0)):
                    anchor = posixpath.dirname(anchor)
                rel_mod = posixpath.normpath(
                    posixpath.join(anchor, module.replace(".", "/")) if module else anchor
                )
            else:
                rel_mod = ""
            for alias in node.names:
                if alias.name == "*":
                    continue
                target: Optional[str] = None
                if node.level:
                    for candidate in (
                        posixpath.normpath(f"{rel_mod}/{alias.name}.py"),
                        posixpath.normpath(f"{rel_mod}/{alias.name}/__init__.py"),
                        posixpath.normpath(f"{rel_mod}.py"),
                        posixpath.normpath(f"{rel_mod}/__init__.py"),
                    ):
                        if candidate in manifest_files:
                            target = candidate
                            break
                else:
                    full = f"{module}.{alias.name}" if module else alias.name
                    target = _resolve_python_module_in_manifest(full, manifest_files)
                if target:
                    aliases[alias.asname or alias.name] = target
    return aliases


class FastAPIResolver:
    """Conecta entrypoints FastAPI aos módulos passados em `include_router(...)`."""

    name = "fastapi"

    def detect(self, manifest_files: Set[str], workspace_root: Optional[Path]) -> bool:
        if workspace_root is None:
            return False
        for file_path in sorted(manifest_files):
            if not file_path.endswith(".py"):
                continue
            content = _read_workspace_file(workspace_root, file_path)
            if content and ("include_router(" in content or "APIRouter(" in content):
                return True
        return False

    def resolve(
        self,
        manifest_files: Set[str],
        workspace_root: Optional[Path],
        nodes: Dict[str, dict],
    ) -> List[FrameworkEdge]:
        del nodes
        if workspace_root is None:
            return []
        edges: List[FrameworkEdge] = []
        for file_path in sorted(manifest_files):
            if not file_path.endswith(".py"):
                continue
            content = _read_workspace_file(workspace_root, file_path)
            if not content or "include_router(" not in content:
                continue
            try:
                tree = ast.parse(content)
            except SyntaxError:
                continue
            aliases = _python_import_aliases(tree, file_path, manifest_files)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                if not isinstance(node.func, ast.Attribute) or node.func.attr != "include_router":
                    continue
                if not node.args:
                    continue
                arg = node.args[0]
                root_name: Optional[str] = None
                if isinstance(arg, ast.Name):
                    root_name = arg.id
                elif isinstance(arg, ast.Attribute) and isinstance(arg.value, ast.Name):
                    root_name = arg.value.id
                if not root_name:
                    continue
                target_file = aliases.get(root_name)
                if target_file and target_file != file_path:
                    edges.append(
                        FrameworkEdge(
                            source=f"file:{file_path}",
                            target=f"file:{target_file}",
                            kind="imports",
                            framework=self.name,
                        )
                    )
        return edges


class DjangoResolver:
    """Conecta `urls.py` (`include(...)`) e `settings.py` (`INSTALLED_APPS`) aos apps locais."""

    name = "django"

    def detect(self, manifest_files: Set[str], workspace_root: Optional[Path]) -> bool:
        if workspace_root is None:
            return False
        for file_path in sorted(manifest_files):
            base = posixpath.basename(file_path)
            if base not in ("urls.py", "settings.py"):
                continue
            content = _read_workspace_file(workspace_root, file_path)
            if not content:
                continue
            if base == "urls.py" and "urlpatterns" in content:
                return True
            if base == "settings.py" and "INSTALLED_APPS" in content:
                return True
        return False

    def _resolve_urls_file(
        self, file_path: str, content: str, manifest_files: Set[str]
    ) -> List[FrameworkEdge]:
        try:
            tree = ast.parse(content)
        except SyntaxError:
            return []
        edges: List[FrameworkEdge] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func_name = (
                node.func.id
                if isinstance(node.func, ast.Name)
                else node.func.attr
                if isinstance(node.func, ast.Attribute)
                else ""
            )
            if func_name != "include" or not node.args:
                continue
            first = node.args[0]
            if not isinstance(first, ast.Constant) or not isinstance(first.value, str):
                continue
            target = _resolve_python_module_in_manifest(first.value, manifest_files)
            if target and target != file_path:
                edges.append(
                    FrameworkEdge(
                        source=f"file:{file_path}",
                        target=f"file:{target}",
                        kind="imports",
                        framework=self.name,
                    )
                )
        return edges

    def _resolve_settings_file(
        self, file_path: str, content: str, manifest_files: Set[str]
    ) -> List[FrameworkEdge]:
        try:
            tree = ast.parse(content)
        except SyntaxError:
            return []
        edges: List[FrameworkEdge] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign):
                continue
            if not any(
                isinstance(target, ast.Name) and target.id == "INSTALLED_APPS"
                for target in node.targets
            ):
                continue
            if not isinstance(node.value, (ast.List, ast.Tuple)):
                continue
            for elt in node.value.elts:
                if not isinstance(elt, ast.Constant) or not isinstance(elt.value, str):
                    continue
                target = _resolve_python_module_in_manifest(elt.value, manifest_files)
                if target and target != file_path:
                    edges.append(
                        FrameworkEdge(
                            source=f"file:{file_path}",
                            target=f"file:{target}",
                            kind="imports",
                            framework=self.name,
                        )
                    )
        return edges

    def resolve(
        self,
        manifest_files: Set[str],
        workspace_root: Optional[Path],
        nodes: Dict[str, dict],
    ) -> List[FrameworkEdge]:
        del nodes
        if workspace_root is None:
            return []
        edges: List[FrameworkEdge] = []
        for file_path in sorted(manifest_files):
            base = posixpath.basename(file_path)
            if base not in ("urls.py", "settings.py"):
                continue
            content = _read_workspace_file(workspace_root, file_path)
            if not content:
                continue
            if base == "urls.py" and "urlpatterns" in content:
                edges.extend(self._resolve_urls_file(file_path, content, manifest_files))
            elif base == "settings.py" and "INSTALLED_APPS" in content:
                edges.extend(self._resolve_settings_file(file_path, content, manifest_files))
        return edges


class SpringResolver:
    """Conecta controllers/services Spring aos beans injetados via `@Autowired` ou construtor."""

    name = "spring"

    def detect(self, manifest_files: Set[str], workspace_root: Optional[Path]) -> bool:
        if workspace_root is None:
            return False
        for file_path in sorted(manifest_files):
            if not file_path.lower().endswith((".java", ".kt")):
                continue
            content = _read_workspace_file(workspace_root, file_path)
            if content and _SPRING_BEAN_ANNOTATION_RE.search(content):
                return True
        return False

    def resolve(
        self,
        manifest_files: Set[str],
        workspace_root: Optional[Path],
        nodes: Dict[str, dict],
    ) -> List[FrameworkEdge]:
        del nodes
        if workspace_root is None:
            return []
        source_files = sorted(
            path for path in manifest_files if path.lower().endswith((".java", ".kt"))
        )
        beans: Dict[str, List[str]] = {}
        contents: Dict[str, str] = {}

        for file_path in source_files:
            content = _read_workspace_file(workspace_root, file_path)
            if not content:
                continue
            contents[file_path] = content
            for match in _SPRING_CLASS_RE.finditer(content):
                beans.setdefault(match.group(1), []).append(file_path)

        edges: List[FrameworkEdge] = []
        for file_path, content in contents.items():
            if not _SPRING_CONSUMER_ANNOTATION_RE.search(content):
                continue
            is_kotlin = file_path.lower().endswith(".kt")
            referenced_types: Set[str] = set()

            for match in _SPRING_AUTOWIRED_FIELD_RE.finditer(content):
                referenced_types.add(match.group(1))
            if is_kotlin:
                for match in _SPRING_KT_AUTOWIRED_RE.finditer(content):
                    referenced_types.add(match.group(1))

            for class_match in _SPRING_CLASS_RE.finditer(content):
                class_name = class_match.group(1)
                if is_kotlin:
                    ctor_re = re.compile(
                        rf"\bclass\s+{re.escape(class_name)}\s*\(([^)]*)\)", re.DOTALL
                    )
                    for ctor_match in ctor_re.finditer(content):
                        for param_match in _SPRING_KT_PARAM_RE.finditer(ctor_match.group(1)):
                            referenced_types.add(param_match.group(1))
                else:
                    ctor_re = re.compile(
                        rf"\b(?:public|protected|private)?\s*{re.escape(class_name)}\s*\(([^)]*)\)",
                        re.DOTALL,
                    )
                    for ctor_match in ctor_re.finditer(content):
                        for param_match in _SPRING_CONSTRUCTOR_PARAM_RE.finditer(
                            ctor_match.group(1)
                        ):
                            referenced_types.add(param_match.group(1))

            for type_name in sorted(referenced_types):
                for target_file in beans.get(type_name, ()):
                    if target_file != file_path:
                        edges.append(
                            FrameworkEdge(
                                source=f"file:{file_path}",
                                target=f"file:{target_file}",
                                kind="imports",
                                framework=self.name,
                            )
                        )
        return edges


DEFAULT_FRAMEWORK_RESOLVERS: Tuple[FrameworkResolver, ...] = (
    ReactNextResolver(),
    NestJSResolver(),
    FastAPIResolver(),
    DjangoResolver(),
    SpringResolver(),
)


def resolve_framework_edges(
    manifest_files: Set[str],
    workspace_root: Optional[Path],
    nodes: Dict[str, dict],
    resolvers: Optional[Sequence[FrameworkResolver]] = None,
) -> Tuple[List[FrameworkEdge], List[str]]:
    """
    Executa todos os resolvers registrados com degradação isolada por resolver.

    Retorna `(edges, frameworks_detected)` com dedup determinístico.
    """
    active_resolvers: Iterable[FrameworkResolver] = (
        DEFAULT_FRAMEWORK_RESOLVERS if resolvers is None else resolvers
    )
    edges: List[FrameworkEdge] = []
    detected: List[str] = []
    seen_edges: Set[Tuple[str, str, str]] = set()

    for resolver in active_resolvers:
        try:
            if not resolver.detect(manifest_files, workspace_root):
                continue
            detected.append(resolver.name)
            for edge in resolver.resolve(manifest_files, workspace_root, nodes):
                if edge.source == edge.target:
                    continue
                if edge.source not in nodes or edge.target not in nodes:
                    continue
                key = (edge.source, edge.target, edge.kind)
                if key in seen_edges:
                    continue
                seen_edges.add(key)
                edges.append(edge)
        except Exception as exc:
            print(
                f"[atlas] Falha no framework resolver '{resolver.name}': {exc}",
                file=sys.stderr,
            )

    return edges, sorted(set(detected))
