import json
import re
import time
from dataclasses import dataclass, field
from html.parser import HTMLParser

from aiohttp import web

from .support import Journal, WAIT

PROFILE = {"id": 123456789, "is_bot": True, "first_name": "Master Kassa", "username": "master_kassa_e2e_bot"}
BOT_INFO = {**PROFILE, **dict.fromkeys((
    "can_join_groups", "can_read_all_group_messages", "supports_guest_queries", "supports_inline_queries",
    "needs_inline_query_location", "can_connect_to_business", "has_main_web_app", "has_topics_enabled",
    "allows_users_to_create_topics", "has_topic_sidebar", "can_manage_bots", "supports_join_request_queries",
), False)}
VOICE = b"OggS fixture audio for the transcription stub"
JSON_FIELDS = {"allowed_updates", "reply_markup", "entities", "caption_entities", "reply_parameters",
               "link_preview_options"}
INTEGER_FIELDS = {"offset", "limit", "timeout", "chat_id", "message_id", "retry_after"}
MESSAGE_FIELDS = {"chat_id", "reply_markup", "parse_mode", "disable_notification", "protect_content",
                  "reply_parameters", "message_thread_id", "allow_paid_broadcast", "business_connection_id"}
METHODS = {
    "getMe": set(),
    "getUpdates": {"offset", "limit", "timeout", "allowed_updates"},
    "deleteWebhook": {"drop_pending_updates"},
    "getWebhookInfo": set(),
    "sendMessage": MESSAGE_FIELDS | {"text", "entities", "link_preview_options", "disable_web_page_preview"},
    "sendPhoto": MESSAGE_FIELDS | {"photo", "caption", "caption_entities", "has_spoiler", "show_caption_above_media"},
    "editMessageText": {"chat_id", "message_id", "text", "parse_mode", "entities", "reply_markup",
                        "link_preview_options", "disable_web_page_preview", "business_connection_id"},
    "editMessageReplyMarkup": {"chat_id", "message_id", "reply_markup", "business_connection_id"},
    "answerCallbackQuery": {"callback_query_id", "text", "show_alert", "url", "cache_time"},
    "sendChatAction": {"chat_id", "action", "message_thread_id", "business_connection_id"},
    "getFile": {"file_id"},
}
METHOD_NAMES = {method.lower(): method for method in METHODS}


def units(text):
    return len(text.encode("utf-16-le")) // 2


class TelegramHTML(HTMLParser):
    tags = {"a", "b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "span", "tg-spoiler",
            "tg-emoji", "code", "pre", "blockquote"}
    attributes = {"a": {"href"}, "span": {"class"}, "code": {"class"},
                  "blockquote": {"expandable"}, "tg-emoji": {"emoji-id"}}

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.open_tags = []

    def handle_starttag(self, tag, attrs):
        assert tag in self.tags, f"Unknown Telegram HTML tag {tag}"
        assert {name for name, _ in attrs} <= self.attributes.get(tag, set()), "Invalid Telegram HTML attributes"
        if tag == "span":
            assert attrs == [("class", "tg-spoiler")], "Invalid Telegram spoiler"
        self.open_tags.append(tag)

    def handle_endtag(self, tag):
        assert self.open_tags and self.open_tags.pop() == tag, "Unbalanced Telegram HTML tags"

    def handle_data(self, data):
        assert "<" not in data and ">" not in data and "&" not in data, "Unescaped Telegram HTML text"

    def handle_entityref(self, name):
        assert name in {"lt", "gt", "amp", "quot"}, "Unknown Telegram HTML entity"

    def handle_charref(self, name):
        assert 0 < int(name.removeprefix("x"), 16 if name.startswith("x") else 10) <= 0x10FFFF

    def handle_startendtag(self, tag, attrs):
        raise AssertionError("Self-closing Telegram HTML tag")

    def handle_comment(self, data):
        raise AssertionError("HTML comments are unsupported by Telegram")


def validate_text(data, field, maximum):
    text = data[field]
    assert isinstance(text, str) and 1 <= units(text) <= maximum, f"Invalid Telegram {field} length"
    mode = data.get("parse_mode", "").lower()
    entities = data.get("entities" if field == "text" else "caption_entities", [])
    assert not (mode and entities), "Telegram parse_mode and explicit entities were both set"
    for entity in entities:
        offset, length = entity["offset"], entity["length"]
        assert entity["type"] and 0 <= offset < offset + length <= units(text), "Invalid Telegram entity range"
    if mode == "html":
        parser = TelegramHTML()
        parser.feed(text)
        parser.close()
        assert not parser.open_tags, "Unclosed Telegram HTML tag"
    elif mode in {"markdown", "markdownv2"}:
        # Check balanced delimiters and links outside code spans, tracking backslash escapes.
        text = re.sub(r"\\.", "x", text)
        text = re.sub(r"```[\s\S]*?```|`[^`\n]+`|\[[^\]\n]+\]\([^)\n]+\)", "x", text)
        assert not re.search(r"[`\[\]]", text), "Malformed Telegram Markdown link or code span"
        stack = []
        delimiters = r"__|\|\||[*_~]" if mode == "markdownv2" else r"[*_]"
        for match in re.finditer(delimiters, text):
            token = match.group()
            if stack and stack[-1] == token:
                stack.pop()
            else:
                assert token not in stack, "Overlapping Telegram Markdown entities"
                stack.append(token)
        assert not stack, "Unbalanced Telegram Markdown entities"
        if mode == "markdownv2":
            assert not re.search(r"[()#\-+=|{}.!]", re.sub(r"\|\|", "", text)), "Unescaped Telegram MarkdownV2 text"
    else:
        assert not mode, "Unknown Telegram parse_mode"


