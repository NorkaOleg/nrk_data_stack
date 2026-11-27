"""
MCP-сервер Qlik: один файл, три режима (QLIK_MODE):
  - cloud   → Qlik Cloud: REST /api/v1 (Bearer) + Engine по wss
  - desktop → Qlik Sense Desktop: ws://localhost:4848/app/, только Engine
              (путь к .qvf передаётся в OpenDoc, а не в URL)
  - onprem  → Qlik Sense Enterprise on Windows: QRS 4242 (сертификаты) + Engine 4747

Зависимости: pip install "mcp[cli]" httpx "websockets<14"
"""

import os, re, json, ssl, asyncio, secrets, time
from datetime import datetime, timedelta
from pathlib import Path

import json
import httpx
import websockets
from mcp.server.mcpserver import MCPServer

# ══════════════════════════════════════════════════════════════════════════
# БЛОК 1. Конфигурация: выбор режима
# ══════════════════════════════════════════════════════════════════════════

def get_engine_cfg() -> dict:
    """URL и аутентификация для QIX Engine в зависимости от режима."""
    mode = os.environ["QLIK_MODE"]

    if mode == "desktop":
        # путь к .qvf передаём в OpenDoc, а не в URL:
        # обратные слэши и пробелы ломают HTTP-строку запроса
        return {"url": "ws://localhost:4848/app/"}

    if mode == "cloud":
        return {
            "url": f'{os.environ["QLIK_TENANT"].rstrip("/")}/app/{os.environ.get("QLIK_APP_ID", "")}',
            "headers": {"Authorization": f'Bearer {os.environ["QLIK_API_KEY"]}'},
        }

    if mode == "onprem":
        cert_dir = Path(os.environ["QLIK_CERT_DIR"])
        ctx = ssl.create_default_context()
        ctx.load_cert_chain(cert_dir / "client.pem", cert_dir / "client_key.pem")
        ctx.load_verify_locations(cert_dir / "root.pem")
        return {
            "url": f'wss://{os.environ["QLIK_HOST"]}:4747/app/{os.environ.get("QLIK_APP_ID", "")}',
            "ssl_ctx": ctx,
            # сертификат аутентифицирует машину, личность задаём заголовком
            "headers": {"X-Qlik-User": os.environ.get(
                "QLIK_USER", "UserDirectory=INTERNAL;UserId=sa_engine")},
        }

    raise ValueError(f"Неизвестный QLIK_MODE: {mode!r}")


# ══════════════════════════════════════════════════════════════════════════
# БЛОК 2. Клиент QIX Engine (общий для всех трёх режимов)
# ══════════════════════════════════════════════════════════════════════════

class QixEngine:
    """Минимальный JSON-RPC клиент QIX Engine API поверх WebSocket."""

    def __init__(self, url: str, headers: dict | None = None,
                 ssl_ctx: ssl.SSLContext | None = None):
        self.url, self.headers, self.ssl_ctx = url, headers or {}, ssl_ctx
        self._ws = None
        self._id = 0
        self._app_handle = None

    async def connect(self):
        extra = {"extra_headers": self.headers}
        if self.ssl_ctx:
            extra["ssl"] = self.ssl_ctx
        self._ws = await websockets.connect(self.url, **extra)

    async def call(self, method: str, handle: int = -1, **params):
        self._id += 1
        await self._ws.send(json.dumps({
            "jsonrpc": "2.0", "id": self._id, "method": method,
            "handle": handle, "params": params,
        }))
        while True:
            msg = json.loads(await self._ws.recv())
            if msg.get("id") == self._id:
                if "error" in msg:
                    raise RuntimeError(f"QIX: {msg['error']}")
                return msg["result"]

    async def open_app(self, app_ref: str):
        """app_ref: GUID (cloud/onprem) или путь к .qvf (desktop)."""
        r = await self.call("OpenDoc", qDocName=app_ref)
        self._app_handle = r["qReturn"]["qHandle"]
        return self._app_handle

    async def query_data(self, dims: list[str], meas: list[str], limit: int = 100):
        h = self._app_handle
        props = {
            "qInfo": {"qId": "", "qType": "HyperCube"},
            "qHyperCubeDef": {
                "qInitialDataFetch": [{"qTop": 0, "qLeft": 0,
                                       "qWidth": len(dims) + len(meas),
                                       "qHeight": limit}],
                "qDimensions": [{"qDef": {"qFieldDefs": [d]}} for d in dims],
                "qMeasures": [{"qDef": {"qDef": m}} for m in meas],
            },
        }
        obj = await self.call("CreateSessionObject", handle=h, qProp=props)
        obj_h = obj["qReturn"]["qHandle"]
        layout = await self.call("GetLayout", handle=obj_h)
        cube = layout["qHyperCube"]
        return {
            "columns": [d["qFallbackTitle"] for d in cube["qDimensionInfo"]] +
                       [m["qFallbackTitle"] for m in cube["qMeasureInfo"]],
            "rows": [row["qText"] for row in cube["qDataPages"][0]["qMatrix"]],
        }


# ══════════════════════════════════════════════════════════════════════════
# БЛОК 3. REST-клиенты: Cloud (/api/v1) и QSEoW (QRS 4242)
# ══════════════════════════════════════════════════════════════════════════

class CloudRest:
    """Qlik Cloud: Bearer + курсорная пагинация через links.next.href."""

    def __init__(self):
        self.base = os.environ["QLIK_TENANT"].rstrip("/")
        self.headers = {"Authorization": f'Bearer {os.environ["QLIK_API_KEY"]}'}

    async def get(self, path: str, params: dict | None = None) -> list | dict:
        out, url, params = [], f"{self.base}{path}", dict(params or {})
        async with httpx.AsyncClient(timeout=60) as c:
            while url:
                r = await c.get(url, headers=self.headers, params=params)
                r.raise_for_status()
                data = r.json()
                out.extend(data["data"] if isinstance(data, dict) and "data" in data
                           else data)
                url = (data.get("links", {}).get("next") or {}).get("href")
                params = None  # параметры уже вшиты в next.href
        return out

    async def get_one(self, path: str, params: dict | None = None) -> dict:
        async with httpx.AsyncClient(timeout=60) as c:
            r = await c.get(f"{self.base}{path}", headers=self.headers, params=params)
            r.raise_for_status()
            return r.json()

    async def post(self, path: str, body: dict, params: dict | None = None) -> dict:
        async with httpx.AsyncClient(timeout=120) as c:
            r = await c.post(f"{self.base}{path}", headers=self.headers,
                             json=body, params=params)
            r.raise_for_status()
            return r.json() if r.content else {}

    async def post_file(self, path: str, filepath: str, field: str = "file") -> dict:
        async with httpx.AsyncClient(timeout=300) as c:
            with open(filepath, "rb") as f:
                r = await c.post(f"{self.base}{path}", headers=self.headers,
                                 files={field: f})
            r.raise_for_status()
            return r.json() if r.content else {}

    async def put(self, path: str, body: dict) -> dict:
        async with httpx.AsyncClient(timeout=60) as c:
            r = await c.put(f"{self.base}{path}", headers=self.headers, json=body)
            r.raise_for_status()
            return r.json() if r.content else {}

    async def get_bytes(self, path: str) -> bytes:
        async with httpx.AsyncClient(timeout=600) as c:
            r = await c.get(f"{self.base}{path}", headers=self.headers)
            r.raise_for_status()
            return r.content


class QrsRest:
    """QSEoW: QRS на порту 4242, сертификаты + Xrfkey.
    При работе через виртуальный прокси базу и заголовки заменяют снаружи."""

    def __init__(self):
        cert_dir = Path(os.environ["QLIK_CERT_DIR"])
        self._ctx = ssl.create_default_context()
        self._ctx.load_cert_chain(cert_dir / "client.pem", cert_dir / "client_key.pem")
        self._ctx.load_verify_locations(cert_dir / "root.pem")
        self.base = f'https://{os.environ["QLIK_HOST"]}:4242'
        self.user = os.environ.get("QLIK_USER",
                                   "UserDirectory=INTERNAL;UserId=sa_repository")
        self._proxy_headers = {}

    async def get(self, path: str, params: dict | None = None) -> list | dict:
        xrf = secrets.token_hex(8)
        p = dict(params or {}); p["xrfkey"] = xrf
        headers = {"X-Qlik-Xrfkey": xrf, "X-Qlik-User": self.user,
                   "Accept": "application/json"}
        headers.update(self._proxy_headers)  # заголовки прокси-подключения (если есть)
        async with httpx.AsyncClient(verify=self._ctx, timeout=60) as c:
            r = await c.get(f"{self.base}{path}", headers=headers, params=p)
            r.raise_for_status()
            return r.json()

    async def post(self, path: str, body: dict, params: dict | None = None) -> dict:
        xrf = secrets.token_hex(8)
        p = dict(params or {}); p["xrfkey"] = xrf
        headers = {"X-Qlik-Xrfkey": xrf, "X-Qlik-User": self.user,
                   "Accept": "application/json", "Content-Type": "application/json"}
        headers.update(self._proxy_headers)
        async with httpx.AsyncClient(verify=self._ctx, timeout=120) as c:
            r = await c.post(f"{self.base}{path}", headers=headers,
                             json=body, params=p)
            r.raise_for_status()
            return r.json() if r.content else {}

    async def put(self, path: str, body: dict) -> dict:
        xrf = secrets.token_hex(8)
        p = {"xrfkey": xrf}
        headers = {"X-Qlik-Xrfkey": xrf, "X-Qlik-User": self.user,
                   "Accept": "application/json", "Content-Type": "application/json"}
        headers.update(self._proxy_headers)
        async with httpx.AsyncClient(verify=self._ctx, timeout=120) as c:
            r = await c.put(f"{self.base}{path}", headers=headers, json=body, params=p)
            r.raise_for_status()
            return r.json() if r.content else {}

    async def get_bytes(self, path: str) -> bytes:
        xrf = secrets.token_hex(8)
        p = {"xrfkey": xrf}
        headers = {"X-Qlik-Xrfkey": xrf, "X-Qlik-User": self.user}
        headers.update(self._proxy_headers)
        async with httpx.AsyncClient(verify=self._ctx, timeout=600) as c:
            r = await c.get(f"{self.base}{path}", headers=headers, params=p)
            r.raise_for_status()
            return r.content

    async def post_file(self, path: str, filepath: str,
                        params: dict | None = None) -> dict:
        xrf = secrets.token_hex(8)
        p = dict(params or {}); p["xrfkey"] = xrf
        headers = {"X-Qlik-Xrfkey": xrf, "X-Qlik-User": self.user}
        headers.update(self._proxy_headers)
        async with httpx.AsyncClient(verify=self._ctx, timeout=600) as c:
            with open(filepath, "rb") as f:
                r = await c.post(f"{self.base}{path}", headers=headers,
                                 files={"file": (os.path.basename(filepath), f)},
                                 params=p)
            r.raise_for_status()
            return r.json() if r.content else {}


