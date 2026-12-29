"""Testes unitários dos FrameworkResolvers heurísticos (v4.0)."""

from __future__ import annotations

import json
from pathlib import Path

from codesteer_atlas.config import FRAMEWORK_EDGE_ORIGIN
from codesteer_atlas.frameworks import (
    DjangoResolver,
    FastAPIResolver,
    FrameworkEdge,
    NestJSResolver,
    ReactNextResolver,
    SpringResolver,
    resolve_framework_edges,
)


def _file_nodes(paths: list[str]) -> dict[str, dict]:
    return {
        f"file:{path}": {"id": f"file:{path}", "kind": "file", "label": Path(path).name, "file_path": path}
        for path in paths
    }


def _write(root: Path, rel_path: str, content: str) -> str:
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return rel_path


def test_react_next_resolver_conecta_layout_page_e_boundaries(tmp_path):
    files = [
        _write(tmp_path, "package.json", json.dumps({"dependencies": {"next": "15.0.0"}})),
        _write(tmp_path, "src/app/layout.tsx", "export default function RootLayout() {}"),
        _write(tmp_path, "src/app/dashboard/page.tsx", "export default function Dashboard() {}"),
        _write(tmp_path, "src/app/dashboard/loading.tsx", "export default function Loading() {}"),
        _write(tmp_path, "src/app/dashboard/error.tsx", "export default function Error() {}"),
        _write(tmp_path, "src/app/api/users/route.ts", "export function GET() {}"),
    ]
    manifest_files = set(files)
    nodes = _file_nodes(files)

    resolver = ReactNextResolver()
    assert resolver.detect(manifest_files, tmp_path) is True

    edges, detected = resolve_framework_edges(manifest_files, tmp_path, nodes, [resolver])
    pairs = {(e.source, e.target, e.origin) for e in edges}

    assert detected == ["react_next"]
    assert ("file:src/app/layout.tsx", "file:src/app/dashboard/page.tsx", FRAMEWORK_EDGE_ORIGIN) in pairs
    assert ("file:src/app/layout.tsx", "file:src/app/api/users/route.ts", FRAMEWORK_EDGE_ORIGIN) in pairs
    assert ("file:src/app/dashboard/page.tsx", "file:src/app/dashboard/loading.tsx", FRAMEWORK_EDGE_ORIGIN) in pairs
    assert ("file:src/app/dashboard/page.tsx", "file:src/app/dashboard/error.tsx", FRAMEWORK_EDGE_ORIGIN) in pairs


def test_nestjs_resolver_conecta_module_controllers_providers_e_imports(tmp_path):
    files = [
        _write(tmp_path, "package.json", json.dumps({"dependencies": {"@nestjs/core": "^10.0.0"}})),
        _write(
            tmp_path,
            "src/users/users.module.ts",
            """
@Module({
  imports: [SharedModule],
  controllers: [UsersController],
  providers: [UsersService],
})
export class UsersModule {}
""",
        ),
        _write(tmp_path, "src/users/users.controller.ts", "export class UsersController {}"),
        _write(tmp_path, "src/users/users.service.ts", "export class UsersService {}"),
        _write(tmp_path, "src/shared/shared.module.ts", "export class SharedModule {}"),
    ]
    manifest_files = set(files)
    nodes = _file_nodes(files)

    edges, detected = resolve_framework_edges(manifest_files, tmp_path, nodes, [NestJSResolver()])
    targets = {e.target for e in edges}

    assert detected == ["nestjs"]
    assert targets == {
        "file:src/users/users.controller.ts",
        "file:src/users/users.service.ts",
        "file:src/shared/shared.module.ts",
    }
    assert all(e.origin == FRAMEWORK_EDGE_ORIGIN and e.source == "file:src/users/users.module.ts" for e in edges)


def test_nestjs_resolver_detecta_por_arquivo_module_sem_package_json(tmp_path):
    files = [
        _write(tmp_path, "src/app.module.ts", "@Module({ providers: [AppService] }) export class AppModule {}"),
        _write(tmp_path, "src/app.service.ts", "export class AppService {}"),
    ]
    resolver = NestJSResolver()
    assert resolver.detect(set(files), tmp_path) is True
    assert resolver.detect(set(files), None) is False


