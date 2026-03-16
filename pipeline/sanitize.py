# docflow/pipeline/sanitize.py
"""
DocFlow - Sanitização de texto antes de enviar para LLM.
Portado do sanitize_text() do repositorio_poc_oficial.
"""
import re


def sanitize_text(text: str) -> str:
    """
    Limpa texto OCR antes de enviar para a LLM.
    Remove escapes inválidos, emails internos e artefatos de LaTeX.
    """
    if not text:
        return ""
    # Remove escape sequences inválidas (mantém \n \t \r \b \f \" \' \\)
    text = re.sub(r'\\(?![ntrbf"\'\\])', '', text)
    # Remove emails internos que podem vazar
    text = re.sub(r'[\w.-]+@[\w.-]+\.\w+', '[EMAIL]', text)
    return text
