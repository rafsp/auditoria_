# docflow/pipeline/orchestrator.py
"""
DocFlow - Orquestrador do pipeline.
Coordena: Upload → OCR → Classificação → Extração → Validação → Relatório.
Acumula múltiplos documentos por tipo (lista) e roteia para o validator correto.
"""
import json
import logging
import os
from io import BytesIO
from datetime import datetime, timezone
from database import (
    SessionLocal, DocumentBatch, Document, ValidationReport,
    ProcessingStatus, Company, Worker
)
from storage import get_storage
from pipeline.ocr_content_understanding import ocr_pdf
from pipeline.classifier import classify_document, classify_document_outro
from pipeline.extractor import (
    extract_data,
    extract_data_chunked,
    extract_data_with_schema
)
from pipeline.extraction_validator import validate_extraction
from pipeline.auditor_opin.processing_pipeline.sheet_preprocessor import extrair_posicional, posicional_para_markdown
from pipeline.auditor_opin.processing_pipeline.process_classifier import ProcessClassifier
from pipeline.auditor_opin.self_check_pipeline.evaluation_orchestrator import create_default_orchestrator
from pipeline.validators.outro_validator import validate_with_agent

logger = logging.getLogger(__name__)


def _extract_workers(session, batch, docs_by_type):
    """
    Extrai trabalhadores dos dados do FGTS.
    Faz uma 2ª chamada LLM com schema relacao_de_trabalhadores
    no texto OCR do detalhe_guia_emitida (igual ao original).
    """
    workers_saved = 0

    # Fonte 1: se relacao_de_trabalhadores já veio extraído
    for worker_data in (docs_by_type.get("relacao_de_trabalhadores") or []):
        workers_saved += _save_workers_from_data(session, batch, worker_data)

    # Fonte 2: se detalhe_guia_emitida já tem trabalhadores embutidos
    for detalhe in (docs_by_type.get("detalhe_guia_emitida") or []):
        if detalhe.get("relacao_de_trabalhadores"):
            workers_saved += _save_workers_from_data(session, batch, detalhe)

    # Fonte 3 (principal): busca no banco o OCR do doc tipo detalhe_guia_emitida
    # e faz extração dedicada com schema relacao_de_trabalhadores
    # Usa extract_data_chunked pra lidar com textos grandes (55+ trabalhadores)
    if workers_saved == 0:
        logger.info("Tentando extrair trabalhadores via LLM (chunked)...")
        for doc in batch.documents:
            # Procura em detalhe_guia_emitida OU qualquer doc que tenha "Relação de Trabalhadores"
            is_detalhe = doc.doc_type == "detalhe_guia_emitida"
            has_workers_text = doc.ocr_text and "Rela" in doc.ocr_text and "Trabalhador" in doc.ocr_text
            if (is_detalhe or has_workers_text) and doc.ocr_text:
                try:
                    extracted = extract_data_chunked("relacao_de_trabalhadores", doc.ocr_text, batch.flow_type)
                    if extracted:
                        saved = _save_workers_from_data(session, batch, extracted)
                        workers_saved += saved
                        logger.info(f"Extração chunked: {saved} trabalhadores do doc {doc.original_filename}")
                except Exception as e:
                    logger.warning(f"Extração de trabalhadores falhou para {doc.original_filename}: {e}")

    if workers_saved:
        session.commit()
        logger.info(f"Batch {batch.id}: {workers_saved} trabalhadores salvos no total.")
    else:
        logger.info(f"Batch {batch.id}: nenhum trabalhador encontrado.")


def _save_workers_from_data(session, batch, data: dict) -> int:
    """Salva trabalhadores de um dict extraído. Retorna contagem."""
    trabalhadores = data.get("relacao_de_trabalhadores", [])
    if not isinstance(trabalhadores, list):
        return 0

    count = 0
    for t in trabalhadores:
        if not isinstance(t, dict):
            continue
        nome = t.get("nome_trabalhador", "").strip()
        if not nome or nome == "NÃO IDENTIFICADO":
            continue

        # Evita duplicata no mesmo batch
        exists = session.query(Worker).filter(
            Worker.batch_id == batch.id,
            Worker.nome == nome,
        ).first()
        if exists:
            continue

        worker = Worker(
            company_id=batch.company_id,
            batch_id=batch.id,
            nome=nome,
            cpf=t.get("cpf", ""),
            matricula=t.get("matricula", ""),
            categoria=str(t.get("categoria", "")),
            competencia=t.get("comp_apuracao", ""),
            valor_fgts=_safe_float(t.get("valor_fgts_na_guia")),
            base_remuneracao=_safe_float(t.get("base_remuneração_total", t.get("base_remuneracao_total"))),
            status="identificado",
            dados_completos=t,
        )
        session.add(worker)
        count += 1

    return count


