"""
process_classifier.py
=====================
Agente de classificação de planilhas financeiras em processos auditáveis.

Usa a mesma LLM do sheet_preprocessor.py: Peers Brain via wrapper OpenAI.
    from peersbrain.wrappers.openai import PeersBrainOpenAI

Posição no pipeline:
    sheet_preprocessor.py  →  process_classifier.py  →  agentes downstream

Fluxo interno
─────────────
  1. Particionamento  — divide o markdown em seções por aba.
                        Baseado no formato REAL gerado pelo sheet_preprocessor:
                          • Cada aba começa com `## NOME_DA_ABA` em linha própria.
                          • `## Observações` é sub-seção anexada à aba anterior.
                          • `---` é separador opcional — ignorado (não é âncora).
                          • Duplicatas do mesmo `## NOME` (artefato de chunking)
                            são silenciosamente descartadas.

  2. Match aba × schema — cada aba é classificada individualmente contra todos
                          os schemas carregados de schemas/<processo>/.

  3. Agregação          — a classificação final é a aba com o maior
                          `winning_score` (score do seu processo vencedor).
                          Todas as abas ficam em `result.tab_results`.

Pontos de entrada:

  classify(markdown)              string markdown em memória
  classify_from_file(md_path)     caminho do .md salvo por processar_arquivo()
  classify_from_sheet(xlsx_path)  pipeline completo a partir do .xlsx

Retorno: ClassificationResult (dataclass serializável via .to_dict())
  .process         → chave canônica do processo vencedor
  .process_label   → rótulo legível
  .confidence      → confiança da aba vencedora
  .scores          → scores da aba vencedora por processo
  .matched_fields  → campos do schema identificados na aba vencedora
  .reasoning       → raciocínio do agente para a aba vencedora
  .winning_tab     → nome da aba que determinou a classificação
  .tab_results     → lista TabResult de cada aba processada
  .metadata        → model, schemas, tokens acumulados, origem
  .is_ambiguous()  → True se margem 1º–2º < threshold

Dependências (mesmas do sheet_preprocessor):
  pip install git+https://peersconsulting@dev.azure.com/peersconsulting/Data%20Science%20Team/_git/Peers%20Brain%20-%20SDK
"""

from __future__ import annotations

import json
import logging
import re
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import openai
from peersbrain.wrappers.openai import PeersBrainOpenAI


# ---------------------------------------------------------------------------
# Logging — mesmo padrão do sheet_preprocessor.py
# ---------------------------------------------------------------------------

LOG_FILE = Path("logs/process_classifier.log")
LOG_FILE.parent.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)

logger = logging.getLogger("process_classifier")


# ---------------------------------------------------------------------------
# Constantes — alinhadas com sheet_preprocessor.py
# ---------------------------------------------------------------------------

SUPPORTED_PROCESSES: dict[str, str] = {
    "medicao":        "Medição",
    "rateio":         "Rateio",
    "contas_abertas": "Contas abertas",
    "contas_receber": "Contas a receber",
    "contas_pagar":   "Contas a pagar",
    "prestacao":      "Prestação de contas",
}

# Mesmos defaults do sheet_preprocessor.py
AUTH_TOKEN = None   # None → az cli (mesmo comportamento do preprocessor)
BASE_URL   = "https://azu-fd-ep-peershub-dev-fvgfatb6c6dufkhk.z01.azurefd.net/api/"
MODEL      = "gpt-4o-mini"

# Nomes de seção gerados pelo preprocessor que são sub-seções de aba,
# não abas independentes.
_SUBSECTION_KEYWORDS = ("observa",)   # cobre "Observações", "Observacao", etc.

MAX_RETRIES      = 3
RETRY_BACKOFF    = 2.0   # segundos base (dobra a cada retry)
MIN_USEFUL_CHARS = 80    # seções com menos chars úteis são descartadas


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------

@dataclass
class MatchedField:
    """Campo do JSON-schema identificado no conteúdo de uma aba."""
    field_path: str    # ex: "itens_rateio[].percentual_aplicado"
    evidence:   str    # trecho literal do markdown que evidencia o campo
    relevance:  float  # 0.0–1.0


