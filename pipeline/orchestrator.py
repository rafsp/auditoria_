# docflow/pipeline/orchestrator.py
"""
DocFlow - Orquestrador do pipeline.
Coordena: Upload → OCR → Classificação → Extração → Validação → Relatório.
Acumula múltiplos documentos por tipo (lista) e roteia para o validator correto.
"""
import json
import logging
from datetime import datetime, timezone
from database import (
    SessionLocal, DocumentBatch, Document, ValidationReport,
    ProcessingStatus, Company, Worker
)
from storage import get_storage
from pipeline.ocr import ocr_pdf
from pipeline.classifier import classify_document
from pipeline.extractor import extract_data, extract_data_chunked
from pipeline.extraction_validator import validate_extraction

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
}


def _get_validator(flow_type: str):
    """Importa dinamicamente o módulo de validação do fluxo."""
    import importlib
    module_name = FLOW_VALIDATORS.get(flow_type, FLOW_VALIDATORS["recebimento"])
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
        required_docs = FLOW_REQUIRED_DOCS.get(batch.flow_type, [])

        # === FASE 1: OCR ===
        batch.status = ProcessingStatus.OCR
        session.commit()
        _notify(ProcessingStatus.OCR, "Executando OCR nos documentos...")

        for doc in batch.documents:
            try:
                pdf_bytes = storage.download(doc.blob_path)
                doc.ocr_text = ocr_pdf(pdf_bytes)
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
            try:
                # Passa required_docs para re-tentativa inteligente
                classifications = classify_document(doc.ocr_text, required_docs=required_docs)
                if classifications:
                    # Primeiro tipo vai pro doc original
                    doc.doc_type = classifications[0]["type"]
                    doc.status = ProcessingStatus.CLASSIFYING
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
                            logger.info(f"Doc virtual criado: {virtual_doc.original_filename} → {extra_type}")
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

        # Roteia para o validator correto baseado no flow_type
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