def get_rest():
    mode = os.environ["QLIK_MODE"]
    if mode == "cloud":
        return CloudRest()
    if mode == "onprem":
        return QrsRest()
    raise ValueError(f"REST-слой недоступен в режиме {mode!r} "
                     f"(Desktop работает только с файлами)")


def _qrs_proxy_rest(vproxy: str, user_dir: str, user_id: str) -> QrsRest:
    """QRS через виртуальный прокси: под личностью пользователя, а не sa_repository.
    В QMC на виртуальном прокси должна быть настроена header-аутентификация."""
    r = QrsRest.__new__(QrsRest)
    r._ctx = None  # 443 с доверенным сертификатом сервера
    r.base = f'https://{os.environ["QLIK_HOST"]}/{vproxy}'
    header_name = os.environ.get("QLIK_AUTH_HEADER", "X-Custom-User")
    r.user = None
    r._proxy_headers = {header_name: f'{user_dir}\\{user_id}',
                        "X-Qlik-User": f"UserDirectory={user_dir};UserId={user_id}"}
    return r


# ══════════════════════════════════════════════════════════════════════════
# БЛОК 4. Классификация приложений-загрузчиков
# ══════════════════════════════════════════════════════════════════════════

# Регэкспы собраны конкатенацией строк — так надёжнее при копировании.
STORE_QVD = re.compile(
    "(?im)^\\s*STORE\\s+.+?\\bINTO\\s+" +
    "\\[?(?:lib://)?[^\\s]*?([\\w\\- ]+\\.qvd)")
SOURCE_QVD = re.compile(
    "(?im)\\bFROM\\b\\s+" +
    "\\[?(?:lib://)?[^\\s]*?([\\w\\- ]+\\.qvd)")
LIB_CONNECT = re.compile("(?im)^\\s*LIB\\s+CONNECT\\s+TO\\s+'([^']+)'")
BINARY_REF = re.compile(
    "(?im)^\\s*BINARY\\s+(?:FROM\\s+)?" +
    "\\[?(\\S+?\\.qvf)")
RESIDENT = re.compile("(?im)\\bRESIDENT\\b")


def _classify(script: str) -> dict:
    stored    = [m.strip().strip("[]") for m in STORE_QVD.findall(script)]
    sourced   = [m.strip().strip("[]") for m in SOURCE_QVD.findall(script)]
    conns     = LIB_CONNECT.findall(script)
    bin_refs  = BINARY_REF.findall(script)
    residents = len(RESIDENT.findall(script))

    if stored and (conns or not sourced):
        kind = "extractor"      # тянет из источников и складывает в QVD
    elif stored and sourced:
        kind = "transformer"    # читает QVD, пишет QVD — средний слой
    elif bin_refs or residents:
        kind = "model"          # собирает модель из QVD/бинарника
    else:
        kind = "presentation"   # не пишет QVD
    return {"kind": kind, "connects": conns, "writes_qvd": stored,
            "reads_qvd": sorted(set(sourced)), "binary_refs": bin_refs,
            "resident_loads": residents}


# ══════════════════════════════════════════════════════════════════════════
# БЛОК 5. MCP-сервер и общее Engine-подключение
# ══════════════════════════════════════════════════════════════════════════

mcp = MCPServer("qlik-universal")
_app: QixEngine | None = None


async def get_app() -> QixEngine:
    """Одно переиспользуемое подключение к приложению."""
    global _app
    if _app is None:
        cfg = get_engine_cfg()
        eng = QixEngine(cfg["url"], cfg.get("headers"), cfg.get("ssl_ctx"))
        await eng.connect()
        ref = os.environ.get("QLIK_APP_ID") or os.environ.get("QLIK_APP_PATH")
        await eng.open_app(ref)
        _app = eng
    return _app


# ══════════════════════════════════════════════════════════════════════════
# БЛОК 6. Тулзы: данные
# ══════════════════════════════════════════════════════════════════════════

@mcp.tool()
async def qlik_query(dims: list, meas: list, limit: int = 100,
                     expect_period: str | None = None,
                     exclude_null: bool = False) -> dict:
    """Достать данные из активного приложения Qlik: измерения + меры.

    meas — выражения Qlik Sense. Фильтрация — ТОЛЬКО set-анализ.
    Проверенные шаблоны (копируй ПОСИМВОЛЬНО, меняй только поля и значения):
    Сумма за период:
      Sum({<Дата={">=01.02.2015<=28.02.2015"}>} [Сумма])
    За месяц (Месяц — дата первого числа месяца, текст вида 'февр. 2015'):
      Sum({<Месяц={'февр. 2015'}>} [Сумма])
    Сумма ВСЕХ продаж контрагентов, торговавших в периоде (p-функция):
      Sum({<%Контрагент_Key=p({<Дата={">=01.02.2015<=28.02.2015"}>} %Контрагент_Key)>} [Сумма])
    Точный день (Дата содержит ВРЕМЯ — точное равенство не работает!):
      Sum({<Дата={">=14.02.2015<15.02.2015"}>} [Сумма])
    Никогда не пиши Дата={'14.02.2015'} — литерал совпадает только с 00:00:00.

    ЖЁСТКИЕ ОГРАНИЧЕНИЯ:
    - внутри <...> — ТОЛЬКО имена полей модели (Дата, Месяц, %Контрагент_Key),
      выражения вроде Date(Floor(...)) ЗАПРЕЩЕНЫ;
    - литералы дат — формат DD.MM.YYYY (01.02.2015), НЕ ISO (2015-02-01);
    - диапазоны — в двойных кавычках {"..."}, литералы — в одинарных {'...'};
    - следи за парностью скобок: Sum({<Поле={...}>} [Поле]) — ровно так.
    Функций SUMIF, AGGREGATE, PEEK, PREVIOUS в выражениях Sense НЕТ.
    Для скалярного результата (одно число) используй тулзу qlik_eval.
    Для типовых расчётов (группировка + фильтры + p()) используй декларативную
    тулзу engine_query — она сама соберёт set-анализ из проверенных шаблонов.

    Дополнительно:
    - expect_period='01.02.2015..28.02.2015' — проверка, какой период реально
      покрыт результатом (защита от молчаливого нуля);
    - exclude_null=True — исключить NULL-группу измерений с предупреждением.
    """
    app = await get_app()
    t0 = time.perf_counter()

    if limit > MAX_ROWS_LIMIT:
        return {"error": f"limit={limit} превышает {MAX_ROWS_LIMIT}. Уменьши выборку."}
    if (len(dims) + len(meas)) * limit > MAX_CELLS_LIMIT:
        return {"error": f"колонки×строки = {(len(dims) + len(meas)) * limit} "
                         f"превышают {MAX_CELLS_LIMIT}. Сузь dims/meas или limit."}

    # предвалидация: измерения — кросс-чек по модели, меры — CheckExpression
    errors, alive = [], []
    try:
        known = await model_fields(app)
    except Exception:
        known = None
    good_dims = list(dims)
    if known is not None:
        good_dims = [d for d in dims if d in known]
        for d in dims:
            if d not in good_dims:
                errors.append({
                    "measure": d,
                    "engine_error": f"измерение '{d}' НЕ найдено в модели "
                                    "(движок свернул бы его в итог-тотал). "
                                    "Проверь имя через qlik_field_stats.",
                })
    for m in meas:
        v = await validate_expression(app, m)
        if v["ok"]:
            alive.append(m)
        else:
            why = (f"неизвестное поле(я) {v['bad_fields']}" if v["bad_fields"]
                   else f"неверное выражение: {v['bad_expr']}")
            errors.append({
                "measure": m,
                "engine_error": f"отклонено ДО выполнения (CheckExpression): {why}",
            })

    if meas and not alive:
        return {"columns": [], "rows": [], "total_rows": 0, "truncated": False,
                "measure_errors": errors,
                "tool_call_seconds": round(time.perf_counter() - t0, 3)}

    res = await run_hypercube(app, good_dims, alive, limit,
                              exclude_null=exclude_null)
    res["measure_errors"] = res.get("measure_errors", []) + errors

    if expect_period and alive:
        pc = []
        for e in alive:
            chk = await period_check(app, e, expect_period)
            pc.append({"measure": e, **chk})
        res["period_check"] = pc

    res["tool_call_seconds"] = round(time.perf_counter() - t0, 3)
    return res

@mcp.tool()
async def qlik_eval(expression: str) -> dict:
    """Вычислить произвольное выражение Qlik и вернуть скалярный результат.
    Поддерживает set-анализ и p(): например Sum({<Дата={">=01.02.2015<=28.02.2015"}>} [Сумма])."""
    app = await get_app()
    r = await app.call("Evaluate", handle=app._app_handle,
                       qExpression=expression)
    if isinstance(r, dict):
        v = r.get("qValue", r.get("qReturn", r))
        if isinstance(v, dict):
            return {"expression": expression,
                    "result": v.get("qText"), "numeric": v.get("qNumber")}
        return {"expression": expression, "result": v}
    return {"expression": expression, "result": r}