@dataclass
class TabResult:
    """
    Resultado do match de uma única aba contra todos os schemas.
    Preservado em ClassificationResult.tab_results para auditoria completa.
    """
    tab_name:       str
    process:        str
    process_label:  str
    confidence:     float
    scores:         dict[str, float]
    matched_fields: list[MatchedField]
    reasoning:      str
    winning_score:  float   # scores[process] — critério de agregação


@dataclass
class ClassificationResult:
    """
    Resultado final da classificação de uma planilha inteira.
    Determinado pela aba com o maior winning_score entre todas as abas.
    Serializável via .to_dict() para consumo por agentes downstream.
    """
    process:        str
    process_label:  str
    confidence:     float
    scores:         dict[str, float]
    matched_fields: list[MatchedField]
    reasoning:      str
    winning_tab:    str              # aba que determinou a classificação
    tab_results:    list[TabResult]  # detalhamento aba a aba
    metadata:       dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def is_ambiguous(self, threshold: float = 0.15) -> bool:
        """
        Retorna True se a margem entre 1º e 2º processo na aba vencedora
        for menor que `threshold` — classificação incerta, revisar.
        """
        sorted_scores = sorted(self.scores.values(), reverse=True)
        if len(sorted_scores) < 2:
            return False
        return (sorted_scores[0] - sorted_scores[1]) < threshold

    def summary(self) -> str:
        """Resumo legível para logging."""
        lines = [
            f"Processo   : {self.process_label}  (confiança {self.confidence:.0%})",
            f"Aba decide : {self.winning_tab}",
            f"Ambíguo    : {'sim — revisar' if self.is_ambiguous() else 'não'}",
            "Scores por aba:",
        ]
        for tr in self.tab_results:
            marker = " ◀ vencedora" if tr.tab_name == self.winning_tab else ""
            lines.append(
                f"  {tr.tab_name:<32}  {tr.process_label:<22}"
                f"  score {tr.winning_score:.3f}{marker}"
            )
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Particionamento do markdown
# ---------------------------------------------------------------------------

class MarkdownPartitioner:
    """
    Divide o markdown gerado pelo sheet_preprocessor em seções por aba.

    Baseado no formato REAL do output (ex: 2026_03_Rateio_2026_normalizado.md):

      ## NOME_DA_ABA          ← inicia seção (linha H2 sozinha)
      | col | col | ...
      |---|---|...
      | dado | ...
      ## Observações          ← sub-seção, anexada à aba atual
      - itens
      ---                     ← separador OPCIONAL, ignorado

    Casos especiais:
      1. `## Observações` → sub-seção da aba atual, não abre nova seção.
      2. `## MESMO_NOME` repetido → artefato de chunking, linha descartada.
      3. `---` → ignorado (não é âncora de partição).
      4. Seções com conteúdo útil < MIN_USEFUL_CHARS → descartadas com warning.
    """

    _H2_RE = re.compile(r"^##\s+(.+)$")

    def partition(self, markdown: str) -> list[dict[str, str]]:
        """
        Retorna lista de { "tab_name": str, "content": str }
        na ordem em que as abas aparecem no markdown.
        """
        sections: list[dict[str, str]] = []
        current_name:  str | None = None
        current_lines: list[str]  = []

        for raw_line in markdown.splitlines():
            stripped = raw_line.strip()

            if stripped == "---":
                continue

            m = self._H2_RE.match(stripped)
            if m:
                title = m.group(1).strip()

                if self._is_subsection(title):
                    if current_name is not None:
                        current_lines.append(raw_line)
                    continue

                if title == current_name:
                    logger.debug("Cabeçalho duplicado ignorado (artefato de chunk): '%s'", title)
                    continue

                if current_name is not None:
                    sections.append({
                        "tab_name": current_name,
                        "content":  "\n".join(current_lines).strip(),
                    })

                current_name  = title
                current_lines = [raw_line]
                continue

            if current_name is not None:
                current_lines.append(raw_line)

        if current_name is not None and current_lines:
            sections.append({
                "tab_name": current_name,
                "content":  "\n".join(current_lines).strip(),
            })

        valid: list[dict[str, str]] = []
        for sec in sections:
            useful = self._useful_chars(sec["content"])
            if useful < MIN_USEFUL_CHARS:
                logger.warning(
                    "Aba '%s' descartada — conteúdo útil insuficiente (%d chars).",
                    sec["tab_name"], useful,
                )
            else:
                valid.append(sec)

        logger.info(
            "Particionamento | %d aba(s) encontrada(s) | %d válida(s) | nomes: %s",
            len(sections), len(valid), [s["tab_name"] for s in valid],
        )

        if not valid and markdown.strip():
            logger.warning(
                "Nenhuma seção válida após particionamento. "
                "Processando markdown completo como aba única 'Planilha'."
            )
            valid = [{"tab_name": "Planilha", "content": markdown.strip()}]

        return valid

    @staticmethod
    def _is_subsection(title: str) -> bool:
        normalized = (
            title.lower()
            .replace("ç", "c").replace("ã", "a").replace("õ", "o")
            .replace("á", "a").replace("é", "e").replace("ó", "o")
            .replace("ú", "u").replace("â", "a").replace("ê", "e")
            .replace("î", "i").replace("ô", "o").replace("û", "u")
        )
        return any(kw in normalized for kw in _SUBSECTION_KEYWORDS)

    @staticmethod
    def _useful_chars(content: str) -> int:
        skip = re.compile(r"^(##\s|---$|\|[-|\s]+\|$)")
        return sum(
            len(ln)
            for ln in content.splitlines()
            if ln.strip() and not skip.match(ln.strip())
        )


