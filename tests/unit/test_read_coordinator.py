import asyncio

from anthill.network.read_coordinator import ReadCoordinator, read_key
from anthill.network.reads import ReadRequest


async def test_prioritized_shared_read_and_cancelled_waiter():
    reads = ReadCoordinator()
    epochs = {"state_epoch": "s", "config_epoch": "c"}
    started, release = asyncio.Event(), asyncio.Event()
    order = []

    def request(i):
        return ReadRequest(
            case_id="case", request_id=str(i), device=f"D{i}", command="show ip route"
        )

    async def fetch(i):
        order.append(i)
        if len(order) == 7:
            started.set()
        await release.wait()

    try:
        for i in range(9):
            reads.submit(read_key(request(i), epochs), lambda i=i: fetch(i), priority=int(i == 0))
        reads.start()
        await asyncio.sleep(0)
        assert order == list(range(1, 7))
        assert reads.shared(request(8), {**epochs, "state_epoch": "new"}) is None
        join = reads.shared(request(8), epochs)
        assert join is not None
        first = asyncio.create_task(join())
        await asyncio.wait_for(started.wait(), 2)
        second = asyncio.create_task(join())
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        assert first.cancelled()
        assert order == [1, 2, 3, 4, 5, 6, 8]
        release.set()
        assert await second
        assert order.count(8) == 1
    finally:
        await reads.close()
