import asyncio, os, traceback

os.environ["QLIK_MODE"] = "desktop"
os.environ["QLIK_APP_PATH"] = r"C:\Users\301 FPS\Documents\Qlik\Sense\Apps\1C_Бухгалтерия.qvf"

import server

try:
    result = asyncio.run(server.qlik_list_apps())
    print("РЕЗУЛЬТАТ:", result)
except Exception:
    traceback.print_exc()

input("Нажми Enter для выхода...")
