async def handle_coroutine(vcr, fn):
    with vcr as cassette:
        return await fn(cassette)


async def handle_async_generator(vcr, fn):
    """Like _handle_generator, for async generators, which have no ``yield from``."""
    with vcr as cassette:
        generator = fn(cassette)
        try:
            value = await generator.__anext__()
            while True:
                try:
                    sent = yield value
                except GeneratorExit:
                    await generator.aclose()
                    raise
                except BaseException as error:
                    value = await generator.athrow(error)
                else:
                    value = await generator.asend(sent)
        except StopAsyncIteration:
            return
