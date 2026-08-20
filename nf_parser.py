"""Parser de DANFE (Nota Fiscal Eletrônica) em PDF.

Extrai o emitente e os itens da tabela "DADOS DOS PRODUTOS / SERVIÇOS",
percorrendo todas as páginas do documento.

Funciona com DANFEs de texto (vetoriais). DANFEs escaneados (imagem) não são
suportados — `parse_nfe_pdf` levanta `NFeParseError` nesse caso.
"""

import re
from dataclasses import dataclass, field

try:
    import pdfplumber
except ImportError:  # pragma: no cover
    pdfplumber = None


class NFeParseError(Exception):
    """Erro ao interpretar o PDF da nota fiscal."""


# ── Layout ────────────────────────────────────────────────────

# Tolerância horizontal ao agrupar caracteres em palavras.
_X_TOLERANCE = 1.5

# Tolerância vertical ao agrupar palavras na mesma linha visual.
_Y_TOLERANCE = 2.0

# Cabeçalho/rodapé que delimitam a tabela de itens dentro de cada página.
_TABLE_START = re.compile(r"DADOS\s+DOS\s+PRODUTOS", re.IGNORECASE)
_TABLE_END = re.compile(r"DADOS\s+ADICIONAIS|Impresso\s+em", re.IGNORECASE)

# Emissores quebram a descrição em blocos de tamanho fixo antes de aplicar o
# wordwrap da coluna. O corte do bloco pode cair no meio de uma palavra
# ("ACOMODAR TABLETS D" + "E ATE 12 POLEGADAS"), então blocos são reunidos sem
# espaço enquanto as linhas dentro de um bloco são reunidas com espaço.
_DESC_BLOCK_LEN = 120

# Quando o corte do bloco cai exatamente sobre um espaço, o espaço se perde no
# PDF (o emissor descarta o branco inicial da linha seguinte e o x0 do texto não
# muda). Só é possível recuperá-lo pela pontuação: um bloco que termina em
# pontuação — ou em " -" — nunca está partindo uma palavra ao meio.
_BLOCK_ENDS_WORD = re.compile(r"([:,;.!?)]|\s-)$")

# Prefixo de referência usado nas descrições: "REF.: ZK333689 - Capa protetora"
_REF_PREFIX = re.compile(r"^REF\s*[.:]*\s*[:\-]?\s*(.+?)\s+-\s+(.+)$", re.IGNORECASE | re.DOTALL)

# Código do produto: sequência longa de dígitos/letras na primeira coluna.
_PRODUCT_CODE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9./_-]{2,}$")

_CNPJ = re.compile(r"\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2}")
_CANHOTO_EMITENTE = re.compile(r"RECEBEMOS\s+DE\s+(.+?)\s+OS\s+PRODUTOS", re.IGNORECASE)
_DEST_SECTION = re.compile(r"DESTINAT[ÁA]RIO\s*/\s*REMETENTE", re.IGNORECASE)


@dataclass
class NFeProduct:
    """Um item da tabela de produtos do DANFE."""

    number: int = 0
    description: str = ""
    reference: str = ""
    product_code: str = ""
    ncm: str = ""
    cfop: str = ""
    unit: str = ""
    quantity: str = ""
    unit_value: str = ""
    total_value: str = ""


@dataclass
class NFeDocument:
    """Resultado da leitura de um DANFE."""

    company_name: str = ""
    company_cnpj: str = ""
    number: str = ""
    series: str = ""
    issue_date: str = ""
    products: list = field(default_factory=list)


# ── Utilitários de layout ─────────────────────────────────────

def _group_lines(words: list) -> list:
    """Agrupa palavras em linhas visuais, ordenadas de cima para baixo."""
    rows = []
    for word in sorted(words, key=lambda w: (w["top"], w["x0"])):
        for row in rows:
            if abs(row[0]["top"] - word["top"]) <= _Y_TOLERANCE:
                row.append(word)
                break
        else:
            rows.append([word])
    return [sorted(row, key=lambda w: w["x0"]) for row in rows]


def _column_bounds(page) -> list:
    """Posições X das réguas verticais que separam as colunas da tabela."""
    verticals = {
        round(line["x0"], 1)
        for line in page.lines
        if abs(line["x0"] - line["x1"]) < 0.5
    }
    return sorted(verticals)


