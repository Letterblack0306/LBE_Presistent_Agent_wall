"""Provider registry for replaceable reasoning backends.

Provider metadata describes transport/model capabilities only. It never grants
workspace permissions, guard authority, validation authority, or completion
truth.

Reference-derived design boundary:
- Cline SDK package separation:
  cline/cline@9a2512bb9835869d74774da99708a7f9d80b0fe8
  sdk/packages/README.md
- OpenCode registry separation:
  anomalyco/opencode@ebb7b76eca82342642c78645109e865614533827
  packages/opencode/src/tool/registry.ts

Those references inform composition only. LBE remains the authority owner.
"""
from __future__ import annotations

from dataclasses import dataclass
from importlib import import_module
from typing import Callable, Mapping

from .coding_reasoning_provider import ToolAwareOpenAICompatibleReasoningBackend
from .first_party_reasoning_provider import (
    AnthropicReasoningBackend,
    GeminiReasoningBackend,
    require_api_key,
)
from .professional_capabilities import CapabilitySupport
from .provider_capability_discovery import (
    ProviderModelCapabilitySnapshot,
    detect_protocol_family,
    discover_provider_model_capabilities,
)
from .professional_provider_events import ProviderProtocolFamily
from .reasoning_contracts import ReasoningBackend
from .reasoning_provider import ProviderConfig
from .runtime.openai_responses_reasoning_backend import (
    OpenAIResponsesReasoningBackend,
)


NATIVE_LBE_ENGINE_ID = "native-lbe"
CLINE_ENGINE_ID = "cline"


class ReasoningEngineUnavailableError(RuntimeError):
    """Selected reasoning engine cannot be loaded.

    This is intentionally distinct from provider fallback. Callers must surface
    the selected engine failure rather than silently selecting another engine.
    """


@dataclass(frozen=True)
class ProviderCapabilities:
    streaming: bool = False
    tool_calls: bool = False
    structured_output: bool = True
    context_limit: int | None = None

    def __post_init__(self) -> None:
        if self.context_limit is not None and self.context_limit <= 0:
            raise ValueError("provider context_limit must be positive when supplied")


@dataclass(frozen=True)
class ProviderDescriptor:
    provider_id: str
    model_id: str
    capabilities: ProviderCapabilities
    protocol_family: ProviderProtocolFamily = ProviderProtocolFamily.UNKNOWN

    def __post_init__(self) -> None:
        if not isinstance(self.provider_id, str) or not self.provider_id.strip():
            raise ValueError("provider_id must be a non-empty string")
        if not isinstance(self.model_id, str) or not self.model_id.strip():
            raise ValueError("model_id must be a non-empty string")
        if not isinstance(self.protocol_family, ProviderProtocolFamily):
            raise TypeError("protocol_family must be ProviderProtocolFamily")


@dataclass(frozen=True)
class ProviderHandle:
    descriptor: ProviderDescriptor
    backend: ReasoningBackend
    engine_id: str = NATIVE_LBE_ENGINE_ID

    def __post_init__(self) -> None:
        _engine_id(self.engine_id)


ProviderFactory = Callable[[ProviderConfig], ProviderHandle]


@dataclass(frozen=True)
class EngineProviderBinding:
    """One explicit reasoning-engine/provider binding.

    A provider may have more than one engine binding. One binding may be the
    default, but selection of a non-default binding is always explicit.
    """

    engine_id: str
    provider_id: str
    factory: ProviderFactory
    default: bool = False

    def __post_init__(self) -> None:
        _engine_id(self.engine_id)
        _provider_id(self.provider_id)
        if not callable(self.factory):
            raise TypeError("provider factory must be callable")


