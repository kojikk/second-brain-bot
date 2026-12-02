"""Mini App «Граф»: аутентификация initData, diff снапшотов, ротация."""
import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

import pytest
from aiohttp import web, CookieJar
from aiohttp.test_utils import TestClient, TestServer

import config
import graph_app
from graph_app import (_all_code_graph, _build_code_graph, _diff,
                       _list_code_projects, _ns_project, _snap_names,
                       take_snapshot, validate_init_data)

BOT_TOKEN = "123456:TEST-token"


def _make_init_data(user_id: int = 1, auth_age_sec: int = 10,
                    token: str = BOT_TOKEN, tamper: bool = False) -> str:
    pairs = {
        "auth_date": str(int(time.time()) - auth_age_sec),
        "query_id": "AAE",
        "user": json.dumps({"id": user_id, "first_name": "K"}),
    }
    check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    h = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    if tamper:
        h = ("0" if h[0] != "0" else "1") + h[1:]
    return urlencode({**pairs, "hash": h})


# --- validate_init_data ---

def test_init_data_valid():
    assert validate_init_data(_make_init_data(user_id=42), BOT_TOKEN) == 42


def test_init_data_bad_hash():
    assert validate_init_data(_make_init_data(tamper=True), BOT_TOKEN) is None


def test_init_data_wrong_token():
    data = _make_init_data(token="999:OTHER")
    assert validate_init_data(data, BOT_TOKEN) is None


def test_init_data_expired(monkeypatch):
    monkeypatch.setattr(config, "GRAPH_AUTH_MAX_AGE", 60)
    data = _make_init_data(auth_age_sec=3600)
    assert validate_init_data(data, BOT_TOKEN) is None


def test_init_data_garbage():
    assert validate_init_data("", BOT_TOKEN) is None
    assert validate_init_data("hash=zzz&user=not-json", BOT_TOKEN) is None


# --- diff ---

def _node(nid: str, mtime: str = "") -> dict:
    n = {"id": nid, "kind": "note", "label": nid, "entity": False, "degree": 1}
    if mtime:
        n["mtime"] = mtime
    return n


def test_diff_no_baseline():
    d = _diff({"nodes": [_node("a.md")], "edges": []}, None)
    assert d["new_nodes"] == [] and d["baseline"] is None


def test_diff_new_touched_and_edges():
    previous = {
        "generated": "2026-06-10T00:00:00Z",
        "nodes": [_node("a.md", "2026-06-01T00:00:00Z"), _node("b.md", "2026-06-01T00:00:00Z")],
        "edges": [{"src": "a.md", "tgt": "b.md", "relation": "ссылается", "layer": "derived"}],
    }
    current = {
        "generated": "2026-06-12T00:00:00Z",
        "nodes": [
            _node("a.md", "2026-06-11T00:00:00Z"),   # изменён после prev.generated
            _node("b.md", "2026-06-01T00:00:00Z"),   # не тронут
            _node("c.md", "2026-06-12T00:00:00Z"),   # новый
        ],
        "edges": [
            {"src": "a.md", "tgt": "b.md", "relation": "ссылается", "layer": "derived"},
            {"src": "a.md", "tgt": "c.md", "relation": "использует", "layer": "semantic"},
        ],
    }
    d = _diff(current, previous)
    assert d["new_nodes"] == ["c.md"]
    assert d["touched_nodes"] == ["a.md"]
    assert d["new_edges"] == [{"src": "a.md", "tgt": "c.md"}]
    assert d["baseline"] == "2026-06-10T00:00:00Z"


# --- take_snapshot: ротация previous только при реальном изменении ---

class _FakeMCP:
    def __init__(self, payloads: list[dict]):
        self._payloads = list(payloads)

    async def call_tool(self, name: str, args: dict) -> str:
        assert name == "graph_export"
        return json.dumps(self._payloads.pop(0), ensure_ascii=False)


def _export(nodes: list[dict], generated: str) -> dict:
    return {"generated": generated, "stats": {"nodes": len(nodes), "edges": 0},
            "nodes": nodes, "edges": []}