def _cell(words: list, x0: float, x1: float) -> str:
    """Texto das palavras cujo centro cai entre x0 e x1."""
    picked = [w["text"] for w in words if x0 <= (w["x0"] + w["x1"]) / 2 < x1]
    return " ".join(picked).strip()


def _join_description(lines: list) -> str:
    """Reconstrói a descrição a partir das linhas quebradas da coluna.

    Dentro de um bloco de `_DESC_BLOCK_LEN` caracteres o emissor quebrou em
    espaços (que devem ser restaurados); na fronteira entre blocos a quebra é
    seca e os pedaços devem ser colados sem separador.

    Cada bloco carrega se fechou exatamente em `_DESC_BLOCK_LEN`; só nesse caso
    o bloco seguinte é colado nele sem separador.
    """
    blocks = []
    current = ""

    for line in lines:
        line = line.strip()
        if not line:
            continue
        candidate = f"{current} {line}" if current else line
        if len(candidate) > _DESC_BLOCK_LEN:
            # Bloco não fechou no limite exato: a quebra veio de um espaço real.
            blocks.append((current, False))
            current = line
        else:
            current = candidate
            if len(current) == _DESC_BLOCK_LEN:
                blocks.append((current, True))
                current = ""

    if current:
        blocks.append((current, False))

    text = ""
    glue_next = False
    for block, closed_exactly in blocks:
        if text:
            glued = glue_next and not _BLOCK_ENDS_WORD.search(text) and not block.startswith("(")
            if not glued:
                text += " "
        text += block
        glue_next = closed_exactly

    return re.sub(r"\s{2,}", " ", text).strip()


def _split_reference(description: str) -> tuple:
    """Separa o prefixo "REF.: <código> - " do restante da descrição."""
    match = _REF_PREFIX.match(description)
    if not match:
        return "", description
    reference = match.group(1).strip().rstrip(".,;-").strip()
    rest = match.group(2).strip()
    if not rest:
        return "", description
    return reference, rest


def _tidy(description: str) -> str:
    """Normaliza espaçamento e pontuação final da descrição."""
    text = re.sub(r"\s+", " ", description).strip()
    text = re.sub(r"\s+([,.;:])", r"\1", text)
    return text.rstrip(" -.,;").strip()


# ── Extração ──────────────────────────────────────────────────

def _page_products(page, columns: list) -> list:
    """Lê os itens da tabela de produtos de uma página."""
    words = page.extract_words(x_tolerance=_X_TOLERANCE)
    rows = _group_lines(words)

    # Recorta a faixa vertical da tabela nesta página.
    start_top = None
    end_top = page.height
    for row in rows:
        text = " ".join(w["text"] for w in row)
        if start_top is None and _TABLE_START.search(text):
            start_top = row[0]["top"]
        elif start_top is not None and _TABLE_END.search(text):
            end_top = row[0]["top"]
            break

    if start_top is None:
        return []

    # Colunas relevantes: código | descrição | NCM | O/CST | CFOP | UN | QUANT | V.UNIT | V.TOTAL | ...
    if len(columns) < 9:
        raise NFeParseError("Não foi possível identificar as colunas da tabela de produtos.")
    code_end, desc_end = columns[0], columns[1]
    edges = columns[1:9]

    items = []
    for row in rows:
        top = row[0]["top"]
        if top <= start_top or top >= end_top:
            continue

        code = _cell(row, 0, code_end)
        description = _cell(row, code_end, desc_end)

        if code and _PRODUCT_CODE.match(code):
            values = [_cell(row, edges[i], edges[i + 1]) for i in range(len(edges) - 1)]
            values += [""] * (7 - len(values))
            items.append({
                "code": code,
                "lines": [description],
                "ncm": values[0],
                "cfop": values[2],
                "unit": values[3],
                "quantity": values[4],
                "unit_value": values[5],
                "total_value": values[6],
            })
        elif items and description:
            # Continuação da descrição do item corrente.
            items[-1]["lines"].append(description)

    return items


