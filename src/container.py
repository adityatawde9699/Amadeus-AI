"""
Dependency Injection Container for Amadeus AI.

Wires up all services with their dependencies using dependency-injector.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, cast

from dependency_injector import containers, providers

from src.app.services.amadeus_service import AmadeusService
from src.app.services.messaging_service import MessagingService
from src.app.services.tool_registry import ToolRegistry
from src.core.config import get_settings
from src.infra.messaging.email_adapter import EmailAdapter
from src.infra.queue.manager import QueueManager


if TYPE_CHECKING:
    import redis.asyncio

    from src.app.services.goal_executor import GoalExecutor
    from src.app.services.notification_policy import OutputDeliveryPolicy
    from src.app.services.skills import SkillEngine
    from src.core.interfaces.repositories import IGoalRepository, ITaskRepository
    from src.infra.cache.cache_service import CacheService
    from src.infra.llm.router import LLMRouter
    from src.infra.search.search_router import SearchRouter
    from src.infra.tools.confirmation import ConfirmationCallback


logger = logging.getLogger(__name__)


# ── Builders and Factories (logic preserved to avoid circular imports) ────────


def _build_redis_client() -> redis.asyncio.Redis | None:
    import redis.asyncio as redis

    settings = get_settings()
    try:
        client: redis.Redis = redis.from_url(settings.REDIS_URL, decode_responses=False)
        logger.info("Redis cache client configured via container")
        return client
    except Exception as e:
        logger.exception("Failed to configure Redis client: %s", e)
        return None


def _build_cache_service(redis_client: redis.asyncio.Redis | None) -> CacheService:
    from src.infra.cache.cache_service import CacheService

    if not redis_client:
        logger.warning("Initializing CacheService in Local Zero-Dependency mode (in-memory dict).")
    return CacheService(redis=redis_client)


def _build_conversation_repo_factory() -> object:
    """Build a per-request conversation repository proxy.

    Returns a lightweight proxy that opens a fresh DB session for every
    repository method call, matching the _SessionProxy pattern used by
    the task/pomodoro tools.  This avoids holding a long-lived session
    inside the singleton AmadeusService.
    """
    from src.infra.persistence.database import get_session
    from src.infra.persistence.repositories.conversation_repository import (
        SQLConversationRepository,
    )

    class _ConversationRepoProxy:
        def __getattr__(self, method_name: str) -> object:
            async def _caller(*args: object, **kwargs: object) -> object:
                async with get_session() as session:
                    repo = SQLConversationRepository(session)
                    return await getattr(repo, method_name)(*args, **kwargs)

            return _caller

    return _ConversationRepoProxy()


def _build_goal_repo_factory() -> object:
    """Build a per-request goal repository proxy."""
    from src.infra.persistence.database import get_session
    from src.infra.persistence.repositories.goal_repository import (
        SQLAlchemyGoalRepository,
    )

    class _GoalRepoProxy:
        def __getattr__(self, method_name: str) -> object:
            async def _caller(*args: object, **kwargs: object) -> object:
                async with get_session() as session:
                    repo = SQLAlchemyGoalRepository(session)
                    return await getattr(repo, method_name)(*args, **kwargs)

            return _caller

    return _GoalRepoProxy()


def _build_tool_registry() -> ToolRegistry:
    registry = ToolRegistry()
    try:
        from src.infra.persistence.database import get_session
        from src.infra.persistence.repositories.note_repository import SQLAlchemyNoteRepository
        from src.infra.persistence.repositories.pomodoro_repository import (
            SQLAlchemyPomodoroRepository,
        )
        from src.infra.persistence.repositories.reminder_repository import (
            SQLAlchemyReminderRepository,
        )
        from src.infra.persistence.repositories.task_repository import SQLAlchemyTaskRepository
        from src.infra.tools.productivity_tools import (
            build_note_tools,
            build_pomodoro_tools,
            build_reminder_tools,
            build_task_tools,
        )

        class _SessionProxy:
            def __init__(self, repo_cls: type) -> None:
                self._repo_cls = repo_cls

            def __getattr__(self, method_name: str) -> object:
                async def _caller(*args: object, **kwargs: object) -> object:
                    async with get_session() as session:
                        repo = self._repo_cls(session)
                        return await getattr(repo, method_name)(*args, **kwargs)

                return _caller

        task_repo = _SessionProxy(SQLAlchemyTaskRepository)
        pomodoro_repo = _SessionProxy(SQLAlchemyPomodoroRepository)
        note_repo = _SessionProxy(SQLAlchemyNoteRepository)
        reminder_repo = _SessionProxy(SQLAlchemyReminderRepository)

        for t in build_task_tools(task_repo):  # type: ignore[arg-type]
            registry.register(t)
        for t in build_pomodoro_tools(pomodoro_repo):  # type: ignore[arg-type]
            registry.register(t)
        for t in build_note_tools(note_repo):  # type: ignore[arg-type]
            registry.register(t)
        for t in build_reminder_tools(reminder_repo):  # type: ignore[arg-type]
            registry.register(t)
        logger.info("Registered repository-injected tools (task, pomodoro, note, reminder)")
    except Exception as e:
        logger.exception("Error registering injected tools: %s", e)

    try:
        from src.infra.tools.filesystem_tools import build_filesystem_tools
        from src.infra.tools.info_tools import get_info_tools
        from src.infra.tools.monitor_tools import get_monitor_tools
        from src.infra.tools.network_tools import get_network_tools
        from src.infra.tools.system_tools import get_system_tools

        for tool in get_info_tools():
            registry.register(tool)
        for tool in get_system_tools():
            registry.register(tool)
        for tool in get_monitor_tools():
            registry.register(tool)
        for tool in get_network_tools():
            registry.register(tool)
        for tool in build_filesystem_tools():
            registry.register(tool)

        # Register developer/sandbox tools
        try:
            from src.infra.tools.developer_tools import get_developer_tools

            for tool in get_developer_tools():
                registry.register(tool)
        except Exception as e:
            logger.warning("Failed to register developer_tools: %s", e)

        # Register OS control tools (screenshot, open/close apps)
        try:
            from src.infra.tools.system_control_tools import get_system_control_tools

            for tool in get_system_control_tools():
                registry.register(tool)
        except Exception as e:
            logger.warning("Failed to register system_control_tools: %s", e)

        # Register workspace semantic search
        try:
            from src.infra.tools.workspace_tools import get_workspace_tools

            for tool in get_workspace_tools():
                registry.register(tool)
        except Exception as e:
            logger.warning("Failed to register workspace_tools: %s", e)

        # Register finance tools (stocks + crypto, keyless APIs)
        try:
            from src.infra.tools.finance_tools import get_finance_tools

            for tool in get_finance_tools():
                registry.register(tool)
        except Exception as e:
            logger.warning("Failed to register finance_tools: %s", e)

        # Register office tools (Windows/pywin32 only — no-op elsewhere)
        try:
            from src.infra.tools.office_tools import get_office_tools

            for tool in get_office_tools():
                registry.register(tool)
        except Exception as e:
            logger.warning("Failed to register office_tools: %s", e)

        # Register web_research and email tools
        try:
            from src.infra.search.search_router import SearchRouter
            from src.infra.tools.web_research_tools import build_web_research_tools

            # Build and initialize a search router for the tool
            _search_router = SearchRouter(
                tavily_api_key=getattr(get_settings(), "TAVILY_API_KEY", None),
            )

            for tool in build_web_research_tools(search_router=_search_router):
                registry.register(tool)
        except Exception as e:
            logger.warning("Failed to register web_research_tools: %s", e)

        # Email tools are opt-in (ENABLE_EMAIL) and need the [email] extra.
        if get_settings().ENABLE_EMAIL:
            try:
                from src.infra.tools.email_tools import get_email_tools

                for tool in get_email_tools():
                    registry.register(tool)
            except Exception as e:
                logger.warning("Failed to register email_tools: %s", e)
        else:
            logger.info("ENABLE_EMAIL disabled — email tools not registered")

        # Register agent tools with dependencies
        try:
            from src.infra.tools.agent_tools import build_agent_tools

            # Since TurbovecMemoryService requires no args to instantiate its wrapper
            from src.infra.turbovec_memory import TurbovecMemoryService

            memory_service = TurbovecMemoryService()

            # Use the global _build_goal_repo_factory and cast them to appease typecheckers
            from typing import cast

            goal_repo_proxy = cast("IGoalRepository", _build_goal_repo_factory())
            task_repo_proxy = cast("ITaskRepository", task_repo)

            # LLM generate for decompose_goal
            async def _llm_generate(prompt: str) -> str:
                # Use global function directly, avoiding self-import
                svc = get_amadeus_service()
                llm = svc._make_llm_generate()
                if llm:
                    return await llm(prompt)
                return ""

            # Background dispatch
            async def _dispatch_bg(prompt: str) -> None:
                from src.core.domain.context import RequestContext
                from src.core.domain.models import PermissionProfile

                svc = get_amadeus_service()
                # Least privilege: agent-scheduled background work runs at STANDARD.
                context = RequestContext(
                    request_id="bg-task",
                    session_id="background",
                    user_id="system",
                    permissions=PermissionProfile.STANDARD,
                )
                await svc.handle_background_event(prompt, context=context)

            # Durable scheduling: persist a row that the scheduler sweeper runs.
            async def _schedule_task(prompt: str, session_id: str, minutes: float) -> int:
                from src.runtime.scheduler import enqueue_task

                return await enqueue_task(prompt, session_id or "background", delay_minutes=minutes)

            # Durable long-horizon goal execution (Phase 2).
            async def _execute_goal(goal_id: int) -> str:
                return await get_goal_executor().start_goal(goal_id)

            for tool in build_agent_tools(
                memory_service=memory_service,
                goal_repository=goal_repo_proxy,
                task_repository=task_repo_proxy,
                tool_registry=registry,
                llm_generate=_llm_generate,
                dispatch_background_event=_dispatch_bg,
                schedule_task=_schedule_task,
                execute_goal_fn=_execute_goal,
            ):
                registry.register(tool)
        except Exception as e:
            logger.warning("Failed to register agent_tools: %s", e)

        logger.info("Tool registry initialized with %d tools", len(registry))

        # ── Plugin Discovery (opt-in) ──────────────────────────────────
        # Auto-importing arbitrary .py files from plugins/ is code execution at
        # startup, so it is disabled by default. Enable explicitly with
        # ENABLE_PLUGINS=true once plugins are trusted/reviewed.
        try:
            settings = get_settings()
            if settings.ENABLE_PLUGINS:
                plugins_dir = settings.BASE_DIR / "plugins"
                if plugins_dir.exists():
                    plugin_count = registry.discover_plugins(plugins_dir)
                    if plugin_count > 0:
                        logger.info("Discovered %d tools from plugins directory", plugin_count)
            else:
                logger.info("ENABLE_PLUGINS disabled — skipping plugin auto-discovery")
        except Exception as e:
            logger.warning("Failed to discover plugins: %s", e)

    except Exception as e:
        logger.exception("Error initializing tool registry: %s", e)
    return registry


def _build_llm_router() -> LLMRouter:
    # NOTE: GeminiAdapter is imported inside the GEMINI_API_KEY check below —
    # importing it pulls google.genai (~62MB RSS), which LOCAL_ONLY_MODE must avoid.
    from src.infra.llm.router import LLMRouter

    settings = get_settings()

    groq_adapter = None
    if settings.GROQ_API_KEY:
        try:
            import groq as _groq_pkg  # noqa: F401 — availability check

            from src.infra.llm.groq_adapter import GroqAdapter

            groq_adapter = GroqAdapter(api_key=settings.GROQ_API_KEY)
        except ImportError:
            logger.warning(
                "groq package is not installed — GroqAdapter disabled. "
                "Run: pip install groq  (or remove GROQ_API_KEY to silence this warning)"
            )
        except Exception as e:
            logger.warning("Failed to configure GroqAdapter: %s", type(e).__name__)

    gemini_adapter = None
    if settings.GEMINI_API_KEY:
        try:
            from src.infra.llm.gemini_adapter import GeminiAdapter

            gemini_adapter = GeminiAdapter(api_key=settings.GEMINI_API_KEY)
        except Exception as e:
            logger.warning("Failed to configure GeminiAdapter: %s", type(e).__name__)

    llama_cpp_adapter = None
    # Resolve GGUF path: SLM_MODEL_PATH > Model/<filename> > auto-download
    try:
        from src.infra.model_manager import ModelManager

        mm = ModelManager(settings)
        resolved_gguf = mm.resolve_gguf_model()
    except Exception as e:
        logger.warning("ModelManager GGUF resolution failed: %s", e)
        resolved_gguf = Path(settings.SLM_MODEL_PATH) if settings.SLM_MODEL_PATH else None

    if resolved_gguf and resolved_gguf.exists():
        try:
            from src.infra.llm.llama_cpp_adapter import LlamaCppAdapter

            llama_cpp_adapter = LlamaCppAdapter(
                model_path=str(resolved_gguf),
                threads=settings.SLM_THREADS,
                context_length=settings.SLM_CTX_SIZE,
                quantize_kv_4bit=settings.SLM_QUANTIZE_KV_4BIT,
                n_gpu_layers=settings.SLM_N_GPU_LAYERS,
                main_gpu=settings.SLM_MAIN_GPU,
            )
        except Exception as e:
            logger.exception("Failed to configure LlamaCppAdapter: %s", e)
    else:
        logger.info("No GGUF model available — LlamaCpp disabled.")

    return LLMRouter(
        llama_cpp=llama_cpp_adapter,
        groq=groq_adapter,
        gemini=gemini_adapter,
        redis_url=getattr(settings, "REDIS_URL", None),
        local_only_mode=settings.LOCAL_ONLY_MODE,
    )


def _build_search_router() -> SearchRouter:
    from src.infra.search.search_router import SearchRouter

    settings = get_settings()
    return SearchRouter(
        tavily_api_key=getattr(settings, "TAVILY_API_KEY", None),
    )


# ── AMASPACE workspace persistence ────────────────────────────────────────────


def _build_workspace_manager() -> object:
    from src.infra.workspace.workspace_manager import WorkspaceManager

    settings = get_settings()
    manager = WorkspaceManager(
        settings.amaspace_root,
        enforce_containment=settings.WORKSPACE_ENFORCE_CONTAINMENT,
    )
    manager.ensure_layout()
    return manager


def _build_artifact_registry(workspace: object) -> object:
    from src.infra.workspace.artifact_registry import ArtifactRegistry

    return ArtifactRegistry(workspace.root / ".index")  # type: ignore[attr-defined]


def _build_storage_service(workspace: object, registry: object) -> object:
    from src.infra.workspace.storage_service import StorageService

    return StorageService(workspace, registry)  # type: ignore[arg-type]


def _build_output_policy(storage_service: object) -> object:
    from src.app.services.notification_policy import OutputDeliveryPolicy

    return OutputDeliveryPolicy(storage_service, get_settings())  # type: ignore[arg-type]


# ── Research engine ───────────────────────────────────────────────────────────


def _build_research_orchestrator(search_router: object, storage_service: object) -> object:
    from src.research.collector import InformationCollector
    from src.research.orchestrator import ResearchOrchestrator
    from src.research.planner import QueryPlanner
    from src.research.storage import ResearchStorage
    from src.research.synthesizer import KnowledgeSynthesizer
    from src.research.validator import SourceValidator

    settings = get_settings()

    # LLM closure (planner + synthesizer). None if no router → heuristic fallback.
    llm_generate = None
    try:
        router = get_llm_router()
    except Exception:
        router = None

    if router is not None:

        async def llm_generate(
            prompt: str, complexity: str = "high", structured: bool = False
        ) -> str:
            text, _ = await router.generate(prompt, complexity=complexity, structured=structured)
            return text

    planner = QueryPlanner(llm_generate, max_subtopics=settings.RESEARCH_MAX_SUBTOPICS)
    collector = InformationCollector(
        search_router,  # type: ignore[arg-type]
        max_sources_per_question=settings.RESEARCH_MAX_SOURCES_PER_QUESTION,
        fetch_timeout=settings.RESEARCH_FETCH_TIMEOUT,
        max_fetch_pages=settings.RESEARCH_MAX_FETCH_PAGES,
    )
    validator = SourceValidator()
    synthesizer = KnowledgeSynthesizer(llm_generate)
    research_storage = ResearchStorage(storage_service)  # type: ignore[arg-type]

    return ResearchOrchestrator(
        planner=planner,
        collector=collector,
        validator=validator,
        synthesizer=synthesizer,
        storage=research_storage,
    )


def _build_command_router(research_orchestrator: object) -> object:
    from src.app.services.command_router import CommandRouter

    settings = get_settings()

    def _skill_commands() -> object | None:
        # Resolved lazily: building AmadeusService (and its model router) must
        # not happen just because the command router was created.
        engine = get_skill_engine()
        return engine.commands if engine is not None else None

    return CommandRouter(
        research_orchestrator,  # type: ignore[arg-type]
        forward_progress=settings.RESEARCH_PROGRESS_NOTIFICATIONS,
        skill_commands=_skill_commands,
    )


def _build_amadeus_service(**kwargs: object) -> AmadeusService:
    """Construct AmadeusService and attach the Agent Skills engine.

    Skills are attached here (not in AmadeusService.__init__) so the service
    stays constructible in isolation; a skill-engine failure disables skills
    instead of preventing startup.
    """
    service = AmadeusService(**kwargs)  # type: ignore[arg-type]
    settings = get_settings()
    if settings.ENABLE_SKILLS:
        try:
            from src.app.services.skills import build_skill_engine

            engine = build_skill_engine(
                settings,
                service.tool_registry,
                graph=service.graph,
                tool_executor=service.tool_executor,
                # Share the IntentRouter's MiniLM instead of loading a second copy.
                embedder_provider=service._intent_router.embedder,
            )
            service.attach_skill_engine(engine)
            logger.info(
                "Agent Skills ready: %d skill(s), %d runnable",
                len(engine.registry.list()),
                len(engine.registry.catalog()),
            )
        except Exception:
            logger.exception("Agent Skills failed to initialise — skills disabled")
    else:
        logger.info("ENABLE_SKILLS disabled — Agent Skills off")
    return service


# =============================================================================
# DEPENDENCY INJECTOR CONTAINER
# =============================================================================


class Container(containers.DeclarativeContainer):
    """IoC container of application dependencies."""

    wiring_config = containers.WiringConfiguration(
        modules=[
            "src.api.routes.chat",
            "src.api.routes.confirm",
            "src.api.routes.health",
            "src.api.routes.llm",
            "src.api.routes.messaging",
            "src.api.routes.tasks",
        ]
    )

    config = providers.Configuration()
    settings = providers.Factory(get_settings)

    redis_client = providers.Singleton(_build_redis_client)
    cache_service = providers.Singleton(_build_cache_service, redis_client=redis_client)

    tool_registry = providers.Singleton(_build_tool_registry)

    conversation_repo = providers.Singleton(_build_conversation_repo_factory)
    goal_repo = providers.Singleton(_build_goal_repo_factory)

    # llm_router and search_router must be declared BEFORE amadeus_service
    # so dependency-injector can resolve them as constructor arguments.
    llm_router = providers.Singleton(_build_llm_router)
    search_router = providers.Singleton(_build_search_router)

    # AMASPACE workspace persistence (Tasks 3 & 4)
    workspace_manager = providers.Singleton(_build_workspace_manager)
    artifact_registry = providers.Singleton(_build_artifact_registry, workspace=workspace_manager)
    storage_service = providers.Singleton(
        _build_storage_service,
        workspace=workspace_manager,
        registry=artifact_registry,
    )
    output_policy = providers.Singleton(_build_output_policy, storage_service=storage_service)

    # Research engine (Task 2) + command-and-control router (Task 1)
    research_orchestrator = providers.Singleton(
        _build_research_orchestrator,
        search_router=search_router,
        storage_service=storage_service,
    )
    command_router = providers.Singleton(
        _build_command_router, research_orchestrator=research_orchestrator
    )

    queue_manager = providers.Singleton(QueueManager)
    email_adapter = providers.Singleton(EmailAdapter)
    messaging_service = providers.Singleton(
        MessagingService,
        email_adapter=email_adapter,
    )

    amadeus_service = providers.Singleton(
        _build_amadeus_service,
        settings=settings,
        tool_registry=tool_registry,
        cache_service=cache_service,
        conversation_repo=conversation_repo,
        goal_repository=goal_repo,
        llm_router=llm_router,
    )


# =============================================================================
# GLOBAL BRIDGES (Backward Compatibility)
# =============================================================================


def get_amadeus_service() -> AmadeusService:
    return global_container.amadeus_service()


def get_skill_engine() -> SkillEngine | None:
    """The Agent Skills engine, or None when skills are disabled."""
    return get_amadeus_service().skill_engine


def get_tool_registry() -> ToolRegistry:
    return global_container.tool_registry()


def get_redis_client() -> redis.asyncio.Redis | None:
    return global_container.redis_client()


def get_cache_service() -> CacheService:
    return global_container.cache_service()


def get_llm_router() -> LLMRouter:
    return global_container.llm_router()


def get_search_router() -> SearchRouter:
    return global_container.search_router()


def get_storage_service() -> object:
    return global_container.storage_service()


def get_workspace_manager() -> object:
    return global_container.workspace_manager()


def get_output_policy() -> OutputDeliveryPolicy:
    return cast("OutputDeliveryPolicy", global_container.output_policy())


def get_research_orchestrator() -> object:
    return global_container.research_orchestrator()


def get_command_router() -> object:
    return global_container.command_router()


def get_queue_manager() -> QueueManager:
    return global_container.queue_manager()


def get_messaging_service() -> MessagingService:
    return global_container.messaging_service()


_goal_executor: GoalExecutor | None = None


def get_goal_executor() -> GoalExecutor:
    """Lazily build the singleton :class:`GoalExecutor` (Phase 2).

    Wired to the live agent graph: each goal step is dispatched through
    ``AmadeusGraph.ainvoke`` on its own ``thread_id`` (so the checkpointer can
    resume it), and decomposition reuses the orchestrator's ``_decompose``.
    """
    global _goal_executor
    if _goal_executor is not None:
        return _goal_executor

    from typing import cast

    from src.app.services.goal_executor import GoalExecutor

    async def _run_subtask(subtask: str, thread_id: str, expert: str | None) -> str:
        from src.core.domain.context import RequestContext
        from src.core.domain.models import PermissionProfile

        svc = get_amadeus_service()
        # Least privilege: durable goal steps run at STANDARD (background origin).
        ctx = RequestContext(
            request_id="goal-step",
            session_id=thread_id,
            user_id="system",
            permissions=PermissionProfile.STANDARD,
        )
        intent = "expert" if (expert and expert != "generalist") else "conversational"
        result = await svc.graph.ainvoke(
            task=subtask,
            context=ctx,
            routing_intent=intent,
            routing_target=expert or "",
        )
        return result.final_answer or result.error or ""

    async def _decompose(goal_text: str, max_steps: int) -> list[dict]:
        svc = get_amadeus_service()
        # Reuse the orchestrator's decomposition (returns [{expert, subtask}]).
        return await svc.graph._decompose(goal_text, max_steps)

    _goal_executor = GoalExecutor(
        goal_repository=cast("IGoalRepository", _build_goal_repo_factory()),
        run_subtask=_run_subtask,
        decompose=_decompose,
    )
    return _goal_executor


def inject_confirmation_callback(confirmation_callback: ConfirmationCallback) -> None:
    service = get_amadeus_service()
    service.tool_executor.confirmation_callback = confirmation_callback
    logger.info("ConfirmationCallback injected into ToolExecutor")


async def shutdown_services() -> None:
    """Clean up container resources on shutdown."""
    logger.info("Shutting down resources...")

    # Cleanly shut down the LangGraph agent checkpointer
    try:
        amadeus = global_container.amadeus_service()
        await amadeus.shutdown()
    except Exception:
        logger.debug("AmadeusService shutdown skipped (not initialized)")

    redis_cli = global_container.redis_client()
    if redis_cli:
        await redis_cli.aclose()

    global_container.shutdown_resources()
    logger.info("Dependencies shut down complete")


global_container = Container()
