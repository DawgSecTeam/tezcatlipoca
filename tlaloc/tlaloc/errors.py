"""The exception taxonomy every layer shares."""


class TlalocError(Exception):
    pass


class ConfigError(TlalocError):
    pass


class StateError(TlalocError):
    pass


class GuardrailError(TlalocError):
    """Breach of hard safety: the run halts, it does not re-plan."""


class PolicyError(TlalocError):
    """A policy bound rejects this candidate; the loop re-plans."""


class EffectParamError(TlalocError):
    pass


class ClefError(TlalocError):
    pass


class LLMError(TlalocError):
    pass


class LLMUnparseable(LLMError):
    pass


class C2Error(TlalocError):
    pass


class TransportError(TlalocError):
    pass
