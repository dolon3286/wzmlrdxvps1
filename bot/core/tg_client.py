from ast import literal_eval
from contextlib import suppress
from pyrogram import Client, enums
from pyrogram.errors import FloodWait
from asyncio import (
    CancelledError,
    Lock,
    TimeoutError as AsyncTimeoutError,
    current_task,
    gather,
    get_running_loop,
    sleep,
    wait_for,
)
from hashlib import sha256
from inspect import signature
from time import monotonic

from .. import LOGGER, bot_loop
from .config_manager import Config

_DB_PARTITION_SALT = b"wzmlx_v3_db_partition_salt"
_PYROGRAM_PATCH_APPLIED = False

_CLOSED_TRANSPORT_TOKENS = (
    "handler is closed",
    "tcptransport",
    "transport is closed",
    "connection closed",
    "connection lost",
    "connection reset",
    "broken pipe",
    "not connected",
    "socket is closed",
    "network is unreachable",
)


def _is_closed_runtime_error(exc):
    if not isinstance(exc, RuntimeError):
        return False
    msg = str(exc).lower()
    return any(token in msg for token in _CLOSED_TRANSPORT_TOKENS)


def _is_closed_transport_error(exc):
    if isinstance(
        exc,
        (
            ConnectionError,
            BrokenPipeError,
            ConnectionResetError,
            ConnectionAbortedError,
            TimeoutError,
            AsyncTimeoutError,
        ),
    ):
        return True
    msg = str(exc).lower()
    return any(token in msg for token in _CLOSED_TRANSPORT_TOKENS)


def _schedule_session_restart(session):
    if (
        not getattr(session, "_wz_started", False)
        or getattr(session, "_wz_closed", False)
        or getattr(session, "_wz_in_restart", False)
    ):
        return
    existing = getattr(session, "_wz_restart_task", None)
    if existing is not None and not existing.done():
        return
    try:
        loop = get_running_loop()
    except RuntimeError:
        return
    session._wz_restart_task = loop.create_task(session.restart())


async def _wait_session_connected(session, timeout):
    connected = getattr(session, "is_connected", None)
    if connected is None:
        return True
    deadline = monotonic() + timeout
    while not connected.is_set():
        if getattr(session, "_wz_closed", False):
            return False
        remaining = deadline - monotonic()
        if remaining <= 0:
            return False
        try:
            await wait_for(connected.wait(), timeout=min(0.5, remaining))
        except (AsyncTimeoutError, TimeoutError):
            continue
    return True


