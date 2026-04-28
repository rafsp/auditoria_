# pipeline/validators/outro_validator.py
"""
Validador para o fluxo 'outro' — ReAct Agent com ferramentas de inspeção de JSON.

Como funciona:
  1. O agente recebe o prompt customizado do usuário + sumário dos schemas.
  2. A cada turno, o LLM emite uma chamada de ferramenta em texto estruturado:
         THINK: <raciocínio>
         ACTION: <nome_da_ferramenta>
         ARGS: <json_object>
  3. O Python executa a ferramenta localmente e devolve:
         RESULT: <json_value>
  4. O loop continua até o LLM chamar `finish` ou atingir MAX_TURNS.
  5. Todos os `record_check(...)` chamados durante o loop são retornados como
     lista de dicts compatível com ValidationReport.checks.

Ferramentas disponíveis:
  - list_docs          → lista os nomes dos documentos disponíveis
  - list_fields        → lista as chaves de nível 1 de um documento
  - get_value          → busca um campo via notação de ponto (ex: "total.value")
  - compare            → compara dois valores escalares
  - record_check       → registra um check estruturado (check_id, title, ...)
  - finish             → sinaliza fim do agente
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

from pipeline.classifier import _call_llm

logger = logging.getLogger(__name__)

MAX_TURNS = 30   # proteção contra loops infinitos

# ---------------------------------------------------------------------------
# Prompt do sistema
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """\
Você é um agente de auditoria de documentos. Sua tarefa é:

{custom_prompt}

Os documentos foram extraídos com os seguintes schemas:
{schema_summary}

Use as ferramentas disponíveis para inspecionar os dados extraídos e registrar \
os resultados das verificações. Para cada verificação, chame record_check(...). \
Quando terminar todas as verificações, chame finish().

=== FERRAMENTAS DISPONÍVEIS ===

1. list_docs
   Lista os nomes dos documentos disponíveis.
   ARGS: {{}}

2. list_fields
   Lista as chaves de nível 1 de um documento específico.
   ARGS: {{"doc_name": "<nome_do_documento>"}}

3. get_value
   Retorna o valor de um campo usando notação de ponto (ex: "totais.valor_bruto").
   Suporta índices numéricos para listas (ex: "itens.0.valor").
   ARGS: {{"doc_name": "<nome>", "field_path": "<caminho.com.pontos>"}}

4. compare
   Compara dois valores escalares.
   Operadores: "eq" (igual), "gt" (maior), "lt" (menor), "approx" (≈ com tolerância 0,01).
   ARGS: {{"a": <valor>, "b": <valor>, "operator": "<op>"}}

5. record_check
   Registra um resultado de verificação estruturado.
   ARGS: {{
     "check_id":       "<identificador único, ex: check_001>",
     "title":          "<título curto da verificação>",
     "description":    "<descrição detalhada do resultado>",
     "passed":         true | false,
     "severity":       "baixo" | "medio" | "alto",
     "evidence":       {{...}},        (opcional — valores inspecionados)
     "recommendation": "<string>"     (opcional — o que fazer se failed)
   }}

6. finish
   Sinaliza que todas as verificações foram registradas.
   ARGS: {{}}

=== FORMATO OBRIGATÓRIO DE CHAMADA ===

THINK: <seu raciocínio passo a passo>
ACTION: <nome_da_ferramenta>
ARGS: <objeto JSON>

