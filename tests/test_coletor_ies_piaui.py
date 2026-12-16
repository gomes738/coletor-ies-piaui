"""Testes do coletor — cobrem os casos CT-01 a CT-05 da atividade.

Nenhum teste acessa a rede de verdade: o HTTP é simulado com
``httpx.MockTransport`` e o Selenium é substituído por monkeypatch.
"""

import csv
import json
import sys
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import coletor_ies_piaui as coletor
from coletor_ies_piaui import (
    PORTAIS,
    PublicacaoIES,
    coletar_portal,
    exportar_csv,
    exportar_json,
    extrair_publicacoes_html,
    verificar_robots_txt,
)

HTML_IFPI = """
<html><body>
<header><nav><a href="/noticias">Notícias</a></nav></header>
<div id="content-core">
  <div class="tileItem visualIEFloatFix">
    <h2 class="tileHeadline"><a class="summary url" href="/noticias/ifpi-oferta-mestrado">
      IFPI oferta Mestrado Profissional em Propriedade Intelectual</a></h2>
    <span class="documentByLine">publicado 10/12/2026 13h14</span>
    <p><span class="description">Inscrições abertas para o mestrado profissional.</span></p>
  </div>
  <div class="tileItem visualIEFloatFix">
    <h2 class="tileHeadline"><a class="summary url" href="/noticias/ifpi-prorroga-inscricoes">
      IFPI prorroga inscrições para professores de aquicultura</a></h2>
    <span class="documentByLine">publicado 09/12/2026 13h58</span>
  </div>
</div>
</body></html>
"""

HTML_UESPI = """
<html><body>
<article class="elementor-post">
  <h5><a href="https://uespi.br/noticia/uespi-se-destaca-no-enade/">
    Uespi se destaca no Enade 2025 com 67% dos cursos avaliados</a></h5>
  <span class="elementor-post-date">11 de dezembro de 2026</span>
</article>
<article class="elementor-post">
  <h5><a href="/edital/resultado-final-afirmasus/">
    Resultado Final da Seleção para Ingresso no Programa AFIRMASUS</a></h5>
</article>
</body></html>
"""

HTML_UFPI = """
<html><body><main>
<div>
  <a href="https://ufpi.br/ultimas-noticias-ufpi/7161-noticia"><img></a>
  <h2><a href="https://ufpi.br/ultimas-noticias-ufpi/7161-noticia">
  Projeto de extensão da UFPI promove ações de prevenção em Floriano</a></h2>
  <p>Resumo da notícia publicada no portal da UFPI.</p>
</div>
</main></body></html>
"""


def portal(sigla):
    return next(p for p in PORTAIS if p.sigla == sigla)


# CT-01: coleta multi-portal (extração por estrutura de cada portal)
@pytest.mark.parametrize(
    "sigla,html,esperado",
    [("IFPI", HTML_IFPI, 2), ("UESPI", HTML_UESPI, 2), ("UFPI", HTML_UFPI, 1)],
)
def test_extracao_por_portal(sigla, html, esperado):
    p = portal(sigla)
    registros = extrair_publicacoes_html(html, p, p.url, limite=5)
    assert len(registros) == esperado
    for registro in registros:
        assert registro.instituicao == sigla
        assert str(registro.url).startswith("http")  # URL absoluta
        assert len(registro.titulo) >= 15


def test_extracao_respeita_limite_e_deduplica():
    html = HTML_IFPI.replace(
        "</div>\n</body>", "</div>" + HTML_IFPI.split('<div class="tileItem visualIEFloatFix">')[1].join(
            ['<div class="tileItem visualIEFloatFix">', "</body>"]
        )
    )
    registros = extrair_publicacoes_html(html, portal("IFPI"),
                                         portal("IFPI").url, limite=5)
    urls = [str(r.url) for r in registros]
    assert len(urls) == len(set(urls))


def test_data_e_resumo_extraidos():
    registros = extrair_publicacoes_html(HTML_IFPI, portal("IFPI"),
                                         portal("IFPI").url)
    assert registros[0].data_publicacao == "10/12/2026 13h14"
    assert "mestrado" in (registros[0].resumo or "")


# CT-02: validação de robots.txt
def cliente_mock(respostas):
    def handler(request):
        return respostas.get(request.url.path, httpx.Response(404))
    return httpx.Client(transport=httpx.MockTransport(handler),
                        follow_redirects=True)


def test_robots_bloqueia_rota_proibida():
    robots = "User-agent: *\nDisallow: /noticias\n"
    with cliente_mock({"/robots.txt": httpx.Response(200, text=robots)}) as c:
        assert verificar_robots_txt(c, "https://www.ifpi.edu.br/noticias") is False


def test_robots_permite_rota_livre():
    robots = "User-agent: *\nDisallow: /wp-admin/\n"
    with cliente_mock({"/robots.txt": httpx.Response(200, text=robots)}) as c:
        assert verificar_robots_txt(c, "https://uespi.br/") is True


def test_robots_ausente_permite():
    with cliente_mock({}) as c:  # 404
        assert verificar_robots_txt(c, "https://ufpi.br/") is True


# CT-03: resiliência — um portal falha, os demais continuam
def test_falha_de_um_portal_nao_interrompe_os_demais(monkeypatch):
    def falso_coletar_portal(client, p, limite, usar_selenium):
        if p.sigla == "UFPI":
            raise httpx.ConnectTimeout("timeout simulado")
        return [PublicacaoIES(
            instituicao=p.sigla,
            titulo=f"Publicação de teste da {p.sigla} com título longo",
            url=f"{p.url}noticia-teste",
            fonte_url=p.url,
            metodo_coleta="httpx_bs4",
        )]

    monkeypatch.setattr(coletor, "coletar_portal", falso_coletar_portal)
    registros = coletor.coletar_todos(intervalo=0)
    assert {r.instituicao for r in registros} == {"UESPI", "IFPI"}


