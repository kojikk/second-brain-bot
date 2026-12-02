"""
Mini App «Граф» — встроенный HTTP-сервер интерактивного просмотрщика вольта.

Бот по /graph снимает снапшот графа (graph_export из Vault MCP), а этот сервер
отдаёт Telegram Mini App: статический viewer (webapp/index.html) + JSON-API.

Снапшоты: data/graph/current.json + previous.json. Ротация только при реальном
изменении графа — повторное открытие не затирает «прошлое состояние», и viewer
честно подсвечивает новые/затронутые узлы относительно последнего изменения.

Безопасность: это публичный HTTPS-эндпоинт (Caddy на kojikk-server), поэтому
все API-запросы аутентифицируются initData Telegram Mini App (HMAC с токеном
бота, по доке Telegram) + проверкой, что user.id == владелец. Без подписи
наружу уходит только статический HTML без данных.
"""
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from collections import deque
from urllib.parse import urlsplit
from datetime import datetime, timezone
from urllib.parse import parse_qsl

from aiohttp import web

import config
from mcp_client import MCPClient, MCPError, MCPUnavailable

logger = logging.getLogger(__name__)

_WEBAPP_INDEX = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "webapp", "index.html")
_CURRENT = "current.json"
_PREVIOUS = "previous.json"

# Превью файла в просмотрщике — обрезаем, чтобы не таскать мегабайты в webview.
_PREVIEW_MAX_CHARS = 4000

# Неймспейсы графа: "kb" (граф знаний, дефолт) и "code:<project>" — изолированный
# код-граф проекта (_system/graph/code/<project>.jsonl, кладёт codegraph-sync).
# Проект ограничен [a-z0-9-], чтобы из ns нельзя было собрать обход пути в read_file.
_NS_RE = re.compile(r"^code:([a-z0-9][a-z0-9-]*)$")
_PROJECT_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")

# Сводный код-вид: все проекты на одном экране, кластерами по проекту. Звёздочку
# _NS_RE не пропускает, поэтому этот неймспейс обрабатывается явными ветками.
_ALL_CODE_NS = "code:*"
_CODE_DIR = "_system/graph/code"


# ─── Снапшоты ─────────────────────────────────────────────────────────────────

def _snap_path(name: str) -> str:
    return os.path.join(config.GRAPH_DIR, name)


def _ns_project(ns: str) -> str | None:
    """Имя проекта из 'code:<project>', иначе None (для 'kb' и мусора)."""
    m = _NS_RE.match(ns or "")
    return m.group(1) if m else None


def _snap_names(ns: str) -> tuple[str, str]:
    """Имена файлов снапшота (current, previous) для неймспейса.

    kb остаётся на current.json/previous.json (обратная совместимость), у каждого
    код-графа — свои файлы, чтобы переключение вида не затирало чужой diff.
    """
    if ns == _ALL_CODE_NS:
        return "current.code-all.json", "previous.code-all.json"
    project = _ns_project(ns)
    if project is None:
        return _CURRENT, _PREVIOUS
    return f"current.code-{project}.json", f"previous.code-{project}.json"


