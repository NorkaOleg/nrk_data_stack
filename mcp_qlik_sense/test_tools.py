"""
Быстрая проверка тулз MCP-сервера Qlik в режиме desktop.
Запуск: python test_tools.py  (Qlik Sense Desktop должен быть запущен)
"""
import asyncio, os, traceback

os.environ["QLIK_MODE"] = "desktop"
os.environ["QLIK_APP_PATH"] = r"C:\Users\301 FPS\Documents\Qlik\Sense\Apps\1C_Бухгалтерия.qvf"

import server


def show(title, result):
    print(f"\n=== {title} ===")
    print(result)


async def main():
    # 1. Список приложений (desktop: читает папку Apps с диска)
    show("qlik_list_apps", await server.qlik_list_apps())

    # 2. Скрипт загрузки активного приложения (через OpenDoc + GetScript)
    res = await server.qlik_get_script()
    show("qlik_get_script (сводка)",
         {"lines": res["lines"], "classification": res["classification"]})
    print("\n--- первые 10 строк скрипта ---")
    print("\n".join(res["script"].splitlines()[:10]))

    # 3. Модель данных (группа 3)
    show("qlik_get_data_model", await server.qlik_get_data_model())


try:
    asyncio.run(main())
except Exception:
    traceback.print_exc()

input("\nНажми Enter для выхода...")
