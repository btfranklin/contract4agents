"""OpenAI handoff history enforcement and native readback."""

import dataclasses
from typing import cast

from contract4agents.materialization._configuration import MISSING, read_public_path
from contract4agents.runtime._utils import PythonCallable


def discard_history(data: object) -> object:
    return cast(PythonCallable[object], dataclasses.replace)(
        data, input_history=(), pre_handoff_items=(), new_items=(), input_items=(),
    )


def observed_handoff_schema(handoff: object) -> object:
    nested = read_public_path(handoff, "nest_handoff_history")
    input_filter = read_public_path(handoff, "input_filter")
    if nested is True and input_filter is None:
        return {"mode": "handoff", "history": "full"}
    if nested is False and input_filter is discard_history:
        return {"mode": "handoff", "history": "none"}
    return MISSING