class ProviderRegistry:
    """Explicit registry of engine/provider factories.

    Registration is composition metadata only. Runtime policy/capability
    authorization remains owned by LBE's existing mode/governance layers.

    The legacy provider->factory constructor remains supported and registers
    native-LBE default bindings. New code should use register_binding().
    """

    def __init__(self, factories: Mapping[str, ProviderFactory] | None = None) -> None:
        self._bindings: dict[tuple[str, str], EngineProviderBinding] = {}
        self._defaults: dict[str, str] = {}
        for provider_id, factory in dict(factories or {}).items():
            self.register(provider_id, factory)

    def register(self, provider_id: str, factory: ProviderFactory) -> None:
        """Backward-compatible native-LBE registration."""
        self.register_binding(
            engine_id=NATIVE_LBE_ENGINE_ID,
            provider_id=provider_id,
            factory=factory,
            default=True,
        )

    def register_binding(
        self,
        *,
        engine_id: str,
        provider_id: str,
        factory: ProviderFactory,
        default: bool = False,
    ) -> None:
        binding = EngineProviderBinding(
            engine_id=_engine_id(engine_id),
            provider_id=_provider_id(provider_id),
            factory=factory,
            default=bool(default),
        )
        key = (binding.provider_id, binding.engine_id)
        if key in self._bindings:
            raise ValueError(
                f"engine/provider binding already registered: "
                f"{binding.engine_id}/{binding.provider_id}"
            )
        if binding.default and binding.provider_id in self._defaults:
            raise ValueError(
                f"default engine already registered for provider: "
                f"{binding.provider_id}"
            )
        self._bindings[key] = binding
        if binding.default:
            self._defaults[binding.provider_id] = binding.engine_id

    def provider_ids(self) -> tuple[str, ...]:
        return tuple(sorted({provider_id for provider_id, _ in self._bindings}))

    def engine_ids(self) -> tuple[str, ...]:
        return tuple(sorted({engine_id for _, engine_id in self._bindings}))

    def default_engine_for_provider(self, provider_id: str) -> str | None:
        clean_id = _provider_id(provider_id)
        if clean_id not in self.provider_ids():
            raise KeyError(f"provider is not registered: {clean_id}")
        return self._defaults.get(clean_id)

    def engines_for_provider(self, provider_id: str) -> tuple[str, ...]:
        clean_id = _provider_id(provider_id)
        return tuple(
            sorted(
                engine_id
                for registered_provider, engine_id in self._bindings
                if registered_provider == clean_id
            )
        )

    def bindings(self) -> tuple[EngineProviderBinding, ...]:
        return tuple(
            self._bindings[key]
            for key in sorted(self._bindings)
        )

    def build(
        self,
        *,
        provider_id: str,
        config: ProviderConfig,
        engine_id: str | None = None,
    ) -> ProviderHandle:
        clean_provider = _provider_id(provider_id)
        if not isinstance(config, ProviderConfig):
            raise TypeError("config must be a ProviderConfig")
        selected_engine = self._resolve_engine(
            provider_id=clean_provider,
            engine_id=engine_id,
        )
        binding = self._bindings.get((clean_provider, selected_engine))
        if binding is None:
            raise KeyError(
                f"engine/provider binding is not registered: "
                f"{selected_engine}/{clean_provider}"
            )
        handle = binding.factory(config)
        if not isinstance(handle, ProviderHandle):
            raise TypeError("provider factory must return ProviderHandle")
        if handle.descriptor.provider_id != clean_provider:
            raise ValueError(
                "provider factory descriptor does not match registered provider_id"
            )
        if handle.descriptor.model_id != config.model.strip():
            raise ValueError(
                "provider factory descriptor model_id does not match config model"
            )
        if handle.engine_id != selected_engine:
            raise ValueError(
                "provider factory engine_id does not match selected engine binding"
            )
        return handle

    def _resolve_engine(self, *, provider_id: str, engine_id: str | None) -> str:
        if engine_id is not None:
            return _engine_id(engine_id)
        default_engine = self._defaults.get(provider_id)
        if default_engine is not None:
            return default_engine
        engines = self.engines_for_provider(provider_id)
        if not engines:
            raise KeyError(f"provider is not registered: {provider_id}")
        if len(engines) == 1:
            return engines[0]
        raise ValueError(
            f"provider has multiple engine bindings and no default: {provider_id}"
        )


def openai_compatible_factory(config: ProviderConfig) -> ProviderHandle:
    return _handle(
        "openai-compatible",
        config,
        ToolAwareOpenAICompatibleReasoningBackend(config=config),
        engine_id=NATIVE_LBE_ENGINE_ID,
    )


