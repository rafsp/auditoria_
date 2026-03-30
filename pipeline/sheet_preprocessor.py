"""
sheet_preprocessor.py
=====================
Converte planilhas financeiras em Markdown normalizado via Peers Brain SDK.

Pipeline:
  1. Extração posicional  — lê todas as abas com openpyxl, preservando
     células mescladas, sinais estruturais e posição relativa das colunas.
  2. Normalização via LLM — envia o texto posicional ao Peers Brain e
     recebe um Markdown estruturado para consumo por outra LLM.

Uso:
  python sheet_preprocessor.py --arquivo caminho/planilha.xlsx
  python sheet_preprocessor.py --arquivo caminho/planilha.xlsx --saida resultado.md
  python sheet_preprocessor.py --dir caminho/pasta/  (processa todos os .xlsx)
  python sheet_preprocessor.py --diagnostico caminho/planilha.xlsx

Dependências:
  pip install openpyxl pandas
  pip install git+https://peersconsulting@dev.azure.com/peersconsulting/Data%20Science%20Team/_git/Peers%20Brain%20-%20SDK
"""

import os
import re
import sys
import logging
import argparse
from pathlib import Path

import openpyxl
from peersbrain.wrappers.openai import PeersBrainOpenAI


# ---------------------------------------------------------------------------
# CONFIGURAÇÃO
# ---------------------------------------------------------------------------

AUTH_TOKEN     = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiI5YWNhMzQzOS1jODQxLTQ3ZWMtODM1OS0wMmQxYThjOTYxNTciLCJlbWFpbCI6InJhZmFlbC5tb3VyYUBwZWVycy5jb20uYnIiLCJnaXZlbl9uYW1lIjoiUmFmYWVsIiwiZGlzcGxheV9uYW1lIjoiUmFmYWVsIE1lc3F1aXRhIGRlIE1vdXJhIiwidG9rZW5faWQiOiI5ODVjNzI4ZC0zMzcxLTQzZDAtYmVmMC03NDM1MThkOWU3MWUiLCJ0b2tlbl9uYW1lIjoidG9rZW4yIiwiZXhwIjoxNzc2Mjg4MzgzfQ.p6QxhKMkR9QVepsTEVVIKYZNI1JFthsOxygQwarFDdY"
BASE_URL       = "https://azu-fd-ep-peershub-dev-fvgfatb6c6dufkhk.z01.azurefd.net/api/"
MODEL          = "gpt-4o-mini"
MAX_LINHAS_ABA = 500

# Abas com mais de CHUNK_CHARS são divididas em blocos de linhas antes de
# serem enviadas ao modelo. Cada chunk gera um bloco de tabela separado
# que é depois concatenado na seção ## da aba.
# Ajuste conforme o modelo usado: gpt-4o-mini suporta ~16k tokens de saída.
CHUNK_CHARS    = 20_000


# ---------------------------------------------------------------------------
# LOGGING
# ---------------------------------------------------------------------------

LOG_FILE = Path("logs/sheet_preprocessor.log")
LOG_FILE.parent.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)

logger = logging.getLogger("sheet_preprocessor")


# ---------------------------------------------------------------------------
# PROMPT
# ---------------------------------------------------------------------------

PROMPT_NORMALIZACAO = """\
Você é um transcritor de planilhas. Sua única função é converter o conteúdo \
posicional de UMA ABA em Markdown sem alterar, resumir, reorganizar ou interpretar nada.

REGRAS ABSOLUTAS:
- Transcreva cada linha do input como uma linha na tabela de saída
- Preserve TODOS os valores exatamente como estão: números, #REF!, textos
- O valor — significa célula vazia intencional — preserve como — na saída
- O número de colunas da tabela de saída deve ser IDÊNTICO ao número de \
segmentos da linha com mais segmentos no input
- NÃO agrupe, NÃO resuma, NÃO reordene, NÃO interprete hierarquias
- NÃO omita nenhuma linha de dados, mesmo que pareça vazia ou repetitiva
- NÃO substitua — por espaço vazio ou célula vazia
- NÃO introduza células vazias onde o input tem —
- Linhas classificadas como [LINHA VAZIA] no input NÃO devem aparecer na \
tabela de saída — omita-as completamente
- Linhas classificadas como [ESPARSA] ou [TÍTULO/RÓTULO] devem aparecer \
normalmente na tabela, sem o marcador
- Toda tabela Markdown deve ter obrigatoriamente a linha de separação \
|---|---|... após o cabeçalho
- Cada linha do input começa com uma coordenada no formato "L001 | " — \
REMOVA essa coordenada; ela NÃO deve aparecer na tabela de saída
- O título da seção ## deve ser EXATAMENTE o nome da aba informado no cabeçalho \
do input (linha "ABA: ...") — NÃO use títulos genéricos como "Planilha"
- Use sentence case no título da seção: capitalize apenas a primeira letra, \
preservando maiúsculas que já existem no nome original (ex: "ORÇADO X REALIZADO" \
deve permanecer "ORÇADO X REALIZADO" pois é o nome real da aba)
- A seção ## Observações deve aparecer UMA ÚNICA VEZ, ao final da tabela, \
contendo apenas anomalias numéricas (soma de itens ≠ total declarado) e \
erros #REF! encontrados nesta aba. Se não houver nenhuma, escreva \
"## Observações\\n- Nenhuma anomalia encontrada."
- Separe o fim da tabela do início das Observações com uma linha em branco
- NÃO produza mais de uma seção ## Observações por aba

FORMATO DE SAÍDA (para cada aba individualmente):
1. ## [nome exato da aba conforme linha "ABA: ..." do input]
2. Tabela Markdown única com todos os dados da aba
3. Linha em branco
4. ## Observações
5. Lista de anomalias ou "- Nenhuma anomalia encontrada."
6. ---

Comece diretamente com ## [nome da aba]. Sem introdução, sem explicação.
"""