# ---------------------------------------------------------------------------
# Carregamento de schemas
# ---------------------------------------------------------------------------

class SchemaLoader:
    """
    Lê schemas JSON da estrutura de pastas:

        schemas/
          medicao/        SCHEMA_teste_medicao.json
          rateio/         SCHEMA_teste_rateio.json
          contas_abertas/ ...
          contas_receber/ ...
          contas_pagar/   ...
          prestacao/      ...

    Suporta múltiplos arquivos por pasta e .jsonc (linhas com // removidas).
    Cache interno evita releituras entre chamadas.
    """

    def __init__(self, schemas_dir: str | Path = "schemas") -> None:
        self.schemas_dir = Path(schemas_dir)
        self._cache: dict[str, list[dict]] | None = None

    def load_all(self, force_reload: bool = False) -> dict[str, list[dict]]:
        """Retorna { processo_key: [schema_dict, ...] }."""
        if self._cache is not None and not force_reload:
            return self._cache

        if not self.schemas_dir.exists():
            raise FileNotFoundError(
                f"Pasta de schemas não encontrada: {self.schemas_dir.resolve()}"
            )

        loaded: dict[str, list[dict]] = {}
        for key in SUPPORTED_PROCESSES:
            process_dir = self.schemas_dir / key
            if not process_dir.is_dir():
                logger.warning("Pasta ausente para processo '%s': %s", key, process_dir)
                continue

            schemas = self._load_from_dir(process_dir)
            if schemas:
                loaded[key] = schemas
                logger.info(
                    "Schemas | processo '%s' | %d arquivo(s): %s",
                    key, len(schemas),
                    [s.get("_source_file", "?") for s in schemas],
                )
            else:
                logger.warning("Nenhum .json em: %s", process_dir)

        if not loaded:
            raise ValueError(
                f"Nenhum schema carregado de '{self.schemas_dir}'. "
                "Verifique a estrutura de pastas."
            )

        self._cache = loaded
        return loaded

    def _load_from_dir(self, directory: Path) -> list[dict]:
        schemas = []
        for file in sorted(directory.iterdir()):
            if file.suffix.lower() not in (".json", ".jsonc"):
                continue
            try:
                schema = self._parse_file(file)
                schema["_source_file"] = file.name
                schemas.append(schema)
            except (json.JSONDecodeError, OSError) as exc:
                logger.error("Erro ao ler '%s': %s", file.name, exc)
        return schemas

    @staticmethod
    def _parse_file(path: Path) -> dict:
        raw   = path.read_text(encoding="utf-8")
        lines = [ln for ln in raw.splitlines() if not ln.strip().startswith("//")]
        return json.loads("\n".join(lines))


# ---------------------------------------------------------------------------
# Construção do prompt
# ---------------------------------------------------------------------------

