import warnings
import unittest
import importlib

# Since metadrive depends on pkg_resources, and pkg_resources is deprecated as an API
warnings.filterwarnings("ignore", category=DeprecationWarning)

try:
  MetaDriveBridge = importlib.import_module("openpilot.tools.sim.bridge.metadrive.metadrive_bridge").MetaDriveBridge
except ModuleNotFoundError:
  MetaDriveBridge = None
from openpilot.tools.sim.tests.test_sim_bridge import TestSimBridgeBase

@unittest.skipIf(MetaDriveBridge is None, "metadrive is not installed")
class TestMetaDriveBridge(TestSimBridgeBase):
  def setup_method(self):
    super().openpilot_setup_method()
    self.test_duration = 30

  def create_bridge(self):
    assert MetaDriveBridge is not None
    return MetaDriveBridge(False, False, self.test_duration, True)


@unittest.skipIf(MetaDriveBridge is None, "metadrive is not installed")
def test_default_build_config_is_backward_compatible():
  from openpilot.tools.sim.bridge.metadrive.metadrive_maps import get_map_config
  b = MetaDriveBridge(False, False)
  cfg = b.build_config()
  assert cfg["traffic_density"] == 0.0
  assert cfg["use_render"] is False
  assert cfg["map_config"] == get_map_config("loop", 60)


@unittest.skipIf(MetaDriveBridge is None, "metadrive is not installed")
def test_build_config_reflects_kwargs():
  from openpilot.tools.sim.bridge.metadrive.metadrive_maps import get_map_config
  b = MetaDriveBridge(False, False, map="roundabout", traffic=0.2, render=True)
  cfg = b.build_config()
  assert cfg["traffic_density"] == 0.2
  assert cfg["use_render"] is True
  assert cfg["multi_thread_render"] is False           # safety when rendering
  assert cfg["map_config"] == get_map_config("roundabout", 60)
