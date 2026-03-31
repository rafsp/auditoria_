"""
process_classifier.py
=====================
Agente de classificação de planilhas financeiras em processos auditáveis.

Usa a mesma LLM do sheet_preprocessor.py: Peers Brain via wrapper OpenAI.
    from peersbrain.wrappers.openai import PeersBrainOpenAI

Posição no pipeline:
    sheet_preprocessor.py  →  process_classifier.py  →  agentes downstream

Arquitetura de classificação
────────────────────────────
Ao invés de analisar aba por aba e eleger a "melhor aba", o classificador
consome TODO o conteúdo do markdown e avalia CADA schema individualmente:

  Etapa 1 — Sumário (condicional)
    Se o markdown for maior que SUMMARIZE_THRESHOLD chars (~25k tokens),
    uma chamada LLM prévia extrai um sumário estrutural compacto contendo:
    abas e cabeçalhos, vocabulário do domínio, tipos de valores e amostras.
    O sumário é usado no lugar do MD original nas chamadas de classificação.
    Isso garante robustez para planilhas muito grandes.

  Etapa 2 — Avaliação schema a schema
    Para cada schema carregado (schemas/<processo>/<arquivo>.json), uma
    chamada LLM independente avalia quantos e quais campos do schema podem
    ser preenchidos com dados do markdown, retornando por campo:
      • level       : "confirmed" | "inferred" | "absent"
      • confidence  : 1.0 | 0.5 | 0.0
      • evidence    : trecho literal do markdown (ou "" se ausente)
    O score ponderado é calculado como:
      score = Σ(peso × confiança) / Σ(peso_total)
      peso  : 2 para campos required, 1 para opcionais

  Etapa 3 — Agregação
    Múltiplas variantes de schema para o mesmo processo → score do processo
    = média dos scores das variantes (todas precisam bater razoavelmente).
    O processo com maior score médio é o classificado.

Pontos de entrada:
  classify(markdown)              string markdown em memória
  classify_from_file(md_path)     caminho do .md salvo por processar_arquivo()
  classify_from_sheet(xlsx_path)  pipeline completo a partir do .xlsx

Utilitários exportados:
  MarkdownPartitioner   divide o MD em seções por aba (uso opcional/externo)

Retorno: ClassificationResult (dataclass serializável via .to_dict())
  .process              → chave canônica do processo vencedor
  .process_label        → rótulo legível
  .score                → score médio do processo vencedor (0.0–1.0)
  .required_coverage    → cobertura dos campos required (0.0–1.0)
  .optional_coverage    → cobertura dos campos opcionais (0.0–1.0)
  .field_evaluations    → avaliação campo a campo da melhor variante
  .reasoning            → raciocínio do agente para o processo vencedor
  .process_scores       → lista ProcessScore de todos os processos (ranking)
  .summarized           → True se etapa de sumário foi executada
  .metadata             → model, schemas, tokens, origem
  .is_ambiguous()       → True se margem 1º–2º < threshold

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

# Defaults idênticos ao sheet_preprocessor.py
AUTH_TOKEN = None   # None → az cli
BASE_URL   = "https://azu-fd-ep-peershub-dev-fvgfatb6c6dufkhk.z01.azurefd.net/api/"
MODEL      = "gpt-4o-mini"

# MDs acima deste limite passam pela etapa de sumário antes da classificação.
# ~100k chars ≈ 25k tokens — deixa margem confortável para schema + prompt.
SUMMARIZE_THRESHOLD = 100_000   # chars

# Pesos para cálculo do score ponderado
WEIGHT_REQUIRED = 2.0
WEIGHT_OPTIONAL = 1.0

# Confiança por nível
CONFIDENCE = {"confirmed": 1.0, "inferred": 0.5, "absent": 0.0}

_SUBSECTION_KEYWORDS = ("observa",)   # usado pelo MarkdownPartitioner

MAX_RETRIES   = 3
RETRY_BACKOFF = 2.0   # segundos base (dobra a cada retry)


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------

@dataclass
class FieldEvaluation:
    """Avaliação de um único campo do schema contra o conteúdo do markdown."""
    field_path: str    # ex: "itens_medicao[].quantidade_medida"
    required:   bool
    level:      str    # "confirmed" | "inferred" | "absent"
    confidence: float  # 1.0 | 0.5 | 0.0
    evidence:   str    # trecho literal do markdown, ou "" se ausente


@dataclass
class SchemaMatchResult:
    """
    Resultado da avaliação de uma variante de schema contra o markdown completo.
    Uma chamada LLM por SchemaMatchResult.
    """
    process_key:       str
    schema_file:       str
    coverage_score:    float   # score ponderado (required=2×, optional=1×)
    required_coverage: float   # média de confiança dos campos required
    optional_coverage: float   # média de confiança dos campos opcionais
    field_evaluations: list[FieldEvaluation]
    reasoning:         str


@dataclass
class ProcessScore:
    """
    Score agregado de um processo financeiro.
    Se o processo tem múltiplas variantes de schema, score = média das variantes.
    """
    process_key:       str
    process_label:     str
    score:             float               # média de coverage_score das variantes
    required_coverage: float               # média de required_coverage das variantes
    optional_coverage: float               # média de optional_coverage das variantes
    schema_results:    list[SchemaMatchResult]   # resultado por variante


@dataclass
class ClassificationResult:
    """
    Resultado final da classificação de uma planilha.
    Serializável via .to_dict() para consumo por agentes downstream.
    """
    process:           str
    process_label:     str
    score:             float
    required_coverage: float
    optional_coverage: float
    field_evaluations: list[FieldEvaluation]   # da melhor variante do processo vencedor
    reasoning:         str                     # da melhor variante do processo vencedor
    process_scores:    list[ProcessScore]      # todos os processos ordenados por score
    summarized:        bool                    # True se etapa de sumário foi executada
    metadata:          dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def is_ambiguous(self, threshold: float = 0.10) -> bool:
        """
        Retorna True se a margem entre 1º e 2º processo for menor que `threshold`.
        Threshold menor que na versão anterior porque o score agora é mais granular.
        """
        scores = sorted((ps.score for ps in self.process_scores), reverse=True)
        if len(scores) < 2:
            return False
        return (scores[0] - scores[1]) < threshold

    def summary(self) -> str:
        """Resumo legível para logging."""
        lines = [
            f"Processo   : {self.process_label}  (score {self.score:.3f})",
            f"  Required coverage : {self.required_coverage:.0%}",
            f"  Optional coverage : {self.optional_coverage:.0%}",
            f"  Sumário usado     : {'sim' if self.summarized else 'não'}",
            f"  Ambíguo           : {'sim — revisar' if self.is_ambiguous() else 'não'}",
            "",
            "Ranking de processos:",
        ]
        for i, ps in enumerate(self.process_scores, 1):
            marker = " ◀ vencedor" if ps.process_key == self.process else ""
            bar = "█" * int(ps.score * 20)
            lines.append(
                f"  {i}. {ps.process_label:<22}  {ps.score:.3f}  {bar}{marker}"
            )
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# MarkdownPartitioner — utilitário opcional
# ---------------------------------------------------------------------------

class MarkdownPartitioner:
    """
    Divide o markdown gerado pelo sheet_preprocessor em seções por aba.

    Mantido como utilitário opcional. Não é usado no fluxo principal de
    classificação (que consome o MD completo), mas pode ser útil para:
      - Inspecionar quais abas foram geradas antes de classificar
      - Passar contexto de aba para agentes downstream
      - Debugging e diagnóstico

    Formato esperado (gerado pelo sheet_preprocessor):
      ## NOME_DA_ABA    ← inicia seção
      | tabela |
      ## Observações    ← sub-seção, anexada à aba anterior
      ---               ← separador opcional, ignorado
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
                    logger.debug(
                        "Cabeçalho duplicado ignorado (artefato de chunk): '%s'", title
                    )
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

        logger.info(
            "MarkdownPartitioner | %d aba(s) encontrada(s): %s",
            len(sections), [s["tab_name"] for s in sections],
        )
        return sections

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