# CT-04: fallback dinâmico quando o HTML estático vem vazio
def test_fallback_selenium_quando_estatico_vazio(monkeypatch):
    p = portal("UESPI")
    respostas = {
        "/robots.txt": httpx.Response(404),
        "/": httpx.Response(200, text="<html><body><div id='app'></div></body></html>"),
    }
    chamado = {}

    def falso_selenium(portal_arg, limite):
        chamado["portal"] = portal_arg.sigla
        return [PublicacaoIES(
            instituicao="UESPI",
            titulo="Notícia carregada via JavaScript no portal da UESPI",
            url="https://uespi.br/noticia-js/",
            fonte_url="https://uespi.br/",
            metodo_coleta="selenium",
        )]

    monkeypatch.setattr(coletor, "coletar_com_selenium", falso_selenium)
    with cliente_mock(respostas) as c:
        registros = coletar_portal(c, p, limite=5, usar_selenium=True)
    assert chamado["portal"] == "UESPI"
    assert len(registros) == 1
    assert registros[0].metodo_coleta == "selenium"


def test_erro_http_500_nao_derruba_portal(monkeypatch):
    p = portal("UFPI")
    respostas = {
        "/robots.txt": httpx.Response(404),
        "/": httpx.Response(500, text="erro"),
    }
    monkeypatch.setattr(coletor, "coletar_com_selenium",
                        lambda portal_arg, limite: [])
    with cliente_mock(respostas) as c:
        assert coletar_portal(c, p, limite=5, usar_selenium=True) == []


# CT-05: exportação e schema (Pydantic)
def registro_exemplo():
    return PublicacaoIES(
        instituicao="IFPI",
        titulo="  IFPI   oferta vagas  em cursos técnicos  ",
        url="https://www.ifpi.edu.br/noticias/vagas",
        resumo="  Resumo   com espaços  ",
        data_publicacao="10/12/2026",
        fonte_url="https://www.ifpi.edu.br/noticias",
        metodo_coleta="httpx_bs4",
    )


def test_pydantic_limpa_espacos():
    r = registro_exemplo()
    assert r.titulo == "IFPI oferta vagas em cursos técnicos"
    assert r.resumo == "Resumo com espaços"


def test_pydantic_rejeita_url_invalida_e_vazia():
    with pytest.raises(ValidationError):
        PublicacaoIES(instituicao="UFPI", titulo="Título válido e longo",
                      url="não-é-url", fonte_url="https://ufpi.br/",
                      metodo_coleta="httpx_bs4")
    with pytest.raises(ValidationError):
        PublicacaoIES(instituicao="UFPI", titulo="Título válido e longo",
                      url="   ", fonte_url="https://ufpi.br/",
                      metodo_coleta="httpx_bs4")


def test_exportacao_json_e_csv_utf8(tmp_path):
    registros = [registro_exemplo()]
    caminho_json = exportar_json(registros, tmp_path / "ies_piaui_dados.json")
    caminho_csv = exportar_csv(registros, tmp_path / "ies_piaui_dados.csv")

    dados = json.loads(caminho_json.read_text(encoding="utf-8"))
    assert dados[0]["instituicao"] == "IFPI"
    assert dados[0]["titulo"].startswith("IFPI oferta")

    with caminho_csv.open(encoding="utf-8", newline="") as f:
        linhas = list(csv.DictReader(f))
    assert linhas[0]["url"] == "https://www.ifpi.edu.br/noticias/vagas"
    assert "técnicos" in linhas[0]["titulo"]  # acentos preservados


def test_preserva_header_interno_em_article_e_extrai_uespi():
    html = """
    <html><body>
      <header><a href="https://uespi.br/menu-longo-de-navegacao/">Link longo de menu que deve ser ignorado</a></header>
      <article class="eael-grid-post">
        <div class="eael-entry-wrapper">
          <header class="eael-entry-header">
            <h5 class="eael-entry-title">
              <a class="eael-grid-post-link" href="https://uespi.br/ciaspi-apresenta-programa-viva/">
                CIASPI apresenta Programa Viva + aos servidores da UESPI
              </a>
            </h5>
          </header>
        </div>
      </article>
    </body></html>
    """
    registros = extrair_publicacoes_html(html, portal("UESPI"), portal("UESPI").url)
    assert len(registros) == 1
    assert "CIASPI" in registros[0].titulo


def test_ifpi_sobe_ate_tileitem_para_extrair_data():
    html = """
    <html><body><div id="content-core">
      <div class="tileItem visualIEFloatFix">
        <div class="tileContent">
          <a href="https://www.ifpi.edu.br/noticias/ouvidoria"><img alt="Confira" /></a>
          <h2 class="tileHeadline">
            <a class="summary url" href="https://www.ifpi.edu.br/noticias/ouvidoria">
              Ouvidoria realiza pesquisa com público do IFPI
            </a>
          </h2>
        </div>
        <span class="documentByLine">publicado 15/12/2026 16h18</span>
      </div>
    </div></body></html>
    """
    registros = extrair_publicacoes_html(html, portal("IFPI"), portal("IFPI").url)
    assert len(registros) == 1
    assert registros[0].data_publicacao == "15/12/2026 16h18"
