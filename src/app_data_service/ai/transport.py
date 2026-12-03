"""AG-UI streaming lifetime and authentication shared by application agents."""

from typing import Annotated

import anyio
import jwt
from fastapi import Depends, HTTPException, Request
from starlette.responses import StreamingResponse

from app_data_service.dependencies import Application, Credential, RequestScope, identity
from app_data_service.sessions import REFRESH_AUDIENCE, REFRESH_LIFETIME


def agent_identity(request: Request, credentials: Credential, app_id: Application):
    if credentials is not None:
        return identity(request, credentials, app_id)
    runtime = request.app.state.runtime
    browser = runtime.browsers.get(app_id)
    if browser is None or browser.cookie not in request.cookies:
        return identity(request, None, app_id)
    identifier = browser.check(request)
    try:
        refresh = browser.refresh_token(identifier)
        claims = runtime.authority.claims(
            refresh, audience=REFRESH_AUDIENCE, maximum_age=REFRESH_LIFETIME, app_id=app_id
        )
        runtime.sessions.session(claims["sub"], claims["session_id"], app_id, refresh=refresh)
    except jwt.InvalidTokenError as error:
        raise HTTPException(401, "session_rejected") from error
    return RequestScope(claims["sub"], app_id, claims["session_id"])


AgentActor = Annotated[RequestScope, Depends(agent_identity)]


class AgentStream(StreamingResponse):
    """Stop and close the upstream on ASGI disconnect or authenticated cancel."""

    def __init__(self, content, stop, model_stop, release):
        super().__init__(
            content,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )
        self.stop = stop
        self.model_stop = model_stop
        self.release = release

    async def __call__(self, scope, receive, send):
        try:
            async with anyio.create_task_group() as tasks:
                finished = False

                async def watch(wait):
                    await wait()
                    if not finished:
                        self.stop.set()
                        self.model_stop.set()
                        tasks.cancel_scope.cancel()

                tasks.start_soon(watch, self.stop.wait)
                tasks.start_soon(watch, lambda: self.listen_for_disconnect(receive))
                try:
                    await self.stream_response(send)
                except OSError:
                    pass
                finally:
                    finished = True
                    tasks.cancel_scope.cancel()
        finally:
            with anyio.CancelScope(shield=True):
                try:
                    await self.body_iterator.aclose()
                finally:
                    await self.release()