@pytest.mark.asyncio
async def test_snapshot_rotation(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "GRAPH_DIR", str(tmp_path))
    v1 = _export([_node("a.md")], "2026-06-10T00:00:00Z")
    v1_again = _export([_node("a.md")], "2026-06-10T01:00:00Z")   # тот же граф, новый generated
    v2 = _export([_node("a.md"), _node("b.md", "2026-06-12T00:00:00Z")], "2026-06-12T00:00:00Z")

    mcp = _FakeMCP([v1, v1_again, v2])

    s1 = await take_snapshot(mcp)
    assert s1["diff"]["baseline"] is None            # первого previous ещё нет

    s2 = await take_snapshot(mcp)
    assert s2["diff"]["baseline"] is None            # граф не менялся — ротации не было

    s3 = await take_snapshot(mcp)
    assert s3["diff"]["new_nodes"] == ["b.md"]       # ротация: prev = v1*, новый узел виден


# --- код-граф: парсинг JSONL и неймспейсы ---

def _code_jsonl() -> str:
    return "\n".join(json.dumps(o, ensure_ascii=False) for o in [
        {"t": "meta", "project": "foo", "commit": "abc1234", "scanned": "2026-06-13"},
        {"t": "node", "id": "a.py", "kind": "module", "file": "a.py"},
        {"t": "node", "id": "a.py#f", "kind": "function", "file": "a.py", "line": 10},
        {"t": "node", "id": "b.py", "kind": "module", "file": "b.py"},
        {"t": "edge", "src": "a.py", "tgt": "a.py#f", "rel": "defines", "conf": "extracted"},
        {"t": "edge", "src": "a.py", "tgt": "b.py", "rel": "imports", "conf": "extracted"},
    ])


def test_build_code_graph():
    g = _build_code_graph(_code_jsonl(), "foo")
    assert g["namespace"] == "code:foo"
    assert g["meta"]["commit"] == "abc1234" and g["meta"]["scanned"] == "2026-06-13"
    assert g["stats"] == {"nodes": 3, "edges": 2}
    byid = {n["id"]: n for n in g["nodes"]}
    assert byid["a.py"]["kind"] == "code" and byid["a.py"]["codeKind"] == "module"
    assert byid["a.py#f"]["codeKind"] == "function" and byid["a.py#f"]["line"] == 10
    assert byid["a.py#f"]["label"] == "f"           # подпись = символ после '#'
    assert byid["a.py"]["degree"] == 2              # два инцидентных ребра
    # «сообщество» = файл: символ делит его с модулем, другой модуль — отдельное
    assert byid["a.py"]["community"] == byid["a.py#f"]["community"]
    assert byid["b.py"]["community"] != byid["a.py"]["community"]
    assert all(e["layer"] == "code" for e in g["edges"])


def test_build_code_graph_skips_garbage():
    g = _build_code_graph('шум\n{"t":"node","id":"x.py","kind":"module"}\n', "p")
    assert g["stats"]["nodes"] == 1


def test_ns_project_validation():
    assert _ns_project("kb") is None
    assert _ns_project("code:second-brain-bot") == "second-brain-bot"
    assert _ns_project("code:../etc/passwd") is None   # обход пути отклонён
    assert _ns_project("garbage") is None
    assert _snap_names("kb") == ("current.json", "previous.json")
    assert _snap_names("code:foo") == ("current.code-foo.json", "previous.code-foo.json")
    assert _snap_names("code:*") == ("current.code-all.json", "previous.code-all.json")


class _FakeReadMCP:
    """MCP, отдающий read_file с untrusted-обёрткой Vault MCP."""

    def __init__(self, jsonl: str):
        self._jsonl = jsonl

    async def call_tool(self, name: str, args: dict) -> str:
        assert name == "read_file"
        assert args["path"] == "_system/graph/code/foo.jsonl"
        return ('<<<UNTRUSTED_VAULT_CONTENT source="x"\nbla\n---\n'
                + self._jsonl + "\nUNTRUSTED_VAULT_CONTENT>>>")


