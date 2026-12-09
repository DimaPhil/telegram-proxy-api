"""Repository invariants enforced as code: the read-only surface, provider boundaries, packaging and gates."""

from __future__ import annotations

import ast
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import yaml
from fastapi.routing import APIRoute
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

from telegram_proxy_api import rpc_policy
from telegram_proxy_api.app import create_app
from telegram_proxy_api.config import Settings
from telegram_proxy_api.gateway import TelethonGateway

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "src" / "telegram_proxy_api"
CLI = ROOT / "cli" / "src" / "telegram_proxy_cli"
LOCK_COMMAND = (
    "uv pip compile pyproject.toml cli/pyproject.toml --extra dev --universal --output-file requirements.lock"
)

# The owner-authorized exception to read-only: join a public channel, then mute and archive it.
JOIN_ROUTE = ("POST", "/chats/{chat_id}/join")
# Telethon requests are classified by rpc_policy, which also checks every request at runtime: Get* reads, reviewed
# non-Get reads with a reason, and the join steps. The short names below are what server modules import.
JOIN_REQUESTS = {name.rsplit(".", 1)[-1] for name in rpc_policy.JOIN_REQUESTS}
# Telethon client and message/dialog helpers that change account state; none may appear in the server.
WRITE_METHODS = {
    "archive",
    "click",
    "delete",
    "delete_dialog",
    "delete_messages",
    "edit",
    "edit_folder",
    "edit_message",
    "forward_messages",
    "forward_to",
    "mark_read",
    "pin",
    "pin_message",
    "reply",
    "send_file",
    "send_message",
    "send_read_acknowledge",
    "unpin",
    "unpin_message",
}
CLIENT_NAMES = {"client", "_client"}
# High-level TelegramClient members the gateway may touch. Add only methods that cannot change account state.
TELETHON_CLIENT_MEMBERS = {
    "add_event_handler",
    "connect",
    "disconnect",
    "download_profile_photo",
    "get_dialogs",
    "get_entity",
    "get_input_entity",
    "get_me",
    "get_messages",
    "is_user_authorized",
    "iter_download",
    "iter_messages",
    "session",
}
# On a session miss, get_entity/get_input_entity with a string silently call contacts.resolveUsername.
ENTITY_LOOKUP_FUNCTIONS = {"_full_entity", "_resolve_numeric", "_resolve_remote_name"}


def parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def functions(tree: ast.AST) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    return [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]


def enclosing(tree: ast.Module) -> dict[ast.AST, str]:
    owner: dict[ast.AST, str] = {}
    for function in functions(tree):
        for node in ast.walk(function):
            owner[node] = function.name  # innermost wins: ast.walk visits outer functions first
    return owner


def test_http_surface_is_read_only_except_join() -> None:
    app = create_app(settings=Settings(_env_file=None))
    writes = {
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute)
        for method in route.methods - {"GET", "HEAD"}
    }

    assert writes == {JOIN_ROUTE}, "The API is read-only; chats_join is the only owner-authorized write."


def test_every_route_has_an_explicit_operation_id() -> None:
    app = create_app(settings=Settings(_env_file=None))
    missing = [
        route.path
        for route in app.routes
        if isinstance(route, APIRoute) and route.include_in_schema and not route.operation_id
    ]

    assert missing == [], "Pass a stable operation_id=...; CLI commands and the OpenAPI snapshot key on it."


def test_readme_lists_every_operation() -> None:
    app = create_app(settings=Settings(_env_file=None))
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    missing = [
        f"{method} {route.path}"
        for route in app.routes
        if isinstance(route, APIRoute) and route.include_in_schema
        for method in sorted(route.methods - {"HEAD"})
        if not re.search(rf"`{re.escape(method)} {re.escape(route.path)}(`|\?)", readme)
    ]

    assert missing == [], "Add these operations to the README API Surface list."


