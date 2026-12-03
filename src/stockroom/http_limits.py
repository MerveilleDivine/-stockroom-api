"""Bound request buffering before validation or database work."""
import asyncio

from starlette.datastructures import MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

MAX_BODY_BYTES = 32 * 1024
BODY_TIMEOUT_SECONDS = 10


class RequestLimits:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return

        async def secure_send(message: Message) -> None:
            if message['type'] == 'http.response.start':
                headers = MutableHeaders(scope=message)
                headers['Cache-Control'] = 'no-store'
                headers['X-Content-Type-Options'] = 'nosniff'
            await send(message)

        async def reject(status: int, code: str) -> None:
            await JSONResponse({'error': code}, status_code=status)(scope, receive, secure_send)

        lengths = [value for name, value in scope['headers'] if name.lower() == b'content-length']
        if lengths:
            if len(lengths) != 1 or not lengths[0].isdigit():
                await reject(400, 'invalid_content_length')
                return
            # Avoid converting an unbounded decimal string to an integer.
            length = lengths[0].lstrip(b'0') or b'0'
            if len(length) > 5 or int(length) > MAX_BODY_BYTES:
                await reject(413, 'request_too_large')
                return

        # All current routes use small JSON or empty bodies. Buffer at most the
        # configured limit, including requests without Content-Length.
        body = bytearray()
        try:
            async with asyncio.timeout(BODY_TIMEOUT_SECONDS):
                while True:
                    message = await receive()
                    if message['type'] == 'http.disconnect':
                        return
                    chunk = message.get('body', b'')
                    if len(body) + len(chunk) > MAX_BODY_BYTES:
                        await reject(413, 'request_too_large')
                        return
                    body.extend(chunk)
                    if not message.get('more_body', False):
                        break
        except TimeoutError:
            await reject(408, 'request_timeout')
            return
        buffered = bytes(body)
        del body
        delivered = False

        async def replay() -> Message:
            nonlocal delivered
            if not delivered:
                delivered = True
                return {'type': 'http.request', 'body': buffered, 'more_body': False}
            return await receive()

        await self.app(scope, replay, secure_send)