@pytest.mark.asyncio
async def test_snapshot_code_ns(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "GRAPH_DIR", str(tmp_path))
    mcp = _FakeReadMCP(_code_jsonl())
    s = await take_snapshot(mcp, "code:foo")
    assert s["graph"]["namespace"] == "code:foo"
    assert s["graph"]["stats"]["nodes"] == 3
    assert (tmp_path / "current.code-foo.json").exists()
    assert s["diff"]["baseline"] is None             # своего previous ещё нет
    # повторный снимок без изменений — ротации previous не возникает
    s2 = await take_snapshot(mcp, "code:foo")
    assert s2["diff"]["baseline"] is None


# --- сводный вид «все проекты» (code:*) ---

class _FakeAllMCP:
    """vault_tree (список проектов) + read_file нескольких код-графов."""

    def __init__(self, files: dict[str, str]):
        self._files = files

    async def call_tool(self, name: str, args: dict) -> str:
        if name == "vault_tree":
            assert args["path"] == "_system/graph/code"
            children = [{"name": f"{p}.jsonl", "type": "file"} for p in self._files]
            children.append({"name": "README.md", "type": "file"})     # не .jsonl → мимо
            children.append({"name": "archive", "type": "dir"})         # папка → мимо
            children.append({"name": "../evil.jsonl", "type": "file"})  # обход пути → мимо
            return json.dumps({"name": "code", "type": "dir", "children": children})
        if name == "read_file":
            for p, jsonl in self._files.items():
                if args["path"] == f"_system/graph/code/{p}.jsonl":
                    return ('<<<UNTRUSTED_VAULT_CONTENT source="x"\nbla\n---\n'
                            + jsonl + "\nUNTRUSTED_VAULT_CONTENT>>>")
            raise AssertionError(args["path"])
        raise AssertionError(name)


@pytest.mark.asyncio
async def test_list_code_projects_filters_and_sorts():
    mcp = _FakeAllMCP({"foo": _code_jsonl(), "bar": _code_jsonl()})
    assert await _list_code_projects(mcp) == ["bar", "foo"]   # мусор отсеян, сортировка


@pytest.mark.asyncio
async def test_all_code_graph_merges_and_clusters():
    g = await _all_code_graph(_FakeAllMCP({"foo": _code_jsonl(), "bar": _code_jsonl()}))
    assert g["namespace"] == "code:*"
    assert g["meta"]["projects"] == ["bar", "foo"]
    byid = {n["id"]: n for n in g["nodes"]}
    # id префиксованы проектом — одинаковые пути не схлопнулись
    assert "foo::a.py" in byid and "bar::a.py" in byid
    assert byid["foo::a.py"]["project"] == "foo"
    # community = проект → разные кластеры/цвета
    assert byid["bar::a.py"]["community"] == 0 and byid["foo::a.py"]["community"] == 1
    # рёбра тоже префиксованы и держатся внутри проекта
    assert any(e["src"] == "foo::a.py" and e["tgt"] == "foo::a.py#f" for e in g["edges"])
    assert g["stats"]["nodes"] == 6 and g["stats"]["edges"] == 4


@pytest.mark.asyncio
async def test_snapshot_all_code_ns(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "GRAPH_DIR", str(tmp_path))
    s = await take_snapshot(_FakeAllMCP({"foo": _code_jsonl()}), "code:*")
    assert s["graph"]["namespace"] == "code:*"
    assert s["graph"]["meta"]["projects"] == ["foo"]
    assert (tmp_path / "current.code-all.json").exists()


@pytest.mark.asyncio
async def test_healthz_ok():
    """Healthcheck-эндпоинт для docker: процесс жив, порт обслуживается."""
    app = web.Application()
    app.router.add_get('/healthz', graph_app._healthz)
    async with TestClient(TestServer(app)) as client:
        r = await client.get('/healthz')
        assert r.status == 200
        assert (await r.json())["status"] == "ok"


