"""Диагностика 4848: что отвечает по HTTP и на какие пути пускает."""
import asyncio, json, urllib.parse
import websockets, httpx

APP = r"C:\Users\301 FPS\Documents\Qlik\Sense\Apps\1C_Бухгалтерия.qvf"

async def http_check():
    for url in ("http://localhost:4848/", "http://localhost:4848/hub"):
        try:
            r = await httpx.AsyncClient(timeout=5, verify=False).get(url)
            print(f"[HTTP GET {url}] {r.status_code}, server: {r.headers.get('server')}")
        except Exception as e:
            print(f"[HTTP GET {url}] FAIL: {type(e).__name__}: {e}")

async def ws_check(label, path):
    try:
        async with websockets.connect(f"ws://localhost:4848{path}",
                                      open_timeout=5) as ws:
            await ws.send(json.dumps({"jsonrpc": "2.0", "id": 1,
                                      "method": "GetDocList",
                                      "handle": -1, "params": {}}))
            data = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            if "error" in data:
                print(f"[{label}] связь OK, движок: {data['error']}")
            else:
                docs = (data.get("result") or {}).get("qDocList", [])
                print(f"[{label}] УСПЕХ: {len(docs)} приложений")
                for d in docs:
                    print("    -", d.get("qDocName"))
    except Exception as e:
        print(f"[{label}] FAIL: {type(e).__name__}: {e}")

async def main():
    await http_check()
    await ws_check("ws /app/ (без документа)", "/app/")
    await ws_check("ws /app/<путь, закодирован>",
                   "/app/" + urllib.parse.quote(APP, safe=""))
    await ws_check("ws /app/имя_файла",
                   "/app/" + urllib.parse.quote(APP.split("\\")[-1], safe=""))

asyncio.run(main())
input("\nНажми Enter для выхода...")