@mcp.tool()
async def qlik_field_stats(field: str) -> dict:
    """Кардинальность и описание поля текущего приложения."""
    app = await get_app()
    lstdef = {
        "qInfo": {"qType": "lst"},
        "qListObjectDef": {
            "qFrequencyMode": "N",
            "qDef": {"qFieldDefs": [field], "qFieldLabels": [field]},
            "qInitialDataFetch": [{"qTop": 0, "qLeft": 0,
                                   "qHeight": 10, "qWidth": 1}],
        },
    }
    obj = await app.call("CreateSessionObject", handle=app._app_handle,
                         qProp=lstdef)
    h = obj["qReturn"]["qHandle"]
    try:
        lay = await app.call("GetLayout", handle=h)
        root = lay.get("qLayout") or lay
        dim_info = root["qListObject"]["qDimensionInfo"]
        info = dim_info[0] if isinstance(dim_info, list) else dim_info
        values = []
        for page in root["qListObject"].get("qDataPages", []):
            matrix = page.get("qMatrix", []) if isinstance(page, dict) else page
            for row in matrix:
                if isinstance(row, dict):
                    values.append(row.get("qText"))
                elif isinstance(row, list) and row:
                    cell = row[0]
                    values.append(cell.get("qText") if isinstance(cell, dict)
                                  else cell)
    finally:
        await app.call("DestroySessionObject", handle=app._app_handle,
                       qId=obj["qReturn"]["qGenericId"])
    return {"field": field, "distinct": info.get("qCardinal"),
            "sample": values}



# ══════════════════════════════════════════════════════════════════════════
# БЛОК 6Б. Фаза 1: предвалидация, period_check, декларативный engine_query
# ══════════════════════════════════════════════════════════════════════════

MAX_ROWS_LIMIT = 5000     # жёсткий отказ ДО вызова движка
MAX_CELLS_LIMIT = 9900    # колонки × строки
DATE_FIELD = "Дата"       # поле дат модели (при мульти-дэше вынести в FIELD_MAP)

EXPR_CACHE: dict = {}     # (app_key, expr) -> результат валидации
MODEL_FIELDS: dict = {}   # app_key -> множество имён полей модели


def _app_key() -> str:
    return (os.environ.get("QLIK_APP_ID") or os.environ.get("QLIK_APP_PATH")
            or "default")


async def model_fields(app) -> set:
    """Кешированный список полей модели активного приложения."""
    if id(app) not in MODEL_FIELDS:
        r = await app.call("GetTablesAndKeys", handle=app._app_handle,
                           qWindowSize={"qcx": 10000, "qcy": 10000},
                           qNullSize={"qcx": 0, "qcy": 0}, qCellHeight=30,
                           qSyntheticMode=False, qIncludeSysVars=False)
        flds = set()
        for t in (r.get("qtr") or []):
            for f in (t.get("qFields") or []):
                if f.get("qName"):
                    flds.add(f["qName"])
        MODEL_FIELDS[id(app)] = flds
    return MODEL_FIELDS[id(app)]


async def validate_expression(app, expr: str) -> dict:
    """Предвалидация ДО гиперкуба: CheckExpression (синтаксис + неизвестные
    поля) + GetFieldsFromExpression (кросс-чек полей по модели).
    Кеш на (сессия, expr)."""
    key = (id(app), expr)
    if key in EXPR_CACHE:
        return {**EXPR_CACHE[key], "cached": True}

    out = {"expanded": expr, "bad_fields": [], "bad_expr": [],
           "ok": True, "cached": False}

    # 1. Раскрытие $() и грубый синтаксис
    try:
        r = await app.call("ExpandExpression", handle=app._app_handle,
                           qExpression=expr)
        out["expanded"] = r.get("qExpandedExpression", expr)
    except RuntimeError as e:
        out.update(ok=False, bad_expr=[str(e)])
        EXPR_CACHE[key] = out
        return out

    # 2. CheckExpression: параметр называется qExpr (не qExpression!).
    #    qBadFieldNames — ПОЗИЦИИ, имена вырезаем из строки по qFrom/qCount
    try:
        chk = await app.call("CheckExpression", handle=app._app_handle,
                             qExpr=expr)
        err = (chk.get("qErrorMsg") or "").strip()
        bad = [expr[r_.get("qFrom", 0):r_.get("qFrom", 0) + r_.get("qCount", 0)]
               for r_ in (chk.get("qBadFieldNames") or [])]
        if err or bad:
            out["ok"] = False
            if bad: out["bad_fields"] = sorted(set(bad))
            if err: out["bad_expr"] = [err]
            EXPR_CACHE[key] = out
            return out
    except RuntimeError:
        pass   # если движок не поддержал — поймает NaN-детектор постфактум

    # 3. Кросс-чек: какие поля реально участвуют, есть ли они в модели
    try:
        r2 = await app.call("GetFieldsFromExpression", handle=app._app_handle,
                            qExpr=expr)
        used = set(r2.get("qFieldNames") or [])
        known = await model_fields(app)
        unknown = sorted(f for f in used if f and f not in known)
        if unknown:
            out["ok"] = False
            out["bad_fields"] = unknown
    except RuntimeError:
        pass   # без кросс-чека, но синтаксическая валидация уже сделана

    EXPR_CACHE[key] = out
    return out


async def run_hypercube(app, dims: list, meas: list, limit: int,
                        sort_by: str | None = None,
                        exclude_null: bool = False) -> dict:
    """Общая дорожка гиперкуба для qlik_query и engine_query.
    Возвращает columns/rows/total_rows/truncated + NaN-детектор мер."""
    hcdef = {
        "qInfo": {"qType": "hc"},
        "qHyperCubeDef": {
            "qDimensions": [{"qDef": {"qFieldDefs": [d], "qFieldLabels": [d]}}
                            for d in dims],
            "qMeasures": [{"qDef": {"qDef": m}} for m in meas],
            "qInitialDataFetch": [{"qTop": 0, "qLeft": 0,
                                   "qWidth": len(dims) + len(meas),
                                   "qHeight": limit}],
        },
    }
    obj = await app.call("CreateSessionObject", handle=app._app_handle,
                         qProp=hcdef)
    h = obj["qReturn"]["qHandle"]
    rows, dropped, total, errors = [], 0, 0, []
    try:
        lay = await app.call("GetLayout", handle=h)
        root = lay.get("qLayout") or lay
        hc = root["qHyperCube"]
        headers = ([c["qFallbackTitle"] for c in hc["qDimensionInfo"]] +
                   [c["qFallbackTitle"] for c in hc["qMeasureInfo"]])
        total = hc.get("qSize", {}).get("qcy", 0)
        for page in hc.get("qDataPages", []):
            for row in page.get("qMatrix", []):
                rows.append([None if v.get("qIsNull") else v.get("qText")
                             for v in row])

        if sort_by and sort_by in headers:
            col = headers.index(sort_by)
            reverse = col >= len(dims)   # меры — по убыванию
            def _key(r):
                v = r[col]
                try:
                    return (0, float(v))
                except (TypeError, ValueError):
                    return (1, str(v) or "")
            rows.sort(key=_key, reverse=reverse)

        if exclude_null and dims and rows and any(r[0] is None for r in rows):
            kept = [r for r in rows if r[0] is not None]
            dropped = len(rows) - len(kept)
            rows = kept

        for i, mi in enumerate(hc.get("qMeasureInfo", [])):
            if str(mi.get("qMin")) == "NaN" or str(mi.get("qMax")) == "NaN":
                errors.append({
                    "measure": meas[i],
                    "engine_error": ("мера не вычислилась (qMin/qMax = NaN): "
                                     "неверное выражение или неизвестная функция. "
                                     "В Qlik Sense нет SUMIF/AGGREGATE/PEEK — "
                                     "используй set-анализ: Sum({<...>} [Сумма])"),
                })
    finally:
        await app.call("DestroySessionObject", handle=app._app_handle,
                       qId=obj["qReturn"]["qGenericId"])

    res = {"columns": headers, "rows": rows, "total_rows": total,
           "truncated": total > limit, "measure_errors": errors}
    if dropped:
        res["null_group_warning"] = (
            f"Исключена NULL-группа измерений ({dropped} строк). "
            "Проверь, не прятала ли она значимую долю итога.")
    return res


def _extract_set(expr: str) -> str | None:
    """Первый set-модификатор {<...>} с учётом вложенности скобок и кавычек."""
    i = expr.find("{<")
    if i < 0:
        return None
    depth, j, q = 0, i, None
    while j < len(expr):
        c = expr[j]
        if q:
            if c == q:
                q = None
        elif c in "'\"":
            q = c
        elif c == "<":
            depth += 1
        elif c == ">":
            depth -= 1
            if depth == 0:
                return expr[i + 2:j]
        j += 1
    return None


def _eval_text(r) -> str | None:
    if isinstance(r, dict):
        v = r.get("qValue", r.get("qReturn", r))
        return v.get("qText") if isinstance(v, dict) else v
    return r


async def period_check(app, expr: str, expect: str) -> dict:
    """Фактический период, покрытый результатом, против ожидаемого.
    expect: '01.02.2015..28.02.2015'. Измеряет Min/Max поля дат ВНУТРИ
    того же set-модификатора, что и мера."""
    mod = _extract_set(expr)
    core = f"{{<{mod}>}} " if mod else ""
    out = {"expected": expect, "ok": False, "actual": None,
           "actual_rows": None, "verdict": ""}
    try:
        rmin = _eval_text(await app.call(
            "Evaluate", handle=app._app_handle,
            qExpression=f"Min({core}[{DATE_FIELD}])"))
        rmax = _eval_text(await app.call(
            "Evaluate", handle=app._app_handle,
            qExpression=f"Max({core}[{DATE_FIELD}])"))
        rcnt = _eval_text(await app.call(
            "Evaluate", handle=app._app_handle,
            qExpression=f"Count({core}[{DATE_FIELD}])"))
    except RuntimeError as e:
        out["verdict"] = f"не удалось измерить период: {e}"
        return out
    if not rmin or not rmax or str(rmin) in ("-", "None") or str(rmax) in ("-", "None"):
        out["actual_rows"] = 0
        out["verdict"] = ("Результат ПУСТОЙ: период не покрыт. Скорее всего, "
                          "литерал не совпал со значениями поля (молчаливый ноль).")
        return out
    out["actual"] = f"{rmin}..{rmax}"
    try:
        out["actual_rows"] = int(str(rcnt).strip())
    except (ValueError, TypeError):
        pass   # счётчик не критичен — период важнее
    try:
        amin = datetime.strptime(str(rmin)[:10], "%d.%m.%Y")
        amax = datetime.strptime(str(rmax)[:10], "%d.%m.%Y")
        efrom, eto = expect.split("..")
        efrom = datetime.strptime(efrom.strip(), "%d.%m.%Y")
        eto = datetime.strptime(eto.strip(), "%d.%m.%Y")
        out["ok"] = efrom <= amin and amax <= eto
        out["verdict"] = ("период совпал" if out["ok"] else
                          f"данные лежат ВНЕ ожидаемого периода "
                          f"({out['actual']} против {expect}) — проверь литералы")
    except ValueError:
        out["verdict"] = f"не удалось разобрать даты: actual={out['actual']}"
    return out