def _safe_float(value):
    """Converte pra float de forma segura."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.replace(".", "").replace(",", "."))
        except ValueError:
            return None
    return None

# Mapa de fluxo → módulo de validação
FLOW_VALIDATORS = {
    "recebimento": "pipeline.validators.recebimento",
    "parcelamento": "pipeline.validators.parcelamento",
    "compensacao": "pipeline.validators.compensacao",
    "fgts": "pipeline.validators.fgts",
    "auditoria-opin": "pipeline.validators.auditoria-opin",
}

# Docs obrigatórios por fluxo (para re-tentativa de classificação)
FLOW_REQUIRED_DOCS = {
    "recebimento": [
        "arrecadacao_de_receitas_federais",
        "comprovante_de_pagamento",
        "relatorio_de_declaracao_completa",
        "recibo_de_entrega",
    ],
    "parcelamento": [
        "arrecadacao_de_receitas_federais",
        "comprovante_de_pagamento",
        "recibo_de_entrega",
        "requerimento_parcelamento",
    ],
    "compensacao": [
        "arrecadacao_de_receitas_federais",
        "comprovante_de_pagamento",
        "recibo_de_entrega",
        "recibo_perdcomp",
        "relatorio_perdcomp",
    ],
    "fgts": [
        "guia_fgts",
        "detalhe_guia_emitida",
        "comprovante_de_pagamento",
    ],
    "auditoria-opin": [
        "medicao",
        "rateio"
    ],
}

DOCUMENT_EXTRACTORS = {
    "medicao": "pipeline.auditor_opin.processing_pipeline.data_transposer_medicao",
    "rateio": "pipeline.auditor_opin.processing_pipeline.data_transposer_rateio",
}

DOCUMENT_SCHEMAS = {
    "medicao": "SCHEMA_teste_medicao_v5.json",
    "rateio": "SCHEMA_teste_rateio_v2.json",
}


def _get_validator(flow_type: str):
    """Importa dinamicamente o módulo de validação do fluxo."""
    import importlib
    module_name = FLOW_VALIDATORS.get(flow_type, FLOW_VALIDATORS["recebimento"])
    module = importlib.import_module(module_name)
    return module

def _get_extractor(doc_type: str):
    """Importa dinamicamente o módulo de extração do documento."""
    import importlib
    module_name = DOCUMENT_EXTRACTORS.get(doc_type, DOCUMENT_EXTRACTORS["medicao"])
    module = importlib.import_module(module_name)
    return module


def process_batch(batch_id: int, callback=None):
    """
    Processa um batch completo: OCR → Classificação → Extração → Validação.
    Acumula múltiplos documentos por tipo em listas.
    """
    session = SessionLocal()

    def _notify(status: ProcessingStatus, msg: str = ""):
        if callback:
            callback(status, msg)

    try:
        batch = session.query(DocumentBatch).get(batch_id)
        if not batch:
            raise RuntimeError(f"Batch {batch_id} não encontrado.")

        storage = get_storage()
        # MUDANÇA: acumula como lista em vez de sobrescrever
        docs_by_type: dict[str, list] = {}

        # === FASE 1: OCR ===
        batch.status = ProcessingStatus.OCR
        session.commit()
        _notify(ProcessingStatus.OCR, "Executando OCR nos documentos...")

        for doc in batch.documents:
            try:
                if doc.file_extension in [".pdf", ".docx", ".pptx", ".png", ".jpg", ".jpeg"]:
                    pdf_bytes = storage.download(doc.blob_path)
                    doc.ocr_text = ocr_pdf(pdf_bytes)
                elif doc.file_extension in [".xlsx", ".xlsm"]:
                    xlsx_bytes = storage.download(doc.blob_path)
                    extracao = extrair_posicional(caminho=BytesIO(xlsx_bytes), from_path=False)
                    doc.ocr_text = posicional_para_markdown(
                        texto_posicional=extracao["texto_posicional"],
                        abas_matrizes=extracao["abas_matrizes"],
                        abas_meta=extracao["meta"].get("sheets", {}),
                    )
                    doc.ocr_metadata = extracao["meta"]
                else:
                    raise RuntimeError(f"Arquivo com extensão não suportada ({doc.file_extension}).")

                doc.status = ProcessingStatus.OCR
                session.commit()
                logger.info(f"OCR OK: {doc.original_filename}")
            except Exception as e:
                doc.status = ProcessingStatus.FAILED
                doc.error_message = str(e)
                session.commit()
                logger.error(f"OCR falhou para {doc.original_filename}: {e}")

        # === FASE 2: CLASSIFICAÇÃO ===
        batch.status = ProcessingStatus.CLASSIFYING
        session.commit()
        _notify(ProcessingStatus.CLASSIFYING, "Classificando documentos...")

        for doc in batch.documents:
            if doc.status == ProcessingStatus.FAILED or not doc.ocr_text:
                continue

            if batch.flow_type == "outro":
                # -------------------------------------------------------
                # Fluxo 'outro': classifica contra os schemas do usuário.
                # O nome do schema que melhor corresponde vira o doc_type.
                # -------------------------------------------------------
                try:
                    matched_name = classify_document_outro(
                        doc_text=doc.ocr_text,
                        schemas=batch.custom_schemas or [],
                    )
                    if matched_name:
                        doc.doc_type = matched_name
                        doc.status   = ProcessingStatus.CLASSIFYING
                        session.commit()
                        logger.info(
                            f"Classificação 'outro' OK: "
                            f"{doc.original_filename} → {doc.doc_type}"
                        )
                    else:
                        # Nenhum schema reconhecido — não falha, apenas avisa
                        doc.doc_type = "desconhecido"
                        doc.status   = ProcessingStatus.CLASSIFYING
                        session.commit()
                        logger.warning(
                            f"Classificação 'outro': nenhum schema reconhecido "
                            f"para {doc.original_filename}"
                        )
                except Exception as e:
                    doc.status        = ProcessingStatus.FAILED
                    doc.error_message = str(e)
                    session.commit()
                    logger.error(
                        f"Classificação 'outro' falhou: {doc.original_filename}: {e}"
                    )

            elif batch.flow_type != "auditoria-opin":
                # -------------------------------------------------------
                # Fluxos padrão não-OPIN: usa o classificador genérico.
                # -------------------------------------------------------
                required_docs = FLOW_REQUIRED_DOCS.get(batch.flow_type, [])
                try:
                    classifications = classify_document(doc.ocr_text, required_docs=required_docs)
                    if classifications:
                        doc.doc_type = classifications[0]["type"]
                        doc.status   = ProcessingStatus.CLASSIFYING
                    session.commit()
                    logger.info(f"Classificação OK: {doc.original_filename} → {doc.doc_type}")

                    # Se o PDF contém múltiplos documentos, cria docs virtuais
                    if len(classifications) > 1:
                        for extra in classifications[1:]:
                            extra_type = extra["type"]
                            if extra_type == "outro_documento":
                                continue
                            # Cria doc virtual com mesmo OCR text mas tipo diferente
                            virtual_doc = Document(
                                batch_id=batch.id,
                                original_filename=f"{doc.original_filename} [{extra_type}]",
                                blob_path=doc.blob_path,
                                doc_type=extra_type,
                                ocr_text=doc.ocr_text,
                                status=ProcessingStatus.CLASSIFYING,
                            )
                            session.add(virtual_doc)
                            session.commit()
                            logger.info(
                                f"Doc virtual criado: {virtual_doc.original_filename} → {extra_type}"
                            )
                except Exception as e:
                    doc.status = ProcessingStatus.FAILED
                    doc.error_message = str(e)
                    session.commit()
                    logger.error(f"Classificação falhou: {doc.original_filename}: {e}")

            else:
                # -------------------------------------------------------
                # Fluxo auditoria-opin: usa o ProcessClassifier específico.
                # -------------------------------------------------------
                classifier = ProcessClassifier()
                try:
                    classification = classifier.classify(
                        markdown=doc.ocr_text, source_meta=doc.ocr_metadata
                    )
                    if classification:
                        doc.doc_type = classification.process
                    doc.status = ProcessingStatus.CLASSIFYING
                    session.commit()
                    logger.info(f"Classificação OK: {doc.original_filename} → {doc.doc_type}")
                except Exception as e:
                    doc.status = ProcessingStatus.FAILED
                    doc.error_message = str(e)
                    session.commit()
                    logger.error(f"Classificação falhou: {doc.original_filename}: {e}")

        # === FASE 3: EXTRAÇÃO ===
        batch.status = ProcessingStatus.EXTRACTING
        session.commit()
        _notify(ProcessingStatus.EXTRACTING, "Extraindo dados estruturados...")

        # Recarrega docs (inclui virtuais criados na classificação)
        session.refresh(batch)
        all_docs = list(batch.documents)

        for doc in all_docs:
            if doc.status == ProcessingStatus.FAILED or not doc.doc_type:
                continue

            # -----------------------------------------------------------
            # Fluxo 'outro': extrai usando APENAS o schema que corresponde
            # ao doc_type atribuído na classificação.
            # -----------------------------------------------------------
            if batch.flow_type == "outro":
                if doc.doc_type in ("desconhecido", None):
                    logger.warning(
                        f"Extração 'outro' ignorada: {doc.original_filename} "
                        f"(doc_type='{doc.doc_type}' não mapeado a nenhum schema)"
                    )
                    continue

                # Localiza o schema pelo nome
                schema_def = None
                for entry in (batch.custom_schemas or []):
                    if entry.get("name") == doc.doc_type:
                        schema_def = entry.get("schema", {})
                        break

                if schema_def is None:
                    logger.warning(
                        f"Extração 'outro': schema '{doc.doc_type}' não encontrado "
                        f"em custom_schemas — pulando {doc.original_filename}"
                    )
                    continue

                try:
                    extracted = extract_data_with_schema(doc.ocr_text or "", schema_def)
                    if extracted:
                        # Armazena como {schema_name: {campos...}} para o agente
                        doc.extracted_data = {doc.doc_type: extracted}
                        doc.status = ProcessingStatus.EXTRACTING
                        session.commit()
                        logger.info(
                            f"Extração 'outro' OK: {doc.original_filename} "
                            f"[schema: {doc.doc_type}]"
                        )
                except Exception as e:
                    doc.status        = ProcessingStatus.FAILED
                    doc.error_message = str(e)
                    session.commit()
                    logger.error(
                        f"Extração 'outro' falhou — {doc.original_filename} "
                        f"[schema: {doc.doc_type}]: {e}"
                    )
                continue  # não cai nos extratores padrão abaixo
            elif batch.flow_type == "auditoria-opin":
                try:
                    extractor = _get_extractor(doc.doc_type)

                    # TODO: passar essas declarações pro próprio extrator
                    schema_file = DOCUMENT_SCHEMAS[doc.doc_type]
                    AUTH_TOKEN = os.getenv("BRAIN_TOKEN")
                    BASE_URL = os.getenv("BRAIN_BASE_URL")

                    extracted = extractor.transpose(markdown=doc.ocr_text, schema_file=schema_file, auth_token=AUTH_TOKEN, base_url=BASE_URL) # extract_data(doc.doc_type, doc.ocr_text, batch.flow_type)
                    if extracted:
                        doc.extracted_data = extracted.data
                        doc.extraction_metadata = extracted.metadata
                        if doc.doc_type not in docs_by_type:
                            docs_by_type[doc.doc_type] = []
                        docs_by_type[doc.doc_type].append(extracted)
                    doc.status = ProcessingStatus.EXTRACTING
                    session.commit()
                    logger.info(f"Extração OK: {doc.original_filename}")
                except Exception as e:
                    doc.status = ProcessingStatus.FAILED
                    doc.error_message = str(e)
                    session.commit()
                    logger.error(f"Extração falhou: {doc.original_filename}: {e}")
            else: # demais fluxos
                try:
                    extracted = extract_data(doc.doc_type, doc.ocr_text, batch.flow_type)
                    if extracted:
                        # Validar campos mínimos
                        is_valid, warnings = validate_extraction(doc.doc_type, extracted)
                        if warnings:
                            logger.warning(f"Extração '{doc.original_filename}': {'; '.join(warnings)}")

                        doc.extracted_data = extracted
                        # MUDANÇA: acumula em lista
                        if doc.doc_type not in docs_by_type:
                            docs_by_type[doc.doc_type] = []
                        docs_by_type[doc.doc_type].append(extracted)
                    doc.status = ProcessingStatus.EXTRACTING
                    session.commit()
                    logger.info(f"Extração OK: {doc.original_filename}")
                except Exception as e:
                    doc.status = ProcessingStatus.FAILED
                    doc.error_message = str(e)
                    session.commit()
                    logger.error(f"Extração falhou: {doc.original_filename}: {e}")

        # === FASE 3.5: EXTRAIR TRABALHADORES (se fluxo FGTS) ===
        try:
            _extract_workers(session, batch, docs_by_type)
        except Exception as e:
            logger.warning(f"Extração de trabalhadores falhou (não-crítico): {e}")

        # === FASE 4: VALIDAÇÃO ===
        batch.status = ProcessingStatus.VALIDATING
        session.commit()
        _notify(ProcessingStatus.VALIDATING, "Executando validações cruzadas...")

        eval_result_list = []

        # -----------------------------------------------------------------------
        # Fluxo 'outro': agente ReAct com ferramentas de inspeção de JSON
        # -----------------------------------------------------------------------
        if batch.flow_type == "outro":
            if batch.custom_schemas and batch.custom_prompt:
                # Consolida extracted_data de todos os docs: {filename: {schema: {...}}}
                extracted_all: dict[str, dict] = {}
                for doc in all_docs:
                    if doc.extracted_data:
                        extracted_all[doc.original_filename] = doc.extracted_data

                _notify(ProcessingStatus.VALIDATING, "Agente de validação em execução...")
                try:
                    outro_checks = validate_with_agent(
                        extracted_data=extracted_all,
                        schemas=batch.custom_schemas,
                        custom_prompt=batch.custom_prompt,
                    )
                except Exception as e:
                    logger.error(f"Agente 'outro' falhou: {e}")
                    outro_checks = [{
                        "check_id":    "agent_error",
                        "process_key": "outro",
                        "title":       "Erro no agente de validação",
                        "description": str(e),
                        "passed":      False,
                        "severity":    "alto",
                        "evidence":    {},
                        "metrics":     {},
                        "tags":        [],
                        "path":        None,
                        "recommendation": "Verifique os logs para mais detalhes.",
                    }]

                passed_c = sum(1 for c in outro_checks if c.get("passed"))
                failed_c = len(outro_checks) - passed_c

                if batch.report:
                    batch.report.checks = outro_checks
                    batch.report.passed = passed_c
                    batch.report.failed = failed_c
                    batch.report.total  = len(outro_checks)
                else:
                    session.add(ValidationReport(
                        batch_id=batch.id,
                        checks=outro_checks,
                        passed=passed_c,
                        failed=failed_c,
                        total=len(outro_checks),
                    ))

                for doc in batch.documents:
                    if doc.status != ProcessingStatus.FAILED:
                        doc.status = ProcessingStatus.COMPLETED

                batch.status     = ProcessingStatus.COMPLETED
                batch.updated_at = datetime.now(timezone.utc)
                session.commit()

                _notify(
                    ProcessingStatus.COMPLETED,
                    f"Concluído: {passed_c}/{len(outro_checks)} checks OK."
                )
                logger.info(
                    f"Batch {batch_id} (outro) concluído: "
                    f"{passed_c}/{len(outro_checks)} checks OK."
                )
                return  # encerra aqui — não cai no validador padrão abaixo
            else:
                logger.warning(
                    f"Batch {batch_id} com flow_type='outro' mas sem schemas/prompt. "
                    f"Pulando validação."
                )

        # -----------------------------------------------------------------------
        # Fluxo OPIN: avaliador determinístico (medicao, rateio, etc.)
        # -----------------------------------------------------------------------

        elif batch.flow_type == "auditoria-opin":
            # Tolerancia configuravel: abs_tol=0.01 (centavos), rel_tol=1e-6
            orch = create_default_orchestrator(abs_tol=0.01, rel_tol=1e-6)
            for doc in all_docs:
                if orch.supports_process(doc.doc_type):
                    # TODO: passar essas declarações pro próprio extrator
                    schema_file = DOCUMENT_SCHEMAS[doc.doc_type]
                    eval_result = orch.evaluate_payload(
                        process_key=doc.doc_type,
                        payload_or_output=doc.extracted_data,
                        schema_file=schema_file,
                        assume_transposer_wrapper=False,
                    )

                    eval_result_list.append(eval_result)
                else:
                    logger.warning(f"Documento não suportado: {doc.original_filename} - (tipo: {doc.doc_type})")
            
            total_checks_data = []
            passed_count = 0
            failed_count = 0
            total_count = 0
            for result in eval_result_list:
                print(f'Processo avaliado : {result.process_key}')
                print(f'Schema            : {result.schema_file}')
                print(f'Passou geral      : {result.passed}')

                summ = result.build_summary()
                s    = summ.to_dict()

                status_icon = '✅' if result.passed else '❌'
                print(f'{status_icon}  Passou geral : {result.passed}')
                print(f'Total de checks  : {s["total_checks"]}')
                print(f'  OK             : {s["passed_checks"]}')
                print(f'  Falhou         : {s["failed_checks"]}')
                print(f'  Taxa de sucesso: {s["success_rate"]:.1%}')
                print(f'  Severidade max : {s["max_severity"] or "(nenhuma falha)"}')
                print()
                print('Falhas por severidade:')
                for sev, n in s['counts_by_severity'].items():
                    bar = '█' * n
                    print(f'  {sev:<8}: {n:>4}  {bar}')

                passed_count += s["passed_checks"]
                failed_count += s["failed_checks"]
                total_count += s["total_checks"]

                check_list = [check.to_dict() for check in result.checks]
                total_checks_data += check_list

            if batch.report:
                # Atualiza relatório existente
                batch.report.checks = total_checks_data
                batch.report.passed = passed_count
                batch.report.failed = failed_count
                batch.report.total = total_count
                report = batch.report
            else:
                # Cria novo relatório
                report = ValidationReport(
                    batch_id=batch.id,
                    checks=total_checks_data,
                    passed=passed_count,
                    failed=failed_count,
                    total=total_count,
                )
                session.add(report)
        # -----------------------------------------------------------------------
        # Fluxo padrão: avaliadores da POC de terceiros
        # -----------------------------------------------------------------------
        else:
            validator = _get_validator(batch.flow_type)
            checks = validator.run_all_checks(docs_by_type)

            report = ValidationReport(
                batch_id=batch.id,
                checks=[
                    {
                        "name": c.name,
                        "passed": c.passed,
                        "message": c.message,
                        "details": c.details,
                    }
                    for c in checks
                ],
                passed=sum(1 for c in checks if c.passed),
                failed=sum(1 for c in checks if not c.passed),
                total=len(checks),
            )
            session.add(report)

        # Finaliza
        for doc in batch.documents:
            if doc.status != ProcessingStatus.FAILED:
                doc.status = ProcessingStatus.COMPLETED

        batch.status = ProcessingStatus.COMPLETED
        batch.updated_at = datetime.now(timezone.utc)
        session.commit()

        _notify(ProcessingStatus.COMPLETED, f"Concluído: {report.passed}/{report.total} checks OK.")
        logger.info(f"Batch {batch_id} concluído: {report.passed}/{report.total} checks passed.")

    except Exception as e:
        batch = session.query(DocumentBatch).get(batch_id)
        if batch:
            batch.status = ProcessingStatus.FAILED
            batch.error_message = str(e)
            session.commit()
        _notify(ProcessingStatus.FAILED, str(e))
        logger.error(f"Batch {batch_id} falhou: {e}")
        raise

    finally:
        session.close()