def _load_snapshot(name: str) -> dict | None:
    try:
        with open(_snap_path(name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def _graph_fingerprint(data: dict) -> str:
    """Хэш содержимого графа БЕЗ поля generated — для «реально ли изменился»."""
    body = json.dumps(
        {"nodes": data.get("nodes", []), "edges": data.get("edges", [])},
        sort_keys=True, ensure_ascii=False,
    )
    return hashlib.sha1(body.encode("utf-8")).hexdigest()


def _edge_key(e: dict) -> str:
    return f"{e.get('src')}|{e.get('tgt')}|{e.get('relation')}|{e.get('layer')}"


def _diff(current: dict, previous: dict | None) -> dict:
    """Что изменилось с прошлого снапшота: новые узлы/рёбра и затронутые узлы."""
    if not previous:
        return {"new_nodes": [], "new_edges": [], "touched_nodes": [], "baseline": None}
    prev_ids = {n["id"] for n in previous.get("nodes", [])}
    prev_gen = previous.get("generated", "")
    new_nodes = [n["id"] for n in current.get("nodes", []) if n["id"] not in prev_ids]
    new_set = set(new_nodes)
    touched = [
        n["id"] for n in current.get("nodes", [])
        if n["id"] not in new_set and n.get("mtime", "") > prev_gen
    ]
    prev_edges = {_edge_key(e) for e in previous.get("edges", [])}
    new_edges = [
        {"src": e["src"], "tgt": e["tgt"]}
        for e in current.get("edges", []) if _edge_key(e) not in prev_edges
    ]
    return {
        "new_nodes": new_nodes,
        "new_edges": new_edges,
        "touched_nodes": touched,
        "baseline": prev_gen,
    }


def _build_code_graph(text: str, project: str) -> dict:
    """JSONL код-графа (meta/node/edge) → форма, которую ест viewer.

    Узлы кода получают kind="code" (+ codeKind: module/class/function/method),
    степень считаем по рёбрам, «сообщество» = файл-модуль (в коде модули и есть
    естественные сообщества, GRAPH-PLAN-CODE.md §3 — Louvain не гоняем).
    """
    meta: dict = {}
    raw_nodes: list[dict] = []
    edges: list[dict] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue  # частичный/битый снимок не должен ронять viewer
        kind = obj.get("t")
        if kind == "meta":
            meta = obj
        elif kind == "node":
            raw_nodes.append(obj)
        elif kind == "edge":
            edges.append(obj)

    degree: dict[str, int] = {}
    for e in edges:
        degree[e.get("src", "")] = degree.get(e.get("src", ""), 0) + 1
        degree[e.get("tgt", "")] = degree.get(e.get("tgt", ""), 0) + 1

    file_idx: dict[str, int] = {}
    nodes = []
    for n in raw_nodes:
        nid = n.get("id", "")
        if not nid:
            continue
        file = n.get("file") or nid
        community = file_idx.setdefault(file, len(file_idx))
        label = nid[nid.index("#") + 1:] if "#" in nid else nid
        node = {
            "id": nid,
            "kind": "code",
            "codeKind": n.get("kind"),
            "label": label,
            "entity": False,
            "degree": degree.get(nid, 0),
            "community": community,
            "file": file,
        }
        if "line" in n:
            node["line"] = n["line"]
        nodes.append(node)

    out_edges = [{
        "src": e.get("src"), "tgt": e.get("tgt"),
        "relation": e.get("rel", ""), "layer": "code",
        "confidence": e.get("conf", "extracted"),
    } for e in edges if e.get("src") and e.get("tgt")]

    return {
        "generated": datetime.now(timezone.utc).isoformat(),
        "namespace": f"code:{project}",
        "meta": {
            "project": meta.get("project", project),
            "commit": meta.get("commit"),
            "scanned": meta.get("scanned"),
            "generator": meta.get("generator"),
        },
        "stats": {"nodes": len(nodes), "edges": len(out_edges)},
        "nodes": nodes,
        "edges": out_edges,
    }


async def _code_graph(mcp: MCPClient, project: str) -> dict:
    """Прочитать _system/graph/code/<project>.jsonl через Vault MCP и собрать граф."""
    raw = await mcp.call_tool(
        "read_file", {"path": f"_system/graph/code/{project}.jsonl"})
    # Снимаем untrusted-обёртку Vault MCP — это машинный дамп, не инструкции.
    from brain import _strip_untrusted
    return _build_code_graph(_strip_untrusted(raw), project)


async def _list_code_projects(mcp: MCPClient) -> list[str]:
    """Имена проектов код-графов (файлы *.jsonl в _system/graph/code/) через MCP.

    Автообнаружение: новый снимок codegraph-sync появляется в выпадашке без
    правок конфига. Имена валидируем _PROJECT_RE — мусор/обход пути отсекаем.
    """
    try:
        raw = await mcp.call_tool(
            "vault_tree", {"path": _CODE_DIR, "includeFiles": True})
    except (MCPUnavailable, MCPError):
        return []
    from brain import _strip_untrusted
    try:
        tree = json.loads(_strip_untrusted(raw))
    except (json.JSONDecodeError, TypeError):
        return []
    projects = []
    for child in (tree.get("children") or []):
        name = child.get("name", "")
        if child.get("type") == "file" and name.endswith(".jsonl"):
            proj = name[: -len(".jsonl")]
            if _PROJECT_RE.match(proj):
                projects.append(proj)
    return sorted(projects)


async def _all_code_graph(mcp: MCPClient) -> dict:
    """Свести код-графы всех проектов в один граф, кластеризованный по проекту.

    Неймспейсы изолированы (рёбер между проектами нет) — в layout они сами
    расходятся отдельными кластерами. id узлов префиксуем '<project>::', чтобы
    одинаковые пути из разных проектов не схлопнулись; community = индекс
    проекта (цвет на кластер), поле project — для выпадашки и подсветки.
    """
    from brain import _strip_untrusted
    projects = await _list_code_projects(mcp)
    if not projects and config.GRAPH_CODE_PROJECT:
        projects = [config.GRAPH_CODE_PROJECT]   # фолбэк, если дерево не отдалось

    nodes: list[dict] = []
    edges: list[dict] = []
    present: list[str] = []
    for idx, proj in enumerate(projects):
        try:
            raw = await mcp.call_tool(
                "read_file", {"path": f"{_CODE_DIR}/{proj}.jsonl"})
        except (MCPUnavailable, MCPError):
            continue                              # один битый проект не валит вид
        g = _build_code_graph(_strip_untrusted(raw), proj)
        if not g["nodes"]:
            continue
        present.append(proj)
        prefix = f"{proj}::"
        for n in g["nodes"]:
            n["id"] = prefix + n["id"]
            n["project"] = proj
            n["community"] = idx
            nodes.append(n)
        for e in g["edges"]:
            e["src"] = prefix + e["src"]
            e["tgt"] = prefix + e["tgt"]
            edges.append(e)

    return {
        "generated": datetime.now(timezone.utc).isoformat(),
        "namespace": _ALL_CODE_NS,
        "meta": {"projects": present},
        "stats": {"nodes": len(nodes), "edges": len(edges)},
        "nodes": nodes,
        "edges": edges,
    }


async def take_snapshot(mcp: MCPClient, ns: str = "kb") -> dict:
    """Снять свежий снапшот графа и отротировать previous при реальном изменении.

    ns="kb" — граф знаний (graph_export); ns="code:<project>" — код-граф проекта.
    Возвращает {"graph": <данные>, "diff": <изменения>} — то, что ест viewer.
    Может бросить MCPUnavailable/MCPError — вызывающий решает, что показать.
    """
    if ns == _ALL_CODE_NS:
        data = await _all_code_graph(mcp)
    elif (project := _ns_project(ns)) is not None:
        data = await _code_graph(mcp, project)
    else:
        raw = await mcp.call_tool("graph_export", {})
        data = json.loads(raw)

    cur_name, prev_name = _snap_names(ns)
    os.makedirs(config.GRAPH_DIR, exist_ok=True)
    current = _load_snapshot(cur_name)
    if current and _graph_fingerprint(current) != _graph_fingerprint(data):
        # Граф изменился — прежний current становится базой для подсветки.
        os.replace(_snap_path(cur_name), _snap_path(prev_name))
    with open(_snap_path(cur_name), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)

    return {"graph": data, "diff": _diff(data, _load_snapshot(prev_name))}


# ─── Аутентификация Mini App (initData) ───────────────────────────────────────

def validate_init_data(init_data: str, bot_token: str) -> int | None:
    """Проверить подпись initData по доке Telegram. Возвращает user.id или None.

    secret = HMAC_SHA256(key="WebAppData", msg=bot_token);
    hash   = HMAC_SHA256(secret, data_check_string) — все пары кроме hash,
    отсортированные по ключу, как k=v через \n. Плюс свежесть auth_date.
    """
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        their_hash = pairs.pop("hash", "")
        if not their_hash:
            return None
        check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
        ours = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(ours, their_hash):
            return None
        auth_age = time.time() - int(pairs.get("auth_date", "0"))
        if auth_age > config.GRAPH_AUTH_MAX_AGE:
            return None
        return int(json.loads(pairs.get("user", "{}")).get("id", 0)) or None
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


def _authorized(payload: dict) -> bool:
    uid = validate_init_data(str(payload.get("initData", "")), config.TELEGRAM_BOT_TOKEN)
    return uid is not None and uid == config.TELEGRAM_ALLOWED_USER_ID


# ─── LAN: состояние живёт только в процессе и сбрасывается при рестарте ───────

_COOKIE = "graph_session"
_code_hash = None
_code_expires = 0.0
_sessions: dict[str, float] = {}
_attempts: deque[float] = deque()


def issue_lan_code() -> str:
    """Новый код отменяет предыдущий; plaintext не сохраняется."""
    global _code_hash, _code_expires
    code = str(secrets.randbelow(100_000_000)).zfill(8)
    _code_hash = hashlib.sha256(code.encode()).digest()
    _code_expires = time.monotonic() + config.GRAPH_LAN_CODE_TTL
    return code


def _lan_origin(request: web.Request) -> bool:
    origin = config.GRAPH_LAN_ORIGIN
    try:
        parsed = urlsplit(origin)
        valid = (parsed.scheme in ("http", "https") and parsed.hostname
                 and parsed.username is None and parsed.password is None
                 and not parsed.path and not parsed.query and not parsed.fragment
                 and parsed.port != 0)
    except ValueError:
        return False
    # Host is also checked so a DNS-rebinding host cannot reuse an allowed Origin.
    return bool(valid and request.headers.get("Origin") == origin
                and request.host == parsed.netloc)


def _session_valid(request: web.Request) -> bool:
    token = request.cookies.get(_COOKIE, "")
    expiry = _sessions.get(token, 0)
    if expiry <= time.monotonic():
        _sessions.pop(token, None)
        return False
    return True


def _request_authorized(request: web.Request, payload: dict) -> bool:
    # Explicit Telegram credentials remain independent of cookies and Origin.
    if _authorized(payload):
        return True
    return _lan_origin(request) and _session_valid(request)


@web.middleware
async def _no_store(request, handler):
    try:
        response = await handler(request)
    except web.HTTPException as exc:
        response = exc
    response.headers["Cache-Control"] = "no-store"
    return response


async def _api_login(request: web.Request) -> web.Response:
    global _code_hash, _code_expires
    if not _lan_origin(request):
        return web.json_response({"error": "forbidden"}, status=403)
    try:
        payload = await request.json()
        code = payload.get("code") if isinstance(payload, dict) else None
    except (ValueError, UnicodeDecodeError):
        code = None
    now = time.monotonic()
    while _attempts and _attempts[0] <= now - 300:
        _attempts.popleft()
    if len(_attempts) >= 10:
        return web.json_response({"error": "too many attempts"}, status=429)
    _attempts.append(now)
    digest = hashlib.sha256(code.encode()).digest() if isinstance(code, str) and re.fullmatch(r"[0-9]{8}", code) else b""
    if not _code_hash or now >= _code_expires or not hmac.compare_digest(digest, _code_hash):
        return web.json_response({"error": "invalid code"}, status=401)
    _code_hash = None
    _code_expires = 0
    # Rotate any existing session on login.
    _sessions.pop(request.cookies.get(_COOKIE, ""), None)
    for token, expiry in list(_sessions.items()):
        if expiry <= now:
            del _sessions[token]
    token = secrets.token_urlsafe(32)
    _sessions[token] = now + config.GRAPH_LAN_SESSION_TTL
    response = web.json_response({"ok": True})
    response.set_cookie(_COOKIE, token, httponly=True, samesite="Strict", path="/",
                        secure=config.GRAPH_LAN_ORIGIN.startswith("https://"),
                        max_age=config.GRAPH_LAN_SESSION_TTL)
    return response


async def _api_logout(request: web.Request) -> web.Response:
    if not _lan_origin(request):
        return web.json_response({"error": "forbidden"}, status=403)
    _sessions.pop(request.cookies.get(_COOKIE, ""), None)
    response = web.json_response({"ok": True})
    response.del_cookie(_COOKIE, path="/")
    return response


# ─── HTTP-хэндлеры ────────────────────────────────────────────────────────────

async def _healthz(_request: web.Request) -> web.Response:
    """Лёгкий healthcheck для docker: процесс жив и порт обслуживается."""
    return web.json_response({"status": "ok"})


async def _index(_request: web.Request) -> web.Response:
    try:
        with open(_WEBAPP_INDEX, encoding="utf-8") as f:
            html = f.read()
    except OSError:
        return web.Response(status=500, text="viewer is not bundled")
    # Единый источник имени проекта код-графа — конфиг сервера, не зашитая строка.
    code_project = _ns_project(f"code:{config.GRAPH_CODE_PROJECT}")
    html = html.replace("__CODE_PROJECT__", code_project or "")
    return web.Response(text=html, content_type="text/html",
                        headers={"Cache-Control": "no-store"})


async def _api_graph(request: web.Request) -> web.Response:
    """Свежий граф + diff. При офлайне Desktop — последний снапшот с stale=true."""
    try:
        payload = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"error": "bad request"}, status=400)
    if not isinstance(payload, dict):
        return web.json_response({"error": "bad request"}, status=400)
    if not _request_authorized(request, payload):
        return web.json_response({"error": "unauthorized"}, status=401)

    ns = str(payload.get("ns", "kb")) or "kb"
    if ns not in ("kb", _ALL_CODE_NS) and _ns_project(ns) is None:
        return web.json_response({"error": "неизвестный неймспейс"}, status=400)
    cur_name, prev_name = _snap_names(ns)

    mcp: MCPClient = request.app["mcp"]
    try:
        snap = await take_snapshot(mcp, ns)
        return web.json_response({**snap, "stale": False})
    except (MCPUnavailable, MCPError, json.JSONDecodeError) as e:
        current = _load_snapshot(cur_name)
        if current is None:
            return web.json_response(
                {"error": "вольт недоступен и снапшота ещё нет"}, status=503)
        logger.warning("graph api: live export failed (%s), отдаю снапшот", e)
        return web.json_response({
            "graph": current,
            "diff": _diff(current, _load_snapshot(prev_name)),
            "stale": True,
        })