# ---------------------------------------------------------------------------
# EXTRAÇÃO POSICIONAL
# ---------------------------------------------------------------------------

def extrair_posicional(caminho: str, max_linhas: int = MAX_LINHAS_ABA) -> dict:
    """
    Lê todas as abas de uma planilha com openpyxl e retorna uma representação
    posicional em texto que preserva:
      - Células mescladas (valor expandido para todas as células do merge)
      - Posição relativa das colunas
      - Colunas de espaçamento removidas (colunas 100% vazias em todas as linhas)
      - Células vazias substituídas por — após remoção das colunas de espaçamento
      - Largura uniforme garantida após remoção (fix de borda em merges)
      - Classificação de linhas: [LINHA VAZIA], [TÍTULO/RÓTULO], [ESPARSA], dados

    Retorna dict com:
      texto_posicional : str  — conteúdo de todas as abas concatenado
      meta             : dict — metadados do arquivo
    """
    path = Path(caminho)

    if not path.exists():
        raise FileNotFoundError(f"Arquivo não encontrado: {caminho}")

    if path.suffix.lower() not in (".xlsx", ".xls", ".xlsm", ".ods"):
        raise ValueError(f"Extensão não suportada: {path.suffix}")

    wb = openpyxl.load_workbook(caminho, data_only=True)
    resultado_abas = {}

    for nome_aba in wb.sheetnames:
        ws = wb[nome_aba]

        # --- Expande células mescladas ---
        merged = {}
        for merge_range in ws.merged_cells.ranges:
            valor_origem = ws.cell(merge_range.min_row, merge_range.min_col).value
            for row in range(merge_range.min_row, merge_range.max_row + 1):
                for col in range(merge_range.min_col, merge_range.max_col + 1):
                    merged[(row, col)] = valor_origem

        # --- Determina range real de colunas com dados ---
        max_col_com_dados = 0
        for row in ws.iter_rows():
            for cell in row:
                coord = (cell.row, cell.column)
                val = merged.get(coord, cell.value)
                if val is not None and str(val).strip():
                    max_col_com_dados = max(max_col_com_dados, cell.column)

        if max_col_com_dados == 0:
            resultado_abas[nome_aba] = "[ABA VAZIA]"
            continue

        # --- Monta matriz bruta ---
        matriz = []
        truncada = False

        for i, row in enumerate(ws.iter_rows(), start=1):
            if i > max_linhas:
                truncada = True
                break

            linha = []
            for cell in row:
                if cell.column > max_col_com_dados:
                    break
                coord = (cell.row, cell.column)
                val = merged.get(coord, cell.value)
                if val is None:
                    linha.append("∅")
                else:
                    val_str = str(val).replace("\n", " ").replace("\r", "").strip()
                    linha.append(val_str if val_str else "∅")

            matriz.append(linha)

        # --- Padeia linhas para largura uniforme ---
        if matriz:
            num_colunas = max(len(l) for l in matriz)
            for linha in matriz:
                while len(linha) < num_colunas:
                    linha.append("∅")

            # --- Identifica colunas de espaçamento (∅ em 100% das linhas) ---
            colunas_espacamento = set()
            for col_idx in range(num_colunas):
                if all(linha[col_idx] == "∅" for linha in matriz):
                    colunas_espacamento.add(col_idx)

            # --- Remove espaçamentos e substitui ∅ restante por — ---
            matriz_final = [
                [("—" if val == "∅" else val)
                 for idx, val in enumerate(linha)
                 if idx not in colunas_espacamento]
                for linha in matriz
            ]

            # --- Garante largura uniforme após remoção (fix de borda em merges) ---
            if matriz_final:
                largura_final = max(len(l) for l in matriz_final)
                for linha in matriz_final:
                    while len(linha) < largura_final:
                        linha.append("—")

        else:
            matriz_final = []

        # --- Converte para texto posicional com classificação de linhas ---
        linhas_texto = []

        if truncada:
            linhas_texto.append(
                f"[LIMITE: +{ws.max_row - max_linhas} linhas omitidas]"
            )

        for i, celulas in enumerate(matriz_final, start=1):
            nao_vazios = [c for c in celulas if c != "—"]
            total = len(celulas)

            if not nao_vazios:
                linhas_texto.append(f"L{i:03d} | [LINHA VAZIA]")

            elif len(nao_vazios) == 1 and total <= 3:
                linhas_texto.append(
                    f"L{i:03d} | [TÍTULO/RÓTULO] {' | '.join(celulas)}"
                )

            elif len(nao_vazios) / max(total, 1) < 0.2:
                linhas_texto.append(
                    f"L{i:03d} | [ESPARSA] {' | '.join(celulas)}"
                )

            else:
                linhas_texto.append(f"L{i:03d} | {' | '.join(celulas)}")

        resultado_abas[nome_aba] = "\n".join(linhas_texto)

    # --- Monta texto final ---
    texto_completo = ""
    for nome_aba, conteudo in resultado_abas.items():
        texto_completo += f"\n\n{'='*60}\n"
        texto_completo += f"ABA: \"{nome_aba}\"\n"
        texto_completo += f"{'='*60}\n"
        texto_completo += conteudo

    return {
        "texto_posicional": texto_completo.strip(),
        "meta": {
            "nome_arquivo" : path.name,
            "num_abas"     : len(resultado_abas),
            "nomes_abas"   : list(resultado_abas.keys()),
            "total_chars"  : len(texto_completo),
        },
    }


