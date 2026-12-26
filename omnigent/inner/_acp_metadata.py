"""Omnigent metadata keys shared by ACP prompt senders."""

_META_INPUT_ITEM_ID = "ai.omnigent/inputItemId"
# Sent to an agent that conversations share or that recognises prompts: whose prompt it is.
_META_SESSION_ID = "ai.omnigent/sessionId"
# Set by a bridge on a ``session/update``: its agent is alive and waits on an open tool call.
# The bridge must stop sending it once the call has been silent for too long, since each one
# keeps the turn alive.
_META_TOOL_WAIT = "omnigent/toolWait"
