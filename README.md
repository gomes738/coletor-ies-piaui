# Coletor de Publicações das IES do Piauí

Atividade 1 da Unidade 4 (Automação Web com Python): monitor acadêmico que
coleta notícias, editais e comunicados recentes dos portais oficiais da
**UFPI**, da **UESPI** e do **IFPI** e consolida tudo em JSON e CSV.

## Como executar

```bash
# 1. Criar e ativar o ambiente virtual
python -m venv .venv
# Windows:
.venv\Scripts\activate
# Linux/macOS:
source .venv/bin/activate

# 2. Instalar as dependências
cc

# 3. Rodar o coletor (gera ies_piaui_dados.json e ies_piaui_dados.csv)
python coletor_ies_piaui.py
```

Opções úteis:

```bash
python coletor_ies_piaui.py --limite 5        # registros por instituição
python coletor_ies_piaui.py --sem-selenium    # só coleta estática
python coletor_ies_piaui.py --saida-dir dados # pasta de saída
```

Para o fallback com Selenium é preciso ter o Google Chrome instalado
(o Selenium Manager baixa o ChromeDriver compatível automaticamente).

## Testes

```bash
pytest -q
```

Os testes usam mocks de rede (`httpx.MockTransport`) e não acessam os
portais de verdade. Eles cobrem os casos CT-01 a CT-05 da atividade.

## Como cada requisito foi atendido

| Etapa da atividade | Implementação |
|---|---|
| 1. Governança (`robots.txt`) | `verificar_robots_txt()` baixa o `/robots.txt` com HTTPX e timeout explícito e interpreta as regras com `urllib.robotparser.RobotFileParser`. Rota bloqueada não é raspada; há `time.sleep` entre portais (rate limiting) e `User-Agent` descritivo. |
| 2. Coleta estática | `httpx.Client(timeout=15.0, follow_redirects=True)` + BeautifulSoup4. Seletores conferidos nos portais ao vivo em 16/12/2026 (UFPI/Joomla: `main h2 > a[href*="/ultimas-noticias-ufpi/"]`; UESPI: `article > h5 > a` com URLs `/noticia/` e `/edital/`; IFPI/Plone: `div.tileItem h2.tileHeadline > a.summary.url`), com reservas genéricas de blocos e de links em títulos `h2`–`h5`. URLs absolutas via `urljoin`, mínimo de 5 registros por instituição. |
| 3. Fallback dinâmico | Se o HTML estático entregar menos registros que o limite, `coletar_com_selenium()` abre o portal com `--headless=new`, espera com `WebDriverWait` + `expected_conditions` (só esperas explícitas) e fecha o navegador em `try/finally: driver.quit()`. |
| 4. Validação | Modelo Pydantic v2 `PublicacaoIES`: limpa espaços residuais, exige título mínimo e `url` válida e não vazia (`HttpUrl`). Cada portal é coletado isolado: timeout ou erro HTTP em um não interrompe os demais. |
| 5. Persistência | `ies_piaui_dados.json` (UTF-8, `indent=2`, acentos preservados) e `ies_piaui_dados.csv` (UTF-8, com cabeçalho). |

## Estrutura dos dados

Cada registro tem: `instituicao`, `titulo`, `url`, `resumo` (quando
disponível), `data_publicacao` (quando disponível), `fonte_url`,
`metodo_coleta` (`httpx_bs4` ou `selenium`) e `coletado_em`.

## Observações

- Portais reais mudam o HTML e às vezes bloqueiam acessos automatizados
  (HTTP 403/timeout). Nesses casos o log mostra o que aconteceu em cada
  portal e a coleta dos demais continua normalmente.
- Se um portal mudar a estrutura, ajuste os seletores em `PORTAIS`
  (início de `coletor_ies_piaui.py`) depois de inspecionar a página no
  DevTools do navegador.