def _apply_pyrogram_transport_patch():
    global _PYROGRAM_PATCH_APPLIED
    if _PYROGRAM_PATCH_APPLIED:
        return
    _PYROGRAM_PATCH_APPLIED = True

    try:
        from pyrogram.connection.transport.tcp.tcp import TCP
        from pyrogram.session.session import Session
    except Exception as exc:
        LOGGER.warning(f"Skipping Pyrogram transport patch: {exc}")
        return

    # Increase tight upstream defaults that trigger premature disconnects under upload load.
    if isinstance(getattr(TCP, "TIMEOUT", None), (int, float)) and TCP.TIMEOUT < 30:
        TCP.TIMEOUT = 30
    if (
        isinstance(getattr(Session, "START_TIMEOUT", None), (int, float))
        and Session.START_TIMEOUT < 5
    ):
        Session.START_TIMEOUT = 5
    if (
        isinstance(getattr(Session, "WAIT_TIMEOUT", None), (int, float))
        and Session.WAIT_TIMEOUT < 30
    ):
        Session.WAIT_TIMEOUT = 30

    orig_tcp_send = getattr(TCP, "send", None)
    if orig_tcp_send is not None:

        async def _safe_tcp_send(self, data):
            writer = getattr(self, "writer", None)
            if writer is None:
                raise ConnectionError("TCP transport is not connected")
            try:
                if writer.is_closing():
                    raise ConnectionError("TCP transport is closed")
            except RuntimeError as exc:
                raise ConnectionError(str(exc) or type(exc).__name__) from exc
            try:
                return await orig_tcp_send(self, data)
            except (RuntimeError, OSError) as exc:
                raise ConnectionError(str(exc) or type(exc).__name__) from exc

        TCP.send = _safe_tcp_send

    orig_tcp_close = getattr(TCP, "close", None)
    if orig_tcp_close is not None:

        def _safe_tcp_close(self):
            try:
                return orig_tcp_close(self)
            except (RuntimeError, OSError):
                sock = getattr(self, "socket", None)
                if sock is not None:
                    with suppress(OSError):
                        sock.close()

        TCP.close = _safe_tcp_close

    orig_session_start = getattr(Session, "start", None)
    orig_session_stop = getattr(Session, "stop", None)
    orig_session_restart = getattr(Session, "restart", None)
    orig_session_send = getattr(Session, "send", None)
    orig_session_invoke = getattr(Session, "invoke", None)

    if orig_session_start is not None:

        async def _safe_session_start(self, *args, **kwargs):
            is_self_restart = (
                getattr(self, "_wz_in_restart", False)
                and current_task() is getattr(self, "_wz_restart_task", None)
            )
            if is_self_restart and getattr(self, "_wz_closed", False):
                raise CancelledError()
            if not is_self_restart:
                self._wz_closed = False
            result = await orig_session_start(self, *args, **kwargs)
            self._wz_started = True
            return result

        Session.start = _safe_session_start

    if orig_session_stop is not None:

        async def _safe_session_stop(self, *args, **kwargs):
            cur = current_task()
            is_self_restart = (
                getattr(self, "_wz_in_restart", False)
                and cur is getattr(self, "_wz_restart_task", None)
            )
            if not is_self_restart:
                self._wz_closed = True
                self._wz_started = False
                restart_task = getattr(self, "_wz_restart_task", None)
                if (
                    restart_task is not None
                    and not restart_task.done()
                    and restart_task is not cur
                ):
                    restart_task.cancel()
                    with suppress(CancelledError, Exception):
                        await restart_task

            conn = getattr(self, "connection", None)
            if conn is None or getattr(conn, "protocol", None) is None:
                connected = getattr(self, "is_connected", None)
                if connected is not None:
                    connected.clear()
                ping_evt = getattr(self, "ping_task_event", None)
                if ping_evt is not None:
                    ping_evt.set()
                for attr in ("ping_task", "network_task"):
                    task = getattr(self, attr, None)
                    if task is not None and task is not cur and not task.done():
                        task.cancel()
                        with suppress(CancelledError, Exception):
                            await task
                if ping_evt is not None:
                    ping_evt.clear()
                results = getattr(self, "results", None)
                if isinstance(results, dict):
                    for res in list(results.values()):
                        evt = getattr(res, "event", None)
                        if evt is not None:
                            evt.set()
                return None

            try:
                return await orig_session_stop(self, *args, **kwargs)
            except (AttributeError, OSError, RuntimeError):
                connected = getattr(self, "is_connected", None)
                if connected is not None:
                    connected.clear()
                results = getattr(self, "results", None)
                if isinstance(results, dict):
                    for res in list(results.values()):
                        evt = getattr(res, "event", None)
                        if evt is not None:
                            evt.set()
                return None

        Session.stop = _safe_session_stop

    if orig_session_restart is not None:

        async def _safe_session_restart(self, *args, **kwargs):
            if getattr(self, "_wz_closed", False) or getattr(
                self, "_wz_in_restart", False
            ):
                return None
            cur = current_task()
            self._wz_in_restart = True
            self._wz_restart_task = cur
            try:
                return await orig_session_restart(self, *args, **kwargs)
            finally:
                if getattr(self, "_wz_restart_task", None) is cur:
                    self._wz_in_restart = False
                    self._wz_restart_task = None

        Session.restart = _safe_session_restart

    if orig_session_send is not None:

        async def _safe_session_send(self, *args, **kwargs):
            if getattr(self, "_wz_closed", False):
                raise ConnectionError("Session is closed")
            try:
                return await orig_session_send(self, *args, **kwargs)
            except RuntimeError as exc:
                if not _is_closed_runtime_error(exc):
                    raise
                connected = getattr(self, "is_connected", None)
                if connected is not None and connected.is_set():
                    _schedule_session_restart(self)
                raise ConnectionError(str(exc) or type(exc).__name__) from exc
            except OSError as exc:
                connected = getattr(self, "is_connected", None)
                if (
                    _is_closed_transport_error(exc)
                    and connected is not None
                    and connected.is_set()
                ):
                    _schedule_session_restart(self)
                raise

        Session.send = _safe_session_send

    if orig_session_invoke is not None:
        invoke_sig = signature(orig_session_invoke)
        has_retries_param = "retries" in invoke_sig.parameters

        async def _safe_session_invoke(self, query, *args, **kwargs):
            inner_query = getattr(query, "query", query)
            qual = getattr(inner_query, "QUALNAME", "")
            query_name = (
                ".".join(qual.split(".")[1:]) if qual else type(inner_query).__name__
            )
            wait_timeout = max(getattr(self, "WAIT_TIMEOUT", 15) or 15, 15)
            outer_retries = 2

            for attempt in range(outer_retries + 1):
                if getattr(self, "_wz_closed", False):
                    raise ConnectionError(f"Session closed while invoking {query_name}")

                connected = getattr(self, "is_connected", None)
                if (
                    getattr(self, "_wz_started", False)
                    and connected is not None
                    and not connected.is_set()
                ):
                    if not await _wait_session_connected(self, wait_timeout):
                        if getattr(self, "_wz_closed", False):
                            raise ConnectionError(
                                f"Session closed while invoking {query_name}"
                            )
                        _schedule_session_restart(self)

                try:
                    if attempt == 0 or not has_retries_param:
                        return await orig_session_invoke(self, query, *args, **kwargs)
                    bound = invoke_sig.bind(self, query, *args, **kwargs)
                    bound.arguments["retries"] = 2
                    return await orig_session_invoke(*bound.args, **bound.kwargs)
                except (OSError, TimeoutError, AsyncTimeoutError, RuntimeError) as exc:
                    if isinstance(exc, RuntimeError) and not _is_closed_runtime_error(
                        exc
                    ):
                        raise
                    if getattr(self, "_wz_closed", False):
                        if (
                            isinstance(exc, (TimeoutError, AsyncTimeoutError))
                            and not str(exc)
                        ):
                            raise TimeoutError(
                                f"Timeout invoking {query_name}"
                            ) from exc
                        if isinstance(exc, RuntimeError):
                            raise ConnectionError(
                                str(exc) or type(exc).__name__
                            ) from exc
                        raise
                    if attempt >= outer_retries:
                        if (
                            isinstance(exc, (TimeoutError, AsyncTimeoutError))
                            and not str(exc)
                        ):
                            raise TimeoutError(
                                f"Timeout invoking {query_name}"
                            ) from exc
                        if isinstance(exc, RuntimeError):
                            raise ConnectionError(
                                str(exc) or type(exc).__name__
                            ) from exc
                        raise
                    if _is_closed_transport_error(exc) or isinstance(
                        exc, RuntimeError
                    ):
                        _schedule_session_restart(self)
                    await sleep(min(1.5 * (attempt + 1), 4.0))
                    if getattr(self, "_wz_started", False):
                        await _wait_session_connected(self, wait_timeout)

        Session.invoke = _safe_session_invoke


