"""FastAPI REST API (PROJECT_SPEC 7) with the single-page Gradio UI mounted at /ui."""

from typing import Annotated, Any
from urllib.parse import quote

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from kubeagent.agent.tools import MAX_WRITE_BYTES
from kubeagent.api.service import (
    ActorBusy,
    AuthError,
    BadRequest,
    KubeAgentService,
    NotFound,
    WorkspaceChangedError,
)


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class TaskRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=8000)


def create_app(service: KubeAgentService, *, with_ui: bool = True,
               lifespan: Any = None) -> FastAPI:
    # The lifespan must be given here: mount_gradio_app wraps it to start Gradio's queue.
    app = FastAPI(title="KubeAgent", docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=lifespan)

    def current_user(authorization: Annotated[str | None, Header()] = None) -> str:
        token = None
        if authorization and authorization.lower().startswith("bearer "):
            token = authorization[7:].strip()
        try:
            return service.user(token)
        except AuthError as exc:
            raise HTTPException(401, "not authenticated",
                                headers={"WWW-Authenticate": "Bearer"}) from exc

    User = Annotated[str, Depends(current_user)]

    @app.exception_handler(NotFound)
    async def not_found(_request: Any, exc: NotFound) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(WorkspaceChangedError)
    async def workspace_changed(_request: Any, exc: WorkspaceChangedError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.exception_handler(BadRequest)
    async def bad_request(_request: Any, exc: BadRequest) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.get("/health")
    def health() -> dict[str, Any]:
        try:
            with service.ctl.db.tx() as conn:
                conn.execute("SELECT 1")
            db_ok = True
        except Exception:
            db_ok = False
        return {"status": "ok" if db_ok else "degraded", "database": db_ok}

    @app.post("/auth/login")
    def login(body: LoginRequest) -> dict[str, str]:
        try:
            return {"token": service.login(body.username, body.password),
                    "token_type": "bearer"}
        except AuthError as exc:
            raise HTTPException(401, "invalid username or password") from exc

    @app.get("/actor/me")
    def actor_me(user: User) -> dict[str, Any]:
        return service.actor_status(user)

    @app.get("/actor/me/events")
    def actor_events(user: User, after: Annotated[int, Query(ge=0)] = 0,
                     limit: Annotated[int, Query(ge=1, le=1000)] = 500) -> list[dict[str, Any]]:
        return service.actor_events(user, after, limit)

    @app.post("/actor/tasks", status_code=202)
    def submit(user: User, body: TaskRequest) -> dict[str, Any]:
        try:
            return service.submit(user, body.prompt)
        except ActorBusy as exc:
            raise HTTPException(409, {
                "error": "actor_busy",
                "message": "Your Actor is already processing a task; wait until it finishes.",
                "task_id": exc.task_id, "status": str(exc.status)}) from exc

    @app.get("/actor/tasks")
    def tasks(user: User, limit: Annotated[int, Query(ge=1, le=100)] = 20
              ) -> list[dict[str, Any]]:
        return service.tasks(user, limit)

    # ---- workspace files: the last committed workspace; writes run through the Actor

    def _download(name: str, data: bytes, media_type: str) -> Response:
        return Response(data, media_type=media_type, headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})

    @app.get("/actor/workspace")
    def workspace(user: User) -> dict[str, Any]:
        return service.workspace(user)

    @app.get("/actor/workspace/file")
    def workspace_file(user: User, path: str) -> Response:
        return _download(path.rsplit("/", 1)[-1], service.read_workspace_file(user, path),
                         "application/octet-stream")

    @app.get("/actor/workspace/archive")
    def workspace_archive(user: User) -> Response:
        name, data = service.workspace_archive(user)
        return _download(name, data, "application/gzip")

    @app.put("/actor/workspace/file", status_code=202)
    async def put_workspace_file(user: User, request: Request, path: str,
                                 base_sha256: str | None = None) -> dict[str, Any]:
        """Write one file. ``base_sha256``: sha256 of the version you edited ("none" if the
        file is new); refused with 409 if the committed file differs."""
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_WRITE_BYTES:
                raise HTTPException(413, f"file larger than {MAX_WRITE_BYTES} bytes")
        try:
            base = None
            if base_sha256 is not None:
                base = {path: None if base_sha256 == "none" else base_sha256}
            return await run_in_threadpool(service.save_workspace_files, user,
                                           [(path, body)], base, "Save")
        except ActorBusy as exc:
            raise HTTPException(409, {
                "error": "actor_busy",
                "message": "Your Actor is processing a task; wait until it finishes.",
                "task_id": exc.task_id, "status": str(exc.status)}) from exc

    @app.get("/tasks/{task_id}")
    def task(user: User, task_id: str) -> dict[str, Any]:
        return service.task(user, task_id)

    @app.get("/tasks/{task_id}/events")
    def task_events(user: User, task_id: str, after: Annotated[int, Query(ge=0)] = 0,
                    limit: Annotated[int, Query(ge=1, le=1000)] = 500
                    ) -> list[dict[str, Any]]:
        return service.task_events(user, task_id, after, limit)

    if with_ui:
        import gradio as gr

        from kubeagent.ui.page import build_page

        # Reject oversized uploads while they are received (before the page's own checks).
        app = gr.mount_gradio_app(app, build_page(service), path="/ui",
                                  max_file_size=MAX_WRITE_BYTES)

        @app.get("/", include_in_schema=False)
        def root() -> RedirectResponse:
            return RedirectResponse("/ui")

    return app