class PromptBuilder:
    """
    Monta system prompt e user prompt enviados ao LLM por aba.

    O system prompt é passado como primeira mensagem com role="system",
    igual ao padrão do sheet_preprocessor.py.
    """

    _SYSTEM = """\
Você é um agente especializado em auditoria financeira governamental/corporativa.

Você receberá o conteúdo de UMA ABA de uma planilha financeira (em Markdown) e os \
JSON-schemas dos 6 processos financeiros auditáveis. Sua tarefa é identificar qual \
processo apresenta o maior grau de correspondência com os dados desta aba.

## Processos disponíveis
{processes_list}

## Critérios de batimento (peso decrescente)
1. Campos `required` do schema — cobertura máxima recebe peso máximo.
2. Vocabulário do domínio — termos técnicos específicos de cada processo.
3. Estrutura tabular — colunas da aba mapeáveis para propriedades do schema.
4. Semântica de valores — percentuais de proporcionalidade, notas fiscais, \
notas de débito, datas de vencimento, saldos bancários, centros de custo, etc.
5. Ausência de campos-chave — penaliza processos com campos `required` ausentes.

## Regras de resposta
- Responda EXCLUSIVAMENTE com JSON válido — sem markdown, sem texto fora do JSON.
- Scores: floats 0.0–1.0 que somam aproximadamente 1.0.
- `processo_classificado`: chave canônica do processo com maior score.
- `confianca`: margem entre 1º e 2º colocados (ex: 0.82 − 0.10 → 0.72).
- `campos_identificados`: mínimo 4 entradas com evidências literais da aba.
- `raciocinio`: português, citando campos dos schemas e trechos da aba.

## Formato de resposta
{{
  "processo_classificado": "<chave_canonica>",
  "confianca": 0.0,
  "scores": {{
    "medicao": 0.0, "rateio": 0.0, "contas_abertas": 0.0,
    "contas_receber": 0.0, "contas_pagar": 0.0, "prestacao": 0.0
  }},
  "campos_identificados": [
    {{"field_path": "...", "evidence": "trecho literal da aba", "relevance": 0.0}}
  ],
  "raciocinio": "..."
}}"""

    _USER = """\
## Aba a classificar: "{tab_name}"

{tab_content}

---

## JSON-Schemas dos Processos Financeiros

{schemas_block}

---

Analise o conteúdo da aba "{tab_name}", faça o batimento com cada schema \
e retorne a classificação no formato JSON especificado."""

    def build_system(self) -> str:
        proc_list = "\n".join(
            f"- `{k}`: {v}" for k, v in SUPPORTED_PROCESSES.items()
        )
        return self._SYSTEM.format(processes_list=proc_list)

    def build_user(
        self,
        tab_name:    str,
        tab_content: str,
        schemas:     dict[str, list[dict]],
    ) -> str:
        blocks: list[str] = []
        for key, schema_list in schemas.items():
            label  = SUPPORTED_PROCESSES.get(key, key)
            header = f"### {label}  (chave: `{key}`)"

            if len(schema_list) == 1:
                body = json.dumps(
                    {k: v for k, v in schema_list[0].items() if k != "_source_file"},
                    ensure_ascii=False, indent=2,
                )
                blocks.append(f"{header}\n{body}")
            else:
                variants = []
                for i, s in enumerate(schema_list, 1):
                    src  = s.get("_source_file", f"variante_{i}")
                    body = json.dumps(
                        {k: v for k, v in s.items() if k != "_source_file"},
                        ensure_ascii=False, indent=2,
                    )
                    variants.append(f"**Variante {i} — {src}**\n{body}")
                blocks.append(header + "\n\n" + "\n\n".join(variants))

        return self._USER.format(
            tab_name=tab_name,
            tab_content=tab_content.strip(),
            schemas_block="\n\n---\n\n".join(blocks),
        )


# ---------------------------------------------------------------------------
# Classificador principal
# ---------------------------------------------------------------------------