AGGS = {"sum": "Sum", "count": "Count", "min": "Min", "max": "Max", "avg": "Avg"}


def build_set_part(f: dict) -> str:
    """Один фильтр -> фрагмент set-модификатора (проверенные формы)."""
    fld, op, vals = f["field"], f.get("op", "in"), f["values"]
    if op == "between":                                   # диапазон: двойные кавычки
        return f'{fld}={{">={vals[0]}<={vals[1]}"}}'
    if op in ("gte", "gt", "lte", "lt"):
        sign = {"gte": ">=", "gt": ">", "lte": "<=", "lt": "<"}[op]
        return f'{fld}={{"{sign}{vals[0]}"}}'
    if op == "ne":                                        # исключение
        return f"{fld}-={{'{vals[0]}'}}"
    lits = ", ".join(f"'{v}'" for v in vals)              # in/eq: одинарные кавычки
    return f"{fld}={{{lits}}}"


@mcp.tool()
async def engine_query(group_by: list[str] | None = None,
                       metrics: list[dict] | None = None,
                       filters: list[dict] | None = None,
                       p_filter: dict | None = None,
                       sort_by: str | None = None,
                       limit: int = 100) -> dict:
    """Декларативный запрос к активному приложению: группировка, меры, фильтры.
    НЕ требует знания синтаксиса Qlik — сервер сам соберёт set-анализ.
    metrics: [{'field': 'Сумма', 'agg': 'sum'}]   (agg: sum/count/min/max/avg)
    filters: [{'field': 'Дата', 'op': 'between', 'values': ['01.02.2015','28.02.2015']}]
             op: between|gte|lte|gt|lt|in|eq|ne; даты — DD.MM.YYYY.
    p_filter: контрагенты/клиенты, торговавшие в периоде:
              {'field': '%Контрагент_Key', 'date_from': '01.02.2015', 'date_to': '28.02.2015'}
    Пример: контрагенты с реализациями в феврале 2015, выручка за весь период
            → Кафе Сказка 282000, Межрегионинтерснабсбыт 55000, итого 337000."""
    app = await get_app()
    t0 = time.perf_counter()
    if limit > MAX_ROWS_LIMIT:
        return {"error": f"limit={limit} превышает {MAX_ROWS_LIMIT}. Уменьши выборку."}


    try:
        fields_known = await model_fields(app)
    except Exception as e:
        return {"error": f"не удалось прочитать модель: {e}",
                "tool_call_seconds": round(time.perf_counter() - t0, 3)}

    errors: list[dict] = []

    # 1. Кросс-чек всех полей декларации по модели — ДО обращения к движку
    def _check(fld):
        if fld not in fields_known:
            errors.append({"field": fld,
                           "engine_error": f"поле '{fld}' НЕ найдено в модели "
                           f"(движок посчитал бы его как 0 и вернул правдоподобный "
                           f"итог). Доступные поля: {sorted(fields_known)}"})
    for d in (group_by or []):
        _check(d)
    for m in (metrics or []):
        _check(m["field"])
    for f in (filters or []):
        _check(f["field"])
    if errors:
        return {"columns": [], "rows": [], "total_rows": 0,
                "measure_errors": errors,
                "tool_call_seconds": round(time.perf_counter() - t0, 3)}

    # 2. Сборка set-анализа из декларации
    parts = [build_set_part(f) for f in (filters or [])]
    if p_filter:
        d_rng = f'>={p_filter["date_from"]}<={p_filter["date_to"]}'
        pf = p_filter["field"]
        parts.append(f'{pf}=p({{<Дата={{"{d_rng}"}}>}} {pf})')
    set_str = f"{{<{', '.join(parts)}>}} " if parts else ""

    # 3. Меры + валидация
    meas, alive = [], []
    for m in (metrics or []):
        expr = f"{AGGS[m['agg'].lower()]}({set_str}[{m['field']}])"
        v = await validate_expression(app, expr)
        if v["ok"]:
            alive.append(expr)
        else:
            errors.append({"measure": expr, "engine_error":
                           f"отклонено ДО выполнения: {v['bad_expr'] or v['bad_fields']}"})
    if (metrics or []) and not alive:
        return {"columns": [], "rows": [], "total_rows": 0,
                "measure_errors": errors,
                "tool_call_seconds": round(time.perf_counter() - t0, 3)}

    # 4. Гиперкуб (NULL-группы не прячутся — по умолчанию exclude_null=True)
    res = await run_hypercube(app, dims=group_by or [], meas=alive,
                              limit=min(limit, MAX_ROWS_LIMIT),
                              sort_by=sort_by, exclude_null=True)
    res["measure_errors"] = res.get("measure_errors", []) + errors

    # 5. period_check: фактическое покрытие периода для between-фильтров по датам
    pc = []
    for f in (filters or []):
        if f["field"] == DATE_FIELD and f.get("op") == "between":
            rng = f'{f["values"][0]}..{f["values"][1]}'
            for e in alive:
                pc.append({"measure": e,
                           **await period_check(app, e, rng)})
    if pc:
        res["period_check"] = pc

    res["tool_call_seconds"] = round(time.perf_counter() - t0, 3)
    return res


@mcp.tool()
async def qlik_check_expression(expr: str) -> dict:
    """Проверить выражение Qlik Sense без вычисления: синтаксис, неизвестные
    функции, неизвестные поля. Дёшево (миллисекунды). Вызывай ПЕРЕД тем,
    как строить сложное выражение, — молчаливый ноль здесь ловится сразу."""
    app = await get_app()
    t0 = time.perf_counter()
    res = await validate_expression(app, expr)
    res["tool_call_seconds"] = round(time.perf_counter() - t0, 3)
    return res


# ══════════════════════════════════════════════════════════════════════════
# БЛОК 7. Тулзы группы 1: навигация
# ══════════════════════════════════════════════════════════════════════════

@mcp.tool()
async def qlik_list_streams(as_user_dir: str = "", as_user_id: str = "") -> dict:
    """Стримы/пространства, доступные в системе. Если указан пользователь —
    вернёт только те, что видны ему (on-prem: через виртуальный прокси)."""
    mode = os.environ["QLIK_MODE"]
    if mode == "cloud":
        spaces = await get_rest().get("/api/v1/spaces", params={"limit": 100})
        return {"spaces": [{"id": s["id"], "name": s.get("name"),
                            "type": s.get("type")} for s in spaces]}
    if mode == "onprem":
        rest = _qrs_proxy_rest("hdr", as_user_dir, as_user_id) \
               if as_user_dir and as_user_id else get_rest()
        streams = await rest.get("/qrs/stream/full")
        return {"streams": [{"id": s["id"], "name": s["name"],
                             "owner": (s.get("owner") or {}).get("name")}
                            for s in streams]}
    return {"error": "в Desktop стримов нет — приложения лежат как .qvf"}


@mcp.tool()
async def qlik_list_apps(stream: str = "", name: str = "", limit: int = 50) -> dict:
    """Приложения: id, имя, стрим/пространство, время последней перезагрузки, владелец.
    stream — имя стрима/пространства, name — подстрока имени приложения."""
    mode = os.environ["QLIK_MODE"]

    if mode == "cloud":
        apps = await get_rest().get("/api/v1/apps", params={"limit": 100})
        space_map = {}
        if stream:
            space_map = {s["name"]: s["id"] for s in
                         await get_rest().get("/api/v1/spaces",
                                              params={"limit": 100})}
        items = [{"id": a["id"], "name": a["attributes"]["name"],
                  "space": a["attributes"].get("spaceId") or "(personal)",
                  "last_reload": a["attributes"].get("lastReloadTime"),
                  "owner": (a.get("owner") or {}).get("name")}
                 for a in apps
                 if (not name or name.lower() in a["attributes"]["name"].lower())
                 and (not stream
                      or a["attributes"].get("spaceId") == space_map.get(stream))]
        return {"apps": items[:limit], "total": len(items)}

    if mode == "onprem":
        parts = []
        if name:   parts.append(f"name like '{name}*'")
        if stream: parts.append(f"stream.name eq '{stream}'")
        q = "?filter=" + "%20and%20".join(parts) if parts else ""
        apps = await get_rest().get(f"/qrs/app/full{q}")
        items = [{"id": a["id"], "name": a["name"],
                  "stream": (a.get("stream") or {}).get("name"),
                  "last_reload": a.get("lastReloadTime"),
                  "owner": (a.get("owner") or {}).get("name"),
                  "published": bool(a.get("published"))}
                 for a in apps]
        return {"apps": items[:limit], "total": len(items)}

    # desktop: GetDocList в свежих сборках Desktop отдаёт пустой список —
    # читаем папку приложений напрямую с диска.
    # id = полный путь к .qvf, его можно сразу подставлять в QLIK_APP_PATH.
    docs_dir = Path(os.environ.get(
        "QLIK_APPS_DIR",
        str(Path.home() / "Documents" / "Qlik" / "Sense" / "Apps")))
    items = [{"id": str(p), "name": p.stem}
             for p in sorted(Path(docs_dir).glob("*.qvf"))]
    if name:
        items = [i for i in items if name.lower() in i["name"].lower()]
    return {"apps": items[:limit], "total": len(items)}


