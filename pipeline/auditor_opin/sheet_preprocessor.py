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
  python sheet_preprocessor.py --arquivo caminho/planilha.xlsm --saida resultado.md
  python sheet_preprocessor.py --dir caminho/pasta/
  python sheet_preprocessor.py --diagnostico caminho/planilha.xlsx

Formatos suportados no fluxo atual:
  .xlsx
  .xlsm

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

# Formatos efetivamente suportados no preprocessor atual
SUPPORTED_SPREADSHEET_EXTENSIONS: frozenset[str] = frozenset({
    ".xlsx",
    ".xlsm",
})


def _validate_supported_extension(path: Path) -> None:
    """
    Valida se a extensão do arquivo é suportada pelo preprocessor atual.
    """
    suffix = path.suffix.lower()
    if suffix not in SUPPORTED_SPREADSHEET_EXTENSIONS:
        allowed = ", ".join(sorted(SUPPORTED_SPREADSHEET_EXTENSIONS))
        raise ValueError(
            f"Extensão não suportada: {path.suffix}. "
            f"Extensões suportadas no fluxo atual: {allowed}"
        )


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

def _classify_row_type(celulas: list[str]) -> str:
    """
    Classifica uma linha da matriz final em uma das categorias:
      - empty
      - label
      - sparse
      - data
    """
    nao_vazios = [c for c in celulas if c != "—"]
    total = len(celulas)

    if not nao_vazios:
        return "empty"
    if len(nao_vazios) == 1 and total <= 3:
        return "label"
    if len(nao_vazios) / max(total, 1) < 0.2:
        return "sparse"
    return "data"


def _row_non_empty_score(celulas: list[str]) -> int:
    """
    Score simples de densidade da linha, usado para sugerir candidatos a header.
    """
    return sum(1 for c in celulas if c != "—")


def _guess_header_candidate_rows(
    matriz_final: list[list[str]],
    top_k: int = 5,
) -> list[dict]:
    """
    Sugere linhas candidatas a cabeçalho, sem ainda mudar a lógica de markdown.

    Critérios:
      - prioriza linhas do tipo 'data'
      - só considera as primeiras 15 linhas
      - usa densidade de células não-vazias como score base
    """
    candidates: list[dict] = []

    for idx, linha in enumerate(matriz_final[:15], start=1):
        row_type = _classify_row_type(linha)
        if row_type != "data":
            continue

        score = _row_non_empty_score(linha)
        candidates.append({
            "row_index": idx,
            "score": score,
            "preview": linha[:8],  # preview curto para debug
        })

    candidates.sort(key=lambda x: (-x["score"], x["row_index"]))
    return candidates[:top_k]


def _first_last_non_empty_row_indices(matriz_final: list[list[str]]) -> tuple[int | None, int | None]:
    """
    Retorna (primeira_linha_nao_vazia, ultima_linha_nao_vazia) em índice 1-based.
    """
    non_empty_indices = [
        idx for idx, linha in enumerate(matriz_final, start=1)
        if any(c != "—" for c in linha)
    ]
    if not non_empty_indices:
        return None, None
    return non_empty_indices[0], non_empty_indices[-1]


