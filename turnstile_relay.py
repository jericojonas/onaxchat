"""Satu-satunya jalur keluar demo: relay TCP ke verifikasi Turnstile.

TLS tetap end-to-end antara gateway dan Cloudflare; relay tidak melihat isinya.
"""
import asyncio
import sys

UPSTREAM = ("challenges.cloudflare.com", 443)


async def pipe(reader, writer):
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()
    writer.close()


async def handle(client_reader, client_writer):
    upstream_writer = None
    try:
        async with asyncio.timeout(15):
            upstream_reader, upstream_writer = await asyncio.open_connection(*UPSTREAM)
            await asyncio.gather(pipe(client_reader, upstream_writer),
                                 pipe(upstream_reader, client_writer))
    except OSError as exc:
        print(f"relay: {exc!r}", file=sys.stderr, flush=True)
    finally:
        client_writer.close()
        if upstream_writer:
            upstream_writer.close()


async def main(listen_address):
    server = await asyncio.start_server(handle, listen_address, 443)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1]))
