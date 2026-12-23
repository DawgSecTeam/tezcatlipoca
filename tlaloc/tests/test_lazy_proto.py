"""Sliver stubs import lazily: google.protobuf's upb extension refuses to import on Python 3.14, and an eager import crashed Mythic deploys before any C2 work."""

from tlaloc.c2 import sliver

STUBS = ("common_pb2", "clientpb", "sliverpb", "services_pb2")


def test_the_protobuf_stubs_are_proxies_not_modules():
    for name in STUBS:
        value = getattr(sliver, name)
        assert isinstance(value, sliver._LazyProto), f"{name} is imported eagerly"


def test_a_proxy_resolves_its_module_only_when_used():
    proxy = sliver._LazyProto(".mythic", "DEFAULT_TRANSPORTS")
    assert proxy._real is None, "constructing the proxy must not import the module"
    assert callable(proxy.count), "attribute access must reach the real object"
    resolved = proxy._load()
    assert resolved is proxy._real, "the resolved object is reused, not re-imported"
    assert isinstance(resolved, tuple)


def test_a_proxy_resolves_a_generated_SUBMODULE_too():
    # commonpb's package __init__ is empty, so reading the attribute off the package raised
    proxy = sliver._LazyProto(".sliver_proto.commonpb", "common_pb2")
    try:
        resolved = proxy._load()
    except ModuleNotFoundError as e:
        assert "google" in str(e)
        return
    assert resolved.__name__.endswith("commonpb.common_pb2")
