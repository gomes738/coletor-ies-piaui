"""
Coletor de publicações dos portais da UFPI, UESPI e IFPI.

Atividade 1 da Unidade 4 — Automação Web com Python.

Fluxo implementado:
1. Verifica o ``robots.txt`` de cada domínio antes da coleta.
2. Coleta estática com HTTPX + BeautifulSoup4.
3. Fallback dinâmico com Selenium WebDriver headless quando o HTML
   estático não entrega registros suficientes.
4. Valida cada registro com Pydantic v2 (``PublicacaoIES``).
5. Exporta os registros consolidados para JSON e CSV em UTF-8.

A falha de um portal (timeout, erro HTTP, bloqueio etc.) é registrada
em log e não interrompe a coleta dos demais.
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import urljoin, urlparse, urlunparse
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup, Tag
from pydantic import BaseModel, Field, HttpUrl, field_validator

# ============================================================================
# 1. CONFIGURAÇÕES GERAIS E PORTAIS ALVO
# ============================================================================

logger = logging.getLogger(__name__)

USER_AGENT = (
    "ColetorIESPiaui/1.0 (atividade academica de automacao web; "
    "Python HTTPX+BeautifulSoup; coleta de noticias publicas)"
)
TIMEOUT_SEGUNDOS = 15.0
LIMITE_PADRAO = 5
INTERVALO_PADRAO = 1.0  # rate limiting ético entre requisições/portais


@dataclass(frozen=True)
class PortalConfig:
    """Configuração de coleta de um portal institucional."""

    sigla: str
    nome: str
    url: str
    # Seletores dos blocos de notícia, do mais específico ao mais genérico.
    # Portais mudam o HTML com o tempo; por isso há vários seletores de
    # reserva e, por último, a busca por links dentro de títulos (h2-h5).
    seletores_container: tuple[str, ...]
    # Links de título conferidos no portal ao vivo; têm prioridade.
    seletores_link: tuple[str, ...] = ()


PORTAIS: tuple[PortalConfig, ...] = (
    PortalConfig(
        sigla="UFPI",
        nome="Universidade Federal do Piauí",
        url="https://ufpi.br/",
        # Joomla: em "Últimas Notícias" cada item é um h2 > a dentro de
        # <main>, apontando para /ultimas-noticias-ufpi/<id>-<slug>.
        seletores_link=(
            'main h2 > a[href*="/ultimas-noticias-ufpi/"]',
            "main h2 > a[href]",
        ),
        seletores_container=(
            "article",
            ".noticia",
            ".noticias .item",
            ".item-noticia",
            ".news-item",
            ".post",
            ".entry",
        ),
    ),
    PortalConfig(
        sigla="UESPI",
        nome="Universidade Estadual do Piauí",
        url="https://uespi.br/",
        # Conferido ao vivo: Notícias e Editais em cards (Essential Addons /
        # Elementor) com título em h5.eael-entry-title > a ou article > h5 > a.
        seletores_link=(
            "article h5.eael-entry-title > a[href]",
            'article > h5 > a[href*="/noticia/"]',
            'article > h5 > a[href*="/edital/"]',
            "article h5 > a[href]",
        ),
        seletores_container=(
            # WordPress + Elementor / Essential Addons: cards de notícias/editais.
            "article.eael-grid-post",
            "article.elementor-post",
            ".elementor-post",
            "article.post",
            "article",
            ".post",
            ".entry",
        ),
    ),
    PortalConfig(
        sigla="IFPI",
        nome="Instituto Federal do Piauí",
        url="https://www.ifpi.edu.br/noticias",
        # Conferido ao vivo (Plone): título em
        # div.tileItem h2.tileHeadline > a.summary.url, descrição em
        # span.description e data/hora em span.documentByLine.
        seletores_link=(
            "#content-core div.tileItem h2.tileHeadline > a.summary.url[href]",
            "div.tileItem h2.tileHeadline > a[href]",
        ),
        seletores_container=(
            # Plone: cada notícia da listagem fica em um .tileItem,
            # com o título em h2.tileHeadline > a.
            "#content-core .tileItem",
            ".tileItem",
            "#content-core article",
            "article",
            ".entry",
        ),
    ),
)

# Links de navegação que nunca são uma publicação.
TITULOS_GENERICOS = {
    "início",
    "inicio",
    "notícias",
    "noticias",
    "todas as notícias",
    "todas notícias",
    "ver mais",
    "leia mais",
    "saiba mais",
    "editais",
    "todos editais",
    "todos os editais",
    "cursos",
    "eventos",
    "destaques",
    "voltar para o topo",
    "próximo",
    "anterior",
}

TRECHOS_URL_IGNORADOS = (
    "/wp-admin",
    "/wp-login",
    "/login",
    "/search",
    "/busca",
    "javascript:",
    "mailto:",
    "tel:",
)

REGEX_DATA = re.compile(
    r"(\d{1,2}/\d{1,2}/\d{4}(?:\s*(?:às|as)?\s*\d{1,2}h\d{2})?"
    r"|\d{1,2}\s+de\s+[a-zç]+\s+de\s+\d{4})",
    re.IGNORECASE,
)


# ============================================================================
# 2. MODELO DE VALIDAÇÃO DE DADOS (PYDANTIC V2)
# ============================================================================


class PublicacaoIES(BaseModel):
    """Registro validado de uma publicação coletada."""

    instituicao: str
    titulo: str = Field(min_length=10)
    url: HttpUrl
    resumo: str | None = None
    data_publicacao: str | None = None
    fonte_url: HttpUrl
    metodo_coleta: Literal["httpx_bs4", "selenium"]
    coletado_em: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc)
    )

    @field_validator("instituicao", "titulo", "resumo", "data_publicacao",
                     mode="before")
    @classmethod
    def limpar_espacos(cls, valor: object) -> object:
        if isinstance(valor, str):
            valor = re.sub(r"\s+", " ", valor).strip()
            return valor or None
        return valor

    @field_validator("url", "fonte_url", mode="before")
    @classmethod
    def url_nao_vazia(cls, valor: object) -> object:
        if isinstance(valor, str):
            valor = valor.strip()
            if not valor:
                raise ValueError("URL não pode ser vazia")
        return valor


# ============================================================================
# 3. GOVERNANÇA E VERIFICAÇÃO DE PERMISSÕES (robots.txt)
# ============================================================================


def _normalizar_url(url: str) -> str:
    """Remove fragmento (#...) para deduplicar registros."""
    partes = urlparse(url)
    return urlunparse(partes._replace(fragment=""))


def _mesmo_dominio(url: str, url_base: str) -> bool:
    host = (urlparse(url).hostname or "").removeprefix("www.")
    host_base = (urlparse(url_base).hostname or "").removeprefix("www.")
    return host == host_base or host.endswith("." + host_base)


def verificar_robots_txt(client: httpx.Client, url_alvo: str) -> bool:
    """
    Consulta o /robots.txt do domínio e informa se a coleta é permitida.

    O download é feito com HTTPX e timeout explícito; a interpretação
    das regras fica com ``urllib.robotparser.RobotFileParser``.
    """
    url_robots = urljoin(url_alvo, "/robots.txt")
    resposta = None
    for tentativa in (1, 2):  # uma nova tentativa em falha transitória
        try:
            resposta = client.get(url_robots, timeout=15.0)
            break
        except httpx.HTTPError as exc:
            logger.warning(
                "Tentativa %d de ler %s falhou (%s).",
                tentativa, url_robots, exc,
            )
            if tentativa == 1:
                time.sleep(INTERVALO_PADRAO)
    if resposta is None:
        # Sem conseguir ler as regras, a postura ética é não coletar.
        logger.warning(
            "Não foi possível ler %s; coleta suspensa por precaução.",
            url_robots,
        )
        return False

    if resposta.status_code >= 500:
        logger.warning(
            "%s respondeu HTTP %s; coleta suspensa por precaução.",
            url_robots, resposta.status_code,
        )
        return False
    if resposta.status_code != 200:
        # 404/410: não há robots.txt publicado, logo não há restrição
        # declarada. Outros 4xx também são registrados em log.
        logger.info(
            "%s respondeu HTTP %s (sem regras publicadas); "
            "coleta de %s permitida.",
            url_robots, resposta.status_code, url_alvo,
        )
        return True

    parser = RobotFileParser()
    parser.set_url(url_robots)
    parser.parse(resposta.text.splitlines())
    permitido = parser.can_fetch(USER_AGENT, url_alvo)
    logger.info(
        "robots.txt de %s: %s para o User-Agent configurado.",
        url_robots,
        "coleta PERMITIDA" if permitido else "coleta BLOQUEADA",
    )
    return permitido


# ============================================================================
# 4. EXTRAÇÃO E COLETA ESTÁTICA PRIMÁRIA (HTTPX + BEAUTIFULSOUP4)
# ============================================================================


def _texto_limpo(elemento: Tag | None) -> str | None:
    if elemento is None:
        return None
    texto = re.sub(r"\s+", " ", elemento.get_text(" ", strip=True)).strip()
    return texto or None


def _extrair_resumo_e_data(container: Tag, titulo: str) -> tuple[str | None, str | None]:
    resumo: str | None = None
    for seletor in (
        ".entry-summary", ".resumo", ".excerpt", ".tileBody",
        ".description", ".descricao", "p",
    ):
        candidato = _texto_limpo(container.select_one(seletor))
        if candidato and candidato != titulo and len(candidato) >= 20:
            # Remove uma eventual data colada no início do resumo.
            candidato = REGEX_DATA.sub("", candidato, count=1).strip(" -–—|")
            resumo = candidato[:500] or None
            break

    data: str | None = None
    elemento_data = container.select_one(
        "time[datetime], time, .data, .date, .published, "
        ".documentByLine, .entry-date"
    )
    texto_data = _texto_limpo(elemento_data)
    if texto_data:
        achado = REGEX_DATA.search(texto_data)
        data = achado.group(1) if achado else texto_data[:60]
    if data is None:
        achado = REGEX_DATA.search(container.get_text(" ", strip=True))
        data = achado.group(1) if achado else None
    return resumo, data


def _registro_a_partir_de_link(
    link: Tag,
    container: Tag,
    portal: PortalConfig,
    url_base: str,
    metodo: Literal["httpx_bs4", "selenium"],
) -> PublicacaoIES | None:
    href = (link.get("href") or "").strip()
    titulo = _texto_limpo(link)
    if not href or not titulo:
        return None
    if any(trecho in href.lower() for trecho in TRECHOS_URL_IGNORADOS):
        return None
    if titulo.lower() in TITULOS_GENERICOS or len(titulo) < 15:
        return None

    url_absoluta = _normalizar_url(urljoin(url_base, href))
    if not _mesmo_dominio(url_absoluta, portal.url):
        return None
    # A página inicial e a própria página de listagem não são publicações.
    if _normalizar_url(url_absoluta).rstrip("/") in {
        _normalizar_url(portal.url).rstrip("/"),
        _normalizar_url(url_base).rstrip("/"),
    }:
        return None

    resumo, data = _extrair_resumo_e_data(container, titulo)
    try:
        return PublicacaoIES(
            instituicao=portal.sigla,
            titulo=titulo,
            url=url_absoluta,
            resumo=resumo,
            data_publicacao=data,
            fonte_url=url_base,
            metodo_coleta=metodo,
        )
    except Exception as exc:  # registro inválido não derruba a coleta
        logger.debug("Registro descartado (%s): %s", titulo[:60], exc)
        return None


def extrair_publicacoes_html(
    html: str,
    portal: PortalConfig,
    url_base: str,
    limite: int = LIMITE_PADRAO,
    metodo: Literal["httpx_bs4", "selenium"] = "httpx_bs4",
) -> list[PublicacaoIES]:
    """Extrai até ``limite`` publicações do HTML de um portal."""
    soup = BeautifulSoup(html, "html.parser")
    # Menu, rodapé e barras laterais só trazem links de navegação/repetidos.
    # Preserva <header>/<footer> dentro de <article> ou <main> (cards de notícia).
    for tag in soup.select("nav, aside, script, style"):
        tag.decompose()
    for tag in soup.select("header, footer"):
        if tag.find_parent(["article", "main"]) is None:
            tag.decompose()

    registros: list[PublicacaoIES] = []
    urls_vistas: set[str] = set()

    def adicionar(registro: PublicacaoIES | None) -> bool:
        if registro is None:
            return False
        chave = str(registro.url)
        if chave in urls_vistas:
            return False
        urls_vistas.add(chave)
        registros.append(registro)
        return len(registros) >= limite

    # Mapeia os blocos de notícia conhecidos para associar o link ao card inteiro
    # (garante que título, resumo e data venham do mesmo registro).
    containers_conhecidos = {
        id(el)
        for seletor in portal.seletores_container
        for el in soup.select(seletor)
    }

    def container_do_link(link: Tag) -> Tag:
        for ancestral in link.parents:
            if not isinstance(ancestral, Tag) or ancestral.name in ("body", "html"):
                break
            if id(ancestral) in containers_conhecidos:
                return ancestral
        container = link.parent if isinstance(link.parent, Tag) else link
        # Sobe um nível para enxergar data/resumo vizinhos do título.
        if container.parent is not None and isinstance(container.parent, Tag):
            container = container.parent
        return container

    # 1) Links de título conferidos no portal ao vivo.
    for seletor in portal.seletores_link:
        for link in soup.select(seletor):
            if adicionar(
                _registro_a_partir_de_link(
                    link, container_do_link(link), portal, url_base, metodo
                )
            ):
                return registros

    # 2) Blocos de notícia conhecidos de cada portal.
    for seletor in portal.seletores_container if not registros else ():
        for container in soup.select(seletor):
            link = container.select_one(
                "h1 a[href], h2 a[href], h3 a[href], h4 a[href], "
                "h5 a[href], h6 a[href]"
            ) or container.select_one("a[href]")
            if link is not None and adicionar(
                _registro_a_partir_de_link(link, container, portal, url_base, metodo)
            ):
                return registros
        if registros:
            # O primeiro seletor que encontra registros é o da estrutura
            # atual do portal; os demais são apenas reserva.
            break

    # 3) Reserva genérica: links dentro de títulos.
    if len(registros) < limite:
        for link in soup.select(
            "h2 a[href], h3 a[href], h4 a[href], h5 a[href]"
        ):
            if adicionar(
                _registro_a_partir_de_link(
                    link, container_do_link(link), portal, url_base, metodo
                )
            ):
                break

    return registros[:limite]


def coletar_estatico(
    client: httpx.Client, portal: PortalConfig, limite: int = LIMITE_PADRAO
) -> list[PublicacaoIES]:
    """Coleta primária: HTTPX + BeautifulSoup4."""
    resposta = client.get(portal.url, timeout=15.0)
    resposta.raise_for_status()
    return extrair_publicacoes_html(
        resposta.text, portal, str(resposta.url), limite, metodo="httpx_bs4"
    )


# ============================================================================
# 5. FALLBACK DINÂMICO (SELENIUM WEBDRIVER HEADLESS)
# ============================================================================


def coletar_com_selenium(
    portal: PortalConfig, limite: int = LIMITE_PADRAO
) -> list[PublicacaoIES]:
    """
    Fallback dinâmico com Selenium WebDriver em modo headless.

    Usa somente esperas explícitas (WebDriverWait + expected_conditions)
    e garante o encerramento do navegador com try/finally.
    """
    # Import tardio: quem só usa a coleta estática não precisa do Selenium.
    from selenium import webdriver
    from selenium.common.exceptions import TimeoutException
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support import expected_conditions as EC
    from selenium.webdriver.support.ui import WebDriverWait

    opcoes = Options()
    opcoes.add_argument("--headless=new")
    opcoes.add_argument("--no-sandbox")
    opcoes.add_argument("--disable-gpu")
    opcoes.add_argument(f"--user-agent={USER_AGENT}")

    driver = webdriver.Chrome(options=opcoes)
    try:
        driver.get(portal.url)
        try:
            WebDriverWait(driver, TIMEOUT_SEGUNDOS).until(
                EC.presence_of_all_elements_located(
                    (
                        By.CSS_SELECTOR,
                        "article a[href], h2 a[href], h3 a[href], "
                        "h4 a[href], h5 a[href]",
                    )
                )
            )
        except TimeoutException:
            logger.warning(
                "%s: nenhum título apareceu no Selenium; "
                "tentando extrair do HTML mesmo assim.",
                portal.sigla,
            )
        html = driver.page_source
        url_final = driver.current_url
    finally:
        driver.quit()

    return extrair_publicacoes_html(
        html, portal, url_final, limite, metodo="selenium"
    )


# ============================================================================
# 6. ORQUESTRAÇÃO POR PORTAL E ISOLAMENTO DE FALHAS
# ============================================================================


def coletar_portal(
    client: httpx.Client,
    portal: PortalConfig,
    limite: int = LIMITE_PADRAO,
    usar_selenium: bool = True,
) -> list[PublicacaoIES]:
    """Coleta um portal com governança, fallback e isolamento de falha."""
    if not verificar_robots_txt(client, portal.url):
        logger.warning(
            "%s: coleta não realizada (robots.txt ou indisponibilidade).",
            portal.sigla,
        )
        return []

    registros: list[PublicacaoIES] = []
    try:
        registros = coletar_estatico(client, portal, limite)
        logger.info(
            "%s: %d registro(s) via HTTPX + BeautifulSoup4.",
            portal.sigla, len(registros),
        )
    except Exception as exc:
        logger.error("%s: falha na coleta estática: %s", portal.sigla, exc)

    if len(registros) < limite and usar_selenium:
        logger.info(
            "%s: HTML estático insuficiente (%d/%d); acionando Selenium.",
            portal.sigla, len(registros), limite,
        )
        try:
            via_selenium = coletar_com_selenium(portal, limite)
            urls = {str(r.url) for r in registros}
            registros.extend(r for r in via_selenium if str(r.url) not in urls)
            registros = registros[:limite]
        except Exception as exc:
            logger.error("%s: falha no fallback Selenium: %s", portal.sigla, exc)

    return registros


def coletar_todos(
    limite: int = LIMITE_PADRAO,
    usar_selenium: bool = True,
    intervalo: float = INTERVALO_PADRAO,
    portais: tuple[PortalConfig, ...] = PORTAIS,
) -> list[PublicacaoIES]:
    """Coleta os três portais, isolando a falha de cada um."""
    todos: list[PublicacaoIES] = []
    with httpx.Client(
        timeout=15.0,
        follow_redirects=True,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "pt-BR,pt;q=0.9",
        },
    ) as client:
        for indice, portal in enumerate(portais):
            if indice > 0 and intervalo > 0:
                time.sleep(intervalo)  # rate limiting entre portais
            try:
                registros = coletar_portal(client, portal, limite, usar_selenium)
            except Exception as exc:  # última linha de defesa
                logger.error("%s: erro inesperado: %s", portal.sigla, exc)
                registros = []
            todos.extend(registros)
            logger.info(
                "%s: %d registro(s) consolidados.", portal.sigla, len(registros)
            )
    return todos


