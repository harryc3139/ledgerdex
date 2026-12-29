"""A scripted stand-in for the Anthropic client. It never touches the network."""

import copy
from itertools import count
from types import SimpleNamespace

from anthropic.types.beta import BetaMessage

from ledgerdex.agent import MODEL

_ids = count(1)


def thinking(text="Checking the records.", signature="sig-1"):
    return {"type": "thinking", "thinking": text, "signature": signature}


def text(value):
    return {"type": "text", "text": value}


def tool_use(name, **arguments):
    return {"type": "tool_use", "id": f"toolu_{next(_ids)}", "name": name, "input": arguments}


def reply(*blocks, stop_reason=None, model=MODEL, **fields):
    calls_tool = any(b["type"] == "tool_use" for b in blocks)
    return BetaMessage.model_validate(
        {
            "id": f"msg_{next(_ids)}",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": list(blocks),
            "stop_reason": stop_reason or ("tool_use" if calls_tool else "end_turn"),
            "stop_sequence": None,
            "usage": {
                "input_tokens": 100,
                "output_tokens": 10,
                "cache_read_input_tokens": 5,
                "cache_creation_input_tokens": None,
            },
            **fields,
        }
    )


class FakeAnthropic:
    """Returns the scripted replies in order, raising any that are exceptions."""

    def __init__(self, *script):
        self.script = list(script)
        self.requests = []
        self.models = SimpleNamespace(retrieve=lambda model: SimpleNamespace(id=model))
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **request):
        # Copy: the loop keeps appending to the same message list.
        self.requests.append(request | {"messages": copy.deepcopy(request["messages"])})
        if not self.script:
            raise AssertionError("the agent asked for more replies than the test scripted")
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step