# ---------------------------------------------------------------------------
# NORMALIZAÇÃO VIA PEERS BRAIN
# ---------------------------------------------------------------------------

def _dividir_em_chunks(conteudo_aba: str, chunk_chars: int) -> list[str]:
    """
    Divide o conteúdo posicional de uma aba em blocos de no máximo chunk_chars,
    sempre quebrando em limites de linha (nunca no meio de uma linha L001 | ...).
    """
    linhas = conteudo_aba.split("\n")
    chunks, atual, tam_atual = [], [], 0

    for linha in linhas:
        tam_linha = len(linha) + 1  # +1 pelo \n
        if tam_atual + tam_linha > chunk_chars and atual:
            chunks.append("\n".join(atual))
            atual, tam_atual = [], 0
        atual.append(linha)
        tam_atual += tam_linha

    if atual:
        chunks.append("\n".join(atual))

    return chunks


def _chamar_modelo(
    client: PeersBrainOpenAI,
    model: str,
    mensagem: str,
    nome_aba: str,
    chunk_idx: int = None,
) -> str:
    """
    Faz uma chamada ao modelo e retorna o conteúdo gerado.
    Loga tokens e alerta se truncado.
    """
    label = f"'{nome_aba}'" if chunk_idx is None else f"'{nome_aba}' chunk {chunk_idx}"

    response = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": PROMPT_NORMALIZACAO},
            {"role": "user",   "content": mensagem},
        ],
    )

    stop       = response.choices[0].finish_reason
    tokens_out = response.usage.completion_tokens
    logger.info(f"      {label} — Tokens saída: {tokens_out:,} | Stop: {stop}")

    if stop == "length":
        logger.warning(f"      ⚠ {label} truncado — reduza CHUNK_CHARS ou MAX_LINHAS_ABA")

    return response.choices[0].message.content


