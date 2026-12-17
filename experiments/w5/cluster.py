"""Four isolated Uvicorn workers. Control is local IPC, never an HTTP admin route."""

import asyncio
import logging
import multiprocessing as mp
import socket
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from time import monotonic_ns

import uvicorn

from src.api.app import create_app
from src.api.runtime import NodeRuntime
from src.core.primitives import NODE_IDS
from src.network.config import ClusterConfig, NodeConfig, RuntimeTimeouts
from src.network.faults import FaultConfig, FaultInjector
from src.network.transport import HttpPeerTransport

TIMERS = RuntimeTimeouts(
    peer_request_timeout_s=2,
    proposal_timeout_s=2,
    prepare_timeout_s=1,
    commit_timeout_s=1,
    stalled_probe_interval_s=1,
    stalled_probe_jitter_s=0,
)


def topology(root, chain_id):
    nodes = {}
    with ExitStack() as stack:
        for name in NODE_IDS:
            sock = stack.enter_context(socket.socket())
            sock.bind(("127.0.0.1", 0))
            directory = root / name
            nodes[name] = NodeConfig(
                name,
                "127.0.0.1",
                sock.getsockname()[1],
                directory,
                directory / "unused.key",
                directory / "ledger.db",
            )
    return ClusterConfig(chain_id, "node1", 3, "generated", nodes, TIMERS, root)


class ObserverTransport(HttpPeerTransport):
    """Record leader dispatch before any injected delay. Preserve normal wire behavior."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.proposed = {}

    async def send_proposal(self, peer_id, proposal, *, is_retry=False):
        self.proposed.setdefault(proposal.height, monotonic_ns())
        return await super().send_proposal(peer_id, proposal, is_retry=is_retry)


async def serve(name, pipe):
    task = None
    while True:
        command, arg = await asyncio.to_thread(pipe.recv)
        if command == "exit":
            break
        reply = None
        if command == "start":
            cluster, genesis, key = arg
            injector = FaultInjector()
            transport = ObserverTransport(name, cluster, fault_injector=injector)
            runtime = NodeRuntime.create(
                node_id=name,
                private_key_hex=key,
                genesis_record=genesis,
                cluster_config=cluster,
                http_transport=transport,
            )
            cfg = uvicorn.Config(
                create_app(runtime=runtime),
                host="127.0.0.1",
                port=cluster.get_node(name).port,
                log_level="error",
                access_log=False,
                timeout_graceful_shutdown=2,
            )
            server = uvicorn.Server(cfg)
            task = asyncio.create_task(server.serve())
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError("Uvicorn startup failed")
                await asyncio.sleep(0.01)
        elif command == "stop":
            if task:
                server.should_exit = True
                await task
                task = None
        elif command == "fault":
            transport.fault_injector = FaultInjector(FaultConfig(**arg))
        elif command == "stats":
            reply = dict(
                metrics=runtime.get_metrics().model_dump(),
                status=runtime.get_status().model_dump(),
                faults=asdict(transport.fault_injector.snapshot_stats()),
                proposals=transport.proposed,
            )
        else:
            raise ValueError(command)
        pipe.send(reply)


def worker(name, pipe):
    logging.basicConfig(level=logging.ERROR)
    try:
        asyncio.run(serve(name, pipe))
    finally:
        pipe.close()


@contextmanager
def workers():
    """Reuse interpreters between runs, never runtimes, clients or ledger files."""
    ctx = mp.get_context("spawn")
    processes, channels = {}, {}

    def call(command, args):
        for name, value in args.items():
            channels[name].send((command, value))
        replies = {}
        for name in args:
            if not channels[name].poll(30):
                raise TimeoutError(f"{name}: {command} timed out")
            replies[name] = channels[name].recv()
        return replies

    try:
        for name in NODE_IDS:
            parent, child = ctx.Pipe()
            process = ctx.Process(target=worker, args=(name, child), daemon=True)
            process.start()
            child.close()
            channels[name], processes[name] = parent, process
        yield call
    finally:
        for channel in channels.values():
            try:
                channel.send(("exit", None))
            except OSError:
                pass
            channel.close()
        for process in processes.values():
            process.join(3)
            if process.is_alive():
                process.terminate()
                process.join(3)
                if process.is_alive():
                    process.kill()
                    process.join()