# ---------------------------------------------------------------------------
# Carregamento de schemas
# ---------------------------------------------------------------------------

class SchemaLoader:
    """
    Lê schemas JSON da estrutura de pastas:

        schemas/
          medicao/        SCHEMA_teste_medicao_v4.json
                          SCHEMA_teste_medicao_v4_resultado.json  ← variante
          rateio/         SCHEMA_teste_rateio_v1.json
          ...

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
# Construção dos prompts
# ---------------------------------------------------------------------------

class PromptBuilder:
    """
    Monta os prompts para as duas etapas: sumário e avaliação de schema.
    """

    # ── Etapa 1: Sumário estrutural ──────────────────────────────────────────

    _SUMMARIZE_SYSTEM = """\
Você é um analista de dados especializado em planilhas financeiras.
Sua tarefa é extrair um sumário estrutural compacto de um markdown de planilha
financeira para ser usado em um processo de classificação automática.

O sumário deve conter APENAS:
1. Lista de abas (seções ## do markdown) com seus cabeçalhos de coluna
2. Vocabulário-chave: termos financeiros, nomes de campos, rótulos relevantes
3. Tipos de valores encontrados (datas, percentuais, valores monetários, IDs, etc.)
4. Até 3 linhas de dados de amostra por aba (as mais representativas)
5. Anomalias ou observações relevantes já presentes no markdown

Formato de saída: markdown compacto, sem tabelas completas, focado em estrutura.
Inicie diretamente com o conteúdo. Sem introdução."""

    _SUMMARIZE_USER = """\
Extraia o sumário estrutural do seguinte markdown de planilha financeira:

{markdown}"""

    # ── Etapa 2: Avaliação de schema ─────────────────────────────────────────

    _EVALUATE_SYSTEM = """\
Você é um agente especializado em auditoria financeira.

Sua tarefa é avaliar em que medida os dados de uma planilha financeira (fornecida \
em Markdown) permitem preencher os campos de um JSON schema específico.

Para CADA campo do schema, avalie:
  - "confirmed" (confiança 1.0): dado claramente presente no markdown com evidência direta
  - "inferred"  (confiança 0.5): dado inferível pelo contexto, mas sem valor explícito
  - "absent"    (confiança 0.0): sem evidência no markdown

Calcule os scores da seguinte forma:
  - peso_campo = 2 se o campo está em "required", 1 se é opcional
  - coverage_score    = Σ(peso × confiança) / Σ(peso total de todos os campos)
  - required_coverage = média de confiança apenas dos campos required
  - optional_coverage = média de confiança apenas dos campos opcionais

Regras:
- Avalie o conteúdo completo do markdown, considerando todas as abas
- Campos aninhados (objetos, arrays) devem ser avaliados nos seus campos-folha
- A evidence deve ser um trecho LITERAL do markdown (máximo 120 chars), ou "" se ausente
- Responda EXCLUSIVAMENTE com JSON válido — sem markdown, sem texto fora do JSON

Formato de resposta:
{
  "coverage_score": 0.0,
  "required_coverage": 0.0,
  "optional_coverage": 0.0,
  "field_evaluations": [
    {
      "field_path": "caminho.do.campo",
      "required": true,
      "level": "confirmed",
      "confidence": 1.0,
      "evidence": "trecho literal do markdown"
    }
  ],
  "reasoning": "Explicação em português de por que este schema se encaixa ou não nos dados da planilha, citando campos específicos e trechos do markdown."
}"""

    _EVALUATE_USER = """\
## Conteúdo da planilha (Markdown)

{md_content}

---

## JSON Schema a avaliar

Processo: {process_label} (chave: `{process_key}`)
Arquivo de schema: {schema_file}

```json
{schema_json}
```

---

Avalie quantos e quais campos deste schema podem ser preenchidos com os dados \
da planilha acima e retorne o resultado no formato JSON especificado."""

    def build_summarize_user(self, markdown: str) -> str:
        return self._SUMMARIZE_USER.format(markdown=markdown)

    def build_evaluate_user(
        self,
        md_content:    str,
        process_key:   str,
        process_label: str,
        schema_file:   str,
        schema:        dict,
    ) -> str:
        schema_clean = {k: v for k, v in schema.items() if k != "_source_file"}
        return self._EVALUATE_USER.format(
            md_content=    md_content.strip(),
            process_label= process_label,
            process_key=   process_key,
            schema_file=   schema_file,
            schema_json=   json.dumps(schema_clean, ensure_ascii=False, indent=2),
        )


# ---------------------------------------------------------------------------
# Classificador principal
# ---------------------------------------------------------------------------

class ProcessClassifier:
    """
    Agente de classificação de planilhas financeiras.

    Consome TODO o conteúdo do markdown e avalia CADA schema individualmente.
    A classificação é baseada em cobertura de campos, não em análise aba a aba.

    Fluxo interno:
      1. [Opcional] Sumário — se MD > SUMMARIZE_THRESHOLD, resume primeiro
      2. Para cada schema carregado → uma chamada LLM → SchemaMatchResult
      3. Agrupa por processo → média dos scores das variantes → ProcessScore
      4. Vencedor = processo com maior score médio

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
        schemas_dir:  str | Path = "schemas",
        model:        str        = MODEL,
        auth_token:   str | None = AUTH_TOKEN,
        base_url:     str        = BASE_URL,
        max_retries:  int        = MAX_RETRIES,
        summarize_threshold: int = SUMMARIZE_THRESHOLD,
    ) -> None:
        """
        Parâmetros
        ----------
        schemas_dir          : pasta raiz dos schemas (schemas/<processo>/)
        model                : modelo a usar (padrão: gpt-4o-mini)
        auth_token           : Peers Brain auth token (padrão: None → az cli)
        base_url             : Peers Brain base URL
        max_retries          : tentativas em falhas transitórias
        summarize_threshold  : limite em chars para acionar etapa de sumário
        """
        self.schemas_dir         = Path(schemas_dir)
        self.model               = model
        self.auth_token          = auth_token
        self.base_url            = base_url
        self.max_retries         = max_retries
        self.summarize_threshold = summarize_threshold

        self._client  = PeersBrainOpenAI(auth_token=auth_token, base_url=base_url)
        self._loader  = SchemaLoader(schemas_dir)
        self._builder = PromptBuilder()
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
        source_meta : metadados de origem opcionais (passe o dict `meta` de
                      extrair_posicional() para rastreabilidade completa)
        """
        if not markdown or not markdown.strip():
            raise ValueError("Markdown vazio — nenhum conteúdo para classificar.")

        schemas = self._get_schemas()
        md_chars = len(markdown)

        logger.info("─" * 60)
        logger.info(
            "Iniciando classificação | modelo: %s | schemas: %d processos | MD: %s chars",
            self.model, len(schemas), f"{md_chars:,}",
        )
        if source_meta:
            logger.info("Origem | %s", source_meta)

        # 1. Sumário condicional
        summarized  = False
        total_in    = 0
        total_out   = 0

        if md_chars > self.summarize_threshold:
            logger.info(
                "MD grande (%s chars > threshold %s) — executando etapa de sumário...",
                f"{md_chars:,}", f"{self.summarize_threshold:,}",
            )
            md_content, in_tok, out_tok = self._summarize(markdown)
            summarized  = True
            total_in   += in_tok
            total_out  += out_tok
            logger.info(
                "Sumário gerado | %s chars (redução de %.0f%%)",
                f"{len(md_content):,}",
                (1 - len(md_content) / md_chars) * 100,
            )
        else:
            md_content = markdown

        # 2. Avaliação schema a schema
        all_schema_results: list[SchemaMatchResult] = []
        total_schemas = sum(len(v) for v in schemas.values())
        schema_idx    = 0

        for process_key, schema_list in schemas.items():
            process_label = SUPPORTED_PROCESSES[process_key]

            for schema in schema_list:
                schema_idx += 1
                schema_file = schema.get("_source_file", f"schema_{schema_idx}")
                logger.info(
                    "Avaliando schema %d/%d | processo: '%s' | arquivo: %s",
                    schema_idx, total_schemas, process_key, schema_file,
                )

                raw, in_tok, out_tok = self._chamar_modelo(
                    system=   self._builder._EVALUATE_SYSTEM,
                    user=     self._builder.build_evaluate_user(
                                  md_content, process_key, process_label,
                                  schema_file, schema,
                              ),
                    nome_aba= f"{process_key}/{schema_file}",
                )
                total_in  += in_tok
                total_out += out_tok

                try:
                    smr = self._parse_schema_result(raw, process_key, schema_file)
                except ValueError as exc:
                    logger.error(
                        "Schema '%s/%s' | parse falhou: %s", process_key, schema_file, exc
                    )
                    smr = self._error_schema_result(process_key, schema_file, str(exc))

                all_schema_results.append(smr)
                logger.info(
                    "Schema '%s/%s' | score: %.3f | required: %.0%% | optional: %.0%%",
                    process_key, schema_file,
                    smr.coverage_score, smr.required_coverage, smr.optional_coverage,
                )

        # 3. Agrupa por processo e calcula score médio das variantes
        process_scores = self._aggregate(all_schema_results, schemas)

        # 4. Elege vencedor
        winner = max(process_scores, key=lambda ps: ps.score)

        # Melhor variante do processo vencedor (maior coverage_score individual)
        best_variant = max(
            (r for r in all_schema_results if r.process_key == winner.process_key),
            key=lambda r: r.coverage_score,
            default=None,
        )

        metadata: dict[str, Any] = {
            "model":          self.model,
            "base_url":       self.base_url,
            "schemas_loaded": {
                k: [s.get("_source_file", "?") for s in v]
                for k, v in schemas.items()
            },
            "md_chars_original": md_chars,
            "md_chars_used":     len(md_content),
            "summarize_threshold": self.summarize_threshold,
            "schemas_evaluated": total_schemas,
            "tokens": {
                "input_total":  total_in,
                "output_total": total_out,
                "grand_total":  total_in + total_out,
            },
            "source": source_meta or {},
        }

        result = ClassificationResult(
            process=           winner.process_key,
            process_label=     winner.process_label,
            score=             winner.score,
            required_coverage= winner.required_coverage,
            optional_coverage= winner.optional_coverage,
            field_evaluations= best_variant.field_evaluations if best_variant else [],
            reasoning=         best_variant.reasoning if best_variant else "",
            process_scores=    process_scores,
            summarized=        summarized,
            metadata=          metadata,
        )

        flag = "AMBÍGUO — revisar" if result.is_ambiguous() else "ok"
        logger.info(
            "Resultado final | '%s' | score: %.3f | required: %.0%% | %s | tokens: %d",
            result.process, result.score, result.required_coverage,
            flag, total_in + total_out,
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
        Integração direta com processar_arquivo() do sheet_preprocessor.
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
        Requer sheet_preprocessor.py no mesmo diretório.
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

        _token = auth_token or self.auth_token
        _url   = base_url   or self.base_url
        _model = model_llm  or self.model

        sheet_path = Path(sheet_path)
        logger.info("Pipeline completo | %s", sheet_path.name)

        if save_md:
            kw: dict[str, Any] = {
                "auth_token": _token, "base_url": _url, "model": _model,
            }
            if md_output:
                kw["saida"] = md_output

            md_path   = processar_arquivo(str(sheet_path), **kw)
            meta_info = _safe_meta(extrair_posicional, str(sheet_path))
            return self.classify_from_file(md_path, source_meta=meta_info)

        else:
            pos       = extrair_posicional(str(sheet_path))
            meta_info = pos["meta"]
            markdown  = normalizar_para_markdown(
                texto_posicional=pos["texto_posicional"],
                auth_token=_token, base_url=_url, model=_model,
            )
            return self.classify(markdown, source_meta=meta_info)

    def classify_batch(
        self,
        markdowns:    list[str],
        source_metas: list[dict] | None = None,
    ) -> list[ClassificationResult]:
        """Classifica uma lista de markdowns sequencialmente."""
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
        Complemento de processar_diretorio() do sheet_preprocessor.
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
    # Internos — etapas de processamento
    # ------------------------------------------------------------------

    def _get_schemas(self) -> dict[str, list[dict]]:
        if self._schemas is None:
            self._schemas = self._loader.load_all()
        return self._schemas

    def _summarize(self, markdown: str) -> tuple[str, int, int]:
        """
        Etapa 1: gera sumário estrutural compacto do markdown.
        Retorna (sumário, input_tokens, output_tokens).
        """
        raw, in_tok, out_tok = self._chamar_modelo(
            system=   self._builder._SUMMARIZE_SYSTEM,
            user=     self._builder.build_summarize_user(markdown),
            nome_aba= "sumário",
        )
        return raw.strip(), in_tok, out_tok

    def _aggregate(
        self,
        results:  list[SchemaMatchResult],
        schemas:  dict[str, list[dict]],
    ) -> list[ProcessScore]:
        """
        Etapa 3: agrupa SchemaMatchResult por processo e calcula score médio.
        Retorna lista ordenada por score decrescente.
        """
        process_scores: list[ProcessScore] = []

        for process_key in schemas:
            label    = SUPPORTED_PROCESSES[process_key]
            variants = [r for r in results if r.process_key == process_key]

            if not variants:
                continue

            avg_score    = sum(r.coverage_score    for r in variants) / len(variants)
            avg_required = sum(r.required_coverage for r in variants) / len(variants)
            avg_optional = sum(r.optional_coverage for r in variants) / len(variants)

            process_scores.append(ProcessScore(
                process_key=       process_key,
                process_label=     label,
                score=             avg_score,
                required_coverage= avg_required,
                optional_coverage= avg_optional,
                schema_results=    variants,
            ))

        return sorted(process_scores, key=lambda ps: ps.score, reverse=True)

    # ------------------------------------------------------------------
    # Internos — chamada ao modelo
    # ------------------------------------------------------------------

    def _chamar_modelo(
        self,
        system:   str,
        user:     str,
        nome_aba: str,
    ) -> tuple[str, int, int]:
        """
        Chama o modelo via PeersBrainOpenAI.
        Mesmo padrão de _chamar_modelo() do sheet_preprocessor:
          - system e user como mensagens (role: system / user)
          - retry exponencial em falhas transitórias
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
                    "LLM | '%s' | entrada: %d | saída: %d | stop: %s",
                    nome_aba, in_tok, out_tok, finish,
                )

                if finish == "length":
                    logger.warning(
                        "⚠ '%s' truncado — resposta incompleta, resultado pode ser impreciso",
                        nome_aba,
                    )

                return response.choices[0].message.content, in_tok, out_tok

            except openai.RateLimitError as exc:
                logger.warning(
                    "Rate limit | '%s' | tentativa %d/%d | aguardando %.1fs",
                    nome_aba, attempt, self.max_retries, backoff,
                )
                time.sleep(backoff); backoff *= 2; last_exc = exc

            except openai.APIStatusError as exc:
                if exc.status_code >= 500:
                    logger.warning(
                        "Erro servidor %d | '%s' | tentativa %d/%d",
                        exc.status_code, nome_aba, attempt, self.max_retries,
                    )
                    time.sleep(backoff); backoff *= 2; last_exc = exc
                else:
                    raise   # 4xx não são retriáveis

            except openai.APIConnectionError as exc:
                logger.warning(
                    "Falha de conexão | '%s' | tentativa %d/%d",
                    nome_aba, attempt, self.max_retries,
                )
                time.sleep(backoff); backoff *= 2; last_exc = exc

        raise RuntimeError(
            f"'{nome_aba}' — falha após {self.max_retries} tentativas | "
            f"último erro: {last_exc}"
        )

    # ------------------------------------------------------------------
    # Internos — parse das respostas
    # ------------------------------------------------------------------

    def _parse_schema_result(
        self,
        raw:         str,
        process_key: str,
        schema_file: str,
    ) -> SchemaMatchResult:
        """Parse do JSON retornado pela avaliação de um schema."""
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
                "Schema '%s/%s' | JSON inválido | primeiros 400 chars:\n%s",
                process_key, schema_file, raw[:400],
            )
            raise ValueError(
                f"JSONDecodeError em '{process_key}/{schema_file}': {exc}"
            ) from exc

        # Campos de cobertura
        coverage_score    = float(data.get("coverage_score",    0.0))
        required_coverage = float(data.get("required_coverage", 0.0))
        optional_coverage = float(data.get("optional_coverage", 0.0))

        # Valida range
        coverage_score    = max(0.0, min(1.0, coverage_score))
        required_coverage = max(0.0, min(1.0, required_coverage))
        optional_coverage = max(0.0, min(1.0, optional_coverage))

        # Avaliações campo a campo
        raw_fields = data.get("field_evaluations", [])
        field_evals: list[FieldEvaluation] = []
        for f in raw_fields:
            if not isinstance(f, dict):
                continue
            level = f.get("level", "absent")
            if level not in CONFIDENCE:
                level = "absent"
            field_evals.append(FieldEvaluation(
                field_path= f.get("field_path", ""),
                required=   bool(f.get("required", False)),
                level=      level,
                confidence= CONFIDENCE[level],
                evidence=   f.get("evidence", ""),
            ))

        # Recalcula coverage_score localmente como validação
        # (se a LLM retornar algo inconsistente, o valor calculado prevalece)
        if field_evals:
            coverage_score, required_coverage, optional_coverage = (
                _compute_scores(field_evals)
            )

        return SchemaMatchResult(
            process_key=       process_key,
            schema_file=       schema_file,
            coverage_score=    coverage_score,
            required_coverage= required_coverage,
            optional_coverage= optional_coverage,
            field_evaluations= field_evals,
            reasoning=         data.get("reasoning", data.get("raciocinio", "")),
        )

    @staticmethod
    def _error_schema_result(
        process_key: str, schema_file: str, error_msg: str
    ) -> SchemaMatchResult:
        return SchemaMatchResult(
            process_key=       process_key,
            schema_file=       schema_file,
            coverage_score=    0.0,
            required_coverage= 0.0,
            optional_coverage= 0.0,
            field_evaluations= [],
            reasoning=         f"Parse falhou: {error_msg}",
        )

    @staticmethod
    def _error_result(error_msg: str) -> ClassificationResult:
        return ClassificationResult(
            process=           "erro",
            process_label=     "Erro",
            score=             0.0,
            required_coverage= 0.0,
            optional_coverage= 0.0,
            field_evaluations= [],
            reasoning=         f"Classificação falhou: {error_msg}",
            process_scores=    [],
            summarized=        False,
            metadata=          {"error": error_msg},
        )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _compute_scores(
    field_evals: list[FieldEvaluation],
) -> tuple[float, float, float]:
    """
    Calcula coverage_score, required_coverage e optional_coverage
    a partir das FieldEvaluations.
    Garante consistência independentemente do que a LLM retornou.
    """
    required = [f for f in field_evals if f.required]
    optional = [f for f in field_evals if not f.required]

    total_weight = (
        sum(WEIGHT_REQUIRED for _ in required) +
        sum(WEIGHT_OPTIONAL for _ in optional)
    )
    weighted_sum = (
        sum(WEIGHT_REQUIRED * f.confidence for f in required) +
        sum(WEIGHT_OPTIONAL * f.confidence for f in optional)
    )

    coverage_score    = weighted_sum / total_weight if total_weight else 0.0
    required_coverage = (
        sum(f.confidence for f in required) / len(required) if required else 0.0
    )
    optional_coverage = (
        sum(f.confidence for f in optional) / len(optional) if optional else 0.0
    )

    return coverage_score, required_coverage, optional_coverage


def _safe_meta(extrair_fn: Any, caminho: str) -> dict:
    """Chama extrair_posicional e retorna meta, capturando erros."""
    try:
        return extrair_fn(caminho)["meta"]
    except Exception:
        return {}