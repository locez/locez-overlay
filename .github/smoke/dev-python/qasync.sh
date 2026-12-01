#!/usr/bin/env bash
set -euo pipefail

QT_QPA_PLATFORM=offscreen python3 - <<'PY'
import asyncio
import contextvars
import socket
import qasync

app = qasync.QtCore.QCoreApplication([])
loop = qasync.QEventLoop(app)
asyncio.set_event_loop(loop)

tag = contextvars.ContextVar("tag", default="unset")
seen = {}
s1, s2 = socket.socketpair()
s1.setblocking(False)
s2.setblocking(False)


async def main():
    done_w = loop.create_future()
    done_r = loop.create_future()

    ctx_w = contextvars.copy_context()
    ctx_w.run(tag.set, "writer-ctx")

    def on_write():
        loop._remove_writer(s1.fileno())
        seen["writer"] = tag.get()
        s1.send(b"ping")
        done_w.set_result(True)

    loop._add_writer(s1.fileno(), on_write, context=ctx_w)
    await asyncio.wait_for(done_w, timeout=2.0)

    ctx_r = contextvars.copy_context()
    ctx_r.run(tag.set, "reader-ctx")

    def on_read():
        loop._remove_reader(s2.fileno())
        seen["reader"] = tag.get()
        seen["payload"] = s2.recv(16)
        done_r.set_result(True)

    loop._add_reader(s2.fileno(), on_read, context=ctx_r)
    await asyncio.wait_for(done_r, timeout=2.0)


try:
    loop.run_until_complete(main())
finally:
    s1.close()
    s2.close()
    loop.close()

assert seen == {
    "writer": "writer-ctx",
    "reader": "reader-ctx",
    "payload": b"ping",
}, seen
PY
