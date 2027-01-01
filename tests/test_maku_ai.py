import json

import pytest
from test_application_scope import headers, login, scoped_authenticated  # noqa: F401

from app_data_service.ai import provider
from app_data_service.modules.maku import routes


def test_translation(authenticated, monkeypatch):
    client = authenticated[0]
    url = routes.PREFIX + "/translate"
    batch = {"model": "astra", "input": [{"id": 1, "ja": "秘密"}, {"id": 2, "ja": "はい"}]}
    assert client.post(url, json=batch).status_code == 401
    auth = headers(login(client, "maku"))
    assert client.post(
        url, headers=headers(login(client, "xy_car_app")), json=batch
    ).status_code in (401, 403)

    calls = []

    async def models(*args, **kwargs):
        calls.append(1)
        return [{"id": "astra"}]

    async def generate(settings, parsed):
        body = routes.request_body(parsed, settings)
        assert body["store"] is False and body["reasoning"] == {"effort": "low"}
        assert body["text"]["format"]["strict"]
        assert json.loads(body["input"])["input"] == batch["input"]
        return {"output": [{"type": "message", "content": [part]}]}

    monkeypatch.setattr(routes, "fetch_models", models)
    monkeypatch.setattr(provider, "fetch_models", models)
    monkeypatch.setattr(routes, "generate", generate)
    for invalid in [
        dict(batch, model="unknown"),
        dict(batch, instructions="秘密"),
        dict(batch, input=batch["input"] * 2),
    ]:
        response = client.post(url, headers=auth, json=invalid)
        assert response.status_code == 422 and "秘密" not in response.text
    part = {"type": "output_text", "text": '{"lines":[{"id":2,"zh":"是"}]}'}
    response = client.post(url, headers=auth, json=batch)
    assert response.json() == json.loads(part["text"])
    assert len(calls) == 1
    assert response.headers["cache-control"] == "no-store"
    part = {"type": "refusal"}
    assert client.post(url, headers=auth, json=batch).json() == {"refusal": True}
    part = {"type": "output_text", "text": '{"lines":[{"id":3,"zh":"秘密"}]}'}
    assert client.post(url, headers=auth, json=batch).status_code == 502


@pytest.mark.parametrize("text", ["bad", '{"lines":[{"id":1,"zh":"a"},{"id":1,"zh":"b"}]}'])
def test_invalid_output(text):
    with pytest.raises(ValueError):
        routes.parse_result(
            {"output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}]},
            {1},
        )