def test_telethon_requests_are_reads_except_the_join() -> None:
    imported: dict[str, Path] = {}
    qualified: dict[str, str] = {}
    aliases: dict[str, str] = {}
    for path in sorted(SERVER.rglob("*.py")):
        for node in ast.walk(parse(path)):
            if isinstance(node, ast.Import):
                assert not any(alias.name.startswith("telethon.tl.functions") for alias in node.names), path
            if isinstance(node, ast.ImportFrom) and node.module:
                names = {alias.name for alias in node.names}
                assert not (node.module in {"telethon", "telethon.tl"} and "functions" in names), path
                if node.module.startswith("telethon.tl.functions"):
                    imported.update(dict.fromkeys(names, path))
                    namespace = node.module.removeprefix("telethon.tl.functions").lstrip(".")
                    qualified.update({name: f"{namespace}.{name}" if namespace else name for name in names})
                    aliases.update({alias.asname: alias.name for alias in node.names if alias.asname})
    writes = {name for name in imported if not rpc_policy.is_read(qualified[name])}

    assert writes <= JOIN_REQUESTS, (
        f"Unreviewed Telethon request(s) {sorted(writes - JOIN_REQUESTS)}. A read goes in rpc_policy."
        "READ_REQUESTS_NOT_NAMED_GET with a reason; a write needs the owner's approval, so do not extend JOIN_REQUESTS."
    )
    elsewhere = {name for name, path in imported.items() if name in JOIN_REQUESTS and path.name != "gateway.py"}
    assert elsewhere == set(), f"Join, mute and archive requests belong to TelethonGateway.join_chat: {elsewhere}"
    gateway = parse(SERVER / "gateway.py")
    owner = enclosing(gateway)
    used_outside_join = {
        aliases.get(node.id, node.id)
        for node in ast.walk(gateway)
        if isinstance(node, ast.Name)
        and aliases.get(node.id, node.id) in JOIN_REQUESTS
        and owner.get(node) not in {None, "_join_channel"}
    }
    assert used_outside_join == set(), "Join, mute and archive requests belong to TelethonGateway._join_channel only."


def test_join_steps_run_only_inside_the_runtime_join_scope() -> None:
    gateway = parse(SERVER / "gateway.py")
    owner = enclosing(gateway)
    callers = {
        (owner.get(node), name)
        for node in ast.walk(gateway)
        if isinstance(node, ast.Call)
        and (name := getattr(node.func, "attr", None) or getattr(node.func, "id", None))
        in {"_join_channel", "join_scope"}
    }
    scoped = [
        call
        for node in ast.walk(gateway)
        if isinstance(node, ast.With)
        and any(getattr(getattr(item.context_expr, "func", None), "id", None) == "join_scope" for item in node.items)
        for call in ast.walk(node)
        if isinstance(call, ast.Call) and getattr(call.func, "attr", None) == "_join_channel"
    ]

    assert callers == {("join_chat", "join_scope"), ("join_chat", "_join_channel")}, callers
    assert len(scoped) == 1, "TelethonGateway.join_chat must call _join_channel inside `with join_scope():`."
    assert TelethonGateway.__init__.__kwdefaults__["client_factory"] is rpc_policy.ReadOnlyTelegramClient, (
        "The server's Telethon client must be ReadOnlyTelegramClient so every RPC is checked before it is sent."
    )


def server_trees() -> list[tuple[Path, ast.Module]]:
    # auth_cli.py is the interactive login tool; it legitimately sends the login code.
    return [(path, parse(path)) for path in sorted(SERVER.rglob("*.py")) if path.name != "auth_cli.py"]


def on_client(node: ast.Attribute) -> bool:
    value = node.value
    return (isinstance(value, ast.Attribute) and value.attr in CLIENT_NAMES) or (
        isinstance(value, ast.Name) and value.id in CLIENT_NAMES
    )


def test_telethon_client_members_are_allowlisted() -> None:
    used = {
        f"{path.name}:{node.attr}"
        for path, tree in server_trees()
        if path.name != "bot_client.py"  # its _client is httpx; test_bot_api_methods_are_reads covers it
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and on_client(node) and node.attr not in TELETHON_CLIENT_MEMBERS
    }

    assert used == set(), (
        f"Unreviewed TelegramClient members {sorted(used)}. Add only methods that cannot change account state."
    )


