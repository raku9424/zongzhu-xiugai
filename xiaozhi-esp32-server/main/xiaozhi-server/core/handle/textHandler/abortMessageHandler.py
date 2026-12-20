from typing import Dict, Any

from core.handle.abortHandle import handleAbortMessage
from core.handle.textMessageHandler import TextMessageHandler
from core.handle.textMessageType import TextMessageType
from core.gateway import approval_prompt


class AbortTextMessageHandler(TextMessageHandler):
    """Abort消息处理器"""

    @property
    def message_type(self) -> TextMessageType:
        return TextMessageType.ABORT

    async def handle(self, conn, msg_json: Dict[str, Any]) -> None:
        # While the Bot is reading the voice bridge's approval question, the
        # BOOT short press stops playback with a reason-less abort. Treat that
        # one gesture as "确认" instead of a normal interruption. Wake-word
        # aborts carry reason "wake_word_detected" and stay normal aborts.
        if not msg_json.get("reason") and await approval_prompt.confirm_from_button(
            conn, stop_current_speech=True
        ):
            return
        await handleAbortMessage(conn)