def test_fastapi_resolver_conecta_include_router_com_alias_e_relativo(tmp_path):
    files = [
        _write(
            tmp_path,
            "src/api/main.py",
            """
from fastapi import FastAPI
from . import users
from .orders import router as orders_router
from api.health import router as health_router

app = FastAPI()
app.include_router(users.router)
app.include_router(orders_router)
app.include_router(health_router)
""",
        ),
        _write(tmp_path, "src/api/__init__.py", ""),
        _write(tmp_path, "src/api/users.py", "from fastapi import APIRouter\nrouter = APIRouter()\n"),
        _write(tmp_path, "src/api/orders.py", "router = object()\n"),
        _write(tmp_path, "src/api/health.py", "router = object()\n"),
    ]
    manifest_files = set(files)
    nodes = _file_nodes(files)

    edges, detected = resolve_framework_edges(manifest_files, tmp_path, nodes, [FastAPIResolver()])
    targets = {e.target for e in edges}

    assert detected == ["fastapi"]
    assert targets == {
        "file:src/api/users.py",
        "file:src/api/orders.py",
        "file:src/api/health.py",
    }
    assert all(e.origin == FRAMEWORK_EDGE_ORIGIN for e in edges)


def test_django_resolver_conecta_urlpatterns_e_installed_apps(tmp_path):
    files = [
        _write(
            tmp_path,
            "proj/urls.py",
            """
from django.urls import path, include
urlpatterns = [
    path("billing/", include("billing.urls")),
]
""",
        ),
        _write(
            tmp_path,
            "proj/settings.py",
            """
INSTALLED_APPS = [
    "django.contrib.admin",
    "billing",
    "accounts.apps.AccountsConfig",
]
""",
        ),
        _write(tmp_path, "billing/__init__.py", ""),
        _write(tmp_path, "billing/urls.py", "urlpatterns = []\n"),
        _write(tmp_path, "accounts/__init__.py", ""),
        _write(tmp_path, "accounts/apps.py", "class AccountsConfig: pass\n"),
    ]
    manifest_files = set(files)
    nodes = _file_nodes(files)

    edges, detected = resolve_framework_edges(manifest_files, tmp_path, nodes, [DjangoResolver()])
    pairs = {(e.source, e.target) for e in edges}

    assert detected == ["django"]
    assert ("file:proj/urls.py", "file:billing/urls.py") in pairs
    assert ("file:proj/settings.py", "file:billing/__init__.py") in pairs
    assert ("file:proj/settings.py", "file:accounts/apps.py") in pairs
    assert all(e.origin == FRAMEWORK_EDGE_ORIGIN for e in edges)


def test_spring_resolver_conecta_autowired_e_construtor_java_e_kotlin(tmp_path):
    files = [
        _write(
            tmp_path,
            "src/UserController.java",
            """
@RestController
public class UserController {
    @Autowired
    private AuditService auditService;

    public UserController(UserService userService) {}
}
""",
        ),
        _write(tmp_path, "src/UserService.java", "@Service\npublic class UserService {}\n"),
        _write(tmp_path, "src/AuditService.java", "@Component\npublic class AuditService {}\n"),
        _write(
            tmp_path,
            "src/OrderController.kt",
            """
@RestController
class OrderController(private val orderRepo: OrderRepository)
""",
        ),
        _write(tmp_path, "src/OrderRepository.kt", "@Repository\nclass OrderRepository\n"),
    ]
    manifest_files = set(files)
    nodes = _file_nodes(files)

    edges, detected = resolve_framework_edges(manifest_files, tmp_path, nodes, [SpringResolver()])
    pairs = {(e.source, e.target) for e in edges}

    assert detected == ["spring"]
    assert ("file:src/UserController.java", "file:src/UserService.java") in pairs
    assert ("file:src/UserController.java", "file:src/AuditService.java") in pairs
    assert ("file:src/OrderController.kt", "file:src/OrderRepository.kt") in pairs
    assert all(e.origin == FRAMEWORK_EDGE_ORIGIN for e in edges)