def validate_markup(markup):
    if "inline_keyboard" not in markup:
        assert markup.get("force_reply") is True, "Unsupported Telegram reply markup"
        return
    rows = markup["inline_keyboard"]
    assert isinstance(rows, list) and all(isinstance(row, list) and row for row in rows), "Malformed keyboard"
    for row in rows:
        for button in row:
            assert isinstance(button["text"], str) and button["text"], "Button has no label"
            fields = set(button) - {"text", "style", "icon_custom_emoji_id"}
            assert fields in ({"callback_data"}, {"url"}), "Invalid inline keyboard button action"
            if "callback_data" in button:
                assert 1 <= len(button["callback_data"].encode()) <= 64, "Invalid Telegram callback_data length"
            else:
                assert button["url"].startswith(("https://", "http://", "tg://")), "Invalid Telegram button URL"


def user(actor):
    return {"id": actor, "is_bot": False, "first_name": f"User {actor}"}


def chat(actor):
    return {"id": actor, "type": "private", "first_name": f"User {actor}"}


@dataclass
class Call:
    method: str
    data: dict
    status: int = 200
    at: float = field(default_factory=time.monotonic)


class Telegram:
    def __init__(self, token):
        self.token = token
        self.calls = Journal[Call]()
        self.messages = Journal[dict]()
        self.updates = Journal[dict]()
        self.errors = []
        self.faults = []
        self.history = {}
        self.message_ids = 0
        self.update_id = 0
        self.acknowledged = 0
        self.callback_ids = set()
        self.app = web.Application(client_max_size=4 * 1024**2)
        self.app.router.add_route("*", "/bot{token}/{method}", self.handle)
        self.app.router.add_get("/file/bot{token}/{path:.*}", self.download)
        self.app.router.add_route("*", "/{path:.*}", self.unexpected)

    async def unexpected(self, request):
        self.errors.append("Unexpected Telegram route")
        return self.error(404)

    @staticmethod
    def error(status, retry_after=None, description="Telegram fixture error"):
        data = {"ok": False, "error_code": status, "description": description}
        if retry_after is not None:
            data["parameters"] = {"retry_after": retry_after}
        return web.json_response(data, status=status)

    async def download(self, request):
        if request.match_info != {"token": self.token, "path": "voice/input.ogg"}:
            return await self.unexpected(request)
        self.calls.append(Call("download", {"file_path": "voice/input.ogg"}))
        return web.Response(body=VOICE, content_type="audio/ogg")

    async def handle(self, request):
        name = request.match_info["method"]
        method = METHOD_NAMES.get(name.lower(), name)
        if request.match_info["token"] != self.token:
            self.errors.append("Telegram token rejected")
            return self.error(401)
        try:
            assert method in METHODS, f"Unknown Telegram method {method}"
            if request.method == "GET":
                data = dict(request.query)
            elif request.method == "POST" and request.content_type == "application/json":
                data = await request.json()
            else:
                assert request.method == "POST"
                data = dict(await request.post())
                photo = data.get("photo")
                if isinstance(photo, str) and photo.startswith("attach://"):
                    data["photo"] = data.pop(photo.removeprefix("attach://"))
            for key, value in data.items():
                if isinstance(value, str):
                    if key in JSON_FIELDS:
                        data[key] = json.loads(value)
                    elif key in INTEGER_FIELDS:
                        data[key] = int(value)
            assert set(data) <= METHODS[method], f"Unknown {method} parameters {set(data) - METHODS[method]}"
            self.validate(method, data)
            call = Call(method, data)
            for index, (fault_method, predicate, status, retry_after, description) in enumerate(self.faults):
                if method == fault_method and predicate(data):
                    self.faults.pop(index)
                    call.status = status
                    self.calls.append(call)
                    if status == 0:
                        await self.respond(method, data)
                        request.transport.abort()
                        return web.Response()
                    return self.error(status, retry_after, description)
            self.calls.append(call)
            result = await self.respond(method, data)
            return web.json_response({"ok": True, "result": result})
        except (AssertionError, ValueError, KeyError, TypeError) as exc:
            self.errors.append(f"{method}: {type(exc).__name__}: {exc}")
            return self.error(400)

    def validate(self, method, data):
        if "reply_markup" in data:
            validate_markup(data["reply_markup"])
        if method in {"sendMessage", "editMessageText"}:
            validate_text(data, "text", 4096)
        if method == "sendPhoto":
            payload = data["photo"]
            assert isinstance(payload, str) or payload.file.read(8) == b"\x89PNG\r\n\x1a\n", "Invalid QR image"
            if "caption" in data:
                validate_text(data, "caption", 1024)
        if method == "answerCallbackQuery":
            assert data["callback_query_id"] in self.callback_ids, "Unknown Telegram callback query"
            if "text" in data:
                validate_text(data, "text", 200)
        if method == "getFile":
            assert data["file_id"] == "e2e-voice"
        if method.startswith("send") or method.startswith("edit"):
            assert isinstance(data["chat_id"], int) and data["chat_id"] > 0, "Invalid private chat ID"
        if method.startswith("edit"):
            assert (data["chat_id"], data["message_id"]) in self.history, "Unknown message to edit"
        if method == "getUpdates":
            assert 1 <= data.get("limit", 100) <= 100 and data.get("timeout", 0) >= 0

    async def respond(self, method, data):
        if method == "getMe":
            return BOT_INFO
        if method == "getFile":
            return {"file_id": "e2e-voice", "file_unique_id": "e2e-voice-unique", "file_path": "voice/input.ogg",
                    "file_size": len(VOICE)}
        if method == "getUpdates":
            offset = data.get("offset", 0)
            self.acknowledged = max(self.acknowledged, offset - 1)
            def ready(update):
                return update["update_id"] > self.acknowledged
            try:
                await self.updates.wait(ready, timeout=min(data.get("timeout", 0), 1), label="Telegram update")
            except AssertionError:
                return []
            return [update for update in self.updates.entries if ready(update)][:data.get("limit", 100)]
        if method == "getWebhookInfo":
            return {"url": "", "has_custom_certificate": False, "pending_update_count": 0}
        if method == "deleteWebhook" and data.get("drop_pending_updates") in (True, "true"):
            self.acknowledged = self.update_id
        if method in {"sendMessage", "sendPhoto", "editMessageText", "editMessageReplyMarkup"}:
            actor = data["chat_id"]
            if method.startswith("edit"):
                message = {**self.history[actor, data["message_id"]]}
                message.pop("reply_markup", None)
            else:
                message = self.message(actor, PROFILE)
            for field in ("text", "caption", "reply_markup"):
                if field in data and (field != "reply_markup" or "inline_keyboard" in data[field]):
                    message[field] = data[field]
            if method == "sendPhoto":
                message["photo"] = [{"file_id": "e2e-photo", "file_unique_id": "e2e-photo-unique",
                                     "width": 300, "height": 300}]
            self.history[actor, message["message_id"]] = message
            self.messages.append(message)
            return message
        return True

    def message(self, actor, sender):
        self.message_ids += 1
        return {"chat": chat(actor), "from": sender, "date": int(time.time()), "message_id": self.message_ids}

    def inject(self, **event):
        self.update_id += 1
        self.updates.append({"update_id": self.update_id, **event})

    def text(self, actor, text, *, reply_to=None):
        message = {**self.message(actor, user(actor)), "text": text}
        if text.startswith("/"):
            message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
        if reply_to:
            message["reply_to_message"] = reply_to
        self.inject(message=message)

    def voice(self, actor):
        self.inject(message={**self.message(actor, user(actor)), "voice": {
            "file_id": "e2e-voice", "file_unique_id": "e2e-voice-unique", "duration": 2, "file_size": len(VOICE),
            "mime_type": "audio/ogg",
        }})

    def callback(self, actor, message, data):
        identifier = str(len(self.callback_ids) + 1)
        self.callback_ids.add(identifier)
        self.inject(callback_query={"id": identifier, "from": user(actor), "chat_instance": str(actor),
                                    "message": {**message, "chat": chat(actor)}, "data": data})
        return identifier

    @staticmethod
    def buttons(message):
        return [button for row in message.get("reply_markup", {}).get("inline_keyboard", []) for button in row]

    async def wait_message(self, actor, *, contains="", button=None, after=0, timeout=WAIT):
        try:
            return await self.messages.wait(
                lambda message: message["chat"]["id"] == actor
                and contains in message.get("text", message.get("caption", ""))
                and (button is None or any(item["text"] == button for item in self.buttons(message))),
                after=after, timeout=timeout, label=f"chat {actor} text {contains!r} button {button!r}",
            )
        except AssertionError as exc:
            recent = [(message["chat"]["id"], message.get("text", message.get("caption", ""))[:240],
                       [item["text"] for item in self.buttons(message)]) for message in self.messages.entries[-8:]]
            raise AssertionError(f"{exc}. Recent Telegram messages: {recent}") from None

    async def press(self, actor, button_text, *, message=None):
        if message is None:
            message = await self.wait_message(actor, button=button_text)
        buttons = [button for button in self.buttons(message) if button["text"] == button_text]
        assert len(buttons) == 1, f"Expected exactly one button {button_text!r}"
        return self.callback(actor, message, buttons[0]["callback_data"])

    def fail_once(self, method, status, *, where=lambda data: True, retry_after=None,
                  description="Telegram fixture error"):
        self.faults.append((method, where, status, retry_after, description))

    def lose_send_response(self, *, where):
        self.fail_once("sendMessage", 0, where=where)
