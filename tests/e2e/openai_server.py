import base64
import json
from dataclasses import dataclass
from inspect import isawaitable

from aiohttp import web

from .support import Journal
from .telegram import VOICE


@dataclass
class Reply:
    match: object
    reply: object
    times: int


def user_text(body):
    return next(message["content"] for message in reversed(body["messages"]) if message["role"] == "user")


def tool_results(body):
    return [json.loads(message["content"]) for message in body["messages"] if message["role"] == "tool"]


def tool_turn(*calls):
    return {
        "content": None,
        "tool_calls": [
            {"id": f"call_{index}_{name}", "type": "function",
             "function": {"name": name, "arguments": json.dumps(arguments)}}
            for index, (name, arguments) in enumerate(calls)
        ],
    }


class OpenAI:
    def __init__(self, llm_key, stt_key, proxy_user, proxy_password):
        self.keys = {"chat": llm_key, "stt": stt_key}
        self.proxy_auth = "Basic " + base64.b64encode(f"{proxy_user}:{proxy_password}".encode()).decode()
        self.proxy_hits = 0
        self.prompts = Journal[dict]()
        self.audio = Journal[dict]()
        self.scripts = []
        self.transcripts = []
        self.errors = []
        self.app = web.Application()
        self.app.router.add_post("/v1/chat/completions", self.complete)
        self.app.router.add_post("/v1/audio/transcriptions", self.transcribe)
        self.app.router.add_route("*", "/{path:.*}", self.unexpected)

    async def unexpected(self, request):
        self.errors.append("Unexpected OpenAI route")
        return web.Response(status=404)

    def authorized(self, request, service):
        proxy = request.headers.get("Proxy-Authorization")
        if proxy is not None:
            if proxy != self.proxy_auth:
                self.errors.append("Proxy credentials rejected")
                return False
            self.proxy_hits += 1
        if request.headers.get("Authorization") != f"Bearer {self.keys[service]}":
            self.errors.append(f"OpenAI {service} API key rejected")
            return False
        return True

    def expect(self, reply, *, match=lambda body: True, times=1):
        self.scripts.append(Reply(match, reply, times))

    def estimate(self, transcript, *items, unmatched=()):
        self.expect({
            "items": [{"code": code, "quantity": quantity, "source_phrase": phrase, "confidence": 0.99}
                      for code, quantity, phrase in items],
            "unmatched": list(unmatched),
        }, match=lambda body: json.loads(user_text(body)).get("transcript") == transcript)

    async def complete(self, request):
        if not self.authorized(request, "chat"):
            return web.Response(status=401)
        body = await request.json()
        self.prompts.append(body)
        try:
            for index, step in enumerate(self.scripts):
                if not step.match(body):
                    continue
                step.times -= 1
                if step.times == 0:
                    self.scripts.pop(index)
                reply = step.reply(body) if callable(step.reply) else step.reply
                if isawaitable(reply):
                    reply = await reply
                break
            else:
                raise AssertionError("Unscripted chat completion")
        except (AssertionError, ValueError, KeyError, TypeError) as exc:
            self.errors.append(f"Chat completion script failed: {type(exc).__name__}: {exc}")
            return web.Response(status=400)
        if isinstance(reply, int):
            return web.json_response({"error": {"type": "fixture_unavailable", "message": "Unavailable"}},
                                     status=reply, headers={"retry-after": "0.05"})
        if isinstance(reply, dict) and "tool_calls" in reply:
            message, reason = reply, "tool_calls"
        else:
            message = {"content": reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)}
            reason = "stop"
        return web.json_response({
            "id": "chatcmpl-e2e", "object": "chat.completion", "created": 1, "model": body["model"],
            "choices": [{"index": 0, "finish_reason": reason, "message": {"role": "assistant", **message}}],
        })

    async def transcribe(self, request):
        if not self.authorized(request, "stt"):
            return web.Response(status=401)
        form = await request.post()
        try:
            payload = form["file"].file.read()
            assert payload == VOICE and form["model"], "Unexpected audio bytes or transcription model"
            assert self.transcripts, "Unscripted audio transcription"
        except (AssertionError, KeyError, AttributeError) as exc:
            self.errors.append(str(exc))
            return web.Response(status=400)
        self.audio.append({"model": form["model"], "file": payload})
        return web.json_response({"text": self.transcripts.pop(0)})
