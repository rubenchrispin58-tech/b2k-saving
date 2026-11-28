import os
from pathlib import Path
from aiohttp import web

PORT = int(os.getenv("PORT", "10000"))
BASE_DIR = Path(__file__).parent


async def index(request: web.Request):
    html_file = BASE_DIR / "webapp" / "index.html"
    if html_file.exists():
        return web.FileResponse(html_file)
    return web.Response(text="webapp/index.html introuvable", status=404)


async def health(request: web.Request):
    return web.Response(text="OK", status=200)


async def main():
    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    print(f"Serveur actif sur le port {PORT}")
    import asyncio
    await asyncio.Event().wait()


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