@pytest.mark.asyncio
async def test_lan_login_session_logout_and_origin(monkeypatch, tmp_path):
    graph_app._sessions.clear()
    graph_app._attempts.clear()
    monkeypatch.setattr(config, "GRAPH_DIR", str(tmp_path))
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", BOT_TOKEN)
    monkeypatch.setattr(config, "TELEGRAM_ALLOWED_USER_ID", 42)
    app = web.Application(middlewares=[graph_app._no_store])
    app["mcp"] = _FakeMCP([_export([], "now"), _export([], "now")])
    app.router.add_post('/api/login', graph_app._api_login)
    app.router.add_post('/api/logout', graph_app._api_logout)
    app.router.add_post('/api/graph', graph_app._api_graph)
    app.router.add_post('/api/preview', graph_app._api_preview)
    async with TestClient(TestServer(app), cookie_jar=CookieJar(unsafe=True)) as client:
        origin = str(client.make_url('/')).rstrip('/')
        monkeypatch.setattr(config, 'GRAPH_LAN_ORIGIN', origin)
        headers = {'Origin': origin}
        code = graph_app.issue_lan_code()
        assert (await client.post('/api/login', json={'code': code})).status == 403
        assert (await client.post('/api/login', json={'code': '0000000x'}, headers=headers)).status == 401
        response = await client.post('/api/login', json={'code': code}, headers=headers)
        assert response.status == 200 and response.headers['Cache-Control'] == 'no-store'
        assert 'HttpOnly' in response.headers['Set-Cookie'] and 'SameSite=Strict' in response.headers['Set-Cookie']
        assert (await client.post('/api/login', json={'code': code}, headers=headers)).status == 401
        assert (await client.post('/api/graph', json={}, headers={'Origin': 'http://evil.test'})).status == 401
        assert (await client.post('/api/graph', json={}, headers=headers)).status == 200
        assert (await client.post('/api/preview', json={'node': 'absent'}, headers=headers)).status == 404
        assert (await client.post('/api/logout', headers={'Origin': 'http://evil.test'})).status == 403
        assert (await client.post('/api/logout', headers=headers)).status == 200
        assert (await client.post('/api/graph', json={}, headers=headers)).status == 401
        # Existing Telegram Mini App remains usable without Origin.
        assert (await client.post('/api/graph', json={'initData': _make_init_data(42)})).status == 200


@pytest.mark.asyncio
async def test_lan_expiry_rate_limit_and_new_code(monkeypatch):
    graph_app._sessions.clear()
    graph_app._attempts.clear()
    clock = [100.0]
    monkeypatch.setattr(graph_app.time, 'monotonic', lambda: clock[0])
    app = web.Application(middlewares=[graph_app._no_store])
    app.router.add_post('/api/login', graph_app._api_login)
    async with TestClient(TestServer(app), cookie_jar=CookieJar(unsafe=True)) as client:
        origin = str(client.make_url('/')).rstrip('/')
        monkeypatch.setattr(config, 'GRAPH_LAN_ORIGIN', origin)
        headers = {'Origin': origin}
        old = graph_app.issue_lan_code()
        new = graph_app.issue_lan_code()
        if old != new:
            assert (await client.post('/api/login', json={'code': old}, headers=headers)).status == 401
        clock[0] += config.GRAPH_LAN_CODE_TTL
        assert (await client.post('/api/login', json={'code': new}, headers=headers)).status == 401
        graph_app._attempts.clear()
        for _ in range(10):
            assert (await client.post('/api/login', json={'code': 'bad'}, headers=headers)).status == 401
        assert (await client.post('/api/login', json={'code': graph_app.issue_lan_code()}, headers=headers)).status == 429
        clock[0] += 300
        assert (await client.post('/api/login', json={'code': graph_app.issue_lan_code()}, headers=headers)).status == 200
        clock[0] += config.GRAPH_LAN_SESSION_TTL
        request = type('Request', (), {'cookies': {graph_app._COOKIE: next(iter(graph_app._sessions))}})()
        assert not graph_app._session_valid(request)