def test_no_telethon_write_helpers_are_called() -> None:
    calls = {
        f"{path.name}:{node.lineno}:{node.func.attr}"
        for path, tree in server_trees()
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in WRITE_METHODS
    }

    assert calls == set(), (
        f"Write helpers {sorted(calls)} would send, edit, delete, mark read, press buttons or archive. "
        "The API is read-only except chats_join."
    )


def test_entity_lookups_stay_in_the_resolution_helpers() -> None:
    gateway = parse(SERVER / "gateway.py")
    owner = enclosing(gateway)
    callers = {
        owner.get(node, "<module>")
        for node in ast.walk(gateway)
        if isinstance(node, ast.Attribute) and node.attr in {"get_entity", "get_input_entity"} and on_client(node)
    }

    assert callers <= ENTITY_LOOKUP_FUNCTIONS, (
        "client.get_entity/get_input_entity resolve unknown strings remotely; use _session_input_entity, "
        f"_resolve_numeric or _resolve_remote_name instead of calling them from {sorted(callers - ENTITY_LOOKUP_FUNCTIONS)}"
    )


def test_bot_api_methods_are_reads() -> None:
    tree = parse(SERVER / "bot_client.py")
    owner = enclosing(tree)
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"_call", "_object"}
        ):
            continue
        keyword = next((kw.value for kw in node.keywords if kw.arg == "method"), None)
        method = node.args[0] if node.args else keyword
        assert method is not None, f"Bot API call without a method name (line {node.lineno})"
        if isinstance(method, ast.Constant):
            assert isinstance(method.value, str) and method.value.startswith("get"), (
                f"Bot API call {method.value!r}: the Bot client is read-only get* methods; it never sends, "
                "acts as the bot or deletes webhooks (operators remove webhooks themselves)."
            )
        else:
            assert owner.get(node) == "_object", f"Bot API method must be a literal get* name (line {node.lineno})"
    url_users = {
        owner.get(node)
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr == "_url" and isinstance(node.ctx, ast.Load)
    }
    assert url_users <= {"_call", "open_file", None}, (
        f"Only _call (literal get* methods) and open_file may build Bot API URLs, not {sorted(map(str, url_users))}"
    )


def test_cli_imports_only_stdlib_httpx_and_itself() -> None:
    allowed = set(sys.stdlib_module_names) | {"httpx", "telegram_proxy_cli"}
    foreign = set()
    for path in CLI.rglob("*.py"):
        for node in ast.walk(parse(path)):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                modules = [node.module]
            else:
                continue
            foreign |= {f"{path.name}:{name}" for name in modules if name.split(".")[0] not in allowed}
    project = tomllib.loads((ROOT / "cli" / "pyproject.toml").read_text(encoding="utf-8"))["project"]

    assert foreign == set(), "The CLI is HTTP-only: no server, Telethon, session or Bot imports."
    assert [re.split(r"[<>=!~\[ ]", item)[0] for item in project["dependencies"]] == ["httpx"]


def test_api_and_cli_release_with_one_version() -> None:
    versions = {
        tomllib.loads((ROOT / name).read_text(encoding="utf-8"))["project"]["version"]
        for name in ("pyproject.toml", "cli/pyproject.toml")
    }

    assert versions == {"0.1.0"}, (
        "The release workflow stamps the version from the tag in its build checkout; keep 0.1.0 in both manifests "
        "and never commit a version bump."
    )


def test_both_suites_keep_the_80_percent_coverage_gate() -> None:
    for name in ("pyproject.toml", "cli/pyproject.toml"):
        addopts = tomllib.loads((ROOT / name).read_text(encoding="utf-8"))["tool"]["pytest"]["ini_options"]["addopts"]
        match = re.search(r"--cov-fail-under=(\d+)", addopts)
        assert match and int(match.group(1)) >= 80, name
    check = (ROOT / "scripts" / "check.py").read_text(encoding="utf-8")
    for step in (
        '"ruff", "check"',
        '"ruff", "format", "--check"',
        '"mypy"',
        '"vulture"',
        "export_openapi.py",
        '"cli/tests"',
    ):
        assert step in check, step