def native_openai_compatible_factory(provider_id: str) -> ProviderFactory:
    clean_provider = _provider_id(provider_id)

    def factory(config: ProviderConfig) -> ProviderHandle:
        config = _declared_credentials(clean_provider, config)
        return _handle(
            clean_provider,
            config,
            ToolAwareOpenAICompatibleReasoningBackend(config=config),
            engine_id=NATIVE_LBE_ENGINE_ID,
        )

    return factory


def _declared_credentials(provider_id: str, config: ProviderConfig) -> ProviderConfig:
    """Fill a missing key from the provider's declared environment variable
    (custom providers file, written by provider selection). The value is read
    when the turn runs and is never stored."""
    if config.api_key:
        return config
    from dataclasses import replace

    from .custom_providers import load_openai_providers, resolve_credentials

    try:
        declared = load_openai_providers().get(provider_id)
    except (OSError, ValueError):
        return config
    if declared is None:
        return config
    api_key, headers = resolve_credentials(declared)
    if not api_key and not headers:
        return config
    return replace(
        config,
        api_key=api_key,
        headers={**headers, **dict(config.headers or {})} or None,
    )


def login_agent_factory(provider_id: str) -> ProviderFactory:
    """Bind a platform that authenticates by the user's own CLI login."""
    clean_provider = _provider_id(provider_id)

    def factory(config: ProviderConfig) -> ProviderHandle:
        from .login_agent_transport import LoginAgentTransport

        return _handle(
            clean_provider,
            config,
            ToolAwareOpenAICompatibleReasoningBackend(
                config=config, transport=LoginAgentTransport(clean_provider)
            ),
            engine_id=NATIVE_LBE_ENGINE_ID,
        )

    return factory


def custom_openai_factory(provider) -> ProviderFactory:
    """Bind a user-declared OpenAI-compatible provider (custom_providers.py)."""
    from dataclasses import replace

    from .custom_providers import resolve_credentials

    def factory(config: ProviderConfig) -> ProviderHandle:
        api_key, headers = resolve_credentials(provider)
        merged = replace(
            config,
            endpoint=config.endpoint if config.endpoint.strip() else (provider.endpoint or config.endpoint),
            api_key=config.api_key or api_key,
            headers={**headers, **dict(config.headers or {})} or None,
            provider_id=provider.provider_id,
        )
        return _handle(
            provider.provider_id,
            merged,
            ToolAwareOpenAICompatibleReasoningBackend(config=merged),
            engine_id=NATIVE_LBE_ENGINE_ID,
        )

    return factory


def openai_factory(config: ProviderConfig) -> ProviderHandle:
    require_api_key(config, "openai")
    family, evidence = detect_protocol_family(
        provider_id="openai",
        endpoint=config.endpoint,
    )
    if family is ProviderProtocolFamily.OPENAI_RESPONSES:
        backend: ReasoningBackend = OpenAIResponsesReasoningBackend(config=config)
    elif family is ProviderProtocolFamily.OPENAI_COMPATIBLE_CHAT:
        backend = ToolAwareOpenAICompatibleReasoningBackend(config=config)
    else:
        raise ValueError(
            "native-lbe reasoning transport is not implemented for "
            f"openai protocol {family.value}: {evidence}"
        )
    return _handle(
        "openai",
        config,
        backend,
        engine_id=NATIVE_LBE_ENGINE_ID,
    )


def anthropic_factory(config: ProviderConfig) -> ProviderHandle:
    family, evidence = detect_protocol_family(
        provider_id="anthropic",
        endpoint=config.endpoint,
    )
    if family is not ProviderProtocolFamily.ANTHROPIC_MESSAGES:
        raise ValueError(
            "native-lbe reasoning transport is not implemented for "
            f"anthropic protocol {family.value}: {evidence}"
        )
    return _handle(
        "anthropic",
        config,
        AnthropicReasoningBackend(config=config),
        engine_id=NATIVE_LBE_ENGINE_ID,
    )


