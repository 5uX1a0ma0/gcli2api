from typing import Any, AsyncIterator

from fastapi import Response
from fastapi.responses import StreamingResponse


async def prepend_async_item(first_item: Any, iterator: AsyncIterator[Any]):
    """Yield a prefetched item before continuing the original iterator."""
    try:
        yield first_item
        async for item in iterator:
            yield item
    finally:
        await close_async_iterator(iterator)


async def close_async_iterator(iterator: AsyncIterator[Any]):
    close = getattr(iterator, "aclose", None)
    if close is not None:
        await close()


class _OwnedStreamingResponse(StreamingResponse):
    def __init__(self, first_item: Any, source: AsyncIterator[Any], *, media_type: str):
        self.source = source
        super().__init__(prepend_async_item(first_item, source), media_type=media_type)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                await close_async_iterator(self.body_iterator)
            finally:
                # Also close if headers failed before the prepended iterator ran.
                await close_async_iterator(self.source)


async def read_first_async_item(iterator: AsyncIterator[Any]) -> Any:
    """Python 3.9-compatible async equivalent of built-in anext()."""
    return await iterator.__anext__()


async def build_streaming_response_or_error(
    iterator: AsyncIterator[Any],
    media_type: str = "text/event-stream",
):
    """
    Prefetch the first async item so router code can return an upstream error
    response directly before FastAPI commits a 200 streaming response.
    """
    try:
        first_item = await read_first_async_item(iterator)
    except StopAsyncIteration:
        return Response(status_code=204)

    if isinstance(first_item, Response):
        await close_async_iterator(iterator)
        return first_item

    return _OwnedStreamingResponse(first_item, iterator, media_type=media_type)