def test_static_analysis_and_mutation_gates_are_not_relaxed() -> None:
    tools = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]
    overrides = tools["mypy"].get("overrides", [])

    assert tools["mypy"]["strict"] is True
    assert all(override["module"] == ["telethon.*"] for override in overrides), "Fix types instead of relaxing mypy."
    assert {"B", "UP", "ASYNC", "RUF", "DTZ"} <= set(tools["ruff"]["lint"]["select"])
    assert tools["vulture"]["min_confidence"] <= 60
    floor = re.search(r"^MINIMUM_KILL_RATE = ([0-9.]+)$", (ROOT / "scripts" / "mutation.py").read_text(), re.M)
    assert floor and float(floor.group(1)) >= 0.84, "Raise the mutation floor as tests improve; never lower it."


def test_lock_satisfies_every_declared_dependency() -> None:
    locked: dict[str, set[Version]] = {}
    for line in (ROOT / "requirements.lock").read_text(encoding="utf-8").splitlines():
        if line and not line.startswith((" ", "#")):
            pin = Requirement(line)
            locked.setdefault(canonicalize_name(pin.name), set()).add(Version(next(iter(pin.specifier)).version))
    stale = []
    for manifest in ("pyproject.toml", "cli/pyproject.toml"):
        project = tomllib.loads((ROOT / manifest).read_text(encoding="utf-8"))["project"]
        extras = [item for items in project.get("optional-dependencies", {}).values() for item in items]
        for requirement in map(Requirement, [*project["dependencies"], *extras]):
            versions = locked.get(canonicalize_name(requirement.name), set())
            if not any(requirement.specifier.contains(version, prereleases=True) for version in versions):
                stale.append(str(requirement))

    assert stale == [], f"requirements.lock does not satisfy {stale}; run: {LOCK_COMMAND}"


def test_cli_wheel_declares_every_packaged_resource() -> None:
    package_data = tomllib.loads((ROOT / "cli" / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["setuptools"][
        "package-data"
    ]["telegram_proxy_cli"]
    tracked = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "--", "cli/src/telegram_proxy_cli"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    resources = {
        str(Path(path).relative_to("cli/src/telegram_proxy_cli")) for path in tracked if not path.endswith(".py")
    }

    assert resources == set(package_data), "List every non-Python CLI file in cli/pyproject.toml package-data."


def test_compose_builds_on_the_bridge_network_and_publishes_on_loopback() -> None:
    services = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]

    assert "telegram-proxy" in services, "Downstream Compose stacks call http://telegram-proxy:4040."
    for name, service in services.items():
        # Compose v5 builds through Bake, which needs an interactive grant for build.network: host.
        assert "network" not in service.get("build", {}), f"{name}: build.network breaks Compose v5 Bake builds."
        # Docker port rules bypass host firewalls such as ufw; host networking would bypass the loopback binding.
        assert all(str(port).startswith("127.0.0.1:") for port in service.get("ports", [])), (
            f"{name}: publish on 127.0.0.1 only; Docker port rules bypass host firewalls such as ufw."
        )
        assert "network_mode" not in service, f"{name}: host networking bypasses the loopback-only port binding."
    assert "${PORT:-4040}" in str(services["telegram-proxy"]["ports"]), "Downstream stacks call port 4040 by default."


def test_provider_provenance_is_per_request() -> None:
    gateway = parse(SERVER / "gateway.py")
    facade = next(node for node in gateway.body if isinstance(node, ast.ClassDef) and node.name == "TelegramGateway")
    targets = [
        target
        for node in ast.walk(facade)
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign))
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
    ]
    shared = {
        target.attr
        for target in targets
        if isinstance(target, ast.Attribute)
        and isinstance(target.value, ast.Name)
        and target.value.id == "self"
        and re.search(r"(^|_)(provider|fallback)", target.attr)
    }

    assert shared == set(), "meta.provider and meta.fallback_used belong to each request's GatewayResult."