@mcp.tool()
async def qlik_find_loader_apps(stream: str = "") -> dict:
    """Сканирует скрипты приложений и строит граф ETL: кто пишет QVD,
    кто читает, чьи таблицы от кого зависят. Оценивает роль каждого приложения:
    extractor / transformer / model / presentation."""
    apps = (await qlik_list_apps(stream=stream, limit=200))["apps"]
    mode = os.environ["QLIK_MODE"]
    results = []

    async def fetch_script(app: dict) -> str:
        try:
            if mode == "cloud":
                scr = await get_rest().get_one(f'/api/v1/apps/{app["id"]}/scripts')
                return scr[0].get("script", "") if isinstance(scr, list) and scr else ""
            if mode == "onprem":
                return await get_rest().get(f'/qrs/app/{app["id"]}/script')
            # desktop: открываем каждый .qvf в отдельном подключении
            eng = QixEngine("ws://localhost:4848/app/")
            await eng.connect()
            await eng.open_app(app["id"])
            return (await eng.call("GetScript", handle=eng._app_handle))["qScript"]
        except Exception as e:
            return f"__ERROR__ {e}"

    scripts = await asyncio.gather(*[fetch_script(a) for a in apps])
    for app, script in zip(apps, scripts):
        if script.startswith("__ERROR__"):
            results.append({"app": app["name"], "id": app["id"], "error": script})
            continue
        info = _classify(script)
        results.append({"app": app["name"], "id": app["id"], **info,
                        "script_bytes": len(script)})

    # граф зависимостей: "AppB читает QVD X, который пишет AppA"
    producers = {}
    for r in results:
        for qvd in r.get("writes_qvd", []):
            producers.setdefault(qvd.lower(), []).append(r["app"])
    edges = []
    for r in results:
        for qvd in r.get("reads_qvd", []):
            for src in producers.get(qvd.lower(), []):
                if src != r["app"]:
                    edges.append({"from": src, "to": r["app"], "via_qvd": qvd})
    return {"apps": results, "dependency_edges": edges}


@mcp.tool()
async def qlik_get_app_access(user_dir: str, user_id: str) -> dict:
    """Эффективные права пользователя: какие стримы и приложения ему видны.
    On-prem: два среза QRS — под sa_repository (всё) и под пользователем
    (через виртуальный прокси) — и разница между ними."""
    mode = os.environ["QLIK_MODE"]
    if mode == "cloud":
        # В Cloud права уже вшиты в токен: этот список и есть доступное
        apps = await get_rest().get("/api/v1/apps", params={"limit": 100})
        return {"apps_visible_to_token":
                [{"id": a["id"], "name": a["attributes"]["name"],
                  "space": a["attributes"].get("spaceId")} for a in apps]}
    if mode == "onprem":
        everything = await get_rest().get(
            "/qrs/app/full?filter=published%20eq%20true")
        theirs = await _qrs_proxy_rest("hdr", user_dir, user_id) \
                      .get("/qrs/app/full?filter=published%20eq%20true")
        vis_ids = {a["id"] for a in theirs}
        hidden = [{"name": a["name"], "stream": (a.get("stream") or {}).get("name")}
                  for a in everything if a["id"] not in vis_ids]
        return {"visible": [{"id": a["id"], "name": a["name"],
                             "stream": (a.get("stream") or {}).get("name")}
                            for a in theirs],
                "hidden": hidden,
                "note": "hidden — есть в системе, но не видно пользователю"}
    return {"error": "в Desktop проверка доступа не нужна — файлы локальные"}


# ══════════════════════════════════════════════════════════════════════════
# БЛОК 8. Тулзы группы 2: QMC — задачи, расписания, история, экспорт/импорт
# ══════════════════════════════════════════════════════════════════════════

@mcp.tool()
async def qlik_list_reload_tasks(app_name: str = "") -> dict:
    """Список reload-задач: имя, приложение, включена ли, ID таски.
    app_name — подстрока имени приложения для фильтра."""
    mode = os.environ["QLIK_MODE"]

    if mode == "cloud":
        tasks = await get_rest().get("/api/scheduling/tasks")
        items = []
        for t in tasks:
            app = t.get("app", {}) or {}
            if app_name and app_name.lower() not in (app.get("name") or "").lower():
                continue
            sched = t.get("schedule") or {}
            items.append({"id": t.get("id"), "name": t.get("name"),
                          "app_id": app.get("id"), "app_name": app.get("name"),
                          "enabled": t.get("enabled", True),
                          "recurrence": sched.get("recurrence"),
                          "time_zone": sched.get("timeZone", "UTC"),
                          "start": sched.get("startDateTime")})
        return {"tasks": items}

    if mode == "onprem":
        q = f"?filter=name%20like%20'*{app_name}*'" if app_name else ""
        tasks = await get_rest().get(f"/qrs/reloadtask/full{q}")
        return {"tasks": [{"id": t["id"], "name": t["name"],
                           "app_id": t["app"]["id"], "app_name": t["app"]["name"],
                           "enabled": t["enabled"]} for t in tasks]}

    return {"error": "в Desktop тасок нет — перезагрузка запускается вручную"}


@mcp.tool()
async def qlik_get_task_schedule(task_id: str) -> dict:
    """Расписание таски: когда и как часто запускается."""
    mode = os.environ["QLIK_MODE"]

    if mode == "cloud":
        t = await get_rest().get_one(f"/api/scheduling/tasks/{task_id}")
        sched = t.get("schedule") or {}
        return {"task": t.get("name"), "enabled": t.get("enabled", True),
                "recurrence": sched.get("recurrence"),
                "time_zone": sched.get("timeZone", "UTC"),
                "start": sched.get("startDateTime"),
                "end": sched.get("endDateTime"),
                "next_run": sched.get("nextExecutionTime")}

    if mode == "onprem":
        events = await get_rest().get(
            f"/qrs/schemaevent/full?filter=reloadTask.id%20eq%20'{task_id}'")
        return {"events": [{"id": e["id"], "name": e.get("name"),
                            "enabled": e["enabled"],
                            "time_zone": e.get("timeZone"),
                            "start": e.get("startDate"),
                            "expiration": e.get("expirationDate"),
                            "filter": e.get("schemaFilterDescription"),
                            "increment": e.get("incrementDescription")}
                           for e in events],
                "note": "filter/increment — формат Qlik, 7 позиций: "
                        "минуты, часы, префикс дня, день недели, "
                        "интервал недель, день месяца, месяц"}

    return {"error": "в Desktop тасок нет"}


@mcp.tool()
async def qlik_create_task(app_id: str, name: str,
                           rrule: str = "RRULE:FREQ=DAILY;BYHOUR=2;BYMINUTE=0;BYSECOND=0",
                           timezone: str = "Europe/Moscow") -> dict:
    """Создать reload-задачу с расписанием. rrule — RFC 5545 (RRULE),
    например 'RRULE:FREQ=DAILY;BYHOUR=2;BYMINUTE=0;BYSECOND=0' — ежедневно в 02:00."""
    mode = os.environ["QLIK_MODE"]

    if mode == "cloud":
        body = {"appId": app_id, "name": name,
                "recurrence": [rrule],
                "startDateTime": "2026-12-01T00:00:00Z",
                "timeZone": timezone, "type": "scheduled_reload"}
        return await get_rest().post("/api/scheduling/tasks", body)

    if mode == "onprem":
        # таска + расписание одним вызовом
        body = {
            "task": {"app": {"id": app_id}, "name": name,
                     "taskType": 0, "enabled": True,
                     "taskSessionTimeout": 1440, "maxRetries": 0},
            "schemaEvents": [{
                "name": f"{name} trigger", "enabled": True, "eventType": 0,
                "timeZone": timezone,
                "startDate": "2026-12-01T00:00:00.000Z",
                "expirationDate": "9999-01-01T00:00:00.000Z",
                "schemaFilterDescription": ["* * - * * * * *"],  # все дни
                "incrementDescription": "0 0 1 0",                # ежедневно
                "incrementOption": 2,
            }],
            "compositeEvents": [],
        }
        return await get_rest().post("/qrs/reloadtask/create", body)

    return {"error": "в Desktop тасок нет"}


def _rrule_to_qlik_filter(rrule: str) -> str:
    """Конвертация RRULE в Qlik schemaFilterDescription (7 позиций:
    минута | час | префикс_дня | день_недели | интервал_недель |
    день_месяца | месяц). Поддерживает FREQ=DAILY/WEEKLY/MONTHLY
    с BYHOUR/BYMINUTE/BYDAY/BYMONTHDAY."""
    parts = dict(p.split("=", 1) for p in rrule.replace("RRULE:", "").split(";")
                 if "=" in p)
    minute = parts.get("BYMINUTE", "*")
    hour   = parts.get("BYHOUR", "*")
    byday  = parts.get("BYDAY", "*")
    day_map = {"MO": "1", "TU": "2", "WE": "3", "TH": "4",
               "FR": "5", "SA": "6", "SU": "0"}
    dow = ",".join(day_map.get(d.strip(), "*") for d in byday.split(",")) \
          if byday != "*" else "*"
    if parts.get("FREQ") == "MONTHLY" and parts.get("BYMONTHDAY"):
        return f"{minute} {hour} - * * {parts['BYMONTHDAY']} *"
    return f"{minute} {hour} - {dow} * * *"


@mcp.tool()
async def qlik_update_task_schedule(task_id: str, rrule: str = "",
                                    timezone: str = "",
                                    enabled: bool | None = None) -> dict:
    """Изменить расписание или включённость существующей таски.
    rrule — новый RFC 5545 RRULE, timezone — IANA-имя ('Europe/Moscow')."""
    mode = os.environ["QLIK_MODE"]

    if mode == "cloud":
        t = await get_rest().get_one(f"/api/scheduling/tasks/{task_id}")
        sched = t.get("schedule") or {}
        if rrule:    sched["recurrence"] = [rrule]
        if timezone: sched["timeZone"] = timezone
        if enabled is not None: t["enabled"] = enabled
        return await get_rest().put(f"/api/scheduling/tasks/{task_id}", t)

    if mode == "onprem":
        events = await get_rest().get(
            f"/qrs/schemaevent/full?filter=reloadTask.id%20eq%20'{task_id}'")
        if not events:
            return {"error": "у таски нет schemaevent-триггера"}
        ev = events[0]
        if rrule:
            new_filter = _rrule_to_qlik_filter(rrule)
            ev["incrementDescription"] = new_filter
            ev["schemaFilterDescription"] = [new_filter]
        if timezone:
            ev["timeZone"] = timezone
        if enabled is not None:
            ev["enabled"] = enabled
        return await get_rest().put(f"/qrs/schemaevent/{ev['id']}", ev)

    return {"error": "в Desktop тасок нет"}