def db_partition_id(bot_id):
    raw = sha256(_DB_PARTITION_SALT + str(bot_id).encode("utf-8")).hexdigest()
    return f"p_{raw[:24]}"


class TgClient:
    _lock = Lock()
    _hlock = Lock()
    _ulock = Lock()
    _connect_locks = {}

    bot = None
    user = None
    helper_bots = {}
    helper_loads = {}
    helper_users = {}
    helper_user_loads = {}

    BNAME = ""
    ID = 0
    PARTITION = ""
    IS_PREMIUM_USER = False
    MAX_SPLIT_SIZE = 2097152000

    @classmethod
    async def ensure_connected(cls, client):
        if client is None or getattr(client, "is_connected", True):
            return
        lock = cls._connect_locks.setdefault(id(client), Lock())
        async with lock:
            if not getattr(client, "is_connected", True):
                await client.connect()

    @classmethod
    def wztgClient(cls, *args, proxy=None, **kwargs):
        _apply_pyrogram_transport_patch()
        kwargs["api_id"] = Config.TELEGRAM_API
        kwargs["api_hash"] = Config.TELEGRAM_HASH
        kwargs["proxy"] = Config.TG_PROXY if proxy is None else proxy
        kwargs["parse_mode"] = enums.ParseMode.HTML
        kwargs["in_memory"] = True
        for param, value in {
            "max_concurrent_transmissions": 10,
            "skip_updates": False,
        }.items():
            if param in signature(Client.__init__).parameters:
                kwargs[param] = value
        return Client(*args, **kwargs)

    @classmethod
    def _parse_proxies(cls, raw):
        if not raw:
            return []
        proxies = []
        for line in raw.split("\n"):
            line = line.strip()
            if not line:
                proxies.append(None)
                continue
            try:
                parsed = literal_eval(line)
                proxies.append(parsed if isinstance(parsed, dict) else None)
            except (ValueError, SyntaxError):
                proxies.append(None)
        return proxies

    @classmethod
    async def _retry_hclient(cls, no, b_token, delay, proxy=None):
        await sleep(delay)
        try:
            hbot = cls.wztgClient(
                f"WZ-HBot{no}",
                bot_token=b_token,
                no_updates=True,
                proxy=proxy,
            )
            await hbot.start()
            LOGGER.info(f"Helper Bot [@{hbot.me.username}] Started!")
            cls.helper_bots[no], cls.helper_loads[no] = hbot, 0
        except FloodWait as e:
            LOGGER.warning(
                f"Helper Bot{no} FloodWait: Retrying in {e.value}s..."
            )
            bot_loop.create_task(cls._retry_hclient(no, b_token, e.value, proxy))
        except Exception as e:
            LOGGER.error(f"Failed to start helper bot {no} from HELPER_TOKENS. {e}")

    @classmethod
    async def start_hclient(cls, no, b_token, proxy=None):
        try:
            hbot = cls.wztgClient(
                f"WZ-HBot{no}",
                bot_token=b_token,
                no_updates=True,
                proxy=proxy,
            )
            await hbot.start()
            LOGGER.info(f"Helper Bot [@{hbot.me.username}] Started!")
            cls.helper_bots[no], cls.helper_loads[no] = hbot, 0
        except FloodWait as e:
            LOGGER.warning(
                f"Helper Bot{no} FloodWait: Retrying in {e.value}s (non-blocking)..."
            )
            bot_loop.create_task(cls._retry_hclient(no, b_token, e.value, proxy))
        except Exception as e:
            LOGGER.error(f"Failed to start helper bot {no} from HELPER_TOKENS. {e}")
            cls.helper_bots.pop(no, None)

    @classmethod
    async def start_helper_bots(cls):
        if not Config.HELPER_TOKENS:
            return
        LOGGER.info("Generating helper client from HELPER_TOKENS")
        bot_proxies = cls._parse_proxies(Config.HELPER_BOT_PROXIES)
        async with cls._hlock:
            await gather(
                *(
                    cls.start_hclient(
                        no, b_token,
                        bot_proxies[no - 1] if bot_proxies and no - 1 < len(bot_proxies) else None,
                    )
                    for no, b_token in enumerate(Config.HELPER_TOKENS.split(), start=1)
                )
            )

    @classmethod
    async def _retry_huser(cls, no, session_string, delay, proxy=None):
        await sleep(delay)
        try:
            huser = cls.wztgClient(
                f"WZ-HUser{no}",
                session_string=session_string,
                sleep_threshold=60,
                no_updates=True,
                proxy=proxy,
            )
            await huser.start()
            uname = huser.me.username or huser.me.first_name
            LOGGER.info(f"Helper User [{uname}] Started!")
            cls.helper_users[no], cls.helper_user_loads[no] = huser, 0
        except FloodWait as e:
            LOGGER.warning(f"Helper User{no} FloodWait: Retrying in {e.value}s...")
            bot_loop.create_task(cls._retry_huser(no, session_string, e.value, proxy))
        except Exception as e:
            LOGGER.error(f"Failed to start helper user {no} from HELPER_STRINGS. {e}")

    @classmethod
    async def start_huser(cls, no, session_string, proxy=None):
        try:
            huser = cls.wztgClient(
                f"WZ-HUser{no}",
                session_string=session_string,
                sleep_threshold=60,
                no_updates=True,
                proxy=proxy,
            )
            await huser.start()
            uname = huser.me.username or huser.me.first_name
            LOGGER.info(f"Helper User [{uname}] Started!")
            cls.helper_users[no], cls.helper_user_loads[no] = huser, 0
        except FloodWait as e:
            LOGGER.warning(
                f"Helper User{no} FloodWait: Retrying in {e.value}s (non-blocking)..."
            )
            bot_loop.create_task(cls._retry_huser(no, session_string, e.value, proxy))
        except Exception as e:
            LOGGER.error(f"Failed to start helper user {no} from HELPER_STRINGS. {e}")
            cls.helper_users.pop(no, None)

    @classmethod
    async def start_helper_users(cls):
        if not Config.HELPER_STRINGS:
            return
        LOGGER.info("Generating helper client from HELPER_STRINGS")
        user_proxies = cls._parse_proxies(Config.HELPER_USER_PROXIES)
        async with cls._ulock:
            await gather(
                *(
                    cls.start_huser(
                        no, session_string,
                        user_proxies[no - 1] if user_proxies and no - 1 < len(user_proxies) else None,
                    )
                    for no, session_string in enumerate(
                        Config.HELPER_STRINGS.split(), start=1
                    )
                )
            )

    @classmethod
    async def start_bot(cls):
        LOGGER.info("Generating client from BOT_TOKEN")
        cls.ID = Config.BOT_TOKEN.split(":", 1)[0]
        cls.PARTITION = db_partition_id(cls.ID)
        cls.bot = cls.wztgClient(
            f"WZ-Bot{cls.ID}",
            bot_token=Config.BOT_TOKEN,
            workdir="/usr/src/app",
        )
        while True:
            try:
                await cls.bot.start()
                break
            except FloodWait as e:
                LOGGER.warning(f"FloodWait: Sleeping for {e.value} seconds...")
                await sleep(e.value)
        cls.BNAME = cls.bot.me.username
        cls.ID = Config.BOT_TOKEN.split(":", 1)[0]
        LOGGER.info(f"WZ Bot : [@{cls.BNAME}] Started!")

    @classmethod
    async def _retry_user(cls, delay):
        await sleep(delay)
        try:
            cls.user = cls.wztgClient(
                "WZ-User",
                session_string=Config.USER_SESSION_STRING,
                sleep_threshold=60,
                no_updates=True,
            )
            await cls.user.start()
            cls.IS_PREMIUM_USER = cls.user.me.is_premium
            if cls.IS_PREMIUM_USER:
                cls.MAX_SPLIT_SIZE = 4194304000
            uname = cls.user.me.username or cls.user.me.first_name
            LOGGER.info(f"WZ User : [{uname}] Started!")
        except FloodWait as e:
            LOGGER.warning(f"User client FloodWait: Retrying in {e.value}s...")
            bot_loop.create_task(cls._retry_user(e.value))
        except Exception as e:
            LOGGER.error(f"Failed to start client from USER_SESSION_STRING. {e}")
            cls.IS_PREMIUM_USER = False
            cls.user = None

    @classmethod
    async def start_user(cls):
        if Config.USER_SESSION_STRING:
            LOGGER.info("Generating client from USER_SESSION_STRING")
            try:
                cls.user = cls.wztgClient(
                    "WZ-User",
                    session_string=Config.USER_SESSION_STRING,
                    sleep_threshold=60,
                    no_updates=True,
                )
                await cls.user.start()
                cls.IS_PREMIUM_USER = cls.user.me.is_premium
                if cls.IS_PREMIUM_USER:
                    cls.MAX_SPLIT_SIZE = 4194304000
                uname = cls.user.me.username or cls.user.me.first_name
                LOGGER.info(f"WZ User : [{uname}] Started!")
            except FloodWait as e:
                LOGGER.warning(
                    f"User client FloodWait: Retrying in {e.value}s (non-blocking)..."
                )
                bot_loop.create_task(cls._retry_user(e.value))
            except Exception as e:
                LOGGER.error(f"Failed to start client from USER_SESSION_STRING. {e}")
                cls.IS_PREMIUM_USER = False
                cls.user = None

    @classmethod
    async def stop(cls):
        async with cls._lock:
            clients = []
            if cls.bot:
                clients.append(cls.bot.stop())
                cls.bot = None
            if cls.user:
                clients.append(cls.user.stop())
                cls.user = None
            if cls.helper_bots:
                clients.extend(h_bot.stop() for h_bot in cls.helper_bots.values())
                cls.helper_bots = {}
            if cls.helper_users:
                clients.extend(h_user.stop() for h_user in cls.helper_users.values())
                cls.helper_users = {}
            if clients:
                await gather(*clients, return_exceptions=True)
            cls._connect_locks.clear()
            LOGGER.info("All Client(s) stopped")

    @classmethod
    async def reload(cls):
        async with cls._lock:
            await cls.bot.restart()
            if cls.user:
                await cls.user.restart()
            if cls.helper_bots:
                await gather(*[h_bot.restart() for h_bot in cls.helper_bots.values()])
            if cls.helper_users:
                await gather(
                    *[h_user.restart() for h_user in cls.helper_users.values()]
                )
            LOGGER.info("All Client(s) restarted")
