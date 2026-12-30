import asyncio

import httpx

from app import keypool


def test_rotates_on_429_and_remembers():
    seen = []

    def handler(request):
        seen.append(request.headers["authorization"])
        return httpx.Response(429 if request.headers["authorization"] == "Bearer t-one" else 200)

    first = keypool.register("Test", "t-one, t-two")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            for _ in range(2):
                r = await client.post("https://x.test/", headers={"Authorization": f"Bearer {first}"}, content=b"a")
                assert r.status_code == 200

    asyncio.run(run())
    assert seen == ["Bearer t-one", "Bearer t-two", "Bearer t-two"]


def test_skips_a_key_without_enough_tokens_left():
    seen = []

    def handler(request):
        seen.append(request.headers["authorization"][-1])
        left = "10" if seen[-1] == "a" else "90000"
        return httpx.Response(200, headers={"x-ratelimit-remaining-tokens": left,
                                            "x-ratelimit-limit-tokens": "100000",
                                            "x-ratelimit-reset-tokens": "30s"})

    first = keypool.register("Room", "r-a,r-b")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            for _ in range(4):
                await client.post("https://x.test/", headers={"Authorization": f"Bearer {first}"},
                                  json={"model": "m", "messages": [], "max_tokens": 500})

    asyncio.run(run())
    assert seen == ["a", "b", "b", "b"]


def test_live_socket_moves_to_the_next_key():
    class Rejected(Exception):
        status_code = 429
        response = None

    first = keypool.register("Live", "l-a,l-b")
    tried = []

    async def open_with(key):
        tried.append(key)
        if key == "l-a":
            raise Rejected()
        return key

    assert asyncio.run(keypool.connect(first, open_with)) == "l-b"
    assert tried == ["l-a", "l-b"]