def extrair_posicional(caminho: str, max_linhas: int = MAX_LINHAS_ABA, from_path: bool = True) -> dict:
    """
    Lê todas as abas de uma planilha suportada (.xlsx/.xlsm) com openpyxl
    e retorna uma representação posicional em texto que preserva:
      - Células mescladas (valor expandido para todas as células do merge)
      - Posição relativa das colunas
      - Colunas de espaçamento removidas (colunas 100% vazias em todas as linhas)
      - Células vazias substituídas por — após remoção das colunas de espaçamento
      - Largura uniforme garantida após remoção (fix de borda em merges)
      - Classificação de linhas: [LINHA VAZIA], [TÍTULO/RÓTULO], [ESPARSA], dados

    Retorna dict com:
    texto_posicional : str  — conteúdo de todas as abas concatenado
    abas_matrizes    : dict — {nome_aba: [lista de listas de células limpas]}
    meta             : dict — metadados do arquivo e por aba, incluindo truncamento
    """
    if from_path:
        path = Path(caminho)
        if not path.exists():
            raise FileNotFoundError(f"Arquivo não encontrado: {caminho}")
        _validate_supported_extension(path)

    wb = openpyxl.load_workbook(caminho, data_only=True)
    resultado_abas  = {}
    abas_matrizes   = {}   # {nome_aba: matriz_final} — usado pela conversão determinística
    abas_meta       = {}   # {nome_aba: metadados estruturados da aba}

    for nome_aba in wb.sheetnames:
        ws = wb[nome_aba]

        # --- Ignora abas ocultas (hidden / veryHidden) ---
        if ws.sheet_state in ("hidden", "veryHidden"):
            logger.info(f"  Aba oculta ignorada: '{nome_aba}' (state={ws.sheet_state})")
            continue

        # --- Expande células mescladas ---
        merged = {}
        merged_ranges_count = len(ws.merged_cells.ranges)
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
            abas_matrizes[nome_aba] = []
            abas_meta[nome_aba] = {
                "sheet_name": nome_aba,
                "sheet_state": ws.sheet_state,
                "is_empty": True,
                "is_truncated": False,
                "original_max_row": ws.max_row,
                "rows_read": 0,
                "omitted_rows": 0,
                "max_col_with_data": 0,
                "final_row_count": 0,
                "final_col_count": 0,
            }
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
        row_type_counts = {
            "empty": 0,
            "label": 0,
            "sparse": 0,
            "data": 0,
        }
        linhas_texto = []

        if truncada:
            linhas_texto.append(
                f"[LIMITE: +{ws.max_row - max_linhas} linhas omitidas]"
            )

        for i, celulas in enumerate(matriz_final, start=1):
            row_type = _classify_row_type(celulas)
            row_type_counts[row_type] += 1

            nao_vazios = [c for c in celulas if c != "—"]
            total = len(celulas)

            if row_type == "empty":
                linhas_texto.append(f"L{i:03d} | [LINHA VAZIA]")
            elif row_type == "label":
                linhas_texto.append(
                    f"L{i:03d} | [TÍTULO/RÓTULO] {' | '.join(celulas)}"
                )
            elif row_type == "sparse":
                linhas_texto.append(
                    f"L{i:03d} | [ESPARSA] {' | '.join(celulas)}"
                )
            else:
                linhas_texto.append(f"L{i:03d} | {' | '.join(celulas)}")

        resultado_abas[nome_aba]  = "\n".join(linhas_texto)
        abas_matrizes[nome_aba]   = matriz_final
        final_col_count = max((len(l) for l in matriz_final), default=0)
        
        anomalias = _detectar_refs(matriz_final)
        first_non_empty_row_index, last_non_empty_row_index = _first_last_non_empty_row_indices(matriz_final)
        header_candidate_rows = _guess_header_candidate_rows(matriz_final)

        abas_meta[nome_aba] = {
            "sheet_name": nome_aba,
            "sheet_state": ws.sheet_state,
            "is_empty": False,
            "is_truncated": truncada,
            "original_max_row": ws.max_row,
            "rows_read": len(matriz),
            "omitted_rows": max(ws.max_row - max_linhas, 0) if truncada else 0,
            "max_col_with_data": max_col_com_dados,
            "final_row_count": len(matriz_final),
            "final_col_count": final_col_count,
            "merged_ranges_count": merged_ranges_count,
            "spacing_columns_removed_count": len(colunas_espacamento) if matriz else 0,
            "row_type_counts": row_type_counts,
            "non_empty_row_count": len(matriz_final) - row_type_counts["empty"],
            "empty_row_count": row_type_counts["empty"],
            "first_non_empty_row_index": first_non_empty_row_index,
            "last_non_empty_row_index": last_non_empty_row_index,
            "header_candidate_rows": header_candidate_rows,
            "contains_ref_error": bool(anomalias),
            "anomalies": anomalias,
        }

    # --- Monta texto posicional completo ---
    texto_completo = ""
    for nome_aba, conteudo in resultado_abas.items():
        texto_completo += f"\n\n{'='*60}\n"
        texto_completo += f"ABA: \"{nome_aba}\"\n"
        texto_completo += f"{'='*60}\n"
        texto_completo += conteudo

    truncated_sheets = [
        nome for nome, info in abas_meta.items()
        if info.get("is_truncated")
    ]

    return {
        "texto_posicional": texto_completo.strip(),
        "abas_matrizes": abas_matrizes,
        "meta": {
            "num_abas": len(resultado_abas),
            "nomes_abas": list(resultado_abas.keys()),
            "total_chars": len(texto_completo),
            "has_truncated_sheets": bool(truncated_sheets),
            "truncated_sheets": truncated_sheets,
            "max_linhas_por_aba": max_linhas,
            "sheets": abas_meta,
        },
    }


# ---------------------------------------------------------------------------
# CONVERSÃO DETERMINÍSTICA PARA MARKDOWN
# ---------------------------------------------------------------------------

