"""Тест фазы 2: снимок метаданных, дифф идемпотентности, рендер doc."""
import asyncio
import json

import server


async def main():
    print("=== 1. снимок метаданных приложения ===")
    r1 = await server.qlik_extract_app()
    print(json.dumps(r1, indent=1, ensure_ascii=False, default=str))

    print("\n=== 2. повторный снимок (дифф) ===")
    r2 = await server.qlik_extract_app()
    print(json.dumps(r2, indent=1, ensure_ascii=False, default=str))

    print("\n=== 3. рендер doc-файла ===")
    r3 = await server.qlik_render_doc()
    print(json.dumps(r3, indent=1, ensure_ascii=False, default=str))


if __name__ == "__main__":
    asyncio.run(main())
