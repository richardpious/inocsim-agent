from dotenv import load_dotenv
import os

# Load .env from project root (two levels up from platform/backend/)
load_dotenv(os.path.join(os.path.dirname(__file__), '..', '..', '.env'))

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
import asyncio
from watchdog.observers import Observer
from chat_history import ChatHistoryDB
from agent_harness import AgentHarness, close_http_client
from models.connection_manager import ConnectionManager
from models.search_engine import SearchEngine
from models.file_watcher import FileChangeHandler
from contextlib import asynccontextmanager
from routes import auth_routes, chat_routes, file_routes, session_routes, ws_routes, model_routes, search_routes, health_routes, vcd_routes, simulation_routes, log_routes, git_routes

# Initialize components
manager = ConnectionManager()
chat_db = ChatHistoryDB()
agent_harness = AgentHarness()
search_engine = SearchEngine()


def _configure_uvicorn_timestamps() -> None:
    """Prefix Uvicorn server and access log lines with local timestamps."""
    import logging
    from uvicorn.logging import AccessFormatter, DefaultFormatter

    log_formats = (
        ("uvicorn", DefaultFormatter, "%(asctime)s %(levelprefix)s %(message)s"),
        (
            "uvicorn.access",
            AccessFormatter,
            '%(asctime)s %(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s',
        ),
    )
    for logger_name, formatter_cls, fmt in log_formats:
        for handler in logging.getLogger(logger_name).handlers:
            use_colors = getattr(handler.formatter, "use_colors", None)
            handler.setFormatter(
                formatter_cls(fmt=fmt, datefmt="%Y-%m-%d %H:%M:%S", use_colors=use_colors)
            )


@asynccontextmanager
async def lifespan(app: FastAPI):
    # ==================== STARTUP ====================
    _configure_uvicorn_timestamps()
    manager.app = app
    loop = asyncio.get_running_loop()

    # Start file watcher
    root_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
    app.state.observer = Observer()
    for d in ["booksim", "docs", "configs", "logs"]:
        path = os.path.join(root_dir, d)
        os.makedirs(path, exist_ok=True)
        app.state.observer.schedule(FileChangeHandler(manager, loop), path=path, recursive=True)
    app.state.observer.start()

    yield

    # ==================== SHUTDOWN ====================
    try:
        # 1. Stop file watcher
        if hasattr(app.state, "observer"):
            app.state.observer.stop()
            app.state.observer.join()

        # 2. Terminate running BookSim simulation subprocesses and close logs
        if hasattr(app.state, "active_simulations"):
            for sim_info in app.state.active_simulations.values():
                try:
                    process = sim_info.get("process")
                    log_file = sim_info.get("log_file")
                    if process and process.poll() is None:
                        process.terminate()
                        process.wait(timeout=2)
                    if log_file and not log_file.closed:
                        log_file.close()
                except Exception as e:
                    print(f"Error cleaning up simulation: {e}")
            app.state.active_simulations.clear()

        # 3. Cancel any in-flight agent harness tasks
        if hasattr(app.state, "agent_harness"):
            for task in list(app.state.agent_harness._active_tasks.values()):
                task.cancel()
            for task in list(app.state.agent_harness._active_tasks.values()):
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass

        # 4. Gracefully close active frontend client WebSockets
        if hasattr(app.state, "manager"):
            for sockets in list(app.state.manager.active_connections.values()):
                for ws in list(sockets):
                    try:
                        await ws.close(code=1001, reason="Server shutting down")
                    except Exception:
                        pass
            app.state.manager.active_connections.clear()

        # 5. Clear in-memory VCD cache
        vcd_routes._vcd_cache.clear()
    finally:
        # 6. Always close shared NVIDIA NIM HTTP client pool
        await close_http_client()

app = FastAPI(lifespan=lifespan)

# Add dependencies to app state for access in routers
app.state.manager = manager
app.state.chat_db = chat_db
app.state.agent_harness = agent_harness
app.state.search_engine = search_engine
app.state.busy_sessions = set()  # tracks sessions with an active agent run
app.state.active_simulations = {} # tracks running booksim subprocesses
app.state.models_cache = None
app.state.models_cache_time = 0

# Serve static files from the frontend build
static_dir = os.path.abspath(
    os.path.join(
        os.path.dirname(__file__),
        "..",
        "frontend",
        "bookin",
        "dist"
    )
)

assets_dir = os.path.join(static_dir, "assets")

# Mount BEFORE any routes so /static/assets/... is served with correct MIME types.
# The catch-all route /{full_path:path} would otherwise intercept these requests first.
if os.path.isdir(static_dir):
    app.mount("/static", StaticFiles(directory=static_dir), name="static")

# Configure CORS origins (configurable via ALLOWED_ORIGINS env var)
raw_allowed_origins = os.environ.get("ALLOWED_ORIGINS")
if raw_allowed_origins:
    allowed_origins = [o.strip() for o in raw_allowed_origins.split(",") if o.strip()]
else:
    allowed_origins = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:10000",
        "http://127.0.0.1:10000",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
    ]

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


app.include_router(auth_routes.router)
app.include_router(chat_routes.router)
app.include_router(file_routes.router)
app.include_router(session_routes.router)
app.include_router(ws_routes.router)
app.include_router(model_routes.router)
app.include_router(search_routes.router)
app.include_router(health_routes.router)
app.include_router(vcd_routes.router)
app.include_router(simulation_routes.router)
app.include_router(log_routes.router)
app.include_router(git_routes.router)


@app.get("/{full_path:path}")
async def serve_spa(full_path: str):
    # Try to serve a physical file from the dist directory first (e.g., assets, images)
    file_path = os.path.join(static_dir, full_path)
    if os.path.exists(file_path) and not os.path.isdir(file_path):
        # Apply long-term caching for immutable hashed assets
        if "assets/" in full_path or full_path.startswith("assets/"):
            return FileResponse(
                file_path,
                headers={"Cache-Control": "public, max-age=31536000, immutable"}
            )
        return FileResponse(file_path)
    
    # Fallback to index.html for client-side routing.
    # Always send no-cache so browsers pick up new builds immediately.
    index_path = os.path.join(static_dir, "index.html")
    if os.path.exists(index_path):
        return FileResponse(
            index_path,
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"}
        )
    return {"message": "Frontend not built or found."}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", 10000)))