def test_telethon_pacer_calls_are_never_nested() -> None:
    gateway = parse(SERVER / "gateway.py")
    telethon = next(node for node in gateway.body if isinstance(node, ast.ClassDef) and node.name == "TelethonGateway")
    methods = {node.name: node for node in telethon.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    pacer = {"_call", "_history_call"}

    def self_calls(node: ast.AST) -> set[str]:
        return {
            sub.func.attr
            for sub in ast.walk(node)
            if isinstance(sub, ast.Call)
            and isinstance(sub.func, ast.Attribute)
            and isinstance(sub.func.value, ast.Name)
            and sub.func.value.id == "self"
        }

    paced = set(pacer)
    while grown := {name for name, node in methods.items() if name not in paced and self_calls(node) & paced}:
        paced |= grown
    nested = []
    for name, method in methods.items():
        if name in pacer:
            continue
        local = {
            node.name: node
            for node in ast.walk(method)
            if isinstance(node, ast.AsyncFunctionDef) and node is not method
        }
        for call in ast.walk(method):
            if not (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and isinstance(call.func.value, ast.Name)
                and call.func.value.id == "self"
                and call.func.attr in pacer
            ):
                continue
            for argument in [*call.args, *(keyword.value for keyword in call.keywords)]:
                inner = self_calls(argument)
                for sub in ast.walk(argument):
                    if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id in local:
                        inner |= self_calls(local[sub.func.id])
                if inner & paced:
                    nested.append(f"{name}:{call.lineno}")

    # The pacer has a fixed number of slots; an awaitable that waits for another slot deadlocks once they run out.
    assert nested == [], f"Never pass an awaitable that itself takes a pacer slot to _call/_history_call: {nested}"


def test_request_paths_never_sleep_to_retry() -> None:
    # Telethon already sleeps through flood waits up to flood_sleep_threshold and remembers longer deadlines only
    # in memory, so a restart forgets them. Longer waits must surface as 429 with Retry-After, not a server sleep.
    allowed = {("gateway", "_supervise_telethon"), ("gateway", "_poll_loop"), ("pacing", "slot")}
    sleeps = set()
    for path in sorted(SERVER.rglob("*.py")):
        tree = parse(path)
        owner = enclosing(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and (
                (isinstance(node.func, ast.Attribute) and node.func.attr == "sleep")
                or (isinstance(node.func, ast.Name) and node.func.id == "sleep")
            ):
                sleeps.add((path.stem, owner.get(node, "<module>")))

    assert sleeps <= allowed, (
        f"Only background loops and the pacer may sleep: {sorted(sleeps - allowed)}. "
        "Surface longer flood waits as 429 with Retry-After; do not retry or sleep in a request path."
    )
    threshold = Settings.model_fields["telegram_flood_sleep_threshold"].default
    assert threshold <= 5, "Raising the default flood_sleep_threshold makes every request wait out longer floods."


def test_telethon_rpcs_go_through_the_pacer() -> None:
    gateway = parse(SERVER / "gateway.py")
    telethon = next(node for node in gateway.body if isinstance(node, ast.ClassDef) and node.name == "TelethonGateway")
    # Lifecycle calls run before requests are served; downloads hold _download_limiter for the whole transfer.
    unpaced_allowed = {"start", "reconnect", "_download_chunks"}

    def on_self_client(node: ast.AST) -> bool:
        return (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "self"
            and node.attr in CLIENT_NAMES
        )

    unpaced = []
    for method in telethon.body:
        if not isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)) or method.name in unpaced_allowed:
            continue
        paced: set[int] = set()
        helpers: set[str] = set()
        for call in ast.walk(method):
            if (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and isinstance(call.func.value, ast.Name)
                and call.func.value.id == "self"
                and call.func.attr in {"_call", "_history_call"}
            ):
                for argument in [*call.args, *(keyword.value for keyword in call.keywords)]:
                    for sub in ast.walk(argument):
                        paced.add(id(sub))
                        if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name):
                            helpers.add(sub.func.id)
        for inner in ast.walk(method):
            if (
                isinstance(inner, (ast.FunctionDef, ast.AsyncFunctionDef))
                and inner is not method
                and inner.name in helpers
            ):
                paced |= {id(sub) for sub in ast.walk(inner)}
        for call in ast.walk(method):
            if isinstance(call, ast.Call) and id(call) not in paced:
                if on_self_client(call.func) or (
                    isinstance(call.func, ast.Attribute) and on_self_client(call.func.value)
                ):
                    unpaced.append(f"{method.name}:{call.lineno}")

    assert unpaced == [], (
        f"Telethon RPCs outside self._call/_history_call: {unpaced}. The pacer bounds concurrency and spacing on the "
        "owner's personal account and maps flood waits to 429 and revoked sessions to 503."
    )


