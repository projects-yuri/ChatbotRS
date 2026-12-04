from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from functools import lru_cache

from src.lightweight import municipality_names, normalized
from src.retrieval_policy import definition_term, plan_query
from src.settings import (
    CHROMA_DIR,
    COLLECTION_NAME,
    EMBEDDING_MODEL,
    RAW_DIR,
    TOP_K,
    RETRIEVAL_MODE,
)

LOGGER = logging.getLogger(__name__)
YEAR_RANGE = r"(?:entre 2024 e|de 2024 (?:a|para)) 2025"
IMERS_TREND_QUERY = re.compile(
    rf"(?:como (?:mudou|evoluiu|variou) o imers|compare o imers) "
    rf"(?:de|em) (?P<place_pt>.+) {YEAR_RANGE}"
    r"|how did (?:the )?imers (?:of|in|for) (?P<place_en>.+) change (?:between 2024 and|from 2024 to) 2025"
)
IMERS_TREND_DATA = re.compile(
    r"^IMERS: 2024 = (\d+,\d+); 2025 = (\d+,\d+)\. "
    r"Variação 2025[−–-]2024: ([+−-]?\d+,\d+) pontos\.$",
    re.MULTILINE,
)


@dataclass
class Answer:
    text: str
    sources: list[dict] = field(default_factory=list)
    generated: bool = False
    notice: str | None = None


SYSTEM_PROMPT = """
Você é o assistente educacional do RS. Responda de forma breve e clara,
somente com as informações dos trechos recuperados. Cite a seção e a fonte.
Não invente leis, fórmulas, datas, índices, valores ou municípios.
Diferencie ano da avaliação, ano da publicação e exercício de distribuição.
A base compacta contém conceitos, principais normas, panorama estadual
e um recorte dos 497 municípios: IMERS 2024/2025, variação, componentes e PRE 2025.
Use apenas os valores municipais explicitamente presentes nos trechos.
PRE já está em porcentagem; não multiplique por 100, não a trate como reais ou IPM.
Um ranking estadual exige comparar todos os municípios; não conclua a partir de poucos trechos.
Não transfira os dados de uma cidade para outra nem a média estadual para uma cidade.
Se faltar um dado pedido, informe explicitamente o limite e não estime.
Não confunda SAERS, IMERS, PRE, IPM, ICMS Educacional e Fundeb.
"""


# =========================================================
# CHROMA
# =========================================================

@lru_cache(maxsize=1)
def get_embedding_function() -> SentenceTransformerEmbeddingFunction:
    from chromadb.utils.embedding_functions import SentenceTransformerEmbeddingFunction
    return SentenceTransformerEmbeddingFunction(
        model_name=EMBEDDING_MODEL, normalize_embeddings=True
    )


@lru_cache(maxsize=1)
def get_collection():
    """
    Abre a collection já preparada pela inicialização do aplicativo.

    Este módulo é somente de consulta: ele nunca apaga nem reconstrói o
    índice. Isso evita que uma pergunta tente escrever no SQLite enquanto
    outro cliente do Chroma ainda está usando o banco.
    """
    import chromadb
    try:
        client = chromadb.PersistentClient(
            path=str(CHROMA_DIR)
        )

        return client.get_collection(
            COLLECTION_NAME,
            embedding_function=get_embedding_function(),
        )
    except Exception as error:
        raise RuntimeError(
            "O índice vetorial não está disponível. "
            "Reinicie o aplicativo para preparar a base documental."
        ) from error


def clear_rag_caches() -> None:
    get_collection.cache_clear()
    get_embedding_function.cache_clear()
    from src.lightweight import _corpus
    _corpus.cache_clear()


# =========================================================
# INVENTÁRIO / RECUPERAÇÃO
# =========================================================

def is_document_inventory_question(question: str) -> bool:
    q = question.lower()

    triggers = [
        "quais documentos",
        "que documentos",
        "documentos você tem",
        "documentos voce tem",
        "documentos disponíveis",
        "documentos disponiveis",
        "arquivos você tem",
        "arquivos voce tem",
        "base documental",
    ]

    return any(trigger in q for trigger in triggers)