def gemini_factory(config: ProviderConfig) -> ProviderHandle:
    family, evidence = detect_protocol_family(
        provider_id="gemini",
        endpoint=config.endpoint,
    )
    if family is ProviderProtocolFamily.GEMINI_GENERATE_CONTENT:
        backend: ReasoningBackend = GeminiReasoningBackend(config=config)
    elif family is ProviderProtocolFamily.OPENAI_COMPATIBLE_CHAT:
        # Gemini's OpenAI-compatible surface (for example
        # /v1beta/openai/chat/completions) is supported by the same native-LBE
        # governed coding transport. Provider health and non-coding turns must
        # select by configured protocol family, not reject a working endpoint.
        backend = ToolAwareOpenAICompatibleReasoningBackend(config=config)
    else:
        raise ValueError(
            "native-lbe reasoning transport is not implemented for "
            f"gemini protocol {family.value}: {evidence}"
        )
    return _handle(
        "gemini",
        config,
        backend,
        engine_id=NATIVE_LBE_ENGINE_ID,
    )


def cline_factory(provider_id: str) -> ProviderFactory:
    """Create a Cline binding without importing Cline at module import time."""
    clean_provider = _provider_id(provider_id)

    def factory(config: ProviderConfig) -> ProviderHandle:
        try:
            module = import_module(
                f"{__package__}.cline_reasoning_provider"
            )
            backend_type = getattr(module, "ClineReasoningBackend")
        except (ImportError, AttributeError) as exc:
            raise ReasoningEngineUnavailableError(
                "reasoning engine unavailable: cline"
            ) from exc
        return _handle(
            clean_provider,
            config,
            backend_type(provider_id=clean_provider, config=config),
            engine_id=CLINE_ENGINE_ID,
        )

    return factory


def _handle(
    provider_id: str,
    config: ProviderConfig,
    backend: ReasoningBackend,
    *,
    engine_id: str,
) -> ProviderHandle:
    snapshot = discover_provider_model_capabilities(
        provider_id=provider_id,
        model_id=config.model.strip(),
        endpoint=config.endpoint.strip(),
    )
    return ProviderHandle(
        descriptor=normalize_provider_descriptor(snapshot),
        backend=backend,
        engine_id=engine_id,
    )


def default_provider_registry() -> ProviderRegistry:
    """Return built-in engine/provider adapters without provider I/O.

    Cline is optional at composition time. Existing Cline-backed routes remain
    registered, while LM Studio additionally has a native OpenAI-compatible
    default binding. No provider silently falls back to another engine.
    """
    registry = ProviderRegistry()

    registry.register_binding(
        engine_id=NATIVE_LBE_ENGINE_ID,
        provider_id="openai-compatible",
        factory=openai_compatible_factory,
        default=True,
    )
    registry.register_binding(
        engine_id=NATIVE_LBE_ENGINE_ID,
        provider_id="openai",
        factory=openai_factory,
        default=True,
    )
    registry.register_binding(
        engine_id=NATIVE_LBE_ENGINE_ID,
        provider_id="anthropic",
        factory=anthropic_factory,
        default=True,
    )
    registry.register_binding(
        engine_id=NATIVE_LBE_ENGINE_ID,
        provider_id="gemini",
        factory=gemini_factory,
        default=True,
    )

    # Platforms reached through the user's own login (their CLI holds the
    # credentials; LBE never sees them). See login_agent_transport.
    from .login_agent_transport import LOGIN_AGENT_SPECS, load_extra_login_agents

    load_extra_login_agents()
    for provider_id in tuple(LOGIN_AGENT_SPECS):
        registry.register_binding(
            engine_id=NATIVE_LBE_ENGINE_ID,
            provider_id=provider_id,
            factory=login_agent_factory(provider_id),
            default=True,
        )

    from .custom_providers import load_openai_providers

    for custom in load_openai_providers().values():
        if custom.provider_id not in registry.provider_ids():
            registry.register_binding(
                engine_id=NATIVE_LBE_ENGINE_ID,
                provider_id=custom.provider_id,
                factory=custom_openai_factory(custom),
                default=True,
            )

    # LM Studio, Ollama, OpenRouter, DeepSeek, Groq, Mistral, Together, Fireworks, and xAI expose OpenAI-compatible chat
    # transports. Native LBE bindings are usable without Cline, while the
    # existing Cline routes stay available as explicit alternatives.
    for provider_id in (
        "lmstudio",
        "ollama",
        "openrouter",
        "deepseek",
        "groq",
        "mistral",
        "together",
        "fireworks",
        "xai",
    ):
        registry.register_binding(
            engine_id=NATIVE_LBE_ENGINE_ID,
            provider_id=provider_id,
            factory=native_openai_compatible_factory(provider_id),
            default=True,
        )
        registry.register_binding(
            engine_id=CLINE_ENGINE_ID,
            provider_id=provider_id,
            factory=cline_factory(provider_id),
        )

    for provider_id in (
        "openai-native",
        "vertex",
        "bedrock",
        "opencode",
    ):
        registry.register_binding(
            engine_id=CLINE_ENGINE_ID,
            provider_id=provider_id,
            factory=cline_factory(provider_id),
            default=True,
        )

    return registry


