from __future__ import annotations

import asyncio
import logging
import signal
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

from trellis.core_actions import Decisions, PostgresActionLog
from trellis.core_api import ApiTrellis
from trellis.core_assembler import Assembler, constitution_lines
from trellis.core_config import Settings
from trellis.core_history import PostgresConversationHistory
from trellis.core_meta_tool import RuleDecisions, meta_tools, rules_waiting
from trellis.core_onboarding import ONBOARDING_SYSTEM, needs_onboarding, onboarding_tools
from trellis.core_model import ModelConnector
from trellis.core_oracle import Oracle
from trellis.infra_anthropic import AnthropicConnector
from trellis.core_registry import TrellisRegistry
from trellis.core_summariser import make_summariser
from trellis.core_clock import Clock
from trellis.core_telegram import TelegramTrellis, make_transcriber
from trellis.core_watcher import (
    PATTERN_RESPONSE_TOOL,
    PostgresWatcherRepository,
    Watcher,
    WatcherDiscovery,
    handle_pattern_response,
)
from trellis.infra_embeddings import LocalEmbedder
from trellis.infra_memory import MemoryIndex
from trellis.infra_search import DEFAULT_NEWS_FEEDS, NewsFeeds, SearchGateway
from trellis.infra_postgres import PostgresDatabase
from trellis.core_profile import (
    CurrentContextService,
    LineGuard,
    PostgresCurrentContextRepository,
    PostgresPreferencesRepository,
    PostgresUserProfileRepository,
    UserProfileService,
)

# Second brain domain — the product. Training and learn are future modules;
# their files exist but are not registered until rebuilt on the lean architecture.
from trellis.domain_focus_claude import BrainDumpClaude
from trellis.domain_focus_repo import (
    PostgresCaptureRepository,
    PostgresEffortRepository,
    PostgresGoalRepository,
    PostgresReminderRepository,
    PostgresTaskRepository,
)
from trellis.domain_focus_service import (
    BrainDumpService,
    CaptureService,
    EffortService,
    GoalService,
    ReminderService,
    TaskService,
)
from trellis.domain_focus_tool import (
    ADD_GOAL_TOOL, handle_add_goal,
    BRAIN_DUMP_TOOL, handle_brain_dump,
    RECALL_TOOL, handle_recall,
    FOCUS_ROOMS,
    FOCUS_SIGNALS,
    focus_context_loader,
    focus_snapshot,
    focus_tools,
)

# Sense domain — Mind / wellbeing tracking (mood, energy, meds, sleep, period) +
# the reading of Garmin health/readiness. The monitoring side.
from trellis.domain_learn_repo import PostgresLearnRepository
from trellis.domain_learn_service import LearnService
from trellis.domain_learn_tool import (
    LEARN_ROOMS,
    LEARN_SIGNALS,
    learn_context_loader,
    learn_tools,
)
from trellis.domain_sense_repo import PostgresStateRepository
from trellis.domain_sense_service import SenseService
from trellis.domain_sense_tool import (
    SENSE_ROOMS,
    SENSE_SIGNALS,
    sense_context_loader,
    sense_snapshot,
    sense_tools,
)

# Move domain — lean running coach (Claude + tools; coaching happens in the turn).
from trellis.infra_garmin import (
    DirectGarminSyncClient,
    GarminActivityReader,
    GarminDirectService,
    GarminSession,
    GarminSyncService,
    PostgresGarminConnectionRepository,
)
from trellis.infra_tracking import PostgresHealthRepository
from trellis.domain_move_repo import PostgresMoveRepository
from trellis.domain_move_service import MoveService
from trellis.domain_move_tool import (
    MOVE_ROOMS,
    MOVE_SIGNALS,
    PlanDecisions,
    move_context_loader,
    move_snapshot,
    move_tools,
)


# --- Permanent context loaders --------------------------------------------

def _profile_loader(svc: UserProfileService):
    def loader(user_id: UUID, now: datetime) -> str | None:
        profile = svc.get(user_id)
        if not profile or profile.is_empty():
            return None
        return f"[User profile]\n{profile.for_coach()}"
    return loader


