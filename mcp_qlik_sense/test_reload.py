"""Открыть приложение, прогнать перезагрузку, показать модель данных."""
import asyncio, json
import websockets

APP = r"C:\Users\301 FPS\Documents\Qlik\Sense\Apps\1C_Бухгалтерия.qvf"

async def main():
    async with websockets.connect("ws://localhost:4848/app/") as ws:
        idc = 0

        async def call(method, handle=-1, **params):
            nonlocal idc
            idc += 1
            await ws.send(json.dumps({"jsonrpc": "2.0", "id": idc,
                                      "method": method,
                                      "handle": handle, "params": params}))
            while True:
                m = json.loads(await ws.recv())
                if m.get("id") == idc:
                    if "error" in m:
                        raise RuntimeError(m["error"])
                    return m["result"]

        r = await call("OpenDoc", qDocName=APP)
        h = r["qReturn"]["qHandle"]
        print("OpenDoc OK, перезагружаю данные...")

        rr = await call("DoReload", handle=h, qMode=0, qPartial=False)
        print("DoReload:", rr)
        if not rr.get("qReturn"):
            print("Есть ошибки скрипта:", rr.get("qScriptError"))

        if rr.get("qReturn"):
            await call("DoSave", handle=h)
            print("Сохранено в .qvf")

        tm = await call("GetTablesAndKeys", handle=h,
                        qWindowSize={"qcx": 10000, "qcy": 100},
                        qNullSize={"qcx": 10000, "qcy": 100},
                        qCellHeight=20, qSyntheticMode=False,
                        qIncludeSysVars=False)
        tables = tm.get("qtr") or []
        print(f"\nТаблиц в модели: {len(tables)}")
        for t in tables:
            print(f"  - {t.get('qName')}: строк {t.get('qNoOfRows')}, "
                  f"полей {len(t.get('qFields', []))}")

asyncio.run(main())
input("\nНажми Enter для выхода...")
