from adbandit.config import get_settings
from adbandit.networks.base import Network
from adbandit.networks.simulated import SimulatedNetwork

_ADAPTERS: dict[str, Network] = {"simulated": SimulatedNetwork()}


def get_network(name: str) -> Network:
    if name == "simulated" and not get_settings().enable_simulated_network:
        raise KeyError(name)
    return _ADAPTERS[name]