def test_resolve_framework_edges_isola_falha_e_avisa_em_stderr(tmp_path, capsys):
    class BrokenResolver:
        name = "broken"

        def detect(self, manifest_files, workspace_root):
            return True

        def resolve(self, manifest_files, workspace_root, nodes):
            raise RuntimeError("boom")

    class GoodResolver:
        name = "good"

        def detect(self, manifest_files, workspace_root):
            return True

        def resolve(self, manifest_files, workspace_root, nodes):
            return [
                FrameworkEdge(source="file:a.py", target="file:b.py", framework=self.name),
                # self-loop e destino inexistente devem ser descartados
                FrameworkEdge(source="file:a.py", target="file:a.py", framework=self.name),
                FrameworkEdge(source="file:a.py", target="file:missing.py", framework=self.name),
            ]

    nodes = _file_nodes(["a.py", "b.py"])
    edges, detected = resolve_framework_edges(
        {"a.py", "b.py"}, tmp_path, nodes, [BrokenResolver(), GoodResolver()]
    )

    captured = capsys.readouterr()
    assert "broken" in captured.err
    assert "boom" in captured.err
    assert len(edges) == 1
    assert edges[0].source == "file:a.py"
    assert edges[0].target == "file:b.py"
    assert detected == ["broken", "good"]


def test_resolvers_sem_workspace_root_degradam_sem_excecao():
    files = {"src/app.py", "src/User.java", "src/app.ts", "proj/urls.py"}
    nodes = _file_nodes(sorted(files))
    edges, detected = resolve_framework_edges(files, None, nodes)

    assert edges == []
    assert detected == []


def test_guards_de_leitura_json_invalido_e_sintaxe_quebrada(tmp_path):
    from codesteer_atlas.frameworks import (
        _index_symbols_by_name,
        _read_package_json_deps,
        _read_workspace_file,
    )

    outside = tmp_path.parent / "outside-secret.txt"
    outside.write_text("secret", encoding="utf-8")
    try:
        assert _read_workspace_file(tmp_path, "../outside-secret.txt") is None
    finally:
        outside.unlink(missing_ok=True)

    _write(tmp_path, "package.json", "{invalid json")
    assert _read_package_json_deps(tmp_path) == set()
    _write(tmp_path, "package.json", "[]")
    assert _read_package_json_deps(tmp_path) == set()

    # Símbolos já indexados entram no mapa sem depender de regex
    nodes = {
        "file:src/svc.ts": {"id": "file:src/svc.ts", "kind": "file", "file_path": "src/svc.ts"},
        "sym:src/svc.ts#Svc": {
            "id": "sym:src/svc.ts#Svc",
            "kind": "symbol",
            "label": "Svc",
            "file_path": "src/svc.ts",
        },
        "sym:src/svc.ts#Svc.run": {
            "id": "sym:src/svc.ts#Svc.run",
            "kind": "symbol",
            "label": "Svc.run",
            "file_path": "src/svc.ts",
        },
        "sym:src/other.py#Py": {
            "id": "sym:src/other.py#Py",
            "kind": "symbol",
            "label": "Py",
            "file_path": "src/other.py",
        },
    }
    assert _index_symbols_by_name(nodes, (".ts",)) == {"Svc": ["src/svc.ts"]}

    # FastAPI e Django toleram SyntaxError e arquivos irrelevantes
    bad_files = {
        _write(tmp_path, "src/broken.py", "def (broken\ninclude_router(x)\n"),
        _write(tmp_path, "proj/urls.py", "urlpatterns = [\n"),
        _write(tmp_path, "proj/settings.py", "INSTALLED_APPS = [\n"),
        _write(
            tmp_path,
            "src/abs_app.py",
            "import api.mod\nfrom api.mod import *\napp.include_router(api.router)\n",
        ),
    }
    assert FastAPIResolver().resolve(bad_files, tmp_path, _file_nodes(sorted(bad_files))) == []
    assert DjangoResolver().resolve(bad_files, tmp_path, _file_nodes(sorted(bad_files))) == []
    assert (
        DjangoResolver().resolve(
            {_write(tmp_path, "empty/urls.py", "x = 1\n")}, tmp_path, {}
        )
        == []
    )
    assert (
        ReactNextResolver().detect({"src/plain.ts"}, tmp_path) is False
    )
    assert (
        NestJSResolver().resolve(
            {_write(tmp_path, "src/a.module.ts", "@Module({ providers: [Missing] })")},
            tmp_path,
            {},
        )
        == []
    )
    assert (
        SpringResolver().resolve(
            {_write(tmp_path, "src/Empty.java", "public class Empty {}")},
            tmp_path,
            {},
        )
        == []
    )