def normalizar_para_markdown(
    texto_posicional: str,
    auth_token: str = AUTH_TOKEN,
    base_url: str = BASE_URL,
    model: str = MODEL,
    chunk_chars: int = CHUNK_CHARS,
) -> str:
    """
    Processa cada aba individualmente e concatena os resultados.

    Abas com mais de chunk_chars caracteres são divididas em blocos de linhas
    e enviadas em múltiplas chamadas — cada chunk gera linhas adicionais da
    mesma tabela. Isso evita o truncamento (stop_reason: length) em abas
    com muitos participantes ou colunas largas.

    O nome da aba é sempre passado explicitamente na mensagem para evitar
    títulos genéricos como 'Planilha'.
    """
    client = PeersBrainOpenAI(auth_token=auth_token, base_url=base_url)

    # Extrai blocos: ABA: "nome" / conteúdo
    blocos = re.findall(
        r'={60}\nABA: "(.+?)"\n={60}\n(.*?)(?=\n={60}|$)',
        texto_posicional,
        flags=re.DOTALL,
    )

    if not blocos:
        logger.warning("  Nenhuma aba encontrada no texto posicional — verifique o formato.")
        return ""

    logger.info(f"  Processando {len(blocos)} aba(s) individualmente...")

    secoes = []

    for nome_aba, conteudo_aba in blocos:
        conteudo_aba = conteudo_aba.strip()
        logger.info(f"    Aba: '{nome_aba}' — {len(conteudo_aba):,} chars")

        # ── Aba pequena: uma única chamada ────────────────────────────────
        if len(conteudo_aba) <= chunk_chars:
            mensagem = (
                f"ABA: \"{nome_aba}\"\n\n"
                f"Conteúdo posicional desta aba:\n\n"
                f"{conteudo_aba}"
            )
            secoes.append(_chamar_modelo(client, model, mensagem, nome_aba))
            continue

        # ── Aba grande: chunking ───────────────────────────────────────────
        chunks = _dividir_em_chunks(conteudo_aba, chunk_chars)
        total  = len(chunks)
        logger.info(f"      → Dividida em {total} chunks de ~{chunk_chars:,} chars")

        partes_tabela  = []  # linhas de tabela dos chunks intermediários
        observacoes    = []  # seção ## Observações do último chunk
        separador_final = "---"

        for i, chunk in enumerate(chunks, start=1):
            is_primeiro = (i == 1)
            is_ultimo   = (i == total)

            if is_primeiro:
                # Primeiro chunk: pede cabeçalho + tabela + observações normais
                mensagem = (
                    f"ABA: \"{nome_aba}\"\n\n"
                    f"Conteúdo posicional desta aba (parte {i} de {total}):\n\n"
                    f"{chunk}\n\n"
                    f"INSTRUÇÃO EXTRA: Este é o primeiro bloco de uma aba grande. "
                    f"Gere o cabeçalho ## e a tabela Markdown normalmente. "
                    f"NÃO gere ## Observações nem --- ainda — eles virão no último bloco."
                )
            elif is_ultimo:
                # Último chunk: pede apenas as linhas restantes + observações + ---
                mensagem = (
                    f"ABA: \"{nome_aba}\"\n\n"
                    f"Conteúdo posicional desta aba (parte {i} de {total} — ÚLTIMO BLOCO):\n\n"
                    f"{chunk}\n\n"
                    f"INSTRUÇÃO EXTRA: Este é o último bloco. NÃO repita o cabeçalho ##. "
                    f"Gere APENAS as linhas de tabela correspondentes a este bloco (sem |---|...| novamente), "
                    f"seguidas de uma linha em branco, ## Observações e ---."
                )
            else:
                # Chunk intermediário: apenas linhas de tabela, sem cabeçalho nem rodapé
                mensagem = (
                    f"ABA: \"{nome_aba}\"\n\n"
                    f"Conteúdo posicional desta aba (parte {i} de {total}):\n\n"
                    f"{chunk}\n\n"
                    f"INSTRUÇÃO EXTRA: Este é um bloco intermediário. "
                    f"NÃO repita o cabeçalho ##, NÃO repita |---|...|, NÃO gere ## Observações nem ---. "
                    f"Gere APENAS as linhas de tabela | ... | correspondentes a este bloco."
                )

            resultado = _chamar_modelo(client, model, mensagem, nome_aba, chunk_idx=i)
            partes_tabela.append(resultado.strip())

        secoes.append("\n".join(partes_tabela))

    markdown = "\n\n".join(secoes)
    logger.info(f"  ✓ Markdown gerado — {len(markdown):,} chars")
    return markdown


# ---------------------------------------------------------------------------
# PROCESSAMENTO DE UM ARQUIVO
# ---------------------------------------------------------------------------

