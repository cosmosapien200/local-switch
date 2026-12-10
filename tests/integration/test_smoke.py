import json
from helpers import running, write_profile, write_settings


async def test_cold_load_and_chat(paths):
    write_settings(paths)
    write_profile(paths, "alpha")
    async with running(paths) as h:
        r = await h.client.get("/v1/models")
        assert [m["id"] for m in r.json()["data"]] == ["alpha"]
        r = await h.chat("alpha")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["model"] == "fake-model"
        assert body["choices"][0]["message"]["content"].startswith("tok0")
        assert h.sup.state.value == "ready"
        r = await h.chat("alpha", stream=True)
        assert r.status_code == 200
        assert r.text.rstrip().endswith("data: [DONE]")