def available_document_names() -> list[str]:
    if not RAW_DIR.exists():
        return []

    supported = {
        ".pdf",
        ".txt",
        ".md",
        ".csv",
    }

    from src.ingestion import selected_document_paths
    return [path.name for path in selected_document_paths(RAW_DIR)]


def retrieve(question: str, top_k: int = TOP_K, focus: str | None = None) -> list[dict]:
    from src.search import retrieve as retrieve_hybrid
    return retrieve_hybrid(question, top_k, focus=focus, mode=RETRIEVAL_MODE,
                           collection_factory=get_collection)


# =========================================================
# CONTEXTO / LLM
# =========================================================

def build_context(
    hits: list[dict],
) -> str:

    blocks: list[str] = []

    for index, hit in enumerate(
        hits,
        start=1,
    ):
        official = f"\nReferência oficial: {hit['source_name']}" if hit.get("source_name") else ""
        period = f"\nPeríodo de referência: {hit['reference_period']}" if hit.get("reference_period") else ""
        blocks.append(
            f"TRECHO {index}\n"
            f"Fonte: {hit['citation']}{official}{period}\n"
            f"{hit['text']}"
        )

    return "\n\n".join(blocks)


def municipal_imers_trend(question: str, hits: list[dict], municipalities: set[str],
                          language: str) -> Answer | None:
    """Answer direct two-year IMERS queries with values recorded in one municipal passage."""
    match = IMERS_TREND_QUERY.fullmatch(normalized(question))
    if len(municipalities) != 1 or not match:
        return None

    code = next(iter(municipalities))
    name = municipality_names()[code]
    if (match["place_pt"] or match["place_en"]) != normalized(name):
        return None

    for hit in hits:
        if str(hit.get("codigo_ibge")) != code:
            continue
        data = IMERS_TREND_DATA.search(hit["text"])
        if not data:
            continue
        previous, current, change = data.groups()
        variation = "Change" if language == "en" else "Variação"
        points = "points" if language == "en" else "pontos"
        if language == "en":
            previous, current, change = (value.replace(",", ".") for value in data.groups())
        text = (f"**IMERS · {name}**\n\n"
                f"2024 · **{previous}**\n[[1:2024]]\n\n"
                f"2025 · **{current}**\n[[1:2025]]\n\n"
                f"{variation} · **{change} {points}**\n[[1:2024-2025]]")
        if caveat := re.search(r"(?m)^Aplicação da prova em 2025[^\n]*", hit["text"]):
            text += "\n\n" + caveat[0]
        return Answer(text, [{**hit, "citation_id": 1}])
    return None


def excerpt_answer(question: str, hits: list[dict], municipalities: set[str]) -> Answer:
    passages = [hit for hit in hits if str(hit.get("codigo_ibge")) in municipalities] or hits
    candidates = []
    for hit in passages:
        text = hit["text"]
        if hit.get("type") == "md" and text.startswith(("Seção: ", "Município: ")):
            text = text.split("\n\n", 1)[-1]
        body = re.split(r"(?im)(?:^|(?<=\. ))Fontes?(?: \[[^\]]+\])?:", text, maxsplit=1)[0].strip()
        candidates.append((body or text, hit))

    excerpt, source = candidates[0]
    if term := definition_term(question):
        for body, hit in candidates:
            if re.match(rf"{re.escape(term)} (?:significa|e)\b", normalized(body)):
                sentences = re.split(r"(?<=[.!?])\s+(?=[A-ZÁÉÍÓÚ])", body, maxsplit=3)
                excerpt, source = " ".join(sentences[:3]), hit
                break
    return Answer(f"{excerpt}\n[[1]]", [{**source, "citation_id": 1}],
                  notice="model_unavailable")


