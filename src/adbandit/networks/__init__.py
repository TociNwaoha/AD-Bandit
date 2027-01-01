from adbandit.config import get_settings
from adbandit.networks.base import Network, Source
from adbandit.networks.google import GoogleAds
from adbandit.networks.meta import Meta
from adbandit.networks.simulated import SimulatedNetwork

# Networks campaigns can be launched on.
_ADAPTERS: dict[str, Network] = {"simulated": SimulatedNetwork()}
# Networks customers sign in to, and results are read from.
_SOURCES: dict[str, Source] = {"google": GoogleAds(), "meta": Meta()}


def get_network(name: str) -> Network:
    if name == "simulated" and not get_settings().enable_simulated_network:
        raise KeyError(name)
    return _ADAPTERS[name]


def get_source(name: str) -> Source:
    """Raises KeyError for an unknown network, or one whose app id and secret are not set."""
    source = _SOURCES[name]
    if not source.configured():
        raise KeyError(name)
    return source