def normalize_provider_descriptor(
    snapshot: ProviderModelCapabilitySnapshot,
) -> ProviderDescriptor:
    """Convert configuration/evidence discovery into a provider-neutral descriptor.

    Technical capability claims remain separate from LBE authorization. Unknown
    claims are never promoted to supported execution features.
    """
    if not isinstance(snapshot, ProviderModelCapabilitySnapshot):
        raise TypeError("snapshot must be ProviderModelCapabilitySnapshot")
    tool_calls = (
        snapshot.capabilities.claim("client_tool_calls").support
        is CapabilitySupport.SUPPORTED
    )
    streaming = (
        snapshot.capabilities.claim("streaming_text").support
        is CapabilitySupport.SUPPORTED
    )
    structured_output = (
        snapshot.capabilities.claim("structured_output").support
        is CapabilitySupport.SUPPORTED
    )
    return ProviderDescriptor(
        provider_id=snapshot.capabilities.provider_id,
        model_id=snapshot.capabilities.model_id,
        capabilities=ProviderCapabilities(
            streaming=streaming,
            tool_calls=tool_calls,
            structured_output=structured_output,
            context_limit=snapshot.context_window,
        ),
        protocol_family=snapshot.capabilities.protocol_family,
    )


def _provider_id(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("provider_id must be a non-empty string")
    return value.strip()


def _engine_id(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("engine_id must be a non-empty string")
    return value.strip()


_API_KEY_PROVIDERS = frozenset({
    "openai", "anthropic", "gemini", "openrouter", "deepseek", "groq",
    "mistral", "together", "fireworks", "xai",
})
_LOCAL_PROVIDERS = frozenset({"lmstudio", "ollama"})
_CLOUD_CREDENTIAL_PROVIDERS = frozenset({"bedrock", "vertex", "openai-native", "opencode"})


def provider_auth_modes(registry: "ProviderRegistry") -> dict[str, dict[str, object]]:
    """Describe how each registered provider authenticates (no secrets, no I/O).

    Modes follow GPT-Knowledge provider-neutral auth classes: ``login`` (the
    platform's own CLI login), ``api_key``, ``none`` (local), ``cloud_credentials``
    (provider credential chain), ``configured`` (custom/OpenAI-compatible endpoint
    whose credentials come from its config), or ``unknown``.
    """
    from .custom_providers import load_openai_providers
    from .login_agent_transport import LOGIN_AGENT_SPECS, login_agent_status

    custom = load_openai_providers()
    modes: dict[str, dict[str, object]] = {}
    for provider_id in registry.provider_ids():
        if provider_id in LOGIN_AGENT_SPECS:
            status = login_agent_status(provider_id)
            modes[provider_id] = {
                "mode": "login",
                "installed": status["installed"],
                "login_hint": status["login_hint"],
            }
        elif provider_id in custom:
            modes[provider_id] = {"mode": custom[provider_id].auth_mode, "custom": True}
        elif provider_id in _API_KEY_PROVIDERS:
            modes[provider_id] = {"mode": "api_key"}
        elif provider_id in _LOCAL_PROVIDERS:
            modes[provider_id] = {"mode": "none"}
        elif provider_id in _CLOUD_CREDENTIAL_PROVIDERS:
            modes[provider_id] = {"mode": "cloud_credentials"}
        elif provider_id == "openai-compatible":
            modes[provider_id] = {"mode": "configured"}
        else:
            modes[provider_id] = {"mode": "unknown"}
    return modes