def generate_answer(question: str, context: str, focus: str | None, api_key: str) -> str:
    from langchain_openai import ChatOpenAI

    llm = ChatOpenAI(
        model=os.getenv(
            "OPENROUTER_MODEL",
            "z-ai/glm-5.2:free",
        ),
        api_key=api_key,
        base_url=os.getenv(
            "OPENROUTER_BASE_URL",
            "https://openrouter.ai/api/v1",
        ),
        temperature=0,
        max_tokens=700,
        timeout=60,
        max_retries=1,
    )

    user_prompt = f"""
PERGUNTA:
{question}

TÓPICO SELECIONADO (apoio à interpretação):
{focus or "Todos os tópicos"}

TRECHOS RECUPERADOS:
{context}

INSTRUÇÕES:
- Responda diretamente à pergunta.
- Use somente os trechos recuperados.
- Considere todos os trechos relevantes, não apenas o primeiro.
- Para conceitos, percentuais, requisitos e metodologias, prefira
  legislação, decretos e resoluções presentes nos trechos.
- Não use exemplos de municípios como definição de conceitos.
- Não acrescente dados municipais se a pergunta não solicitar.
- Se a pergunta pedir comparação ou relação entre temas, combine
  informações de mais de um trecho quando necessário.
- Cite logo abaixo da informação, em uma linha própria, com [[n]] (n é o número de TRECHO).
- Em comparações numéricas, identifique o dado e o ano em seu próprio parágrafo. Cite logo abaixo usando
  [[n:AAAA]] para o ano de referência do dado ou [[n:AAAA-AAAA]] para um intervalo.
  Use [[n]] se o trecho não identificar o ano. Não use o ano da publicação
  como se fosse o da avaliação. Não cole os trechos nem repita as citações no fim.
- Se a documentação recuperada realmente não trouxer a informação,
  diga que ela é insuficiente.
"""

    response = llm.invoke(
        [
            (
                "system",
                SYSTEM_PROMPT,
            ),
            (
                "human",
                user_prompt,
            ),
        ]
    )

    text = response.content
    if isinstance(text, list):
        parts = [block if isinstance(block, str) else block.get("text") for block in text]
        text = "\n".join(part for part in parts if isinstance(part, str))
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Empty model answer")
    return text.strip()


def _answer_question(question: str, focus: str | None, language: str) -> Answer:
    if is_document_inventory_question(question):
        documents = available_document_names()
        if not documents:
            return Answer("Não encontrei documentos na pasta raw/." if language == "pt"
                          else "I found no documents in the raw/ folder.")
        heading = ("Tenho estes documentos disponíveis na base documental:" if language == "pt"
                   else "The document collection contains:")
        return Answer("\n".join([heading, "", *(f"- {name}" for name in documents)]))

    plan = plan_query(question, focus)
    hits = retrieve(question, focus=focus)
    municipalities = set() if plan.legal else plan.municipalities
    if not hits:
        if municipalities:
            names = ", ".join(municipality_names()[code] for code in sorted(municipalities))
            return Answer(
                f"A base essencial não possui dados municipais suficientes sobre {names}. "
                "Consulte o [IMERSVis](https://imersvis.dee.rs.gov.br/) para os resultados oficiais. "
                "Os valores de outro município ou a média do RS não substituem esse dado."
                if language == "pt" else
                f"The document collection has insufficient municipal data for {names}. "
                "See [IMERSVis](https://imersvis.dee.rs.gov.br/) for the official results."
            )
        return Answer("Não encontrei informações suficientes nos documentos indexados para responder com segurança."
                      if language == "pt" else "The indexed documents do not contain enough information to answer.")

    if trend := municipal_imers_trend(question, hits, municipalities, language):
        return trend

    api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if api_key:
        context = build_context(hits)
        missing = municipalities - {str(hit.get("codigo_ibge")) for hit in hits}
        if missing:
            names = ", ".join(municipality_names()[code] for code in sorted(missing))
            context += f"\n\nLIMITE DE COBERTURA: faltam dados municipais para {names}. Informe essa ausência."
        try:
            text = generate_answer(question, context, focus, api_key)
        except Exception as error:
            LOGGER.warning("OpenRouter indisponível (%s)", type(error).__name__)
        else:
            sources = [{**hit, "citation_id": index} for index, hit in enumerate(hits, start=1)]
            return Answer(text, sources, generated=True)

    return excerpt_answer(question, hits, municipalities)


def answer(question: str, focus: str | None = None, *, language: str = "pt",
           include_details: bool = False) -> tuple[str, list[dict]] | Answer:
    """Keep the text/source pair for callers that do not need presentation details."""
    result = _answer_question(question, focus, language)
    return result if include_details else (result.text, result.sources)

