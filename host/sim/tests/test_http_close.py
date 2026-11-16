"""HTTP shutdown must reap transports left flushing after Uvicorn's grace."""

import asyncio
import socket

import uvicorn

from twinbench.board import Board, BoardServer


def test_http_shutdown_aborts_a_response_that_the_client_stopped_reading():
    async def scenario():
        baseline = asyncio.all_tasks()
        logs = []
        board = Board((), timeout=0.2, log=logs.append)
        buffered = asyncio.Event()
        transports = []

        async def response(scope, receive, send):
            connection = next(iter(server.server_state.connections))
            transport = connection.transport
            transports.append(transport)
            transport.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1024)
            await send(dict(type="http.response.start", status=200, headers=[(b"content-length", b"1048576")]))
            await send(dict(type="http.response.body", body=b"x" * 1048576))
            assert transport.get_write_buffer_size() > 65536
            buffered.set()

        async with asyncio.timeout(5), board.running("127.0.0.1", 0):
            with socket.create_server(("127.0.0.1", 0)) as listener:
                listener.setblocking(False)
                config = uvicorn.Config(
                    response,
                    lifespan="off",
                    access_log=False,
                    log_config=None,
                    timeout_graceful_shutdown=0.05,
                )
                server = BoardServer(config, board)
                task = asyncio.create_task(server.serve(sockets=[listener]))
                writer = None
                try:
                    await server.listening.wait()
                    _, writer = await asyncio.open_connection("127.0.0.1", listener.getsockname()[1])
                    writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
                    writer.transport.pause_reading()
                    writer.write(b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
                    await writer.drain()
                    await buffered.wait()
                    host_socket = transports[0].get_extra_info("socket")
                    server.should_exit = True
                    async with asyncio.timeout(2):
                        await task
                    assert host_socket.fileno() == -1
                    assert transports[0].get_write_buffer_size() == 0
                    assert not server.server_state.connections
                    assert not server.server_state.tasks
                    failures = [line for line in logs if "HTTP_CLOSE_TIMEOUT" in line]
                    assert len(failures) == 1 and "verdict=INCONCLUSIVE" in failures[0]
                finally:
                    if writer is not None:
                        writer.transport.abort()
                        await writer.wait_closed()
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        assert not (asyncio.all_tasks() - baseline)

    asyncio.run(scenario())