def _escape_md_cell(value: str) -> str:
    """
    Escapa conteúdo de célula para uso seguro em tabela Markdown.

    Regras:
      - `|` vira `\\|`
      - quebras de linha residuais viram espaço
      - tabs viram espaço
      - espaços múltiplos são colapsados
      - None vira string vazia
    """
    if value is None:
        return ""

    text = str(value)
    text = text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    text = text.replace("\t", " ")
    text = text.replace("|", r"\|")
    text = re.sub(r"\s{2,}", " ", text).strip()
    return text


def _celulas_para_linha_md(celulas: list[str]) -> str:
    """Serializa uma lista de células como linha de tabela Markdown."""
    escaped = [_escape_md_cell(c) for c in celulas]
    return "| " + " | ".join(escaped) + " |"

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

def _resolve_header_row_index(
    matriz_final: list[list[str]],
    sheet_meta: dict | None = None,
) -> int | None:
    """
    Resolve a linha de cabeçalho (índice 1-based na matriz da aba).

    Prioridade:
      1. usa `header_candidate_rows` vindos do metadata da aba
      2. recalcula candidatos localmente com `_guess_header_candidate_rows(...)`
      3. fallback para a primeira linha não-vazia
    """
    if not matriz_final:
        return None

    # 1) prioridade para metadata já calculado na extração
    if isinstance(sheet_meta, dict):
        candidates = sheet_meta.get("header_candidate_rows") or []
        if candidates:
            row_index = candidates[0].get("row_index")
            if isinstance(row_index, int) and 1 <= row_index <= len(matriz_final):
                return row_index

    # 2) fallback local
    local_candidates = _guess_header_candidate_rows(matriz_final)
    if local_candidates:
        row_index = local_candidates[0].get("row_index")
        if isinstance(row_index, int) and 1 <= row_index <= len(matriz_final):
            return row_index

    # 3) última linha de defesa: primeira linha não-vazia
    for idx, linha in enumerate(matriz_final, start=1):
        if any(c != "—" for c in linha):
            return idx

    return None


def _render_pre_table_context(rows: list[list[str]]) -> str:
    """
    Renderiza linhas anteriores ao cabeçalho como contexto textual,
    sem transformá-las em tabela Markdown.
    """
    rendered: list[str] = []

    for row in rows:
        values = [str(c).strip() for c in row if str(c).strip() and c != "—"]
        if not values:
            continue

        # junta sem usar pipes para não formar pseudo-tabela
        line = " • ".join(_escape_md_cell(v) for v in values)
        rendered.append(f"- {line}")

    if not rendered:
        return ""

    return "Contexto pré-tabela:\n" + "\n".join(rendered)