def processar_arquivo(
    caminho: str,
    saida: str = None,
    auth_token: str = AUTH_TOKEN,
    base_url: str = BASE_URL,
    model: str = MODEL,
) -> str:
    """
    Executa o pipeline completo para um único arquivo:
      1. Extração posicional
      2. Normalização via LLM
      3. Salvamento do .md

    Retorna o caminho do arquivo Markdown gerado.
    """
    path = Path(caminho)
    logger.info(f"{'─'*60}")
    logger.info(f"Arquivo  : {path.name}")

    logger.info("  Extraindo conteúdo posicional...")
    resultado = extrair_posicional(caminho)
    meta = resultado["meta"]
    logger.info(f"  Abas     : {meta['nomes_abas']}")
    logger.info(f"  Chars    : {meta['total_chars']:,}")

    markdown = normalizar_para_markdown(
        texto_posicional=resultado["texto_posicional"],
        auth_token=auth_token,
        base_url=base_url,
        model=model,
    )

    if saida:
        caminho_saida = Path(saida)
    else:
        caminho_saida = path.with_name(path.stem + "_normalizado.md")

    caminho_saida.write_text(markdown, encoding="utf-8")
    logger.info(f"  Salvo em : {caminho_saida}")

    return str(caminho_saida)


# ---------------------------------------------------------------------------
# PROCESSAMENTO EM LOTE
# ---------------------------------------------------------------------------

def processar_diretorio(
    diretorio: str,
    auth_token: str = AUTH_TOKEN,
    base_url: str = BASE_URL,
    model: str = MODEL,
) -> None:
    """
    Processa todos os arquivos .xlsx/.xls/.xlsm/.ods de um diretório.
    """
    extensoes = {".xlsx", ".xls", ".xlsm", ".ods"}
    arquivos = [
        p for p in Path(diretorio).iterdir()
        if p.suffix.lower() in extensoes
    ]

    if not arquivos:
        logger.warning(f"Nenhum arquivo encontrado em: {diretorio}")
        return

    logger.info(f"Encontrados {len(arquivos)} arquivo(s) em '{diretorio}'")

    resultados = {"ok": [], "erro": []}

    for arquivo in sorted(arquivos):
        try:
            processar_arquivo(
                str(arquivo),
                auth_token=auth_token,
                base_url=base_url,
                model=model,
            )
            resultados["ok"].append(arquivo.name)
        except Exception as e:
            logger.exception(f"  ✗ Erro em {arquivo.name}")
            resultados["erro"].append((arquivo.name, str(e)))

    logger.info(f"{'='*60}")
    logger.info(f"Resumo: {len(resultados['ok'])} OK  |  {len(resultados['erro'])} erro(s)")
    for nome, erro in resultados["erro"]:
        logger.error(f"  ✗ {nome}: {erro}")


# ---------------------------------------------------------------------------
# DIAGNÓSTICO
# ---------------------------------------------------------------------------

def diagnosticar(caminho: str) -> None:
    """
    Exibe o texto posicional sem chamar a LLM.
    Útil para verificar se a extração está correta antes de chamar o modelo.
    """
    resultado = extrair_posicional(caminho)
    meta = resultado["meta"]
    texto = resultado["texto_posicional"]

    print(f"Arquivo  : {meta['nome_arquivo']}")
    print(f"Abas     : {meta['nomes_abas']}")
    print(f"Chars    : {meta['total_chars']:,}")
    print(f"Linhas   : {texto.count(chr(10)):,}")
    print()

    linha_mais_larga = max(texto.split("\n"), key=lambda l: l.count("|"), default="")
    print(f"Linha mais larga: {linha_mais_larga.count('|')} colunas")
    print(linha_mais_larga[:300], "..." if len(linha_mais_larga) > 300 else "")
    print()
    print("─── Texto posicional completo ───")
    print(texto)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Converte planilhas financeiras em Markdown via Peers Brain."
    )

    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--arquivo", "-a", help="Caminho do arquivo .xlsx a processar")
    group.add_argument("--dir",     "-d", help="Diretório com planilhas para processar em lote")
    group.add_argument("--diagnostico",   help="Exibe o texto posicional sem chamar a LLM")

    parser.add_argument("--saida",  "-s", help="Caminho do .md de saída (apenas com --arquivo)", default=None)
    parser.add_argument("--token",  "-t", help="Peers Brain auth token (padrão: PEERSBRAIN_TOKEN)", default=AUTH_TOKEN)
    parser.add_argument("--url",    "-u", help=f"Base URL do Peers Brain (padrão: {BASE_URL})", default=BASE_URL)
    parser.add_argument("--model",  "-m", help=f"Modelo a usar (padrão: {MODEL})", default=MODEL)

    args = parser.parse_args()

    if args.diagnostico:
        diagnosticar(args.diagnostico)

    elif args.arquivo:
        processar_arquivo(
            caminho=args.arquivo,
            saida=args.saida,
            auth_token=args.token,
            base_url=args.url,
            model=args.model,
        )

    elif args.dir:
        processar_diretorio(
            diretorio=args.dir,
            auth_token=args.token,
            base_url=args.url,
            model=args.model,
        )


if __name__ == "__main__":
    main()