"""Aislamiento de Params y msgq por test, para las pruebas de ORBIT (usan pytest).

openpilot 1.0 pasa a unittest y borra este fichero. Sin el, los Params que escribe un test
los lee el siguiente (p. ej. SteerTorqueMode) y los resultados dependen del orden. Se repone
solo esa parte del conftest original.
"""
import os

import pytest

from openpilot.common.prefix import OpenpilotPrefix


@pytest.fixture(scope="function", autouse=True)
def openpilot_function_fixture():
  entorno = dict(os.environ)
  with OpenpilotPrefix() as prefijo:
    yield
    assert os.environ.get("OPENPILOT_PREFIX") == prefijo.prefix
  os.environ.clear()
  os.environ.update(entorno)