def posicional_para_markdown(
    texto_posicional: str,
    abas_matrizes: dict,
    abas_meta: dict | None = None,
) -> str:
    """
    Converte o texto posicional em Markdown de forma completamente determinística.

    Regras aplicadas:
    - Uma seção ## por aba com o nome exato
    - A tabela principal da aba não usa mais automaticamente a primeira linha visível
    como cabeçalho; a linha de header é inferida por metadata/heurística
    - Linhas anteriores ao cabeçalho são preservadas como contexto textual
    - Linhas vazias não entram na tabela
    - Todas as linhas da tabela são normalizadas para o mesmo número de colunas
    - — preservado como — (célula vazia intencional)
    - ## Observações ao final de cada aba com anomalias detectadas e metadados úteis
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
        sheet_meta = (abas_meta or {}).get(nome_aba, {})
        matriz = abas_matrizes.get(nome_aba, [])

        # Aba vazia
        if conteudo_aba == "[ABA VAZIA]" or not matriz:
            obs_lines = ["- Nenhuma anomalia encontrada."]
            if sheet_meta:
                obs_lines.append("- Aba sem dados.")
            secao = f"## {nome_aba}\n\n*Aba sem dados.*\n\n## Observações\n" + "\n".join(obs_lines) + "\n\n---"
            secoes.append(secao)
            continue

        # Resolve linha de cabeçalho na matriz original (1-based)
        header_row_index = _resolve_header_row_index(matriz, sheet_meta=sheet_meta)
        if header_row_index is None:
            header_row_index = 1

        # Separa contexto pré-tabela e corpo tabular
        pre_rows = []
        table_rows = []

        for idx, row in enumerate(matriz, start=1):
            if not any(c != "—" for c in row):
                continue

            if idx < header_row_index:
                pre_rows.append(row)
            else:
                table_rows.append(row)

        if not table_rows:
            secao = (
                f"## {nome_aba}\n\n"
                f"*Aba sem dados visíveis após seleção de cabeçalho.*\n\n"
                f"## Observações\n"
                f"- Linha de cabeçalho inferida: {header_row_index}\n\n---"
            )
            secoes.append(secao)
            continue

        # Normaliza largura
        n_colunas = max(len(l) for l in table_rows)
        normalized_rows = []
        for linha in table_rows:
            row_copy = list(linha)
            while len(row_copy) < n_colunas:
                row_copy.append("—")
            normalized_rows.append(row_copy)

        cabecalho = normalized_rows[0]
        dados = normalized_rows[1:]
        separador = _separador_md(n_colunas)

        linhas_tabela = [
            _celulas_para_linha_md(cabecalho),
            separador,
        ] + [_celulas_para_linha_md(l) for l in dados]

        tabela = "\n".join(linhas_tabela)

        context_block = _render_pre_table_context(pre_rows)
        if context_block:
            context_block += "\n\n"

        # Observações
        anomalias = list(sheet_meta.get("anomalies") or _detectar_refs(matriz))
        obs_lines = []

        obs_lines.append(f"- Linha de cabeçalho inferida: {header_row_index}")

        if sheet_meta.get("is_truncated"):
            obs_lines.append(
                f"- Aba truncada: {sheet_meta.get('omitted_rows', 0)} linha(s) omitida(s)."
            )

        header_candidates = sheet_meta.get("header_candidate_rows") or []
        if header_candidates:
            obs_lines.append(
                f"- Candidatos de cabeçalho considerados: "
                f"{[c.get('row_index') for c in header_candidates]}"
            )

        if anomalias:
            obs_lines.extend(f"- {a}" for a in anomalias)
        else:
            obs_lines.append("- Nenhuma anomalia encontrada.")

        secao = (
            f"## {nome_aba}\n\n"
            f"{context_block}"
            f"{tabela}\n\n"
            f"## Observações\n"
            + "\n".join(obs_lines)
            + "\n\n---"
        )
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
    sheets_meta = meta.get("sheets", {})

    logger.info(f"  Abas     : {meta['nomes_abas']}")
    logger.info(f"  Chars    : {meta['total_chars']:,}")

    print(f"Abas truncadas: {meta.get('truncated_sheets') or 'nenhuma'}")
    print()

    for sheet_name, info in sheets_meta.items():
        print(f"[{sheet_name}]")
        print(f"  truncada: {info.get('is_truncated')}")
        print(f"  linhas finais: {info.get('final_row_count')}")
        print(f"  colunas finais: {info.get('final_col_count')}")
        print(f"  tipos de linha: {info.get('row_type_counts')}")
        print(f"  header candidates: {info.get('header_candidate_rows')}")
        print(f"  anomalias: {info.get('anomalies')}")
        print()

    if meta.get("has_truncated_sheets"):
        logger.warning("  Abas truncadas: %s", meta.get("truncated_sheets"))

    for sheet_name, sheet_meta in (meta.get("sheets") or {}).items():
        logger.info(
            "  Aba '%s' | linhas=%s | cols=%s | truncada=%s | tipos=%s",
            sheet_name,
            sheet_meta.get("final_row_count"),
            sheet_meta.get("final_col_count"),
            sheet_meta.get("is_truncated"),
            sheet_meta.get("row_type_counts"),
        )

    logger.info("  Convertendo para Markdown (modo determinístico)...")
    markdown = posicional_para_markdown(
        texto_posicional=resultado["texto_posicional"],
        abas_matrizes=resultado["abas_matrizes"],
        abas_meta=(resultado.get("meta") or {}).get("sheets", {}),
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
    Processa todos os arquivos suportados pelo preprocessor atual de um diretório.
    """
    arquivos = [
        p for p in Path(diretorio).iterdir()
        if p.suffix.lower() in SUPPORTED_SPREADSHEET_EXTENSIONS
    ]

    if not arquivos:
        logger.warning(
            "Nenhum arquivo suportado encontrado em: %s | extensões aceitas: %s",
            diretorio,
            ", ".join(sorted(SUPPORTED_SPREADSHEET_EXTENSIONS)),
        )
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
    sheets_meta = meta.get("sheets", {})
    truncated_sheets = meta.get("truncated_sheets", [])

    print(f"Arquivo  : {meta['nome_arquivo']}")
    print(f"Abas     : {meta['nomes_abas']}")
    print(f"Chars    : {meta['total_chars']:,}")
    print(f"Linhas   : {texto.count(chr(10)):,}")
    print()

    print(f"Abas truncadas: {truncated_sheets if truncated_sheets else 'nenhuma'}")
    print()
    for sheet_name, info in sheets_meta.items():
        print(
            f"- {sheet_name}: "
            f"truncada={info.get('is_truncated')} | "
            f"linhas_lidas={info.get('rows_read')} | "
            f"linhas_omitidas={info.get('omitted_rows')}"
        )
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