def _current_context_loader(svc: CurrentContextService):
    def loader(user_id: UUID, now: datetime) -> str | None:
        entries = svc.live(user_id, now.date())
        if entries:
            return "[Live — their words]\n" + "\n".join(
                f"{e.said_on.strftime('%-d %b')}: {e.text}" for e in entries)
        # Nothing live: their life moved on and this slot went dark — surface
        # it so a natural moment refills it (never nag).
        return ("[Live — their words] empty — ask what's live in their life "
                "when a natural moment comes.")
    return loader


# --- Main -----------------------------------------------------------------

def build_model(settings: Settings) -> ModelConnector:
    """The ONE place a model provider is chosen — conversation, brain-dump
    synthesis, Watcher discovery and the summary fallback all receive this.
    Everything above it speaks core_model and cannot tell providers apart."""
    if settings.model_provider == "anthropic":
        return AnthropicConnector.from_key(
            settings.anthropic_api_key, settings.anthropic_model, settings.small_model)
    raise ValueError(f"no connector for model provider {settings.model_provider!r}")


def build_watcher(
    database: PostgresDatabase,
    settings: Settings,
    model: ModelConnector,
    *,
    memory: MemoryIndex | None = None,
    history: PostgresConversationHistory | None = None,
) -> Watcher:
    """The ONE way to construct the Watcher, fully wired. A missing dep here
    doesn't error — it reads as a failed verification (10 Aug), so partial
    hand-wiring is banned. Pass shared instances to reuse them; omitted deps
    are built fresh (repos are stateless wrappers, duplicates are harmless)."""
    return Watcher(
        PostgresWatcherRepository(database),
        WatcherDiscovery(model),
        state_repo=PostgresStateRepository(database),
        health_repo=PostgresHealthRepository(database),
        run_repo=PostgresMoveRepository(database, settings.timezone),
        tz=settings.timezone,
        task_repo=PostgresTaskRepository(database),
        capture_repo=PostgresCaptureRepository(database),
        effort_repo=PostgresEffortRepository(database),
        memory=memory if memory is not None else MemoryIndex(database, LocalEmbedder()),
        history=history if history is not None
        else PostgresConversationHistory(database, settings.timezone),
    )


@dataclass
class Wiring:
    """Everything main() needs from the assembled app."""
    assembler: Any
    reminder_service: Any
    move_service: Any
    watcher: Any
    history: Any
    memory: Any
    transcriber: Any
    garmin_sync: Any
    decisions: Any          # what is waiting for their press, and what a press does (PlanDecisions)
    task_service: Any = None
    news_feeds: Any = None  # the outlets' feeds — main() warms them so the first news search doesn't wait
    preferences: Any = None  # the preference rows — /prefs and /pref
    context_service: Any = None  # life-context lines — /brain lists and removes them


