"""Common tool frame and ASGI interaction helpers for offline workflow tests."""

import json

from morrow.core.models import AssistantMessage, FunctionToolCall
from test_stage8_chat_submission import drain


def tool_call(name, **arguments):
    return AssistantMessage(
        tool_calls=(FunctionToolCall(id="call_action", name=name, arguments=json.dumps(arguments)),)
    )


async def submit(fx, session_id, path, body):
    response = await fx.client.post(path + "/interactions", body)
    assert response.status == 202, response.body
    await drain(fx, session_id)
    key = body["client_message_id"]
    receipt = (await fx.client.get(path + "/interactions/" + key)).json()["receipt"]
    assert receipt["status"] == "settled", receipt
    return receipt


async def send(fx, session_id, path, key, text):
    return await submit(fx, session_id, path, {"client_message_id": key, "text": text})