# ============================================================================
# 7. EXPORTAÇÃO (JSON / CSV) E INTERFACE DE LINHA DE COMANDO (CLI)
# ============================================================================


def exportar_json(registros: list[PublicacaoIES], caminho: Path) -> Path:
    dados = [r.model_dump(mode="json") for r in registros]
    caminho.write_text(
        json.dumps(dados, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return caminho


def exportar_csv(registros: list[PublicacaoIES], caminho: Path) -> Path:
    campos = list(PublicacaoIES.model_fields)
    with caminho.open("w", encoding="utf-8", newline="") as arquivo:
        escritor = csv.DictWriter(arquivo, fieldnames=campos, delimiter=",")
        escritor.writeheader()
        for registro in registros:
            escritor.writerow(registro.model_dump(mode="json"))
    return caminho


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Coleta notícias/editais da UFPI, UESPI e IFPI."
    )
    parser.add_argument(
        "--limite", type=int, default=LIMITE_PADRAO,
        help="registros por instituição (padrão: 5)",
    )
    parser.add_argument(
        "--saida-dir", type=Path, default=Path("."),
        help="pasta dos arquivos ies_piaui_dados.json/.csv (padrão: atual)",
    )
    parser.add_argument(
        "--sem-selenium", action="store_true",
        help="desativa o fallback dinâmico com Selenium",
    )
    parser.add_argument(
        "--intervalo", type=float, default=INTERVALO_PADRAO,
        help="segundos de espera entre portais (rate limiting)",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)

    registros = coletar_todos(
        limite=args.limite,
        usar_selenium=not args.sem_selenium,
        intervalo=args.intervalo,
    )

    args.saida_dir.mkdir(parents=True, exist_ok=True)
    caminho_json = exportar_json(registros, args.saida_dir / "ies_piaui_dados.json")
    caminho_csv = exportar_csv(registros, args.saida_dir / "ies_piaui_dados.csv")

    por_instituicao: dict[str, int] = {}
    for registro in registros:
        por_instituicao[registro.instituicao] = (
            por_instituicao.get(registro.instituicao, 0) + 1
        )
    print(f"Registros coletados: {len(registros)} {por_instituicao}")
    print(f"JSON: {caminho_json}")
    print(f"CSV:  {caminho_csv}")

    if not registros:
        print(
            "Nenhum registro coletado. Verifique a conexão e os logs acima.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
