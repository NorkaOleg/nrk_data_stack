"""Фаза 1: проверка предвалидации, period_check и декларативного engine_query.
Запуск: python test_phase1.py  (приложение настроено через QLIK_MODE / .env)"""
import asyncio
import server


def show(title, res):
    print(f"=== {title} ===")
    print(res)
    print()


async def main():
    # 1. Валидный p() — ожидаю ok=True
    show("check_expr: валидный p()", await server.qlik_check_expression(
        'Sum({<%Контрагент_Key=p({<Дата={">=01.02.2015<=28.02.2015"}>} %Контрагент_Key)>} [Сумма])'))

    # 2. SUMIF — ожидаю ok=False, bad_expr не пустой
    show("check_expr: SUMIF", await server.qlik_check_expression("SUMIF(x, y, z)"))

    # 3. Латинская a в [Суммa] — ожидаю ok=False, bad_fields=['Суммa']
    #    (главный тест против молчаливого нуля)
    show("check_expr: латинская a в Суммa",
         await server.qlik_check_expression("Sum([Суммa])"))

    # 4. Сумма за февраль — ожидаю 50000 и period_check внутри 01.02..28.02
    show("engine_query: сумма за февраль", await server.engine_query(
        metrics=[{"field": "Сумма", "agg": "sum"}],
        filters=[{"field": "Дата", "op": "between",
                  "values": ["01.02.2015", "28.02.2015"]}]))
    # ожидаю: rows=[['50000']], period_check.ok=True

    # 5. p() за весь период — ожидаю 337000
    show("engine_query: p() за весь период", await server.engine_query(
        metrics=[{"field": "Сумма", "agg": "sum"}],
        p_filter={"field": "%Контрагент_Key",
                  "date_from": "01.02.2015", "date_to": "28.02.2015"}))
    # ожидаю: rows=[['337000']]

    # 6. Ловушка молчаливого нуля: Месяц литералом — ожидаю 0,
    #    НО period_check.verdict='Результат ПУСТОЙ...'
    show("qlik_query: ловушка Месяц={'01.02.2015'} + expect_period",
         await server.qlik_query(
             dims=[],
             meas=["Sum({<Месяц={'01.02.2015'}>} [Сумма])"],
             expect_period="01.02.2015..28.02.2015"))

    # 7. Превышение лимита — ожидаю error
    show("engine_query: превышение лимита", await server.engine_query(
        metrics=[{"field": "Сумма", "agg": "sum"}], limit=10000))
    # ожидаю: error='limit=10000 превышает 5000...'


asyncio.run(main())
