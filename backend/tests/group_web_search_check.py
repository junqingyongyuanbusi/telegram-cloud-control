"""Offline checks: python -m tests.group_web_search_check."""

import asyncio
import json

import httpx
from pydantic import SecretStr

from app.services.group_search import build_message_queries
from app.services.group_web_search import search_web_links


def test_native_query_priority() -> None:
    queries = build_message_queries(["Project A", "Project B", "project a"], languages=["en"])
    assert [q.query for q in queries[:4]] == [
        "Project A", "Project B", "Project A discussion", "Project B discussion"
    ]
    assert any(q.query == "Project B community" for q in queries)
    assert any(q.query == "Project A 交流群" for q in build_message_queries(["Project A"], languages=["zh"]))
    assert len({q.query.casefold() for q in queries}) == len(queries)
    assert len(build_message_queries([f"Project {i}" for i in range(20)])) == 40


SERPER_RESULTS = [
    {"link": "https://project.example/community", "title": "Join https://t.me/WebsiteOnly"},
    {"link": "https://t.me/PublicGroup/123"},
    {"link": "https://t.me/s/AnotherGroup/9"},
    {"link": "https://t.me/+PrivateInviteHash"},
    {"link": "https://evil.test/?next=https://t.me/Sneaky"},
]


async def test_serper_contract() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.url.host == "google.serper.dev"
        assert request.headers["X-API-KEY"] == "test-token"
        payload = json.loads(request.content)
        assert payload["num"] == 10
        if "Project B" in payload["q"]:
            return httpx.Response(429, text="provider data must not leak")
        if "Project C" in payload["q"]:
            raise httpx.ReadTimeout("provider data must not leak", request=request)
        return httpx.Response(200, json={"organic": SERPER_RESULTS})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        disabled = await search_web_links(
            ["Project A"], enabled=False, provider="serper",
            api_key=SecretStr("test-token"), http_client=client,
        )
        assert disabled == [] and requests == []
        results = await search_web_links(
            ["Project A", "Project B", "Project C", "Ignored Project"],
            enabled=True, provider="SERPER", api_key=SecretStr("test-token"), http_client=client,
        )

    assert len(requests) == 3
    assert [result.query for result in results] == [
        f'"{term}" Telegram group site:t.me' for term in ("Project A", "Project B", "Project C")
    ]
    ok, rate_limited, timed_out = results
    assert ok.error == ""
    assert ok.source.value == "external_web"
    assert [link.url for link in ok.links] == [
        "https://t.me/publicgroup", "https://t.me/anothergroup"
    ]
    assert rate_limited.error == "HTTP 429" and rate_limited.links == []
    assert timed_out.error == "ReadTimeout" and timed_out.links == []


async def test_provider_selection_and_endpoint_guard() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        if request.url.host == "api.search.brave.com":
            return httpx.Response(200, json={"web": {"results": [{"url": "https://t.me/BraveGroup"}]}})
        return httpx.Response(200, json={"organic": [{"link": "https://t.me/LocalGroup"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        brave = await search_web_links(
            ["Project A"], enabled=True, provider="brave", api_key=SecretStr("key"), http_client=client,
        )
        unknown = await search_web_links(
            ["Project A"], enabled=True, provider="custom_json", api_key=SecretStr("key"), http_client=client,
        )
        no_key = await search_web_links(
            ["Project A"], enabled=True, provider="serper", api_key=SecretStr("  "), http_client=client,
        )
        insecure = await search_web_links(
            ["Project A"], enabled=True, provider="serper", api_key=SecretStr("key"),
            base_url="http://127.0.0.1:8080/search", http_client=client,
        )

    assert [link.value for link in brave[0].links] == ["bravegroup"]
    assert len(unknown) == 1 and unknown[0].error == "unsupported provider=custom_json"
    assert len(no_key) == 1 and no_key[0].error == "provider or api_key missing"
    assert len(insecure) == 1 and insecure[0].error == "base_url must be https"
    assert insecure[0].links == []
    assert seen == ["api.search.brave.com"]


if __name__ == "__main__":
    test_native_query_priority()
    asyncio.run(test_serper_contract())
    asyncio.run(test_provider_selection_and_endpoint_guard())
    print("group_web_search_check: ok")
