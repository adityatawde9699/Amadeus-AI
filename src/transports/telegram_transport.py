"""
Telegram Bot Adapter for Amadeus AI — powered by python-telegram-bot v20+.

Responsibilities:
  - Run a long-polling loop in the background (no webhooks).
  - Parse incoming Updates and pass them to AmadeusService.
  - Send text replies with optional inline keyboards.

Why python-telegram-bot v20+?
  - Fully async (asyncio-native) — perfect for FastAPI.
  - Native Update parsing with type safety.
  - Built-in Markdown/HTML parse-mode helpers.
  - Runs perfectly behind a home NAT without ngrok via Long Polling.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from src.core.config import get_settings
from src.core.domain.context import RequestContext
from src.core.domain.models import PermissionProfile


logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Parsed Message Dataclass (preserved for backward compat with existing routes)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TelegramMessage:
    """Parsed incoming Telegram message (text only)."""

    chat_id: int
    text: str
    message_id: int
    from_user_id: int
    from_username: str | None = None


import asyncio

from src.infra.tools.confirmation import ConfirmationCallback


if TYPE_CHECKING:
    from src.runtime.core import AmadeusRuntime


# ---------------------------------------------------------------------------
# Confirmation Callback
# ---------------------------------------------------------------------------


class TelegramConfirmationCallback(ConfirmationCallback):
    """Hits the user up on Telegram for confirmation using inline buttons."""

    def __init__(self, transport: TelegramTransport, chat_id: int):
        self.transport = transport
        self.chat_id = chat_id

    async def request_approval(
        self,
        tool_name: str,
        args: dict[str, Any],
        request_id: str,
        preview: str = "",
    ) -> bool:
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        # Record the owning chat_id so only that chat can resolve this request.
        self.transport._pending_confirmations[request_id] = (future, self.chat_id)

        text = (
            f"⚠️ *Confirmation Required*\n\nTool: `{tool_name}`\nPreview: {preview}\nArgs: `{args}`"
        )
        buttons = [
            [
                {"text": "✅ Approve", "callback_data": f"confirm_yes:{request_id}"},
                {"text": "❌ Deny", "callback_data": f"confirm_no:{request_id}"},
            ]
        ]

        success = await self.transport.send_buttons(self.chat_id, text, buttons)
        if not success:
            self.transport._pending_confirmations.pop(request_id, None)
            return False

        try:
            return await asyncio.wait_for(future, timeout=60)
        except TimeoutError:
            return False
        finally:
            self.transport._pending_confirmations.pop(request_id, None)


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


class TelegramTransport:
    """
    Asynchronous Telegram Bot adapter backed by python-telegram-bot v20+.

    Usage:
        transport = TelegramTransport(runtime)

        # Start polling:
        await transport.start_polling()

        # Stop polling:
        await transport.stop_polling()
    """

    def __init__(self, runtime: AmadeusRuntime | None = None, bot_token: str | None = None) -> None:
        self.runtime = runtime
        settings = get_settings()
        self._token = bot_token or settings.TELEGRAM_BOT_TOKEN
        self._application: Any = None
        self._bot: Any = None
        # request_id -> (future, owning_chat_id). The chat id makes resolution
        # owner-aware: a click from any other chat is ignored.
        self._pending_confirmations: dict[str, tuple[asyncio.Future[bool], int]] = {}
        self._active_tasks: set[asyncio.Task] = set()

        if not self._token:
            logger.warning("TELEGRAM_BOT_TOKEN is not configured — Telegram adapter disabled")
            return

        self._init_application()

    def _init_application(self) -> None:
        """Initialize a python-telegram-bot Application instance for polling."""
        try:
            from telegram.ext import (
                ApplicationBuilder,
                CallbackQueryHandler,
                CommandHandler,
                MessageHandler,
                filters,
            )

            # Using ApplicationBuilder is required for v20+ polling
            if self._token is None:
                raise ValueError("Token must be set at this point")

            settings = get_settings()
            builder = (
                ApplicationBuilder()
                .token(self._token)
                .connect_timeout(settings.TELEGRAM_CONNECT_TIMEOUT)
                .read_timeout(settings.TELEGRAM_READ_TIMEOUT)
            )
            if settings.TELEGRAM_PROXY_URL:
                builder = builder.proxy(settings.TELEGRAM_PROXY_URL)
                logger.info(
                    "Telegram using proxy: %s",
                    settings.TELEGRAM_PROXY_URL,
                )

            self._application = builder.build()
            self._bot = self._application.bot

            # Register the main message handler
            self._application.add_handler(
                MessageHandler(filters.TEXT & (~filters.COMMAND), self._handle_message)
            )
            # Slash commands the CommandRouter understands. The text handler
            # above excludes COMMAND updates, so without this /skill (and the
            # long-documented /research) never reached the router.
            self._application.add_handler(
                CommandHandler(["skill", "skills", "research"], self._handle_message)
            )
            # Register callback query handler for inline button confirmations
            self._application.add_handler(CallbackQueryHandler(self._handle_callback_query))

            logger.info(
                "python-telegram-bot Application instance created "
                "(connect_timeout=%.1fs, read_timeout=%.1fs)",
                settings.TELEGRAM_CONNECT_TIMEOUT,
                settings.TELEGRAM_READ_TIMEOUT,
            )
        except ImportError:
            logger.exception(
                "python-telegram-bot is not installed. Run: pip install 'python-telegram-bot>=20.7'"
            )
            self._application = None
            self._bot = None

    # -----------------------------------------------------------------------
    # Manual payload parsing (for webhook / test usage)
    # -----------------------------------------------------------------------

    def parse_update(self, payload: dict) -> TelegramMessage | None:
        """
        Parse a raw Telegram Update dict into a TelegramMessage.

        This provides a library-independent parsing path for webhook
        payloads and unit tests.  The long-polling path uses
        python-telegram-bot's own Update objects instead.

        Args:
            payload: Raw JSON dict from a Telegram webhook POST.

        Returns:
            TelegramMessage if the update contains a text message,
            None otherwise.
        """
        message = payload.get("message")
        if not message:
            return None

        text = message.get("text")
        if not text:
            return None

        chat = message.get("chat", {})
        from_user = message.get("from", {})

        return TelegramMessage(
            chat_id=chat.get("id", 0),
            text=text,
            message_id=message.get("message_id", 0),
            from_user_id=from_user.get("id", 0),
            from_username=from_user.get("username"),
        )

    # -----------------------------------------------------------------------
    # Inbound — Polling loop handlers
    # -----------------------------------------------------------------------

    async def _handle_message(self, update: Any, context: Any) -> None:
        """
        Callback for python-telegram-bot to process incoming text messages.
        Passes the extracted information directly to the AmadeusService.

        SEC-03: Only MASTER_TELEGRAM_CHAT_ID is authorised to send commands.
        Any other Telegram user receives a polite rejection and the task is dropped.
        """
        if not update.message or not update.message.text:
            return

        msg = update.message
        chat_id = msg.chat_id
        text = msg.text

        # ── Authorization guard (SEC-03) — FAIL CLOSED ───────────────────────
        # The allowlist must be explicitly configured and valid. A missing,
        # empty, or malformed MASTER_TELEGRAM_CHAT_ID denies ALL input rather
        # than falling through to full-privilege processing.
        settings = get_settings()
        allowed_ids, allowlist_valid = settings.parse_telegram_allowlist()
        if not allowlist_valid:
            logger.error(
                "Telegram allowlist missing/invalid — denying chat_id=%s (set "
                "MASTER_TELEGRAM_CHAT_ID to a comma-separated list of numeric ids)",
                chat_id,
            )
            await self.send_message(chat_id, "Unauthorized.")
            return
        if chat_id not in allowed_ids:
            logger.warning("Unauthorized Telegram access attempt from chat_id=%s", chat_id)
            await self.send_message(chat_id, "Unauthorized.")
            return
        # ─────────────────────────────────────────────────────────────────────

        logger.info("Received telegram message from chat_id=%s", chat_id)

        import asyncio

        task = asyncio.create_task(self._process_and_reply_background(chat_id, text))
        self._active_tasks.add(task)
        task.add_done_callback(self._active_tasks.discard)

    def _get_command_router(self) -> Any:
        """Lazily resolve the CommandRouter from the DI container (cached)."""
        if not getattr(self, "_command_router_loaded", False):
            self._command_router: Any = None
            try:
                from src.container import get_command_router

                self._command_router = get_command_router()
            except Exception:
                logger.warning("CommandRouter unavailable — commands disabled", exc_info=True)
            self._command_router_loaded = True
        return self._command_router

    def _apply_output_policy(
        self, text: str, *, request_id: str | None, session_id: str | None
    ) -> str:
        """Apply the conversation-only OutputDeliveryPolicy to a runtime reply."""
        try:
            from src.container import get_output_policy

            policy = get_output_policy()
            return policy.deliver(text, request_id=request_id, session_id=session_id)
        except Exception:
            logger.warning("Output policy unavailable — sending raw reply", exc_info=True)
            return text

    async def _process_and_reply_background(self, chat_id: int, text: str) -> None:
        """Runs the singleton AmadeusRuntime inside a background task.

        v5 conversation-only mode: explicit commands (e.g. ``research <topic>``)
        are handled by the CommandRouter, which persists output to AMASPACE and
        sends only status notifications. Everything else flows through the
        runtime; its reply is passed through the OutputDeliveryPolicy so large
        outputs are saved and replaced with a path notification rather than
        dumped into the chat.
        """
        try:
            if not self.runtime or not self.runtime.amadeus_service:
                logger.error("Telegram transport has no valid runtime")
                return

            service = self.runtime.amadeus_service
            request_id = str(uuid.uuid4())
            session_id = str(chat_id)

            async def _notify(notification: Any) -> None:
                await self.send_message(chat_id, notification.render())

            context = self._request_context(chat_id, request_id)

            # ── Command-and-control: explicit task commands ──────────────────
            command_router = self._get_command_router()
            if command_router is not None:
                # Skill commands may run tools (/skill run): give them the
                # same per-session confirmation and progress channels.
                self._register_session_channels(service, chat_id, session_id)
                try:
                    handled = await command_router.try_handle(
                        text,
                        notify=_notify,
                        request_id=request_id,
                        session_id=session_id,
                        context=context,
                        reply=self._reply_callback(chat_id),
                    )
                    if handled:
                        return
                except Exception:
                    logger.exception("telegram_command_handling_failed")
                    await self.send_message(chat_id, "⚠️ Sorry, that command failed.")
                    return
                finally:
                    self._unregister_session_channels(service, session_id)

            # ── Conversational / runtime task path ───────────────────────────
            # Register a request-scoped, per-session confirmation callback rather
            # than mutating the shared executor (which would let concurrent
            # requests cross-talk approval channels).
            self._register_session_channels(service, chat_id, session_id)
            try:
                response = await self.runtime.process_task(context, text)
                logger.info("Telegram response for chat_id=%s: %s", chat_id, str(response)[:100])
            finally:
                # Always remove the per-session callbacks, even on exception.
                self._unregister_session_channels(service, session_id)

            reply_text = response if isinstance(response, str) else str(response)
            reply_text = self._apply_output_policy(
                reply_text, request_id=request_id, session_id=session_id
            )
            await self.send_message(chat_id, reply_text)
        except Exception as exc:
            # Chaos-03: Surface QueueFullError as a user-readable "busy" message
            # instead of a generic error so the user knows to retry later.
            from src.app.services.agent_loop import QueueFullError

            if isinstance(exc, QueueFullError):
                logger.warning(
                    "AgentOrchestrator queue full for chat_id=%s — sending busy message", chat_id
                )
                await self.send_message(
                    chat_id,
                    "⏳ I'm processing several requests right now. Please try again in a moment.",
                )
                return
            logger.exception("telegram_polling_processing_failed")
            await self.send_message(
                chat_id, "⚠️ Sorry, something went wrong processing your request."
            )

    # -----------------------------------------------------------------------
    # Session helpers (permission profile, confirmation + progress channels)
    # -----------------------------------------------------------------------

    @staticmethod
    def _request_context(chat_id: int, request_id: str | None = None) -> RequestContext:
        settings = get_settings()
        elevated = settings.telegram_elevated_ids()
        # Allowlisted users run at STANDARD; SYSTEM_FULL requires explicit
        # elevation via TELEGRAM_ELEVATED_CHAT_IDS.
        profile = (
            PermissionProfile.SYSTEM_FULL if chat_id in elevated else PermissionProfile.STANDARD
        )
        session_id = str(chat_id)
        return RequestContext(
            request_id=request_id or str(uuid.uuid4()),
            session_id=session_id,
            user_id=session_id,
            permissions=profile,
            memory_scope="global",
            trace_id=str(uuid.uuid4()),
            cancellation_token=asyncio.Event(),
        )

    def _register_session_channels(self, service: Any, chat_id: int, session_id: str) -> None:
        service.tool_executor.register_confirmation_callback(
            session_id, TelegramConfirmationCallback(self, chat_id)
        )
        engine = getattr(service, "skill_engine", None)
        if engine is not None:

            async def _progress(message: str) -> None:
                await self.send_message(chat_id, message, parse_mode=None)

            engine.runtime.register_progress(session_id, _progress)

    @staticmethod
    def _unregister_session_channels(service: Any, session_id: str) -> None:
        service.tool_executor.unregister_confirmation_callback(session_id)
        engine = getattr(service, "skill_engine", None)
        if engine is not None:
            engine.runtime.unregister_progress(session_id)

    def _reply_callback(self, chat_id: int) -> Any:
        """Send a command reply; buttons carry single-use skill action tokens."""

        async def _reply(text: str, buttons: list[list[tuple[str, str]]]) -> None:
            if buttons:
                rows = [
                    [{"text": label, "callback_data": f"skact:{token}"} for label, token in row]
                    for row in buttons
                ]
                if await self.send_buttons(chat_id, text, rows):
                    return
            # Plain text: skill reports contain '_' and '*' that break Markdown.
            await self.send_message(chat_id, text, parse_mode=None)

        return _reply

    def _chat_authorised(self, chat_id: int | None) -> bool:
        if chat_id is None:
            return False
        allowed_ids, valid = get_settings().parse_telegram_allowlist()
        return bool(valid and chat_id in allowed_ids)

    async def _handle_skill_action(self, query: Any, token: str) -> None:
        """A skill button was pressed: re-check authorisation, run its command."""
        chat_id = getattr(getattr(query, "message", None), "chat_id", None)
        if not self._chat_authorised(chat_id):
            logger.warning("Ignoring skill action from unauthorised chat_id=%s", chat_id)
            return
        assert chat_id is not None
        router = self._get_command_router()
        service = getattr(self.runtime, "amadeus_service", None) if self.runtime else None
        if router is None or service is None:
            return
        context = self._request_context(chat_id)

        async def _notify(notification: Any) -> None:
            await self.send_message(chat_id, notification.render())

        self._register_session_channels(service, chat_id, context.session_id)
        try:
            handled = await router.handle_skill_action(
                token, context=context, notify=_notify, reply=self._reply_callback(chat_id)
            )
        finally:
            self._unregister_session_channels(service, context.session_id)
        if handled:
            try:
                await query.edit_message_reply_markup(reply_markup=None)
            except Exception as e:
                logger.debug("Failed to clear skill buttons: %s", e)
        else:
            await self.send_message(chat_id, "That button has expired.", parse_mode=None)

    async def _handle_callback_query(self, update: Any, context: Any) -> None:
        """Handle inline button clicks for confirmations and skill actions."""
        query = update.callback_query
        await query.answer()

        data = query.data
        if data and data.startswith("skact:"):
            task = asyncio.create_task(self._handle_skill_action(query, data.split(":", 1)[1]))
            self._active_tasks.add(task)
            task.add_done_callback(self._active_tasks.discard)
            return
        if data and (data.startswith(("confirm_yes:", "confirm_no:"))):
            approved = data.startswith("confirm_yes:")
            request_id = data.split(":", 1)[1]

            pending = self._pending_confirmations.get(request_id)
            if not pending:
                return
            future, owner_chat_id = pending

            # Owner check: only the chat that the confirmation was sent to may
            # resolve it. Reject clicks forged/replayed from any other chat.
            clicker_chat_id = getattr(getattr(query, "message", None), "chat_id", None)
            if clicker_chat_id is not None and clicker_chat_id != owner_chat_id:
                logger.warning(
                    "Ignoring confirmation for request_id=%s from non-owner chat_id=%s",
                    request_id,
                    clicker_chat_id,
                )
                return

            if future and not future.done():
                future.set_result(approved)
                status = "✅ Approved" if approved else "❌ Denied"
                try:
                    # Edit the message to replace buttons with the resulting status
                    old_text = query.message.text if query.message else "Confirmation Required"
                    await query.edit_message_text(
                        f"{old_text}\n\n*Status*: {status}", parse_mode="Markdown"
                    )
                except Exception as e:
                    logger.debug("Failed to edit message text: %s", e)

    async def start_polling(self) -> bool:
        """
        Start the background long-polling loop.
        Call this in the FastAPI lifespan startup event.

        Retries up to TELEGRAM_MAX_RETRIES times with exponential back-off
        so that transient network errors (e.g. ConnectTimeout at startup)
        don't permanently disable the Telegram interface.
        """
        if not self._application:
            return False

        settings = get_settings()

        # Fail closed: never expose the command channel without a valid allowlist.
        _allowed, allowlist_valid = settings.parse_telegram_allowlist()
        if not allowlist_valid:
            logger.error(
                "Refusing to start Telegram polling: MASTER_TELEGRAM_CHAT_ID is "
                "missing or malformed. Set a comma-separated list of numeric chat "
                "ids to authorise users."
            )
            return False

        max_retries = settings.TELEGRAM_MAX_RETRIES

        for attempt in range(1, max_retries + 1):
            try:
                await self._application.initialize()
                await self._application.start()
                await self._application.updater.start_polling()
                logger.info(
                    "Telegram long polling started successfully (attempt %d/%d)",
                    attempt,
                    max_retries,
                )
                return True
            except Exception as exc:
                # Distinguish a network-level timeout from a bad token / other error
                is_timeout = (
                    "timeout" in type(exc).__name__.lower() or "timed out" in str(exc).lower()
                )
                if is_timeout:
                    logger.warning(
                        "Telegram connect timed out (attempt %d/%d): %s — "
                        "check connectivity to api.telegram.org or set TELEGRAM_PROXY_URL.",
                        attempt,
                        max_retries,
                        exc,
                    )
                else:
                    logger.exception(
                        "Failed to start telegram polling (attempt %d/%d): %s",
                        attempt,
                        max_retries,
                        exc,
                    )

                if attempt < max_retries:
                    backoff = 2 ** (attempt - 1)  # 1 s, 2 s, 4 s ...
                    logger.info("Retrying Telegram polling in %ds...", backoff)
                    await asyncio.sleep(backoff)
                    # Re-initialize application state before next attempt
                    try:
                        self._init_application()
                    except Exception:
                        logger.exception("Failed to reinitialize Telegram application")

        logger.error(
            "Telegram polling failed after %d attempts. "
            "Tip: check api.telegram.org reachability, token validity, "
            "or set TELEGRAM_PROXY_URL / increase TELEGRAM_CONNECT_TIMEOUT in .env.",
            max_retries,
        )
        return False

    async def stop_polling(self) -> bool:
        """
        Stop the background long-polling loop cleanly.
        Call this in the FastAPI lifespan shutdown event.
        """
        if not self._application:
            return False

        try:
            # Stop the updater and application
            if self._application.updater:
                await self._application.updater.stop()
            await self._application.stop()
            await self._application.shutdown()
            logger.info("Telegram long polling stopped successfully")
            return True
        except Exception as exc:
            logger.exception("Failed to stop telegram polling: %s", exc)
            return False

    # -----------------------------------------------------------------------
    # Outbound — send replies
    # -----------------------------------------------------------------------

    # Telegram hard-limits all messages to 4096 UTF-16 code units.
    # We use a slightly smaller cap to leave room for the parse-mode overhead.
    _TELEGRAM_MAX_LEN: int = 4000

    def _truncate(self, text: str) -> str:
        """Clip text to Telegram's message length limit."""
        if len(text) <= self._TELEGRAM_MAX_LEN:
            return text
        suffix = "\n\n… [message truncated]"
        return text[: self._TELEGRAM_MAX_LEN - len(suffix)] + suffix

    async def send_message(
        self, chat_id: int, text: str, parse_mode: str | None = "Markdown"
    ) -> bool:
        """
        Send a text message to a Telegram chat.

        Args:
            chat_id: Telegram chat or user ID.
            text: Message body (supports Markdown by default).
            parse_mode: "Markdown", "MarkdownV2", or "HTML".

        Returns:
            True on success, False on failure.
        """
        if self._bot is None:
            logger.error("Cannot send — Telegram bot not initialized")
            return False

        # Guard against empty text — Telegram API rejects it (400 Bad Request).
        if not text or not text.strip():
            logger.warning(
                "send_message called with empty text for chat_id=%s — using fallback", chat_id
            )
            text = "I couldn't generate a response. Please try again."

        text = self._truncate(text)

        try:
            await self._bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode=parse_mode,
            )
            logger.info("telegram_message_sent chat_id=%s", chat_id)
            return True
        except RuntimeError as exc:
            # Raised by python-telegram-bot when the HTTP client is already torn
            # down during application shutdown (race between a long LLM call and
            # Ctrl-C).  The response was ready but the transport is gone — drop it
            # gracefully rather than filling the log with a full traceback.
            if "not initialized" in str(exc).lower():
                logger.warning(
                    "telegram_send_skipped chat_id=%s — bot HTTP client already "
                    "shut down (response arrived after shutdown started): %s",
                    chat_id,
                    exc,
                )
                return False
            logger.exception("telegram_send_failed chat_id=%s error=%s", chat_id, exc)
            return False
        except Exception as exc:
            if "parse entities" in str(exc).lower() or "bad request" in str(exc).lower():
                logger.warning(
                    "Telegram markdown parsing failed, falling back to raw text. Error: %s", exc
                )
                try:
                    await self._bot.send_message(
                        chat_id=chat_id,
                        text=text,
                        parse_mode=None,
                    )
                    logger.info("telegram_message_sent (raw text fallback) chat_id=%s", chat_id)
                    return True
                except RuntimeError as re_exc:
                    if "not initialized" in str(re_exc).lower():
                        logger.warning(
                            "telegram_send_skipped (fallback) chat_id=%s — bot shut down", chat_id
                        )
                        return False
                    logger.exception(
                        "telegram_send_failed (fallback) chat_id=%s error=%s", chat_id, re_exc
                    )
                    return False
                except Exception as fallback_exc:
                    logger.exception(
                        "telegram_send_failed (fallback) chat_id=%s error=%s", chat_id, fallback_exc
                    )
                    return False

            logger.exception("telegram_send_failed chat_id=%s error=%s", chat_id, exc)
            return False

    async def send_buttons(
        self,
        chat_id: int,
        text: str,
        buttons: list[list[dict[str, str]]],
    ) -> bool:
        """
        Send a text message with an inline keyboard.

        Args:
            chat_id: Telegram chat or user ID.
            text: Message body text.
            buttons: 2D list of button dicts. Each dict must have
                     "text" (display label) and "callback_data" (payload).

                     Example:
                     [
                         [{"text": "✅ Yes", "callback_data": "confirm_yes"},
                          {"text": "❌ No",  "callback_data": "confirm_no"}],
                     ]

        Returns:
            True on success, False on failure.
        """
        if self._bot is None:
            logger.error("Cannot send buttons — Telegram bot not initialized")
            return False

        # Truncate before sending to avoid 400 "Message is too long".
        text = self._truncate(text)

        try:
            from telegram import (
                InlineKeyboardButton,
                InlineKeyboardMarkup,
            )

            keyboard = [
                [
                    InlineKeyboardButton(text=btn["text"], callback_data=btn["callback_data"])
                    for btn in row
                ]
                for row in buttons
            ]
            reply_markup = InlineKeyboardMarkup(keyboard)

            await self._bot.send_message(
                chat_id=chat_id,
                text=text,
                reply_markup=reply_markup,
            )
            logger.info(
                "telegram_buttons_sent chat_id=%s buttons=%d", chat_id, sum(len(r) for r in buttons)
            )
            return True
        except Exception as exc:
            logger.exception("telegram_buttons_send_failed chat_id=%s error=%s", chat_id, exc)
            return False

    @property
    def is_ready(self) -> bool:
        """True if the bot token is set and the Bot instance is initialized."""
        return self._bot is not None