@mcp.tool()
async def qlik_run_task(task_id: str) -> dict:
    """Запустить reload-таску прямо сейчас (аналог «Start» в QMC)."""
    mode = os.environ["QLIK_MODE"]

    if mode == "cloud":
        r = await get_rest().post(f"/api/scheduling/tasks/{task_id}/actions/start",
                                  {})
        return {"started": True, "result": r}

    if mode == "onprem":
        await get_rest().post(f"/qrs/task/{task_id}/start", {})
        return {"started": True,
                "note": "результат появится в qlik_get_task_history "
                        "через пару секунд"}

    return {"error": "в Desktop тасок нет"}


@mcp.tool()
async def qlik_run_reload_now(app_id: str) -> dict:
    """Запустить перезагрузку приложения без создания таски (только Cloud).
    Лимит Qlik: до 192 reload'ов в сутки на приложение."""
    mode = os.environ["QLIK_MODE"]
    if mode != "cloud":
        return {"error": "этот способ — только для Cloud; "
                         "в on-prem используйте qlik_run_task"}
    r = await get_rest().post("/api/v1/reloads", {"appId": app_id})
    return {"reload_id": r.get("id"), "status": r.get("status")}


@mcp.tool()
async def qlik_get_task_history(task_id: str, limit: int = 10) -> dict:
    """История запусков таски: статус, время начала/окончания, длительность."""
    mode = os.environ["QLIK_MODE"]

    if mode == "cloud":
        t = await get_rest().get_one(f"/api/scheduling/tasks/{task_id}")
        app_id = (t.get("app") or {}).get("id")
        if not app_id:
            return {"error": "у таски не найдено приложение"}
        hist = await get_rest().get(f"/api/v1/apps/{app_id}/reloads",
                                    params={"limit": limit})
        return {"history": [{"id": r.get("id"), "status": r.get("status"),
                             "start": r.get("startTime"), "end": r.get("endTime"),
                             "duration_s": r.get("duration")}
                            for r in hist]}

    if mode == "onprem":
        # история лежит в executionresult и привязана к operational-таске
        task = await get_rest().get(f"/qrs/reloadtask/{task_id}")
        op_id = (task.get("operational") or {}).get("id")
        if not op_id:
            return {"error": "таска ещё ни разу не запускалась"}
        hist = await get_rest().get(
            f"/qrs/executionresult/full?filter=Task.Id%20eq%20{op_id}")
        status_names = {0: "neverstarted", 1: "triggered", 2: "started",
                        3: "queued", 4: "retrying", 5: "success",
                        6: "error", 7: "aborted", 8: "skipped"}
        return {"history": [{"status": status_names.get(h.get("status"),
                                                      h.get("status")),
                             "start": h.get("startTime"),
                             "end": h.get("endTime"),
                             "duration_s": h.get("duration"),
                             "log": h.get("logFile")}
                            for h in hist[:limit]]}

    return {"error": "в Desktop тасок нет"}


@mcp.tool()
async def qlik_export_app(app_id: str, out_path: str, no_data: bool = False) -> dict:
    """Выгрузить приложение в .qvf файл. no_data=True — без данных (шаблон)."""
    mode = os.environ["QLIK_MODE"]

    if mode == "cloud":
        r = await get_rest().get_one(
            f"/api/v1/apps/{app_id}/export?noData={str(no_data).lower()}")
        data = await get_rest().get_bytes(r["downloadPath"])
        Path(out_path).write_bytes(data)
        return {"saved": out_path, "bytes": len(data)}

    if mode == "onprem":
        data = await get_rest().get_bytes(f"/qrs/app/{app_id}/appfile")
        Path(out_path).write_bytes(data)
        return {"saved": out_path, "bytes": len(data)}

    # desktop: приложение — локальный файл, выгрузка = копия .qvf
    import shutil
    src = os.environ.get("QLIK_APP_PATH", "")
    if not src or not Path(src).exists():
        return {"error": "QLIK_APP_PATH не задан или файл не найден"}
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, out_path)
    return {"saved": out_path, "bytes": Path(out_path).stat().st_size}


@mcp.tool()
async def qlik_import_app(filepath: str, name: str) -> dict:
    """Импортировать .qvf файл как новое приложение."""
    mode = os.environ["QLIK_MODE"]

    if mode == "cloud":
        from urllib.parse import quote
        return await get_rest().post_file(
            f"/api/v1/apps?name={quote(name)}", filepath, field="dataFile")

    if mode == "onprem":
        return await get_rest().post_file(
            f"/qrs/app/upload?filter=name%20eq%20'{name}'", filepath)

    return {"error": "в Desktop используйте QMC/папку приложений"}


# ══════════════════════════════════════════════════════════════════════════
# БЛОК 10. Тулзы группы 3: скрипт загрузки и модель данных
# ══════════════════════════════════════════════════════════════════════════

@mcp.tool()
async def qlik_get_script() -> dict:
    """Полный скрипт загрузки активного приложения (Engine GetScript)."""
    app = await get_app()
    r = await app.call("GetScript", handle=app._app_handle)
    script = r.get("qScript", "")
    return {"script": script, "lines": script.count("\n") + 1,
            "classification": _classify(script)}


@mcp.tool()
async def qlik_set_script(script: str, run_reload: bool = False) -> dict:
    """Заменить скрипт загрузки активного приложения.
    ВНИМАНИЕ: мутация. Требует подтверждения пользователя в чате.
    run_reload=True — сразу прогнать перезагрузку (DoReload)."""
    app = await get_app()
    await app.call("SetScript", handle=app._app_handle, qScript=script)
    result = {"saved": True}
    if run_reload:
        rr = await app.call("DoReload", handle=app._app_handle, qMode=0)
        result["reload_done"] = bool(rr.get("qReturn"))
    return result


@mcp.tool()
async def qlik_check_script(script: str) -> dict:
    """Проверить скрипт без сохранения: Engine вернёт синтаксические ошибки.
    Не меняет приложение."""
    app = await get_app()
    r = await app.call("CheckScriptSyntax", handle=app._app_handle,
                       qScript=script)
    return {"errors": r.get("qErrors", []),
            "ok": not r.get("qErrors")}


@mcp.tool()
async def qlik_get_data_model() -> dict:
    """Модель данных активного приложения: таблицы, поля, число строк,
    ключевые поля (для построения схемы звезда/снежинка/link)."""
    app = await get_app()
    r = await app.call("GetTablesAndKeys", handle=app._app_handle,
                       qWindowSize={"qcx": 10000, "qcy": 10000},
                       qNullSize={"qcx": 0, "qcy": 0},
                       qCellHeight=30,
                       qSyntheticMode=False,
                       qIncludeSysVars=False)
    # движок возвращает таблицы под ключом qtr, ключи — под qk
    tables = r.get("qtr") or r.get("qTables") or []
    keys = r.get("qk") or []
    out = []
    for t in tables:
        out.append({
            "table": t.get("qName"),
            "rows": t.get("qNoOfRows"),
            "fields": [{"name": f.get("qName"),
                        "is_key": f.get("qKeyType", "NOT_KEY") != "NOT_KEY",
                        "key_type": f.get("qKeyType"),
                        "tags": f.get("qTags", []),
                        "distinct": f.get("qnTotalDistinctValues")}
                       for f in t.get("qFields", [])],
        })
    synthetic = [t["table"] for t in out
                 if any(f.get("qKeyType") == "$Synthetic" for f in [])]  # см. ниже
    synthetic = [k for k in keys
                 if any(fld.startswith("$Syn") for fld in k.get("qKeyFields", []))]
    return {"tables": out, "key_links": keys,
            "synthetic_keys": synthetic,
            "warnings": (["есть синтетические ключи — модель нужно развязать"]
                         if synthetic else [])}


@mcp.tool()
async def qlik_get_data_lineage() -> dict:
    """Откуда данные: источники активного приложения (линейдж) —
    Cloud: REST /data/metadata; on-prem: QRS app metadata; Desktop: из скрипта."""
    mode = os.environ["QLIK_MODE"]
    ref = os.environ.get("QLIK_APP_ID") or ""
    if mode == "cloud" and ref:
        meta = await get_rest().get_one(f"/api/v1/apps/{ref}/data/metadata")
        return {"sources": [
            {"path": c.get("name"), "type": c.get("contentInfo", {}).get("type")}
            for c in (meta.get("connections") or [])]}
    if mode == "onprem" and ref:
        meta = await get_rest().get(f"/qrs/app/{ref}/datametadata")
        return {"sources": (meta or {}).get("connections", [])}
    # desktop и fallback: парсим скрипт на LIB CONNECT
    app = await get_app()
    r = await app.call("GetScript", handle=app._app_handle)
    return {"sources": LIB_CONNECT.findall(r.get("qScript", "")),
            "note": "извлечено из скрипта по LIB CONNECT"}


# ══════════════════════════════════════════════════════════════════════════
# БЛОК 12 (фаза 2, v2). Экстрактор метаданных приложения:
# снимок JSON + автодифф + рендер Markdown.
# Исправления против v1:
#   1) объекты листов берутся через GetChildInfos у каждого листа
#      (в общем списке app objects их нет — причина "objects: 0");
#   2) названия мастер-элементов из qData ("/qMeta/title") с фолбэком
#      GetObject -> GetProperties -> qMetaDef.title;
#   3) переменные: определение из qDefinition (+ фолбэк GetVariableById);
#   4) классификация UI: _classify_app понижает model -> presentation,
#      если есть листы с объектами / мастер-элементы (kind_note);
#   5) file_sources: файловые источники без LIB CONNECT (lib://*.xlsx...);
#   6) повторный снимок в ту же секунду не затирает предыдущий (суффикс _2..),
#      дифф всегда берётся по latest.json ДО перезаписи.
# Использует из основной части файла: mcp, get_app, _classify, model_fields,
# QixEngine, re, json, os, time, datetime, Path.
# ══════════════════════════════════════════════════════════════════════════

import hashlib

SNAPSHOTS_DIR = Path("snapshots")
DOCS_DIR = Path("docs")
SNAPSHOT_VERSION = 2

_FILE_SOURCE = re.compile(
    r"(?i)lib://[^'\"\]]+?\.(xlsx|xlsm|xls|csv|txt|tsv|parquet|json)")


def _app_ref() -> str:
    return (os.environ.get("QLIK_APP_ID") or os.environ.get("QLIK_APP_PATH")
            or "default")


def _safe_name(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "_", name)