def wire(settings: Settings, database: PostgresDatabase, model: ModelConnector, clock=None) -> Wiring:
    """The whole app, assembled — houses, tools, context, the conversation
    engine — from settings, a migrated database and a model. main() runs it
    behind Telegram; the evaluation harness runs the SAME wiring behind a
    scripted or real model, so what is evaluated is what is deployed."""
    brain_dump_claude = BrainDumpClaude(model)

    # Embeddings — semantic memory, LOCAL (fastembed/bge-small). No key, no
    # network, no rate limits — always constructed. The model loads lazily on
    # first embed; any runtime failure degrades gracefully (embed returns None ->
    # NULL embedding, recall reports unavailable), nothing crashes.
    embedder = LocalEmbedder()

    # Web search — read-only window on the outside world. Always constructed:
    # pubmed/scholar/trials and the outlets' own news feeds need no key, so even
    # a bare install can cite real papers and read the wires on day one. The
    # feeds are ranked against the query by the same local embedder.
    news_feeds = NewsFeeds(settings.news_feeds or DEFAULT_NEWS_FEEDS, embedder=embedder)
    web_search = SearchGateway(settings.tavily_api_key, settings.guardian_api_key, feeds=news_feeds)

    # The one Trellis-wide meaning index — every domain files cards here and
    # recall searches across the lot.
    memory = MemoryIndex(database, embedder)

    # Summaries: Groq (free) when configured, Anthropic Haiku as fallback —
    # a retired Groq model degrades to Haiku instead of silently stopping.
    transcriber = None
    groq_client = None
    if settings.groq_api_key:
        from groq import Groq as GroqClient
        groq_client = GroqClient(api_key=settings.groq_api_key)
        transcriber = make_transcriber(groq_client)
    summariser = make_summariser(groq_client, fallback=model)

    history = PostgresConversationHistory(database, settings.timezone)
    preferences_repository = PostgresPreferencesRepository(database)

    # --- Permanent context services ---
    profile_service = UserProfileService(PostgresUserProfileRepository(database))
    # Shape control for what the model writes into always-loaded slots: a word
    # limit, and a near-repeat warning against their rows and the constitution.
    line_guard = LineGuard(embedder, reference=constitution_lines())
    context_service = CurrentContextService(PostgresCurrentContextRepository(database), line_guard)

    # --- Second brain domain services ---
    capture_repo = PostgresCaptureRepository(database)
    effort_repo = PostgresEffortRepository(database)
    task_repo = PostgresTaskRepository(database)
    reminder_repo = PostgresReminderRepository(database)
    goal_repo = PostgresGoalRepository(database)
    state_repo = PostgresStateRepository(database)

    move_repo = PostgresMoveRepository(database, settings.timezone)
    health_reader = PostgresHealthRepository(database)

    # No projection is wired (the Obsidian vault was retired 2 Dec 2026). Every
    # service keeps its optional `projection` seam, so a future view — a web
    # front end, a vault again — plugs in here without the houses changing.
    capture_service = CaptureService(capture_repo, memory=memory)
    effort_service = EffortService(effort_repo, memory=memory)
    task_service = TaskService(task_repo, settings.timezone, memory=memory)
    reminder_service = ReminderService(reminder_repo, settings.timezone)
    goal_service = GoalService(goal_repo)
    learn_service = LearnService(
        PostgresLearnRepository(database), settings.timezone, sources=web_search,
        memory=memory,   # map pieces are recallable by meaning: the past reaches today's story
    )

    def _dump_hints(uid) -> str | None:
        bits = []
        try:
            efforts = [e.title for e in effort_service.list_all(uid)]
            if efforts:
                bits.append("efforts: " + ", ".join(efforts[:10]))
        except Exception:
            logging.getLogger(__name__).warning("dump hints: efforts failed", exc_info=True)
        try:
            threads = [th.title for th in learn_service.list_threads(uid)]
            if threads:
                bits.append("learning threads: " + ", ".join(threads[:10]))
        except Exception:
            logging.getLogger(__name__).warning("dump hints: threads failed", exc_info=True)
        return "; ".join(bits) or None

    brain_dump_service = BrainDumpService(
        capture_repo, task_repo, brain_dump_claude, settings.timezone,
        memory=memory, hints_provider=_dump_hints,
    )

    # --- Move domain (reads goals from the second brain; stores its own plan) ---
    # Garmin push (workouts -> watch) + recent-run read + data sync, all through ONE
    # in-process session holder. Gated on the secret key (to decrypt the stored
    # token). Absent -> the coach still plans; the Garmin tools just say "connect first".
    #
    # --- Sense domain (Mind / wellbeing tracking + reads Garmin health) ---
    sense_service = SenseService(state_repo, settings.timezone, health_reader=health_reader)

    garmin_push = None
    garmin_read = None
    garmin_sync = None
    if settings.trellis_secret_key.strip():
        garmin_connections = PostgresGarminConnectionRepository(database, settings.trellis_secret_key)
        garmin_session = GarminSession(garmin_connections)
        garmin_push = GarminDirectService(garmin_session)
        garmin_client = DirectGarminSyncClient(garmin_session)
        garmin_read = GarminActivityReader(garmin_client)
        garmin_sync = GarminSyncService(
            connection_repository=garmin_connections,
            health_repository=health_reader,
            client=garmin_client,
        )

    move_service = MoveService(
        move_repo,
        goal_service,
        settings.timezone,
        garmin_push=garmin_push,
        garmin_read=garmin_read,
        garmin_sync=garmin_sync,
        health_repo=health_reader,
    )

    # --- Registry ---
    # Register ALL domains before constructing Assembler.
    # The router snapshots signals at Assembler init — domains added after are invisible.
    registry = TrellisRegistry()

    registry.add_domain(
        "focus",
        focus_context_loader(task_service, goal_service, effort_service),
        focus_tools(
            task_service=task_service,
            goal_service=goal_service,
            capture_service=capture_service,
            effort_service=effort_service,
            reminder_service=reminder_service,
            sense_service=sense_service,
            web_search=web_search,
            tz=settings.timezone,
        ),
        FOCUS_SIGNALS,
        rooms=FOCUS_ROOMS,
    )

    registry.add_domain(
        "sense",
        sense_context_loader(sense_service, settings.timezone),
        sense_tools(sense_service, settings.timezone),
        SENSE_SIGNALS,
        rooms=SENSE_ROOMS,
    )

    registry.add_domain(
        "learn",
        learn_context_loader(learn_service),
        learn_tools(learn_service),
        LEARN_SIGNALS,
        rooms=LEARN_ROOMS,
    )

    registry.add_domain(
        "move",
        move_context_loader(move_service, goal_service),
        move_tools(move_service, sense_service),
        MOVE_SIGNALS,
        rooms=MOVE_ROOMS,
    )

    oracle = Oracle(model)

    # --- The Watcher (the big brain's slow mind) ---
    # Discovery is the ONLY source of hypotheses — nothing is planted here.
    watcher = build_watcher(database, settings, model, memory=memory, history=history)

    # Always-available tools — offered every turn regardless of the routed domain.
    always_tools = [
        (
            BRAIN_DUMP_TOOL,
            lambda uid, inp, now: handle_brain_dump(
                uid, inp, now, brain_dump_service=brain_dump_service,
                tz=settings.timezone,
            ),
        ),
        *meta_tools(context_service, preferences_repository, guard=line_guard),
        (
            PATTERN_RESPONSE_TOOL,
            lambda uid, inp, now: handle_pattern_response(uid, inp, now, watcher=watcher),
        ),
    ]
    # Recall is Trellis-wide, so it's always available (like brain_dump).
    always_tools.append((
        RECALL_TOOL,
        lambda uid, inp, now: handle_recall(uid, inp, now, memory=memory, history=history,
                                            tz=settings.timezone),
    ))

    assembler = Assembler(
        clock=clock,
        timezone=settings.timezone,
        oracle=oracle,
        registry=registry,
        history=history,
        permanent=[
            ("profile", _profile_loader(profile_service)),
            ("current_context", _current_context_loader(context_service)),
            ("snapshot", focus_snapshot(task_service, reminder_service, goal_service)),
            ("sense_snapshot", sense_snapshot(sense_service)),
            ("move_snapshot", move_snapshot(move_service)),
            ("rules_waiting", rules_waiting(preferences_repository)),
        ],
        always_tools=always_tools,
        intelligence=("watcher", watcher.intelligence_context),
        summariser=summariser,
        default_domain="focus",
        embedder=embedder,
        preferences=preferences_repository,
        action_log=lambda uid: PostgresActionLog(database, uid),
        onboarding_check=lambda uid: needs_onboarding(profile_service, uid),
        onboarding_system=ONBOARDING_SYSTEM,
        onboarding_tools=[
            *onboarding_tools(profile_service),
            (
                BRAIN_DUMP_TOOL,
                lambda uid, inp, now: handle_brain_dump(
                    uid, inp, now, brain_dump_service=brain_dump_service,
                    tz=settings.timezone,
                ),
            ),
            (
                ADD_GOAL_TOOL,
                lambda uid, inp, now: handle_add_goal(uid, inp, now, goal_service=goal_service),
            ),
        ],
    )

    return Wiring(assembler=assembler, reminder_service=reminder_service, move_service=move_service,
                  watcher=watcher, history=history, memory=memory, transcriber=transcriber,
                  garmin_sync=garmin_sync, task_service=task_service, news_feeds=news_feeds,
                  preferences=preferences_repository, context_service=context_service,
                  decisions=Decisions(
                      PlanDecisions(move_service, action_log=lambda uid: PostgresActionLog(database, uid),
                                    history=history),
                      RuleDecisions(preferences_repository, action_log=lambda uid: PostgresActionLog(database, uid),
                                    history=history)))


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    settings = Settings.from_env()
    settings.validate()
    if not settings.telegram_allowed_users:
        logging.getLogger(__name__).warning(
            "TELEGRAM_ALLOWED_USERS is empty: nobody can use this bot. Send it "
            "/start to learn your Telegram id, add it to .env, and restart.")

    database = PostgresDatabase(settings.database_url)
    database.migrate(Path(__file__).with_name("migrations"))

    w = wire(settings, database, build_model(settings))
    garmin_sync, move_service, watcher = w.garmin_sync, w.move_service, w.watcher

    # Background Garmin refresh (every 6h — see core_clock) — keeps each
    # connected user's health/readiness and recent runs current without them
    # asking. Same path as the on-demand sync_garmin tool. Only wired when
    # Garmin sync is configured. Not-connected is expected (debug); anything
    # else is a real failure and must be VISIBLE (warning).
    background_garmin_sync = None
    if garmin_sync is not None:
        def background_garmin_sync() -> None:
            now = datetime.now(timezone.utc)
            for uid, _telegram_id in database.list_users():
                try:
                    move_service.sync_garmin(uid, now=now, days=3)
                except RuntimeError:
                    logging.getLogger("trellis.core_main").debug(
                        "garmin sync skipped for %s (not connected)", uid
                    )
                except Exception:
                    logging.getLogger("trellis.core_main").warning(
                        "garmin sync failed for %s", uid, exc_info=True
                    )

    if w.news_feeds is not None:
        w.news_feeds.warm()
    # What runs on the clock belongs to no door: reminders and check-ins, the
    # Garmin refresh, the Watcher's tick, one turn at a time.
    clock = Clock(
        database,
        w.assembler,
        w.reminder_service,
        garmin_sync=background_garmin_sync,
        watcher_tick=lambda: [
            watcher.tick(uid, datetime.now(timezone.utc))
            for uid, _tg in database.list_users()
        ],
    )
    # The doors. Each is opened only if it is configured: Telegram by its bot
    # token, the app's door by its own token. Either alone, or both.
    telegram = TelegramTrellis(
        settings,
        database,
        w.assembler,
        w.reminder_service,
        clock=clock,
        tasks=w.task_service,
        preferences=w.preferences,
        context=w.context_service,
        athlete=w.move_service,
        transcriber=w.transcriber,
        memory=w.memory,
        message_log=w.history,
        decisions=w.decisions,
    ) if settings.telegram_bot_token else None
    api = ApiTrellis(settings, database, w.assembler, clock,
                     decisions=w.decisions, history=w.history) if settings.api_token else None
    # Reminders and check-ins go out through Telegram while it is open: the
    # app's door cannot deliver yet (it answers; it does not call).
    asyncio.run(run([door for door in (telegram, api) if door is not None], clock, delivers=telegram))


async def run(doors: list, clock: Clock, *, delivers=None, stop: asyncio.Event | None = None) -> None:
    """Trellis, running: open each door, start the clock, wait to be told to
    stop, then close everything in turn. Start-up owns this — no door does —
    so Trellis runs the same whichever doors are open. A door that cannot open
    stops the start: half a Trellis is not started quietly."""
    log = logging.getLogger(__name__)
    stop = stop or asyncio.Event()
    loop = asyncio.get_running_loop()
    signals = []
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGABRT):
        try:
            loop.add_signal_handler(sig, stop.set)
            signals.append(sig)
        except (NotImplementedError, RuntimeError, ValueError):
            pass                                  # no signals here (not the main thread): `stop` is the way
    opened = []
    try:
        for door in doors:
            await door.open()
            opened.append(door)
        clock.start(delivers)
        log.info("Trellis is running: %s", ", ".join(type(door).__name__ for door in opened) or "no door")
        await stop.wait()
    finally:
        await clock.stop()
        for door in reversed(opened):
            try:
                await door.close()
            except Exception:
                log.warning("a door did not close cleanly", exc_info=True)
        for sig in signals:
            loop.remove_signal_handler(sig)


if __name__ == "__main__":
    main()