def _extract_company(page) -> tuple:
    """Razão social e CNPJ do emitente (primeira página do DANFE)."""
    words = page.extract_words(x_tolerance=_X_TOLERANCE, extra_attrs=["size", "fontname"])
    rows = _group_lines(words)
    texts = [" ".join(w["text"] for w in row) for row in rows]

    name = ""

    # A razão social é a primeira linha em negrito abaixo do rótulo
    # "IDENTIFICAÇÃO DO EMITENTE", dentro da caixa da esquerda.
    label_top = None
    for row, text in zip(rows, texts):
        if "IDENTIFICAÇÃO DO EMITENTE" in text.upper():
            label_top = row[0]["top"]
            break

    if label_top is not None:
        for row in rows:
            if row[0]["top"] <= label_top:
                continue
            bold = [w for w in row if "Bold" in w.get("fontname", "") and w["x0"] < 240]
            if bold and len(bold) == len(row):
                name = " ".join(w["text"] for w in bold).strip()
                break

    # Alternativa: o canhoto "RECEBEMOS DE <razão social> OS PRODUTOS...".
    if not name:
        canhoto = _CANHOTO_EMITENTE.search(" ".join(texts))
        if canhoto:
            name = canhoto.group(1).strip()

    # O CNPJ do emitente fica entre o rótulo "IDENTIFICAÇÃO DO EMITENTE" e a
    # seção "DESTINATÁRIO / REMETENTE". O canhoto, no topo da folha, também cita
    # o destinatário — por isso a busca não pode começar do início da página.
    cnpj = ""
    for row, text in zip(rows, texts):
        if label_top is not None and row[0]["top"] <= label_top:
            continue
        if _DEST_SECTION.search(text):
            break
        found = _CNPJ.search(text)
        if found:
            cnpj = found.group(0)
            break

    return name, cnpj


def _extract_identification(page) -> tuple:
    """Número, série e data de emissão da nota."""
    text = page.extract_text(x_tolerance=_X_TOLERANCE) or ""
    number = series = issue_date = ""

    found = re.search(r"N[ºo°]\.?\s*([\d.]+)", text)
    if found:
        number = found.group(1).replace(".", "").lstrip("0") or "0"

    found = re.search(r"S[ée]rie\s*(\d+)", text, re.IGNORECASE)
    if found:
        series = found.group(1)

    found = re.search(r"EMISS[ÃA]O:\s*(\d{2}/\d{2}/\d{4})", text, re.IGNORECASE)
    if found:
        issue_date = found.group(1)

    return number, series, issue_date


def parse_nfe_pdf(path: str) -> NFeDocument:
    """Lê um DANFE em PDF e devolve emitente + itens."""
    if pdfplumber is None:
        raise NFeParseError(
            "pdfplumber não instalado. Execute: pip3 install pdfplumber"
        )

    try:
        pdf = pdfplumber.open(path)
    except Exception as exc:
        raise NFeParseError(f"Não foi possível abrir o PDF: {exc}") from exc

    raw_items = []
    with pdf:
        if not pdf.pages:
            raise NFeParseError("PDF vazio.")

        first = pdf.pages[0]
        if not (first.extract_text() or "").strip():
            raise NFeParseError(
                "O PDF não contém texto — provavelmente é um DANFE escaneado. "
                "Envie o arquivo original emitido pelo sistema fiscal."
            )

        company_name, company_cnpj = _extract_company(first)
        number, series, issue_date = _extract_identification(first)

        for page in pdf.pages:
            raw_items.extend(_page_products(page, _column_bounds(page)))

    products = []
    for index, item in enumerate(raw_items, start=1):
        description = _join_description(item["lines"])
        reference, description = _split_reference(description)
        description = _tidy(description)
        if not description:
            continue
        products.append(NFeProduct(
            number=index,
            description=description,
            reference=reference,
            product_code=item["code"],
            ncm=item["ncm"],
            cfop=item["cfop"],
            unit=item["unit"],
            quantity=item["quantity"],
            unit_value=item["unit_value"],
            total_value=item["total_value"],
        ))

    if not products:
        raise NFeParseError(
            "Nenhum produto encontrado. O PDF é um DANFE de nota fiscal eletrônica?"
        )

    # Renumera após descartar linhas vazias.
    for position, product in enumerate(products, start=1):
        product.number = position

    return NFeDocument(
        company_name=company_name,
        company_cnpj=company_cnpj,
        number=number,
        series=series,
        issue_date=issue_date,
        products=products,
    )