def _uniq_path(p: Path) -> Path:
    """snapshot_<штамп>.json: если файл с таким именем уже есть — суффикс _2.."""
    if not p.exists():
        return p
    i = 2
    while True:
        q = p.with_name(f"{p.stem}_{i}{p.suffix}")
        if not q.exists():
            return q
        i += 1


def _object_title(props: dict) -> str:
    meta = props.get("qMeta") or {}
    md = meta.get("qMetaDef") or meta
    return (meta.get("title") or md.get("title") or "")


def _parse_object(obj_id: str, props: dict, sheet_title: str) -> dict:
    """Свойства объекта листа -> компактное описание с выражениями."""
    out = {
        "id": obj_id,
        "type": props.get("visualization")
                or (props.get("qInfo") or {}).get("qType", "?"),
        "sheet": sheet_title,
        "title": _object_title(props),
        "dimensions": [], "measures": [], "master_refs": [],
    }
    hc = props.get("qHyperCubeDef")
    if isinstance(hc, dict):
        for d in (hc.get("qDimensions") or []):
            lib = d.get("qLibraryId")
            if lib:
                out["master_refs"].append({"kind": "dimension", "id": lib})
            else:
                flds = (d.get("qDef") or {}).get("qFieldDefs") or []
                out["dimensions"].append(", ".join(map(str, flds)))
        for m in (hc.get("qMeasures") or []):
            lib = m.get("qLibraryId")
            if lib:
                out["master_refs"].append({"kind": "measure", "id": lib})
            else:
                expr = (m.get("qDef") or {}).get("qDef", "")
                if expr:
                    out["measures"].append(expr)
    # одиночные меры (KPI и т.п.): qMeasure.qDef / labels.*.qStringExpression
    qm = props.get("qMeasure")
    if isinstance(qm, dict) and qm.get("qDef"):
        out["measures"].append(qm["qDef"])
    labels = props.get("labels")
    if isinstance(labels, dict):
        for v in labels.values():
            if isinstance(v, dict) and v.get("qStringExpression"):
                out["measures"].append(
                    json.dumps(v["qStringExpression"], ensure_ascii=False))
    return out


async def _sheet_children(app, sheet_id: str) -> list:
    """Объекты листа: в списке app objects их нет, только через GetChildInfos."""
    try:
        obj = await app.call("GetObject", handle=app._app_handle, qId=sheet_id)
        h = obj["qReturn"]["qHandle"]
        infos = await app.call(
            "GetChildInfos", handle=h,
            qOptions={"qTypes": ["chart", "masterobject", "masterobjectVisualization"],
                      "qMaxNbrOfErrors": -1})
        out = []
        for ci in (infos.get("qInfos") or []):
            out.append({"id": ci.get("qId"), "type": ci.get("qType")})
        return out
    except RuntimeError:
        return []  # лист без детей — норма


async def _object_props(app, obj_id: str) -> dict:
    obj = await app.call("GetObject", handle=app._app_handle, qId=obj_id)
    return await app.call("GetProperties", handle=obj["qReturn"]["qHandle"])


async def _create_list(app, q_type: str, so: dict):
    obj = await app.call("CreateSessionObject", handle=app._app_handle,
                         qProp=so)
    h = obj["qReturn"]["qHandle"]
    gen_id = obj["qReturn"].get("qGenericId")
    try:
        lay = await app.call("GetLayout", handle=h)
        return (lay.get("qLayout") or lay), h
    finally:
        if gen_id is not None:
            try:
                await app.call("DestroySessionObject", handle=app._app_handle,
                               qId=gen_id)
            except RuntimeError:
                pass


async def _master_measures(app) -> list:
    so = {"qInfo": {"qId": "", "qType": "mlist"},
          "qMeasureListDef": {"qType": "measure",
              "qData": {"title": "/qMeta/title", "tags": "/qMeta/tags"},
              "qInitialDataFetch": [{"qTop": 0, "qLeft": 0,
                                     "qHeight": 500, "qWidth": 1}]}}
    root, _ = await _create_list(app, "mlist", so)
    out = []
    for it in (root.get("qMeasureList") or {}).get("qItems") or []:
        mid = (it.get("qInfo") or {}).get("qId")
        title = (it.get("qMeta") or {}).get("title") \
                or (it.get("qData") or {}).get("title") or ""
        defn = None
        try:
            props = await _object_props(app, mid)
            qm = props.get("qMeasure") or {}
            defn = qm.get("qDef")
            title = title or qm.get("qLabel") or _object_title(props)
        except RuntimeError:
            pass
        out.append({"id": mid, "title": title, "definition": defn})
    return out


async def _master_dimensions(app) -> list:
    so = {"qInfo": {"qId": "", "qType": "dlist"},
          "qDimensionListDef": {"qType": "dimension",
              "qData": {"fieldDefs": "/qDim/qFieldDefs",
                        "title": "/qMeta/title"},
              "qInitialDataFetch": [{"qTop": 0, "qLeft": 0,
                                     "qHeight": 500, "qWidth": 1}]}}
    root, _ = await _create_list(app, "dlist", so)
    out = []
    for it in (root.get("qDimensionList") or {}).get("qItems") or []:
        did = (it.get("qInfo") or {}).get("qId")
        title = (it.get("qMeta") or {}).get("title") \
                or (it.get("qData") or {}).get("title") or ""
        flds = (it.get("qData") or {}).get("fieldDefs")
        if not flds:
            try:
                props = await _object_props(app, did)
                flds = (props.get("qDim") or {}).get("qFieldDefs")
                title = title or _object_title(props)
            except RuntimeError:
                flds = None
        out.append({"id": did, "title": title,
                    "field_defs": flds or []})
    return out


async def _master_visualizations(app) -> list:
    so = {"qInfo": {"qId": "", "qType": "mobjlist"},
          "qAppObjectListDef": {"qType": "masterobject",
              "qData": {"title": "/qMeta/title",
                        "objectType": "/qMeta/objectType"},
              "qInitialDataFetch": [{"qTop": 0, "qLeft": 0,
                                     "qHeight": 500, "qWidth": 1}]}}
    root, _ = await _create_list(app, "mobjlist", so)
    out = []
    for it in (root.get("qAppObjectList") or {}).get("qItems") or []:
        mid = (it.get("qInfo") or {}).get("qId")
        title = (it.get("qMeta") or {}).get("title") \
                or (it.get("qData") or {}).get("title") or ""
        vtype = (it.get("qData") or {}).get("objectType")
        try:
            props = await _object_props(app, mid)
            title = title or _object_title(props)
            vtype = vtype or props.get("visualization") \
                    or (props.get("qInfo") or {}).get("qType")
        except RuntimeError:
            pass
        out.append({"id": mid, "title": title, "type": vtype})
    return out


async def _variables(app) -> list:
    so = {"qInfo": {"qId": "", "qType": "varlist"},
          "qVariableListDef": {
              "qShowDefinition": True,
              "qShowConfig": False, "qShowReserve": False,
              "qData": {"tags": "/qMeta/tags"},
              "qInitialDataFetch": [{"qTop": 0, "qLeft": 0,
                                     "qHeight": 1000, "qWidth": 1}]}}
    root, _ = await _create_list(app, "varlist", so)
    out = []
    for it in (root.get("qVariableList") or {}).get("qItems") or []:
        meta = it.get("qMeta") or {}
        name = meta.get("qName") or ""
        defn = it.get("qDefinition")
        if defn is None:
            try:
                vo = await app.call("GetVariableById", handle=app._app_handle,
                                    qId=meta.get("qId"))
                vp = await app.call("GetProperties",
                                    handle=vo["qReturn"]["qHandle"])
                defn = vp.get("qDefinition")
            except (RuntimeError, KeyError):
                defn = None
        out.append({"name": name, "definition": defn})
    return out


async def _fields_of_expr(app, expr, cache: dict) -> set:
    if not expr or not isinstance(expr, str):
        return set()
    if expr in cache:
        return cache[expr]
    try:
        r = await app.call("GetFieldsFromExpression", handle=app._app_handle,
                           qExpr=expr)
        fs = {f for f in (r.get("qFieldNames") or [])
              if f and not f.startswith("$")}
    except RuntimeError:
        fs = set()
    cache[expr] = fs
    return fs


def _classify_app(script: str, base: dict, has_ui: bool) -> dict:
    """Роль приложения: движковая классификация + UI-слой.
    Если есть визуализационный слой, а _classify выдала model — понижаем."""
    base = dict(base)
    base["file_sources"] = sorted(
        {m.group(0) for m in _FILE_SOURCE.finditer(script)})
    base["has_ui"] = has_ui
    if has_ui and base.get("kind") == "model":
        base["kind"] = "presentation"
        base["kind_note"] = ("в приложении есть визуализационный слой "
                             "(листы с объектами или мастер-элементы) — "
                             "движковая классификация 'model' понижена "
                             "до 'presentation'")
    return base


def _diff(prev: dict | None, snap: dict) -> dict:
    if not prev:
        return None
    out = {"script_changed": False, "added": [], "removed": [], "changed": [],
           "summary": "без изменений"}
    if prev.get("script", "") != snap.get("script", ""):
        a = hashlib.md5(prev["script"].encode("utf-8")).hexdigest()
        b = hashlib.md5(snap["script"].encode("utf-8")).hexdigest()
        out["script_changed"] = (a != b)
    CATEGORIES = (("sheets", "id", "title"),
                  ("objects", "id", "title"),
                  ("master_measures", "id", "title"),
                  ("master_dimensions", "id", "title"),
                  ("master_visualizations", "id", "title"),
                  ("variables", "name", "definition"))
    for cat, key, _ in CATEGORIES:
        old = {x.get(key): x for x in (prev.get(cat) or []) if x.get(key)}
        new = {x.get(key): x for x in (snap.get(cat) or []) if x.get(key)}
        for k in sorted(set(new) - set(old)):
            out["added"].append({"category": cat, key: k})
        for k in sorted(set(old) - set(new)):
            out["removed"].append({"category": cat, key: k})
        for k in sorted(set(old) & set(new)):
            if json.dumps(old[k], sort_keys=True, ensure_ascii=False) != \
               json.dumps(new[k], sort_keys=True, ensure_ascii=False):
                out["changed"].append({"category": cat, key: k})
    if out["script_changed"] or out["added"] or out["removed"] or out["changed"]:
        parts = []
        if out["script_changed"]:
            parts.append("изменился скрипт")
        if out["added"]:
            parts.append(f"добавлено: {len(out['added'])}")
        if out["removed"]:
            parts.append(f"удалено: {len(out['removed'])}")
        if out["changed"]:
            parts.append(f"изменено: {len(out['changed'])}")
        out["summary"] = "; ".join(parts)
    return out