class ProcessClassifier:
    """
    Agente de classificação de planilhas financeiras por análise aba a aba.

    Usa a mesma infraestrutura do sheet_preprocessor.py:
      PeersBrainOpenAI(auth_token=, base_url=) com interface OpenAI.

    Integração com sheet_preprocessor.py
    ──────────────────────────────────────

    Padrão A — a partir do .md salvo por processar_arquivo() (mais comum):

        from sheet_preprocessor import processar_arquivo
        from process_classifier import ProcessClassifier

        classifier = ProcessClassifier(auth_token=TOKEN, base_url=URL)
        md_path    = processar_arquivo("planilha.xlsx", auth_token=TOKEN)
        result     = classifier.classify_from_file(md_path)

    Padrão B — markdown em memória:

        from sheet_preprocessor import extrair_posicional, normalizar_para_markdown
        from process_classifier import ProcessClassifier

        classifier = ProcessClassifier(auth_token=TOKEN, base_url=URL)
        pos        = extrair_posicional("planilha.xlsx")
        markdown   = normalizar_para_markdown(pos["texto_posicional"], auth_token=TOKEN)
        result     = classifier.classify(markdown)

    Padrão C — pipeline completo em um único passo:

        from process_classifier import ProcessClassifier

        classifier = ProcessClassifier(auth_token=TOKEN, base_url=URL)
        result     = classifier.classify_from_sheet("planilha.xlsx")
    """

    def __init__(
        self,
        schemas_dir:  str | Path  = "schemas",
        model:        str         = MODEL,
        auth_token:   str | None  = AUTH_TOKEN,
        base_url:     str         = BASE_URL,
        max_retries:  int         = MAX_RETRIES,
    ) -> None:
        """
        Parâmetros
        ----------
        schemas_dir : pasta raiz dos schemas (schemas/<processo>/)
        model       : modelo a usar (padrão: gpt-4o-mini)
        auth_token  : Peers Brain auth token (padrão: None → az cli)
        base_url    : Peers Brain base URL
        max_retries : tentativas em falhas transitórias
        """
        self.schemas_dir = Path(schemas_dir)
        self.model       = model
        self.auth_token  = auth_token
        self.base_url    = base_url
        self.max_retries = max_retries

        self._client      = PeersBrainOpenAI(auth_token=auth_token, base_url=base_url)
        self._loader      = SchemaLoader(schemas_dir)
        self._builder     = PromptBuilder()
        self._partitioner = MarkdownPartitioner()
        self._schemas: dict[str, list[dict]] | None = None

    # ------------------------------------------------------------------
    # Pontos de entrada públicos
    # ------------------------------------------------------------------

    def classify(
        self,
        markdown:    str,
        source_meta: dict[str, Any] | None = None,
    ) -> ClassificationResult:
        """
        Classifica uma planilha a partir do seu markdown completo.

        Parâmetros
        ----------
        markdown    : conteúdo gerado pelo sheet_preprocessor (todas as abas)
        source_meta : metadados de origem opcionais repassados ao resultado
                      (passe o dict `meta` de extrair_posicional() para
                      rastreabilidade completa no pipeline)
        """
        if not markdown or not markdown.strip():
            raise ValueError("Markdown vazio — nenhum conteúdo para classificar.")

        schemas = self._get_schemas()

        logger.info("─" * 60)
        logger.info(
            "Iniciando classificação | modelo: %s | schemas: %d processos",
            self.model, len(schemas),
        )
        if source_meta:
            logger.info("Origem | %s", source_meta)

        # 1. Particiona em abas
        tabs = self._partitioner.partition(markdown)
        if not tabs:
            raise ValueError(
                "Nenhuma seção de aba válida encontrada no markdown. "
                "Verifique se o arquivo foi gerado pelo sheet_preprocessor."
            )

        # 2. Classifica cada aba individualmente
        system_prompt  = self._builder.build_system()
        tab_results:   list[TabResult] = []
        total_in_tok   = 0
        total_out_tok  = 0

        for i, tab in enumerate(tabs, 1):
            name    = tab["tab_name"]
            content = tab["content"]
            logger.info(
                "Aba %d/%d | '%s' | %d chars",
                i, len(tabs), name, len(content),
            )

            user_prompt = self._builder.build_user(name, content, schemas)
            raw, in_tok, out_tok = self._chamar_modelo(
                system_prompt, user_prompt, nome_aba=name
            )
            total_in_tok  += in_tok
            total_out_tok += out_tok

            try:
                tr = self._parse_tab_response(raw, name)
            except ValueError as exc:
                logger.error("Aba '%s' | parse falhou: %s", name, exc)
                tr = self._error_tab_result(name, str(exc))

            tab_results.append(tr)
            logger.info(
                "Aba '%s' | → '%s' | score: %.3f | confiança: %.2f",
                name, tr.process, tr.winning_score, tr.confidence,
            )

        # 3. Elege a aba com melhor score absoluto
        valid = [tr for tr in tab_results if tr.process != "erro"]
        if not valid:
            raise RuntimeError(
                "Todas as abas falharam no parse. Consulte os logs para detalhes."
            )

        winner = max(valid, key=lambda tr: tr.winning_score)

        metadata: dict[str, Any] = {
            "model":          self.model,
            "base_url":       self.base_url,
            "schemas_loaded": {
                k: [s.get("_source_file", "?") for s in v]
                for k, v in schemas.items()
            },
            "tabs_total":   len(tabs),
            "tabs_valid":   len(valid),
            "tabs_failed":  len(tab_results) - len(valid),
            "tokens": {
                "input_total":  total_in_tok,
                "output_total": total_out_tok,
                "grand_total":  total_in_tok + total_out_tok,
            },
            "source": source_meta or {},
        }

        result = ClassificationResult(
            process=       winner.process,
            process_label= winner.process_label,
            confidence=    winner.confidence,
            scores=        winner.scores,
            matched_fields=winner.matched_fields,
            reasoning=     winner.reasoning,
            winning_tab=   winner.tab_name,
            tab_results=   tab_results,
            metadata=      metadata,
        )

        flag = "AMBÍGUO — revisar" if result.is_ambiguous() else "ok"
        logger.info(
            "Resultado final | '%s' | aba: '%s' | confiança: %.2f | %s | "
            "tokens: entrada %d / saída %d",
            result.process, result.winning_tab, result.confidence, flag,
            total_in_tok, total_out_tok,
        )
        logger.info("\n%s", result.summary())
        return result

    def classify_from_file(
        self,
        md_path:     str | Path,
        source_meta: dict[str, Any] | None = None,
    ) -> ClassificationResult:
        """
        Lê um .md do disco e classifica.

        Integração direta com processar_arquivo() do sheet_preprocessor,
        que retorna o caminho do .md salvo como str:

            md_path = processar_arquivo("planilha.xlsx", auth_token=TOKEN)
            result  = classifier.classify_from_file(md_path)
        """
        path = Path(md_path)
        if not path.exists():
            raise FileNotFoundError(f"Arquivo não encontrado: {path.resolve()}")

        size_kb = path.stat().st_size / 1024
        logger.info("Lendo markdown | %s | %.1f KB", path.name, size_kb)
        markdown = path.read_text(encoding="utf-8")

        meta = {"md_file": path.name, "md_size_kb": round(size_kb, 1),
                **(source_meta or {})}
        return self.classify(markdown, source_meta=meta)

    def classify_from_sheet(
        self,
        sheet_path:  str | Path,
        auth_token:  str | None = None,
        base_url:    str | None = None,
        model_llm:   str | None = None,
        save_md:     bool       = True,
        md_output:   str | None = None,
    ) -> ClassificationResult:
        """
        Pipeline completo: .xlsx → markdown → classificação.

        Requer sheet_preprocessor.py no mesmo diretório (ou no PYTHONPATH).

        Parâmetros
        ----------
        sheet_path : planilha de entrada (.xlsx/.xls/.xlsm/.ods)
        auth_token : Peers Brain token (padrão: mesmo do classificador)
        base_url   : Peers Brain base URL (padrão: mesmo do classificador)
        model_llm  : modelo do preprocessor (padrão: gpt-4o-mini)
        save_md    : se True (padrão), salva o .md gerado em disco
        md_output  : caminho de saída do .md (apenas se save_md=True)
        """
        try:
            from sheet_preprocessor import (
                extrair_posicional,
                normalizar_para_markdown,
                processar_arquivo,
            )
        except ImportError as exc:
            raise ImportError(
                "sheet_preprocessor.py não encontrado. "
                "Certifique-se de que ambos os arquivos estão no mesmo diretório."
            ) from exc

        # Usa os mesmos parâmetros do classificador se não forem sobrescritos
        _token   = auth_token or self.auth_token
        _url     = base_url   or self.base_url
        _model   = model_llm  or self.model

        sheet_path = Path(sheet_path)
        logger.info("Pipeline completo | %s", sheet_path.name)

        if save_md:
            kw: dict[str, Any] = {
                "auth_token": _token,
                "base_url":   _url,
                "model":      _model,
            }
            if md_output:
                kw["saida"] = md_output

            md_path = processar_arquivo(str(sheet_path), **kw)

            try:
                meta_info = extrair_posicional(str(sheet_path))["meta"]
            except Exception:
                meta_info = {}

            return self.classify_from_file(md_path, source_meta=meta_info)

        else:
            pos       = extrair_posicional(str(sheet_path))
            meta_info = pos["meta"]
            markdown  = normalizar_para_markdown(
                texto_posicional=pos["texto_posicional"],
                auth_token=_token,
                base_url=_url,
                model=_model,
            )
            return self.classify(markdown, source_meta=meta_info)

    def classify_batch(
        self,
        markdowns:    list[str],
        source_metas: list[dict] | None = None,
    ) -> list[ClassificationResult]:
        """
        Classifica uma lista de markdowns sequencialmente.
        Erros individuais não quebram o pipeline.
        """
        metas   = source_metas or [{}] * len(markdowns)
        results = []
        for i, (md, meta) in enumerate(zip(markdowns, metas), 1):
            logger.info("Batch | planilha %d/%d", i, len(markdowns))
            try:
                results.append(self.classify(md, source_meta=meta))
            except Exception as exc:
                logger.error("Batch | erro na planilha %d | %s", i, exc)
                results.append(self._error_result(str(exc)))
        return results

    def classify_batch_from_files(
        self,
        md_paths: list[str | Path],
    ) -> list[ClassificationResult]:
        """
        Classifica uma lista de arquivos .md sequencialmente.

        Complemento de processar_diretorio() do sheet_preprocessor, que salva
        um _normalizado.md por planilha:

            processar_diretorio("planilhas/", auth_token=TOKEN)
            classifier = ProcessClassifier(auth_token=TOKEN)
            md_files   = sorted(Path("planilhas/").glob("*_normalizado.md"))
            results    = classifier.classify_batch_from_files(md_files)
        """
        results = []
        for i, path in enumerate(md_paths, 1):
            logger.info("Batch | %d/%d | %s", i, len(md_paths), Path(path).name)
            try:
                results.append(self.classify_from_file(path))
            except Exception as exc:
                logger.error("Batch | erro em '%s' | %s", path, exc)
                results.append(self._error_result(str(exc)))
        return results

    def reload_schemas(self) -> None:
        """Força recarregamento dos schemas do disco."""
        self._schemas = self._loader.load_all(force_reload=True)
        logger.info("Schemas recarregados | %d processos.", len(self._schemas))

    # ------------------------------------------------------------------
    # Internos — padrão idêntico ao _chamar_modelo do sheet_preprocessor
    # ------------------------------------------------------------------

    def _get_schemas(self) -> dict[str, list[dict]]:
        if self._schemas is None:
            self._schemas = self._loader.load_all()
        return self._schemas

    def _chamar_modelo(
        self,
        system:   str,
        user:     str,
        nome_aba: str,
    ) -> tuple[str, int, int]:
        """
        Chama o modelo via PeersBrainOpenAI com retry em falhas transitórias.
        Segue o mesmo padrão de _chamar_modelo() do sheet_preprocessor:
          - system e user como mensagens na lista (role: system / user)
          - resposta via response.choices[0].message.content
          - tokens via response.usage.prompt_tokens / completion_tokens
          - alerta se finish_reason == "length"

        Retorna (texto_resposta, prompt_tokens, completion_tokens).
        """
        messages = [
            {"role": "system", "content": system},
            {"role": "user",   "content": user},
        ]

        last_exc: Exception | None = None
        backoff = RETRY_BACKOFF

        for attempt in range(1, self.max_retries + 1):
            try:
                response = self._client.chat.completions.create(
                    model=self.model,
                    messages=messages,
                )

                finish  = response.choices[0].finish_reason
                in_tok  = response.usage.prompt_tokens
                out_tok = response.usage.completion_tokens

                logger.info(
                    "LLM | aba '%s' | tokens entrada: %d | saída: %d | stop: %s",
                    nome_aba, in_tok, out_tok, finish,
                )

                if finish == "length":
                    logger.warning(
                        "⚠ Aba '%s' truncada — considere reduzir o conteúdo da aba",
                        nome_aba,
                    )

                return response.choices[0].message.content, in_tok, out_tok

            except openai.RateLimitError as exc:
                logger.warning(
                    "Rate limit | aba '%s' | tentativa %d/%d | aguardando %.1fs",
                    nome_aba, attempt, self.max_retries, backoff,
                )
                time.sleep(backoff); backoff *= 2; last_exc = exc

            except openai.APIStatusError as exc:
                if exc.status_code >= 500:
                    logger.warning(
                        "Erro servidor %d | aba '%s' | tentativa %d/%d",
                        exc.status_code, nome_aba, attempt, self.max_retries,
                    )
                    time.sleep(backoff); backoff *= 2; last_exc = exc
                else:
                    raise   # 4xx não são retriáveis

            except openai.APIConnectionError as exc:
                logger.warning(
                    "Falha de conexão | aba '%s' | tentativa %d/%d",
                    nome_aba, attempt, self.max_retries,
                )
                time.sleep(backoff); backoff *= 2; last_exc = exc

        raise RuntimeError(
            f"Aba '{nome_aba}' — falha após {self.max_retries} tentativas | "
            f"último erro: {last_exc}"
        )

    def _parse_tab_response(self, raw: str, tab_name: str) -> TabResult:
        """Parse do JSON retornado pelo LLM para uma aba."""
        clean = raw.strip()
        if clean.startswith("```"):
            parts = clean.split("```")
            clean = parts[1] if len(parts) > 1 else clean
            if clean.startswith("json"):
                clean = clean[4:]
        clean = clean.strip().rstrip("`").strip()

        try:
            data = json.loads(clean)
        except json.JSONDecodeError as exc:
            logger.error(
                "Aba '%s' | JSON inválido | primeiros 400 chars:\n%s",
                tab_name, raw[:400],
            )
            raise ValueError(f"JSONDecodeError na aba '{tab_name}': {exc}") from exc

        process_key = data.get("processo_classificado", "")
        if process_key not in SUPPORTED_PROCESSES:
            raise ValueError(
                f"Aba '{tab_name}' | processo inválido: '{process_key}'"
            )

        raw_scores: dict = data.get("scores", {})
        scores = {k: float(raw_scores.get(k, 0.0)) for k in SUPPORTED_PROCESSES}
        total  = sum(scores.values())
        if total > 0 and abs(total - 1.0) > 0.05:
            scores = {k: v / total for k, v in scores.items()}

        raw_fields = data.get("campos_identificados", [])
        matched = [
            MatchedField(
                field_path=f.get("field_path", f.get("campo",     "")),
                evidence=  f.get("evidence",   f.get("evidencia", "")),
                relevance= float(f.get("relevance", f.get("relevancia", 0.8))),
            )
            for f in raw_fields if isinstance(f, dict)
        ]

        winning_score = scores.get(process_key, 0.0)

        return TabResult(
            tab_name=      tab_name,
            process=       process_key,
            process_label= SUPPORTED_PROCESSES[process_key],
            confidence=    float(data.get("confianca", winning_score)),
            scores=        scores,
            matched_fields=matched,
            reasoning=     data.get("raciocinio", ""),
            winning_score= winning_score,
        )

    @staticmethod
    def _error_tab_result(tab_name: str, error_msg: str) -> TabResult:
        return TabResult(
            tab_name=      tab_name,
            process=       "erro",
            process_label= "Erro",
            confidence=    0.0,
            scores=        {k: 0.0 for k in SUPPORTED_PROCESSES},
            matched_fields=[],
            reasoning=     f"Parse falhou: {error_msg}",
            winning_score= 0.0,
        )

    @staticmethod
    def _error_result(error_msg: str) -> ClassificationResult:
        return ClassificationResult(
            process=       "erro",
            process_label= "Erro",
            confidence=    0.0,
            scores=        {k: 0.0 for k in SUPPORTED_PROCESSES},
            matched_fields=[],
            reasoning=     f"Classificação falhou: {error_msg}",
            winning_tab=   "",
            tab_results=   [],
            metadata=      {"error": error_msg},
        )