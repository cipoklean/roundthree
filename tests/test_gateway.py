import asyncio

import httpx

from roundthree.gateway import ConnectorStatus, Gateway


def test_gateway_sends_no_authorization_header(settings):
    async def run():
        settings.gw_agentmail = "https://gateway.test/base"
        gateway = Gateway(settings)
        await gateway.http.aclose()
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["headers"] = request.headers
            return httpx.Response(200, json={"ok": True})

        gateway.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        gateway.statuses["agentmail"] = ConnectorStatus("agentmail", "connected", "https://gateway.test/base")
        try:
            response = await gateway.request("agentmail", "GET", "/v0/inboxes")
        finally:
            await gateway.close()
        return response, seen

    response, seen = asyncio.run(run())
    assert response.json() == {"ok": True}
    assert "authorization" not in seen["headers"]
