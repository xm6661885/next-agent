"""Send messages to the channels (Telegram, ...) bound to the calling agent."""
from pydantic import Field
from . import Input, mcp_tool


class Empty(Input):
    pass


class Send(Input):
    channel_id: str = Field(min_length=1)
    text: str = ''
    files: list[str] = Field(default_factory=list, max_length=10)
    chat_id: str = ''


def channel_tools(builtin, caller):
    target_kind = 'more_agent' if caller['module'] == 'more_agents' else 'agent'

    def channels():
        return builtin.core.modules['channels']

    async def listing(args):
        service = channels()
        rows = []
        for c in service.tool_channels(caller['agent_id'], caller['session_id'], target_kind=target_kind):
            chats = list(dict.fromkeys(filter(None, [service.state.get(c.id, {}).get('last_chat'), *(u for u in c.allow_from if u != '*')])))
            rows.append(dict(channel_id=c.id, name=c.name, type=c.type, default_chat=chats[0] if chats else '', chats=chats))
        return rows

    async def send(args):
        if not args.text.strip() and not args.files: raise ValueError('text or files is required')
        return await channels().tool_send(caller, args.channel_id, args.text, args.files, args.chat_id)

    return [
        mcp_tool('channels_list', 'List the message channels (e.g. Telegram bots) of your agent that you can message. '
                 'chats are the user ids you may send to; default_chat is used when chat_id is omitted.', Empty, listing),
        mcp_tool('channel_send', 'Send a message, and optionally local files (absolute paths), to the user through a channel. '
                 'The message is labelled with your agent and conversation; if the user replies to it, the reply comes '
                 'back to this conversation as a new message.', Send, send),
    ]