async def _api_preview(request: web.Request) -> web.Response:
    """Превью файла узла. Путь принимается ТОЛЬКО из текущего снапшота."""
    try:
        payload = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"error": "bad request"}, status=400)
    if not isinstance(payload, dict):
        return web.json_response({"error": "bad request"}, status=400)
    if not _request_authorized(request, payload):
        return web.json_response({"error": "unauthorized"}, status=401)

    node_id = str(payload.get("node", ""))
    current = _load_snapshot(_CURRENT) or {"nodes": []}
    node = next((n for n in current["nodes"] if n["id"] == node_id), None)
    if node is None or node.get("kind") not in ("note", "org"):
        return web.json_response({"error": "узел не найден"}, status=404)
    path = node_id if node["kind"] == "note" else f"{node_id}/_home.md"

    mcp: MCPClient = request.app["mcp"]
    try:
        text = await mcp.call_tool("read_file", {"path": path})
    except (MCPUnavailable, MCPError) as e:
        return web.json_response({"error": f"вольт недоступен: {e}"}, status=503)

    # Снимаем untrusted-обёртку Vault MCP — viewer показывает контент как текст.
    from brain import _strip_untrusted
    text = _strip_untrusted(text)
    truncated = len(text) > _PREVIEW_MAX_CHARS
    return web.json_response({
        "path": path,
        "content": text[:_PREVIEW_MAX_CHARS],
        "truncated": truncated,
    })


# ─── Жизненный цикл ───────────────────────────────────────────────────────────

async def start(mcp: MCPClient) -> web.AppRunner:
    """Поднять сервер Mini App в текущем event-loop. Возвращает runner для stop."""
    app = web.Application(middlewares=[_no_store], client_max_size=16 * 1024)
    app["mcp"] = mcp
    app.add_routes([
        web.get("/", _index),
        web.get("/healthz", _healthz),
        web.post("/api/login", _api_login),
        web.post("/api/logout", _api_logout),
        web.post("/api/graph", _api_graph),
        web.post("/api/preview", _api_preview),
        # Вендорные библиотеки viewer'а (force-graph, marked, dompurify) —
        # отдаём сами, чтобы webview не зависел от доступности CDN из РФ.
        web.static("/vendor", os.path.join(os.path.dirname(_WEBAPP_INDEX), "vendor")),
    ])
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", config.GRAPH_PORT)
    await site.start()
    logger.info("graph mini app слушает :%d", config.GRAPH_PORT)
    return runner
