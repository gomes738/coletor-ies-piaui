"""CT-04: o fallback Selenium usa headless, espera explícita e quit().

O Selenium de verdade é substituído por módulos falsos, então o teste
roda sem navegador instalado.
"""

import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import coletor_ies_piaui as coletor
from coletor_ies_piaui import PORTAIS

HTML = """
<html><body>
<article class="elementor-post">
  <h5><a href="https://uespi.br/noticia-dinamica/">
    Notícia dinâmica carregada via JavaScript na UESPI</a></h5>
</article>
</body></html>
"""


def test_selenium_headless_espera_explicita_e_quit(monkeypatch):
    estado = {"argumentos": [], "quit": False, "esperou": False}

    class FakeOptions:
        def add_argument(self, argumento):
            estado["argumentos"].append(argumento)

    class FakeDriver:
        current_url = "https://uespi.br/"
        page_source = HTML

        def get(self, url):
            estado["url"] = url

        def find_elements(self, by, seletor):
            estado["seletor_espera"] = seletor
            return [object()]

        def quit(self):
            estado["quit"] = True

    class FakeWebDriverWait:
        def __init__(self, driver, timeout):
            self.driver = driver
            estado["timeout_espera"] = timeout

        def until(self, condicao):
            estado["esperou"] = True
            return condicao(self.driver)

    def presence_of_all_elements_located(locator):
        return lambda driver: driver.find_elements(*locator)

    selenium = types.ModuleType("selenium")
    webdriver = types.ModuleType("selenium.webdriver")
    webdriver.Chrome = lambda options: FakeDriver()
    selenium.webdriver = webdriver

    exceptions = types.ModuleType("selenium.common.exceptions")
    exceptions.TimeoutException = type("TimeoutException", (Exception,), {})

    chrome_options = types.ModuleType("selenium.webdriver.chrome.options")
    chrome_options.Options = FakeOptions

    by = types.ModuleType("selenium.webdriver.common.by")
    by.By = types.SimpleNamespace(CSS_SELECTOR="css selector")

    support = types.ModuleType("selenium.webdriver.support")
    expected = types.ModuleType("selenium.webdriver.support.expected_conditions")
    expected.presence_of_all_elements_located = presence_of_all_elements_located
    support.expected_conditions = expected

    ui = types.ModuleType("selenium.webdriver.support.ui")
    ui.WebDriverWait = FakeWebDriverWait

    for nome, modulo in {
        "selenium": selenium,
        "selenium.webdriver": webdriver,
        "selenium.common": types.ModuleType("selenium.common"),
        "selenium.common.exceptions": exceptions,
        "selenium.webdriver.chrome": types.ModuleType("selenium.webdriver.chrome"),
        "selenium.webdriver.chrome.options": chrome_options,
        "selenium.webdriver.common": types.ModuleType("selenium.webdriver.common"),
        "selenium.webdriver.common.by": by,
        "selenium.webdriver.support": support,
        "selenium.webdriver.support.expected_conditions": expected,
        "selenium.webdriver.support.ui": ui,
    }.items():
        monkeypatch.setitem(sys.modules, nome, modulo)

    portal = next(p for p in PORTAIS if p.sigla == "UESPI")
    registros = coletor.coletar_com_selenium(portal, limite=5)

    assert "--headless=new" in estado["argumentos"]
    assert estado["esperou"] is True
    assert estado["timeout_espera"] == coletor.TIMEOUT_SEGUNDOS
    assert estado["quit"] is True
    assert len(registros) == 1
    assert registros[0].metodo_coleta == "selenium"