@mcp.tool()
async def qlik_extract_app() -> dict:
    """Снимок метаданных активного приложения: скрипт (роль, коннекты, QVD-потоки,
    файловые источники), листы с объектами (типы, заголовки, выражения),
    мастер-меры/измерения/визуализации, переменные, поля-сироты,
    неиспользуемые поля. Сохраняет snapshots/<app>/<штамп>.json + latest.json
    и сравнивает с предыдущим снимком (добавлено/удалено/изменено)."""
    app = await get_app()
    t0 = time.perf_counter()

    try:
        script = (await app.call("GetScript", handle=app._app_handle))["qScript"]
    except RuntimeError as e:
        script = ""

    try:
        known = await model_fields(app)
    except Exception as e:
        return {"error": f"не удалось прочитать модель: {e}",
                "tool_call_seconds": round(time.perf_counter() - t0, 3)}

    # --- листы ---
    sheets = []
    so = {"qInfo": {"qId": "", "qType": "sheets"},
          "qAppObjectListDef": {"qType": "sheet",
              "qData": {"title": "/qMeta/title"},
              "qInitialDataFetch": [{"qTop": 0, "qLeft": 0,
                                     "qHeight": 200, "qWidth": 1}]}}
    try:
        root, _ = await _create_list(app, "sheets", so)
        for it in (root.get("qAppObjectList") or {}).get("qItems") or []:
            sid = (it.get("qInfo") or {}).get("qId") or ""
            title = (it.get("qMeta") or {}).get("title") \
                    or (it.get("qData") or {}).get("title") or ""
            sheets.append({"id": sid, "title": title,
                           "objects": await _sheet_children(app, sid)})
    except RuntimeError as e:
        sheets.append({"id": "", "title": f"<ошибка списка листов: {e}>",
                       "objects": []})

    # --- объекты листов (v2: через GetChildInfos -> GetObject -> GetProperties) ---
    objects, expr_cache = [], {}
    for sh in sheets:
        for child in sh["objects"]:
            try:
                props = await _object_props(app, child["id"])
                o = _parse_object(child["id"], props, sh["title"])
                o["child_type"] = child.get("type")
                objects.append(o)
            except RuntimeError as e:
                objects.append({"id": child["id"], "sheet": sh["title"],
                                "error": f"GetProperties: {e}"})

    master_measures = await _master_measures(app)
    master_dims = await _master_dimensions(app)
    master_viz = await _master_visualizations(app)
    variables = await _variables(app)

    # --- поля: использованные, сироты, неиспользуемые ---
    used, orphan = set(), set()
    for o in objects:
        for e in o.get("measures", []) + o.get("dimensions", []):
            fs = await _fields_of_expr(app, e, expr_cache)
            used |= fs
            orphan |= fs - known
    for d in master_dims:
        for fld in (d.get("field_defs") or []):
            if fld:
                used.add(fld)
    for mm in master_measures:
        if mm.get("definition"):
            fs = await _fields_of_expr(app, mm["definition"], expr_cache)
            used |= fs
            orphan |= fs - known
    unused = sorted(known - used)

    base = _classify(script)
    has_ui = bool(objects) or bool(master_measures) or bool(master_viz)
    classify = _classify_app(script, base, has_ui)

    snap = {
        "version": SNAPSHOT_VERSION,
        "app": _app_ref(),
        "created": datetime.now().isoformat(timespec="seconds"),
        "script": script,
        "sheets": sheets,
        "objects": objects,
        "master_measures": master_measures,
        "master_dimensions": master_dims,
        "master_visualizations": master_viz,
        "variables": variables,
        "used_fields": sorted(used),
        "orphan_fields": sorted(orphan),
        "unused_fields": unused,
        "classify": {k: v for k, v in classify.items() if k != "kind_note"},
        "kind_note": classify.get("kind_note", ""),
    }

    # --- сохранение + дифф ---
    folder = SNAPSHOTS_DIR / _safe_name(_app_ref())
    folder.mkdir(parents=True, exist_ok=True)
    prev = None
    latest = folder / "latest.json"
    if latest.exists():
        try:
            prev = json.loads(latest.read_text(encoding="utf-8"))
        except Exception:
            prev = None
    snap_file = _uniq_path(folder / (datetime.now().strftime("%Y%m%d_%H%M%S")
                                     + ".json"))
    snap_file.write_text(json.dumps(snap, ensure_ascii=False, indent=1),
                         encoding="utf-8")
    latest.write_text(json.dumps(snap, ensure_ascii=False, indent=1),
                      encoding="utf-8")

    return {
        "snapshot_file": str(snap_file),
        "counts": {
            "sheets": len(sheets),
            "sheets_with_objects": sum(1 for s in sheets if s["objects"]),
            "objects": len(objects),
            "master_measures": len(master_measures),
            "master_dimensions": len(master_dims),
            "master_visualizations": len(master_viz),
            "variables": len(variables),
        },
        "classify": {k: v for k, v in classify.items() if k != "has_ui"},
        "has_ui": has_ui,
        "orphan_fields": snap["orphan_fields"],
        "unused_fields_count": len(unused),
        "diff_with_previous": _diff(prev, snap),
        "tool_call_seconds": round(time.perf_counter() - t0, 3),
    }


@mcp.tool()
async def qlik_render_doc() -> dict:
    """Рендер последнего снимка (latest.json) в Markdown:
    docs/<app>.md — роль приложения, QVD-потоки, листы с выражениями,
    мастер-элементы, переменные, предупреждения (сироты, неиспользуемые поля).
    Готовая вики-страница для публикации."""
    folder = SNAPSHOTS_DIR / _safe_name(_app_ref())
    latest = folder / "latest.json"
    if not latest.exists():
        return {"error": "снимка нет — сначала вызови qlik_extract_app"}
    snap = json.loads(latest.read_text(encoding="utf-8"))

    c = snap["classify"]
    L = [f"# Qlik дашборд: `{snap['app']}`", "",
         f"Снимок: {snap['created']} | элементов: sheets={len(snap['sheets'])}, "
         f"objects={len(snap['objects'])}, "
         f"master_measures={len(snap['master_measures'])}, "
         f"master_dimensions={len(snap['master_dimensions'])}, "
         f"master_visualizations={len(snap['master_visualizations'])}, "
         f"variables={len(snap['variables'])}", "", "## Скрипт и роль", "",
         f"- Роль приложения: **{c.get('kind', '?')}**"]
    if snap.get("kind_note"):
        L.append(f"  - {snap['kind_note']}")
    L += [
        f"- Коннекты: {', '.join(c.get('connects') or []) or '—'}",
        f"- Пишет QVD: {', '.join(c.get('writes_qvd') or []) or '—'}",
        f"- Читает QVD: {', '.join(c.get('reads_qvd') or []) or '—'}",
        f"- BINARY-ссылки: {', '.join(c.get('binary_refs') or []) or '—'}",
        f"- Файловые источники: {', '.join(c.get('file_sources') or []) or '—'}",
        f"- RESIDENT-загрузки: {c.get('resident_loads', 0)}", "",
    ]

    L.append("## Листы")
    for sh in snap["sheets"]:
        L.append(f"\n### {sh['title'] or sh['id']}")
        if not sh["objects"]:
            L.append("(объектов нет)")
            continue
        for o in snap["objects"]:
            if o.get("sheet") != (sh["title"] or sh["id"]) and o.get("id") \
               not in {x["id"] for x in sh["objects"]}:
                continue
            L.append(f"- **{o.get('title') or o['id']}** "
                     f"({o.get('type', o.get('child_type', '?'))})")
            if o.get("error"):
                L.append(f"  - ошибка свойств: {o['error']}")
                continue
            for d in o.get("dimensions", []):
                L.append(f"  - измерение: `{d}`")
            for m in o.get("measures", []):
                L.append(f"  - мера: `{m}`")
            for r in o.get("master_refs", []):
                L.append(f"  - мастер-элемент ({r['kind']}): `{r['id']}`")
    L.append("")

    L.append("## Мастер-меры")
    if snap["master_measures"]:
        for m in snap["master_measures"]:
            L.append(f"- **{m['title'] or m['id']}**: `{m.get('definition') or '—'}`")
    else:
        L.append("(нет)")

    L.append("\n## Мастер-измерения")
    if snap["master_dimensions"]:
        for d in snap["master_dimensions"]:
            L.append(f"- **{d['title'] or d['id']}**: "
                     f"{', '.join(map(str, d.get('field_defs') or [])) or '—'}")
    else:
        L.append("(нет)")

    L.append("\n## Мастер-визуализации")
    if snap["master_visualizations"]:
        for v in snap["master_visualizations"]:
            L.append(f"- **{v['title'] or v['id']}** ({v.get('type', '?')})")
    else:
        L.append("(нет)")

    L.append("\n## Переменные")
    if snap["variables"]:
        for v in snap["variables"]:
            L.append(f"- **{v['name']}** = `{v.get('definition') or '—'}`")
    else:
        L.append("(нет)")

    warns = []
    if snap.get("orphan_fields"):
        warns.append("Поля-сироты (в выражениях объектов нет в модели): "
                     + ", ".join(snap["orphan_fields"]))
    if snap.get("unused_fields"):
        warns.append(f"Неиспользуемых полей модели: {len(snap['unused_fields'])}"
                     + (": " + ", ".join(snap["unused_fields"])
                        if len(snap["unused_fields"]) <= 15 else ""))
    if warns:
        L.append("\n## Предупреждения")
        for w in warns:
            L.append(f"- {w}")

    DOCS_DIR.mkdir(exist_ok=True)
    doc = DOCS_DIR / (_safe_name(_app_ref()) + ".md")
    text = "\n".join(L) + "\n"
    doc.write_text(text, encoding="utf-8")
    return {"doc_file": str(doc), "size_chars": len(text),
            "preview": text[:1200],
            "tool_call_seconds": round(0, 3)}


# ══════════════════════════════════════════════════════════════════════════
# БЛОК 13. Запуск
# ══════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    mcp.run()
