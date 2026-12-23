"""GuardrailError halts the run; PolicyError rejects one candidate and the loop re-plans."""


class TlalocError(Exception):
    pass


class ConfigError(TlalocError):
    pass


class RosterError(ConfigError):
    pass


class StateError(TlalocError):
    pass


class GuardrailError(TlalocError):
    pass


class PolicyError(TlalocError):
    pass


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