# Server architecture as data. Each module lists the sibling modules and third-party packages it may import, so a new
# dependency edge is a deliberate edit here rather than an accident. Leaves (errors, models, pacing, bot_store) stay
# framework-free; Telethon stays behind the gateway and serializers; HTTP frameworks stay in the HTTP layer.
SERVER_IMPORTS: dict[str, tuple[set[str], set[str]]] = {
    "__init__": (set(), set()),
    "errors": (set(), set()),
    "models": (set(), {"pydantic"}),
    "pacing": (set(), set()),
    "bot_store": (set(), {"cryptography"}),
    "bot_client": ({"errors"}, {"httpx"}),
    "config": ({"bot_client"}, {"pydantic", "pydantic_settings"}),
    "session": ({"config"}, {"telethon"}),
    "serializers": ({"models"}, {"telethon"}),
    "updates": ({"models"}, {"telethon"}),
    "rpc_policy": (set(), {"telethon"}),
    "bot_serializers": ({"bot_client", "models", "serializers"}, {"pydantic"}),
    "gateway": (
        {
            "bot_client",
            "bot_serializers",
            "bot_store",
            "config",
            "errors",
            "models",
            "pacing",
            "rpc_policy",
            "serializers",
            "session",
            "updates",
        },
        {"telethon"},
    ),
    "responses": ({"gateway", "models"}, {"starlette"}),
    "dependencies": ({"config", "errors", "gateway"}, {"fastapi"}),
    "app": ({"config", "dependencies", "errors", "gateway", "models", "responses", "updates"}, {"fastapi", "yaml"}),
    "main": ({"app", "config"}, {"uvicorn"}),
    "auth_cli": ({"config", "session"}, {"telethon"}),
}


def module_imports(path: Path) -> tuple[set[str], set[str]]:
    internal: set[str] = set()
    external: set[str] = set()
    for node in ast.walk(parse(path)):
        if isinstance(node, ast.ImportFrom) and node.level == 1:
            internal |= {node.module.split(".")[0]} if node.module else {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            external.add(node.module.split(".")[0])
        elif isinstance(node, ast.Import):
            external |= {alias.name.split(".")[0] for alias in node.names}
    assert not any(name == "telegram_proxy_api" for name in external), f"{path.name}: use relative imports"
    return internal, external - set(sys.stdlib_module_names) - {"__future__"}


def test_server_modules_import_only_their_declared_dependencies() -> None:
    modules = {path.stem: path for path in SERVER.glob("*.py")}
    assert set(modules) == set(SERVER_IMPORTS), "Declare each new or removed server module in SERVER_IMPORTS."
    violations = []
    for name, path in sorted(modules.items()):
        internal, external = module_imports(path)
        allowed_internal, allowed_external = SERVER_IMPORTS[name]
        violations += [f"{name} -> .{module}" for module in sorted(internal - allowed_internal)]
        violations += [f"{name} -> {package}" for package in sorted(external - allowed_external)]

    assert violations == [], (
        f"Undeclared dependency edges {violations}. Keep Telethon behind gateway/serializers and frameworks in the "
        "HTTP layer; if the edge is intended, add it to SERVER_IMPORTS."
    )


def test_server_import_graph_is_acyclic() -> None:
    # The imports the code actually has, so an unused permission in SERVER_IMPORTS cannot fail an acyclic refactor.
    graph = {path.stem: module_imports(path)[0] for path in SERVER.glob("*.py")}
    visiting: set[str] = set()
    done: set[str] = set()

    def visit(name: str, trail: tuple[str, ...]) -> None:
        assert name not in visiting, f"Import cycle: {' -> '.join((*trail, name))}"
        if name in done:
            return
        visiting.add(name)
        for dependency in sorted(graph.get(name, set())):
            visit(dependency, (*trail, name))
        visiting.discard(name)
        done.add(name)

    for name in sorted(graph):
        visit(name, ())
