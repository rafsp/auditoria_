"""
sheet_preprocessor.py
=====================
Converte planilhas financeiras em Markdown normalizado de forma determinística.

Pipeline:
  1. Extração posicional  — lê todas as abas com openpyxl, preservando
     células mescladas, sinais estruturais e posição relativa das colunas.
  2. Conversão determinística — transforma o texto posicional em Markdown
     usando regras fixas de código, sem nenhuma chamada de LLM.

A conversão é 100% determinística: mesmo input → mesmo output, sempre.

Uso:
  python sheet_preprocessor.py --arquivo caminho/planilha.xlsx
  python sheet_preprocessor.py --arquivo caminho/planilha.xlsx --saida resultado.md
  python sheet_preprocessor.py --dir caminho/pasta/
  python sheet_preprocessor.py --diagnostico caminho/planilha.xlsx

Dependências:
  pip install openpyxl
"""

import os
import re
import sys
import logging
import argparse
from pathlib import Path

import openpyxl


# ---------------------------------------------------------------------------
# CONFIGURAÇÃO
# ---------------------------------------------------------------------------

MAX_LINHAS_ABA = 500   # limite de linhas por aba lidas da planilha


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
      abas_linhas      : dict — {nome_aba: [lista de listas de células limpas]}
      meta             : dict — metadados do arquivo
    """
    path = Path(caminho)

    if not path.exists():
        raise FileNotFoundError(f"Arquivo não encontrado: {caminho}")

    if path.suffix.lower() not in (".xlsx", ".xls", ".xlsm", ".ods"):
        raise ValueError(f"Extensão não suportada: {path.suffix}")

    wb = openpyxl.load_workbook(caminho, data_only=True)
    resultado_abas  = {}
    abas_matrizes   = {}   # {nome_aba: matriz_final} — usado pela conversão determinística

    for nome_aba in wb.sheetnames:
        ws = wb[nome_aba]

        # --- Ignora abas ocultas (hidden / veryHidden) ---
        if ws.sheet_state in ("hidden", "veryHidden"):
            logger.info(f"  Aba oculta ignorada: '{nome_aba}' (state={ws.sheet_state})")
            continue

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
            resultado_abas[nome_aba]  = "[ABA VAZIA]"
            abas_matrizes[nome_aba]   = []
            continue

        # --- Monta matriz bruta ---
        matriz   = []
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
                val   = merged.get(coord, cell.value)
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
            total      = len(celulas)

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

        resultado_abas[nome_aba]  = "\n".join(linhas_texto)
        abas_matrizes[nome_aba]   = matriz_final

    # --- Monta texto posicional completo ---
    texto_completo = ""
    for nome_aba, conteudo in resultado_abas.items():
        texto_completo += f"\n\n{'='*60}\n"
        texto_completo += f"ABA: \"{nome_aba}\"\n"
        texto_completo += f"{'='*60}\n"
        texto_completo += conteudo

    return {
        "texto_posicional": texto_completo.strip(),
        "abas_matrizes":    abas_matrizes,
        "meta": {
            "nome_arquivo" : path.name,
            "num_abas"     : len(resultado_abas),
            "nomes_abas"   : list(resultado_abas.keys()),
            "total_chars"  : len(texto_completo),
        },
    }


# ---------------------------------------------------------------------------
# CONVERSÃO DETERMINÍSTICA PARA MARKDOWN
# ---------------------------------------------------------------------------

def _celulas_para_linha_md(celulas: list[str]) -> str:
    """Serializa uma lista de células como linha de tabela Markdown."""
    return "| " + " | ".join(celulas) + " |"


def _separador_md(n_colunas: int) -> str:
    """Gera a linha |---|---|...| com n_colunas colunas."""
    return "|" + "|".join(["---"] * n_colunas) + "|"


def _extrair_celulas(linha_posicional: str) -> list[str] | None:
    """
    Extrai as células de uma linha posicional do formato:
      L001 | celula1 | celula2 | ...
      L001 | [ESPARSA] celula1 | celula2 | ...
      L001 | [TÍTULO/RÓTULO] valor

    Retorna None para linhas [LINHA VAZIA] ou marcadores de limite.
    Remove o prefixo de coordenada (L001) e os marcadores de classificação.
    """
    # Ignora linhas de controle
    if "[LINHA VAZIA]" in linha_posicional:
        return None
    if linha_posicional.startswith("[LIMITE"):
        return None

    # Remove coordenada "L001 | " do início
    partes = linha_posicional.split(" | ", 1)
    if len(partes) < 2:
        return None

    conteudo = partes[1]

    # Remove marcadores de classificação
    conteudo = re.sub(r"^\[(ESPARSA|TÍTULO/RÓTULO)\] ", "", conteudo)

    return conteudo.split(" | ")


def _detectar_refs(matriz: list[list[str]]) -> list[str]:
    """Retorna lista de anomalias encontradas na matriz."""
    anomalias = []

    tem_ref = any(
        "#REF!" in cel
        for linha in matriz
        for cel in linha
    )
    if tem_ref:
        anomalias.append("Células com erro #REF! encontradas — verifique referências externas ou fórmulas quebradas.")

    return anomalias


def posicional_para_markdown(texto_posicional: str, abas_matrizes: dict) -> str:
    """
    Converte o texto posicional em Markdown de forma completamente determinística.

    Regras aplicadas:
    - Uma seção ## por aba com o nome exato
    - Linhas [LINHA VAZIA] omitidas
    - Marcadores [ESPARSA] e [TÍTULO/RÓTULO] removidos
    - Coordenadas L001 removidas
    - Primeira linha com dados vira cabeçalho + separador |---|
    - Todas as linhas com o mesmo número de colunas (largura da linha mais larga)
    - — preservado como — (célula vazia intencional)
    - ## Observações ao final de cada aba com anomalias detectadas
    - --- separando cada aba
    """
    # Extrai blocos por aba
    blocos = re.findall(
        r'={60}\nABA: "(.+?)"\n={60}\n(.*?)(?=\n={60}|$)',
        texto_posicional,
        flags=re.DOTALL,
    )

    if not blocos:
        logger.warning("  Nenhuma aba encontrada no texto posicional.")
        return ""

    secoes = []

    for nome_aba, conteudo_aba in blocos:
        conteudo_aba = conteudo_aba.strip()

        # Aba vazia
        if conteudo_aba == "[ABA VAZIA]":
            secao = f"## {nome_aba}\n\n*Aba sem dados.*\n\n## Observações\n- Nenhuma anomalia encontrada.\n\n---"
            secoes.append(secao)
            continue

        # Extrai células de cada linha, descartando vazias e limites
        linhas_md = []
        for linha in conteudo_aba.split("\n"):
            celulas = _extrair_celulas(linha)
            if celulas is not None:
                linhas_md.append(celulas)

        if not linhas_md:
            secao = f"## {nome_aba}\n\n*Aba sem dados visíveis após filtragem.*\n\n## Observações\n- Nenhuma anomalia encontrada.\n\n---"
            secoes.append(secao)
            continue

        # Normaliza largura: todas as linhas com o mesmo nº de colunas
        n_colunas = max(len(l) for l in linhas_md)
        for linha in linhas_md:
            while len(linha) < n_colunas:
                linha.append("—")

        # Monta tabela Markdown
        cabecalho  = linhas_md[0]
        dados      = linhas_md[1:]
        separador  = _separador_md(n_colunas)

        linhas_tabela = [
            _celulas_para_linha_md(cabecalho),
            separador,
        ] + [_celulas_para_linha_md(l) for l in dados]

        tabela = "\n".join(linhas_tabela)

        # Detecta anomalias na matriz original
        matriz = abas_matrizes.get(nome_aba, [])
        anomalias = _detectar_refs(matriz)

        if anomalias:
            obs = "## Observações\n" + "\n".join(f"- {a}" for a in anomalias)
        else:
            obs = "## Observações\n- Nenhuma anomalia encontrada."

        secao = f"## {nome_aba}\n{tabela}\n\n{obs}\n\n---"
        secoes.append(secao)

    return "\n\n".join(secoes)


# ---------------------------------------------------------------------------
# PROCESSAMENTO DE UM ARQUIVO
# ---------------------------------------------------------------------------

def processar_arquivo(caminho: str, saida: str = None) -> str:
    """
    Executa o pipeline completo para um único arquivo:
      1. Extração posicional (openpyxl)
      2. Conversão determinística para Markdown
      3. Salvamento do .md

    Retorna o caminho do arquivo Markdown gerado.
    """
    path = Path(caminho)
    logger.info(f"{'─'*60}")
    logger.info(f"Arquivo  : {path.name}")

    logger.info("  Extraindo conteúdo posicional...")
    resultado = extrair_posicional(caminho)
    meta      = resultado["meta"]
    logger.info(f"  Abas     : {meta['nomes_abas']}")
    logger.info(f"  Chars    : {meta['total_chars']:,}")

    logger.info("  Convertendo para Markdown (modo determinístico)...")
    markdown = posicional_para_markdown(
        texto_posicional=resultado["texto_posicional"],
        abas_matrizes=resultado["abas_matrizes"],
    )
    logger.info(f"  ✓ Markdown gerado — {len(markdown):,} chars")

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

def processar_diretorio(diretorio: str) -> None:
    """
    Processa todos os arquivos .xlsx/.xls/.xlsm/.ods de um diretório.
    """
    extensoes = {".xlsx", ".xls", ".xlsm", ".ods"}
    arquivos  = [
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
            processar_arquivo(str(arquivo))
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
    Exibe o texto posicional sem executar a conversão.
    Útil para inspecionar o que foi extraído da planilha.
    """
    resultado = extrair_posicional(caminho)
    meta      = resultado["meta"]
    texto     = resultado["texto_posicional"]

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
        description="Converte planilhas financeiras em Markdown (modo determinístico, sem LLM)."
    )

    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--arquivo",    "-a", help="Caminho do arquivo .xlsx a processar")
    group.add_argument("--dir",        "-d", help="Diretório com planilhas para processar em lote")
    group.add_argument("--diagnostico",      help="Exibe o texto posicional sem converter")

    parser.add_argument("--saida", "-s", help="Caminho do .md de saída (apenas com --arquivo)", default=None)

    args = parser.parse_args()

    if args.diagnostico:
        diagnosticar(args.diagnostico)

    elif args.arquivo:
        processar_arquivo(caminho=args.arquivo, saida=args.saida)

    elif args.dir:
        processar_diretorio(diretorio=args.dir)


if __name__ == "__main__":
    main()