Aguarde o RESULT antes de prosseguir para a próxima ação.
"""

# ---------------------------------------------------------------------------
# Execução de ferramentas
# ---------------------------------------------------------------------------

def _resolve_path(data: Any, path: str) -> Any:
    """Resolve notação de ponto com suporte a índices numéricos."""
    parts = path.split(".")
    current = data
    for part in parts:
        if current is None:
            return None
        if isinstance(current, list):
            try:
                current = current[int(part)]
            except (ValueError, IndexError):
                return None
        elif isinstance(current, dict):
            current = current.get(part)
        else:
            return None
    return current


def _execute_tool(
    tool_name: str,
    args: dict,
    extracted_data: dict[str, dict],
    checks: list[dict],
) -> tuple[Any, bool]:
    """
    Executa uma ferramenta e retorna (resultado, is_finish).

    extracted_data: {doc_name: {schema_name: {...extracted...}, ...}, ...}
    checks:         lista mutável onde record_check acumula resultados
    """

    # --- list_docs ---
    if tool_name == "list_docs":
        return list(extracted_data.keys()), False

    # --- list_fields ---
    if tool_name == "list_fields":
        doc_name = args.get("doc_name", "")
        doc = extracted_data.get(doc_name)
        if doc is None:
            return {"error": f"Documento '{doc_name}' não encontrado. Use list_docs."}, False
        # doc é {schema_name: {campos...}, ...}
        all_fields: dict[str, list[str]] = {}
        for schema_name, payload in doc.items():
            if isinstance(payload, dict):
                all_fields[schema_name] = list(payload.keys())
        return all_fields, False

    # --- get_value ---
    if tool_name == "get_value":
        doc_name   = args.get("doc_name", "")
        field_path = args.get("field_path", "")
        doc = extracted_data.get(doc_name)
        if doc is None:
            return {"error": f"Documento '{doc_name}' não encontrado."}, False
        # Tenta em cada schema do doc
        for schema_name, payload in doc.items():
            value = _resolve_path(payload, field_path)
            if value is not None:
                return {"schema": schema_name, "value": value}, False
        return {"error": f"Campo '{field_path}' não encontrado em '{doc_name}'."}, False

    # --- compare ---
    if tool_name == "compare":
        a        = args.get("a")
        b        = args.get("b")
        operator = args.get("operator", "eq")
        try:
            fa, fb = float(a), float(b)
        except (TypeError, ValueError):
            # Fallback para comparação de string
            if operator == "eq":
                return {"result": str(a) == str(b)}, False
            return {"error": "Valores não numéricos só suportam operator 'eq'."}, False

        if operator == "eq":
            result = fa == fb
        elif operator == "approx":
            result = abs(fa - fb) <= 0.01
        elif operator == "gt":
            result = fa > fb
        elif operator == "lt":
            result = fa < fb
        else:
            return {"error": f"Operador desconhecido: '{operator}'. Use eq/approx/gt/lt."}, False
        return {"result": result, "a": fa, "b": fb, "diff": fa - fb}, False

    # --- record_check ---
    if tool_name == "record_check":
        severity_map = {"baixo": "baixo", "medio": "medio", "alto": "alto"}
        severity = severity_map.get(str(args.get("severity", "medio")).lower(), "medio")
        check = {
            "check_id":       str(args.get("check_id", f"check_{len(checks)+1:03d}")),
            "process_key":    "outro",
            "title":          str(args.get("title", "Verificação")),
            "description":    str(args.get("description", "")),
            "passed":         bool(args.get("passed", False)),
            "severity":       severity,
            "evidence":       args.get("evidence") or {},
            "metrics":        {},
            "tags":           [],
            "path":           None,
            "recommendation": args.get("recommendation"),
        }
        checks.append(check)
        logger.info(
            f"  [AGENT] record_check: {check['check_id']} — "
            f"{'✅' if check['passed'] else '❌'} {check['title']}"
        )
        return {"recorded": check["check_id"]}, False

    # --- finish ---
    if tool_name == "finish":
        return {"message": f"{len(checks)} check(s) registrado(s)."}, True

    return {"error": f"Ferramenta desconhecida: '{tool_name}'."}, False


# ---------------------------------------------------------------------------
# Parser de saída do LLM
# ---------------------------------------------------------------------------

# Aceita variações como "ACTION:" / "Action:" / "AÇÃO:" etc.
_RE_THINK  = re.compile(r"THINK\s*:\s*(.+?)(?=ACTION\s*:|$)", re.IGNORECASE | re.DOTALL)
_RE_ACTION = re.compile(r"ACTION\s*:\s*(\w+)", re.IGNORECASE)
_RE_ARGS   = re.compile(r"ARGS\s*:\s*(\{.*?\}|\[\]|\{\})", re.IGNORECASE | re.DOTALL)


def _parse_llm_turn(text: str) -> tuple[str | None, dict]:
    """Extrai (tool_name, args) da saída do LLM."""
    action_m = _RE_ACTION.search(text)
    if not action_m:
        return None, {}

    tool_name = action_m.group(1).strip().lower()

    args_m = _RE_ARGS.search(text)
    args   = {}
    if args_m:
        try:
            args = json.loads(args_m.group(1))
        except json.JSONDecodeError:
            # Tenta extrair mesmo com aspas simples
            try:
                args = json.loads(args_m.group(1).replace("'", '"'))
            except json.JSONDecodeError:
                logger.warning(f"ARGS inválidos para '{tool_name}': {args_m.group(1)[:200]}")

    return tool_name, args


# ---------------------------------------------------------------------------
# Conversa multi-turno
# ---------------------------------------------------------------------------

def _build_conversation(system: str) -> list[dict]:
    return [{"role": "user", "content": system}]


def _append_assistant(conv: list[dict], text: str) -> list[dict]:
    conv.append({"role": "assistant", "content": text})
    return conv


def _append_result(conv: list[dict], result: Any) -> list[dict]:
    result_text = f"RESULT: {json.dumps(result, ensure_ascii=False)}"
    conv.append({"role": "user", "content": result_text})
    return conv


def _call_llm_conv(conv: list[dict]) -> str:
    """
    Monta um prompt linear a partir da conversa e chama _call_llm.
    O Brain API é text-only, então concatenamos os turnos com marcadores de role.
    """
    lines = []
    for msg in conv:
        role = msg["role"].upper()
        lines.append(f"[{role}]\n{msg['content']}")
    full_prompt = "\n\n".join(lines)
    return _call_llm(full_prompt)


# ---------------------------------------------------------------------------
# API pública
# ---------------------------------------------------------------------------

def validate_with_agent(
    extracted_data: dict[str, dict],
    schemas: list[dict],
    custom_prompt: str,
) -> list[dict]:
    """
    Executa o agente ReAct e retorna a lista de checks registrados.

    Args:
        extracted_data: {doc_filename: {schema_name: {campos extraídos...}, ...}, ...}
        schemas:        Lista de schemas no formato [{"name": str, "schema": {...}}, ...]
        custom_prompt:  Prompt de validação fornecido pelo usuário no upload.

    Returns:
        Lista de dicts compatível com ValidationReport.checks.
    """
    checks: list[dict] = []

    # Monta sumário dos schemas para o sistema
    schema_summary = json.dumps(
        [{"nome": s["name"], "campos": list(s["schema"].keys())} for s in schemas],
        ensure_ascii=False,
        indent=2,
    )

    system = SYSTEM_PROMPT.format(
        custom_prompt=custom_prompt.strip(),
        schema_summary=schema_summary,
    )

    conv = _build_conversation(system)
    logger.info(f"[AGENT] Iniciando loop ReAct — max {MAX_TURNS} turnos.")

    for turn in range(1, MAX_TURNS + 1):
        logger.info(f"[AGENT] Turno {turn}/{MAX_TURNS}")

        try:
            llm_output = _call_llm_conv(conv)
        except Exception as e:
            logger.error(f"[AGENT] Erro na chamada LLM (turno {turn}): {e}")
            break

        _append_assistant(conv, llm_output)

        tool_name, args = _parse_llm_turn(llm_output)

        if tool_name is None:
            logger.warning(f"[AGENT] Nenhuma ACTION reconhecida no turno {turn}. Encerrando.")
            break

        logger.info(f"[AGENT] ACTION={tool_name}  ARGS={json.dumps(args)[:200]}")

        try:
            result, is_finish = _execute_tool(tool_name, args, extracted_data, checks)
        except Exception as e:
            result     = {"error": str(e)}
            is_finish  = False
            logger.warning(f"[AGENT] Ferramenta '{tool_name}' lançou exceção: {e}")

        _append_result(conv, result)

        if is_finish:
            logger.info(f"[AGENT] finish() chamado — {len(checks)} check(s) registrado(s).")
            break
    else:
        logger.warning(f"[AGENT] MAX_TURNS ({MAX_TURNS}) atingido sem finish().")

    if not checks:
        # Fallback: garante ao menos um check de aviso no relatório
        checks.append({
            "check_id":       "agent_no_checks",
            "process_key":    "outro",
            "title":          "Agente não registrou verificações",
            "description":    (
                "O agente foi executado mas não chamou record_check(). "
                "Verifique o prompt e os schemas fornecidos."
            ),
            "passed":         False,
            "severity":       "medio",
            "evidence":       {},
            "metrics":        {},
            "tags":           [],
            "path":           None,
            "recommendation": (
                "Revise o prompt de validação para garantir que o agente "
                "saiba quais verificações realizar."
            ),
        })

    return checks
