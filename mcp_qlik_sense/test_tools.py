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

    show("qlik_query (сумма по месяцам)",
    await server.qlik_query(dims=["Месяц"], meas=["Sum([Сумма])"]))
    show("qlik_field_stats", await server.qlik_field_stats(field="Контрагент"))

    show("qlik_eval (set-анализ, февраль)",
         await server.qlik_eval(
             'Sum({<Дата={">=01.02.2015<=28.02.2015"}>} [Сумма])'))

    show("qlik_query (здоровый)",
         await server.qlik_query(dims=["Месяц"], meas=["Sum([Сумма])"], limit=10))

    show("qlik_query (кривое выражение)",
         await server.qlik_query(dims=[], meas=["SUMIF(x, y, z)"], limit=5))


    show("qlik_query (set-анализ, копия шаблона)",
         await server.qlik_query(dims=[],
             meas=["Sum({<Месяц={'01.02.2015'}>} [Сумма])"], limit=5))
    
    show("qlik_query (p(), копия шаблона)",
         await server.qlik_query(dims=[],
             meas=["Sum({<%Контрагент_Key=p({<Дата={\">=01.02.2015<=28.02.2015\"}>} %Контрагент_Key)>} [Сумма])"],
             limit=5))

    show("qlik_field_stats (Месяц)",
         await server.qlik_field_stats(field="Месяц"))

    show("qlik_query (Месяц, текстовый литерал)",
         await server.qlik_query(dims=[],
             meas=["Sum({<Месяц={'февр. 2015'}>} [Сумма])"], limit=5))
    
try:
    asyncio.run(main())
except Exception:
    traceback.print_exc()

input("\nНажми Enter для выхода...")
