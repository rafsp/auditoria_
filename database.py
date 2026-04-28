# docflow/database.py
"""
DocFlow - Database layer.
SQLAlchemy models. Troca PostgreSQL ↔ SQLite mudando DATABASE_URL.
"""
import enum
from datetime import datetime, timezone
from sqlalchemy import (
    create_engine, Column, Integer, String, Text, Float,
    DateTime, Enum, ForeignKey, JSON, Boolean
)
from sqlalchemy.orm import declarative_base, relationship, sessionmaker
from config import settings

Base = declarative_base()


class ProcessingStatus(str, enum.Enum):
    PENDING = "pending"
    OCR = "ocr"
    CLASSIFYING = "classifying"
    EXTRACTING = "extracting"
    VALIDATING = "validating"
    COMPLETED = "completed"
    FAILED = "failed"


class Company(Base):
    __tablename__ = "companies"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), nullable=False)
    cnpj = Column(String(20), unique=True, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    is_active = Column(Boolean, default=True)

    batches = relationship("DocumentBatch", back_populates="company", cascade="all, delete-orphan")

    def __repr__(self):
        return f"<Company {self.name}>"


class DocumentBatch(Base):
    __tablename__ = "document_batches"

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey("companies.id"), nullable=True)
    periodo = Column(String(50), nullable=True)
    flow_type = Column(String(50), default="recebimento")
    status = Column(Enum(ProcessingStatus), default=ProcessingStatus.PENDING)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc),
                        onupdate=lambda: datetime.now(timezone.utc))
    error_message = Column(Text, nullable=True)

    # "Outro" flow — user-supplied extraction schemas and validation prompt
    # custom_schemas: [{"name": str, "schema": {...}}, ...]
    custom_schemas = Column(JSON, nullable=True)
    custom_prompt  = Column(Text, nullable=True)

    company = relationship("Company", back_populates="batches")
    documents = relationship("Document", back_populates="batch", cascade="all, delete-orphan")
    report = relationship("ValidationReport", back_populates="batch", uselist=False,
                          cascade="all, delete-orphan")

    def __repr__(self):
        return f"<Batch #{self.id} - {self.status.value}>"


class Document(Base):
    __tablename__ = "documents"

    id = Column(Integer, primary_key=True, autoincrement=True)
    batch_id = Column(Integer, ForeignKey("document_batches.id"), nullable=False)
    original_filename = Column(String(500), nullable=False)
    file_extension = Column(String(16), nullable=False)
    ocr_metadata = Column(JSON, nullable=True)
    blob_path = Column(String(1000), nullable=True)
    doc_type = Column(String(100), nullable=True)
    ocr_text = Column(Text, nullable=True)
    extracted_data = Column(JSON, nullable=True)
    extraction_metadata = Column(JSON, nullable=True)
    status = Column(Enum(ProcessingStatus), default=ProcessingStatus.PENDING)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    error_message = Column(Text, nullable=True)

    batch = relationship("DocumentBatch", back_populates="documents")

    def __repr__(self):
        return f"<Document {self.original_filename} ({self.doc_type})>"


class ValidationReport(Base):
    __tablename__ = "validation_reports"

    id = Column(Integer, primary_key=True, autoincrement=True)
    batch_id = Column(Integer, ForeignKey("document_batches.id"), nullable=False, unique=True)
    checks = Column(JSON, nullable=True)
    passed = Column(Integer, default=0)
    failed = Column(Integer, default=0)
    total = Column(Integer, default=0)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    batch = relationship("DocumentBatch", back_populates="report")


class Worker(Base):
    """Trabalhador/funcionário terceirizado vinculado a uma empresa."""
    __tablename__ = "workers"

    id = Column(Integer, primary_key=True, autoincrement=True)
    company_id = Column(Integer, ForeignKey("companies.id"), nullable=False)
    batch_id = Column(Integer, ForeignKey("document_batches.id"), nullable=True)
    nome = Column(String(300), nullable=False)
    cpf = Column(String(20), nullable=True)
    matricula = Column(String(50), nullable=True)
    categoria = Column(String(50), nullable=True)
    competencia = Column(String(20), nullable=True)
    valor_fgts = Column(Float, nullable=True)
    base_remuneracao = Column(Float, nullable=True)
    status = Column(String(50), default="identificado")  # identificado, conforme, divergente
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    dados_completos = Column(JSON, nullable=True)  # JSON com todos os campos extraídos

    company = relationship("Company", backref="workers")
    batch = relationship("DocumentBatch", backref="workers")

    def __repr__(self):
        return f"<Worker {self.nome} ({self.cpf})>"


# --- Engine & Session ---

engine = create_engine(
    settings.db.url,
    pool_pre_ping=True,
    echo=False,
)


SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def init_db():
    """Cria todas as tabelas se não existirem."""
    Base.metadata.create_all(bind=engine)


def get_session():
    """Context manager para sessões."""
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()