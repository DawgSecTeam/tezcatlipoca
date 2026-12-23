from teardown.plan import TeardownPlan
from teardown.steps import (ArtifactStep, EngineCaptureStep, EstateStep,  # noqa: F401
                            PortalStep, PreStopStep, RedStep, RemoteAccessStep)


def build_terminal_plan():
    steps = [PortalStep(), EngineCaptureStep(), ArtifactStep(), RedStep(), PreStopStep(),
             EstateStep(), RemoteAccessStep()]
    return TeardownPlan([], steps)
