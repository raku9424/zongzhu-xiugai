"""Use the board's BOOT short press as one-tap confirmation for the DSH voice bridge.

The voice bridge writes its approval question as an ordinary Bot reply.  While
that question is the latest Bot reply, a BOOT short press means "确认" instead
of "start listening" (idle) or "stop speaking" (still reading the question):

* idle -> the firmware sends ``listen/start`` without a preceding wake-word
  ``listen/detect``.  The listen handler routes that to this module.
* speaking -> the firmware sends ``abort`` without a ``reason``.  The abort
  handler routes it here.

There is no firmware change: both messages already exist for the button.
"""
from __future__ import annotations

_MARKERS = ("请说“确认”", '请说"确认"', "等你确认")


def is_approval_prompt(text: str) -> bool:
    text = text or ""
    return any(marker in text for marker in _MARKERS)


def note_reply(conn, text: str) -> None:
    """Remember whether the Bot reply just sent is the bridge's approval prompt."""
    conn.approval_prompt_active = bool(is_approval_prompt(text))


async def confirm_from_button(conn, *, stop_current_speech: bool = False) -> bool:
    """Short press while an approval prompt is active -> submit 确认 to the bridge."""
    if not getattr(conn, "approval_prompt_active", False):
        return False
    conn.approval_prompt_active = False
    conn.logger.bind(tag="gateway").info("BOOT 短按确认：提交语音审批确认")
    if stop_current_speech:
        # This is a confirmation, not "stop and resume the prompt later".
        conn.gateway_reply_now = None
        from core.handle.abortHandle import handleAbortMessage

        await handleAbortMessage(conn)
    conn.client_abort = False
    # Ignore microphone frames sent while the device is briefly in listening
    # state after the button press; the gateway will speak the normal ack.
    conn.bot_ui_waiting = True
    try:
        conn.reset_audio_states()
    except Exception:
        pass
    from core import gateway

    handled = await gateway.dispatch(conn, "确认")
    if not handled:
        conn.bot_ui_waiting = False
        conn.logger.bind(tag="gateway").warning("BOOT 短按确认未被网关接管")
    return True
