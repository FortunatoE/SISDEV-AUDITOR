import hashlib
import json
import os
import re
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pandas as pd

from .database import ROOT, connect
from .file_validation import validate_ooxml_path
from .normalization import document, identifier, key, lot, number, text, unit


DATA = ROOT / "dados"
SOURCES = [
    ("sap_entry_current", DATA / "entrada_sisdev.xlsx", 0),
    ("sap_exit_current", DATA / "saída_sisdev.xlsx", 0),
    ("sap_entry_history", DATA / "historico_sisdev" / "entrada_sisdev.xlsx", 0),
    ("sap_exit_history", DATA / "historico_sisdev" / "saída_sisdev.xlsx", 0),
    ("sap_stock", DATA / "MB52.xlsx", 0),
    ("sisdev_stock", DATA / "Relatório Saldo de Agrotóxico.pdf", 0),
    ("sisdev_movement", DATA / "RelAnaliseMovimentacaoAgrotoxico (2).xlsx", 2),
    ("agrotis_recipe", DATA / "ReceitasEmitidas.xls", 0),
]
SOURCE_BY_NAME = {source: (path, skiprows) for source, path, skiprows in SOURCES}
REQUIRED_SOURCES = set(SOURCE_BY_NAME)
RECIPE_CACHE = {}
PAGE_SIZES = {25, 50, 100, 250}
MAX_SOURCE_ROWS = 250_000
MAX_SOURCE_COLUMNS = 200
BOA_ESPERANCA_NAME = "BOA ESPERANCA AGROPECUARIA"
BOA_ESPERANCA_CNPJ_ROOT = "01722958"

SITUATION_DESCRIPTIONS = {
    "PENDENTE": "Aguardando regularização no SISDEV",
    "TRATADO": "Regularização confirmada pelo usuário; aguarda a próxima conciliação",
    "REGULARIZADO": "Movimento conciliado",
    "SEM_RECEITA": "Receita agronômica não localizada em D ou D-1",
    "RECEITAS_MULTIPLAS": "Mais de uma receita compatível foi localizada",
    "DIVERGENTE": "Dados divergentes entre NF, SAP e SISDEV",
    "LOTE_NAO_MAPEADO": "Lote sem correspondência confiável",
    "MATERIAL_NAO_MAPEADO": "Material sem correspondência confiável",
    "SALDO_PARCIAL": "Saldo SISDEV insuficiente para a quantidade necessária",
    "SEM_SALDO": "Nenhum saldo SISDEV disponível para o lote",
    "ERRO_CONCILIACAO": "A conciliação não pôde ser concluída",
    "MOVIMENTACAO_NAO_LOCALIZADA": "Movimentação SISDEV compatível não localizada",
    "PENDENTE_ESTORNO": "Retorno aguardando confirmação da movimentação original",
    "ESTORNO_PARCIAL": "Estorno confirmado para parte da quantidade retornada",
    "ESTORNO_COMPLETO": "Estorno confirmado para toda a quantidade retornada",
    "ENTRADA_FORNECEDOR": "Entrada de fornecedor sem necessidade de receita ou estorno",
    "OK": "Dados disponíveis para conferência e regularização",
}

RECOMMENDED_ACTIONS = {
    "TRATADO": "Importar as fontes atualizadas e conciliar para confirmar a regularização.",
    "SEM_RECEITA": "Localizar ou emitir a receita agronômica correspondente.",
    "RECEITAS_MULTIPLAS": "Verificar e selecionar a receita correta.",
    "SEM_SALDO": "Verificar movimentações anteriores do lote.",
    "SALDO_PARCIAL": "Verificar a quantidade disponível e a divergência de saldo.",
    "LOTE_NAO_MAPEADO": "Cadastrar ou sugerir a correspondência do lote.",
    "MATERIAL_NAO_MAPEADO": "Cadastrar ou sugerir a correspondência do material.",
    "DIVERGENTE": "Conferir os dados da NF, SAP e SISDEV.",
    "PENDENTE": "Conferir os dados e realizar o lançamento no SISDEV.",
    "OK": "Conferir os dados apresentados e realizar o lançamento no SISDEV.",
    "ERRO_CONCILIACAO": "Revisar os dados de origem e executar novamente a conciliação.",
    "MOVIMENTACAO_NAO_LOCALIZADA": "Revisar o vínculo entre a saída SAP e a movimentação SISDEV.",
    "PENDENTE_ESTORNO": "Localizar e confirmar a saída original antes de realizar o estorno.",
    "ESTORNO_PARCIAL": "Conferir a quantidade já estornada e concluir a diferença restante.",
    "ESTORNO_COMPLETO": "Conferir o estorno registrado e concluir o tratamento da pendência.",
    "ENTRADA_FORNECEDOR": "Conferir os dados da NF, material e lote e realizar a entrada no SISDEV.",
}

REGULARIZATION_PRIORITY = {
    "SEM_SALDO": (100, "ALTA", "Não existe saldo para executar o lançamento."),
    "PENDENTE_ESTORNO": (95, "ALTA", "O retorno depende da confirmação da saída original."),
    "MOVIMENTACAO_NAO_LOCALIZADA": (90, "ALTA", "A movimentação original ainda não foi localizada."),
    "DIVERGENTE": (85, "ALTA", "Há divergência entre SAP, SISDEV ou NF."),
    "SALDO_PARCIAL": (80, "ALTA", "O saldo é menor que a quantidade necessária."),
    "SEM_RECEITA": (75, "ALTA", "A saída não possui receita compatível."),
    "RECEITAS_MULTIPLAS": (60, "MEDIA", "Há mais de uma receita possível para decisão humana."),
    "LOTE_NAO_MAPEADO": (55, "MEDIA", "O lote precisa de correspondência confiável."),
    "MATERIAL_NAO_MAPEADO": (55, "MEDIA", "O material precisa de correspondência confiável."),
    "PENDENTE": (30, "BAIXA", "A pendência requer conferência operacional."),
    "ESTORNO_PARCIAL": (30, "BAIXA", "Parte do estorno já foi confirmada."),
    "OK": (10, "BAIXA", "Os dados estão prontos para conferência final."),
    "ESTORNO_COMPLETO": (5, "BAIXA", "O estorno já foi confirmado."),
    "ENTRADA_FORNECEDOR": (20, "BAIXA", "A entrada de fornecedor requer apenas os dados fiscais e do lote."),
    "ERRO_CONCILIACAO": (85, "ALTA", "A regra de conciliação não pôde ser aplicada."),
}

REQUIRED_COLUMNS = {
    "sap_entry_current": {"Número de nota fiscal eletrônica", "Séries", "Texto breve material", "Quantidade"},
    "sap_exit_current": {"Número de nota fiscal eletrônica", "Séries", "Texto breve material", "Quantidade"},
    "sap_entry_history": {"Número de nota fiscal eletrônica", "Séries", "Texto breve material", "Quantidade"},
    "sap_exit_history": {"Número de nota fiscal eletrônica", "Séries", "Texto breve material", "Quantidade"},
    "sap_stock": {"Centro", "Texto breve material", "Utilização livre", "Lote"},
    "sisdev_movement": {"Nº NF", "SÉRIE NF", "TIPO MOVIMENTO", "PRODUTO", "LOTE", "QNT", "VOLUME"},
    "agrotis_recipe": {"Número do receituário", "Data de Emissão", "Produto", "Dose", "Tipo de Dosagem", "Nome RT"},
}


def field(row, *names):
    normalized = {key(k): value for k, value in row.items()}
    for name in names:
        if key(name) in normalized:
            return normalized[key(name)]
    return None


def iso_date(value):
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    if isinstance(value, (datetime, date, pd.Timestamp)):
        return value.date().isoformat() if hasattr(value, "date") else value.isoformat()
    raw = text(value)
    if not raw:
        return None
    day_first = bool(re.match(r"^\d{1,2}/\d{1,2}/\d{4}", raw))
    parsed = pd.to_datetime(raw, errors="coerce", dayfirst=day_first)
    return None if pd.isna(parsed) else parsed.date().isoformat()


def _json_value(value):
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    if isinstance(value, (datetime, date, pd.Timestamp)):
        return value.isoformat()
    if hasattr(value, "item"):
        try:
            value = value.item()
        except (TypeError, ValueError):
            pass
    return value if isinstance(value, (str, int, float, bool)) else str(value)


def _serialize_row(row):
    return {str(column): _json_value(value) for column, value in row.items()}


def _blob_time(blob):
    return text(blob.get("uploadedAt") or blob.get("uploaded_at") or blob.get("url"))


def _cloud_sources(only_source=None):
    """Download the newest object per source; callers can request exactly one source."""
    if not os.getenv("BLOB_READ_WRITE_TOKEN"):
        return {}
    token = os.environ["BLOB_READ_WRITE_TOKEN"]
    prefix = f"sisdev/{only_source}/" if only_source else "sisdev/"
    blobs = []
    cursor = None
    while True:
        query = {"prefix": prefix, "limit": "1000"}
        if cursor:
            query["cursor"] = cursor
        request = Request(
            "https://blob.vercel-storage.com?" + urlencode(query),
            headers={"Authorization": f"Bearer {token}", "x-api-version": "7"},
        )
        with urlopen(request, timeout=30) as response:
            payload = json.load(response)
        blobs.extend(payload.get("blobs", []))
        cursor = payload.get("cursor") if payload.get("hasMore") else None
        if not cursor:
            break
    latest = {}
    for blob in blobs:
        parts = text(blob.get("pathname")).split("/")
        if len(parts) < 3:
            continue
        source = parts[1]
        if source not in SOURCE_BY_NAME or (only_source and source != only_source):
            continue
        if source not in latest or _blob_time(blob) > _blob_time(latest[source]):
            latest[source] = blob
    target = Path("/tmp/sisdev")
    files = {}
    for source, blob in latest.items():
        source_target = target / source
        source_target.mkdir(parents=True, exist_ok=True)
        path = source_target / Path(blob["pathname"]).name
        with urlopen(Request(blob["url"], headers={"Authorization": f"Bearer {token}"}), timeout=90) as response:
            path.write_bytes(response.read())
        files[source] = path
    return files


def _pdf_metadata(page_text):
    cnpj_match = re.search(r"REVENDA:\s*([0-9.\-/]+)", page_text or "", re.IGNORECASE)
    city_match = re.search(r"MUNIC[ÍI]PIO\s*:?\s*([A-ZÀ-Ü ]+)", page_text or "", re.IGNORECASE)
    return {
        "cnpj": identifier(cnpj_match.group(1)) if cnpj_match else "",
        "municipio": text(city_match.group(1)) if city_match else "",
    }


def _parse_sisdev_stock_pdf(path):
    try:
        import pdfplumber
    except ImportError as exc:
        raise RuntimeError("Instale pdfplumber para processar o PDF de estoque SISDEV.") from exc

    records = []
    metadata = {"cnpj": "", "municipio": ""}
    with pdfplumber.open(path) as pdf:
        for page_number, page in enumerate(pdf.pages, start=1):
            current_metadata = _pdf_metadata(page.extract_text() or "")
            metadata = {name: value or metadata[name] for name, value in current_metadata.items()}
            grouped = defaultdict(list)
            for word in page.extract_words(keep_blank_chars=False):
                grouped[round(float(word["top"]), 1)].append(word)
            parsed_lines = []
            for top in sorted(grouped):
                words = sorted(grouped[top], key=lambda value: float(value["x0"]))
                # Only the first page has the report header.  Continuation pages
                # start with stock rows at the top of the page.
                if (page_number == 1 and top < 150) or top > page.height - 25:
                    continue
                columns = defaultdict(list)
                for word in words:
                    x0 = float(word["x0"])
                    if x0 < 190:
                        column = "product"
                    elif x0 < 450:
                        column = "package"
                    elif x0 < 530:
                        column = "lot"
                    elif x0 < 610:
                        column = "size"
                    elif x0 < 660:
                        column = "unit"
                    elif x0 < 750:
                        column = "quantity"
                    else:
                        column = "volume"
                    columns[column].append(word["text"])
                parsed_lines.append((top, columns))

            anchors = [(top, columns) for top, columns in parsed_lines
                       if all(columns[name] for name in ("lot", "unit", "quantity", "volume"))]
            fragments = {top: {"product": [], "package": []} for top, _ in anchors}
            for top, columns in parsed_lines:
                if not anchors:
                    break
                anchor_top, _ = min(anchors, key=lambda anchor: abs(anchor[0] - top))
                # Wrapped product/package text sits about 4.7 pt above/below
                # the numeric anchor; a narrow window avoids footer/header text.
                if abs(anchor_top - top) <= 8.5:
                    fragments[anchor_top]["product"].extend(columns["product"])
                    fragments[anchor_top]["package"].extend(columns["package"])

            for top, columns in anchors:
                product = " ".join(fragments[top]["product"]).strip()
                package = " ".join(fragments[top]["package"]).strip()
                if not product:
                    continue
                records.append({
                    "PRODUTO": product,
                    "EMBALAGEM": package,
                    "LOTE": " ".join(columns["lot"]),
                    "TAMANHO": number("".join(columns["size"])),
                    "U.M.": " ".join(columns["unit"]),
                    "QUANTIDADE": number("".join(columns["quantity"])),
                    "VOLUME": number("".join(columns["volume"])),
                    "CNPJ": metadata["cnpj"],
                    "MUNICIPIO": metadata["municipio"],
                    "CENTRO": "",
                    "_row_number": page_number * 10000 + len(records) + 1,
                })
    if not records:
        raise ValueError("O PDF SISDEV não contém linhas de estoque reconhecíveis.")
    return records


def _validate_columns(source, columns):
    expected = REQUIRED_COLUMNS.get(source)
    if not expected:
        return
    found = {key(column) for column in columns}
    missing = sorted(column for column in expected if key(column) not in found)
    if missing:
        raise ValueError(f"Fonte {source}: colunas obrigatórias ausentes: {', '.join(missing)}")


def _read_source(source, path):
    path = Path(path)
    if source == "sisdev_stock":
        parsed = _parse_sisdev_stock_pdf(path)
        if len(parsed) > MAX_SOURCE_ROWS:
            raise ValueError(f"Fonte {source}: quantidade de registros acima do limite de {MAX_SOURCE_ROWS}.")
        return [(int(row.pop("_row_number")), row) for row in parsed]
    skiprows = SOURCE_BY_NAME[source][1]
    with path.open("rb") as source_file:
        signature = source_file.read(8)
    # Agrotis may name an OOXML workbook ``.xls``. Select the reader from the
    # actual content so the API and asynchronous worker handle it consistently.
    if signature.startswith(b"PK"):
        archive_error = validate_ooxml_path(path)
        if archive_error:
            raise ValueError(archive_error)
        excel_engine = "openpyxl"
    elif signature.startswith(bytes.fromhex("D0CF11E0")):
        excel_engine = "xlrd"
    else:
        excel_engine = None
    frame = pd.read_excel(path, skiprows=skiprows, dtype=object, engine=excel_engine).dropna(axis=1, how="all")
    if len(frame.columns) > MAX_SOURCE_COLUMNS:
        raise ValueError(f"Fonte {source}: quantidade de colunas acima do limite de {MAX_SOURCE_COLUMNS}.")
    if len(frame.index) > MAX_SOURCE_ROWS:
        raise ValueError(f"Fonte {source}: quantidade de registros acima do limite de {MAX_SOURCE_ROWS}.")
    _validate_columns(source, frame.columns)
    rows = []
    for index, series in frame.iterrows():
        data = _serialize_row(series.to_dict())
        if any(value not in (None, "") for value in data.values()):
            rows.append((int(index) + skiprows + 2, data))
    return rows


def _product_name(value):
    value = text(value)
    value = re.sub(r"^\s*\d+\s*-\s*", "", value)
    value = re.sub(r"\s*-\s*Reg\.?\s*MAPA\s*:.*$", "", value, flags=re.IGNORECASE)
    return value.strip()


def _movement_direction(value):
    normalized = key(value)
    if "SAIDA" in normalized:
        return "2"
    if "ENTRADA" in normalized or "DEVOLUCAO" in normalized:
        return "1"
    return ""


def _expected_direction(source, value=None):
    """Return the SISDEV direction code, deriving it from the SAP source.

    The SAP extracts do not consistently expose a direction column.  A valid
    value in the file is allowed to override the source convention, otherwise
    entry sources are direction 1 and exit sources are direction 2.
    """
    raw = text(value)
    if raw in {"1", "2"}:
        return raw
    override = _movement_direction(raw)
    if override:
        return override
    if source.startswith("sap_entry_"):
        return "1"
    if source.startswith("sap_exit_"):
        return "2"
    return ""


def _series(value):
    raw = text(value)
    if re.fullmatch(r"\d+(?:[.,]0+)?", raw):
        return str(int(float(raw.replace(",", "."))))
    return identifier(raw)


def _summary_for_run(conn, run_id, lock=False):
    suffix = " FOR UPDATE" if lock and getattr(conn, "postgres", False) else ""
    row = conn.execute("SELECT summary_json FROM import_runs WHERE id=?" + suffix, (run_id,)).fetchone()
    if not row:
        raise ValueError(f"Execução {run_id} não encontrada.")
    try:
        summary = json.loads(row["summary_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        summary = {}
    summary.setdefault("sources", {})
    summary.setdefault("source_details", {})
    summary.setdefault("warnings", [])
    return summary


def _save_summary(conn, run_id, summary, status=None):
    if status:
        conn.execute("UPDATE import_runs SET status=?, summary_json=? WHERE id=?", (status, json.dumps(summary, ensure_ascii=False), run_id))
    else:
        conn.execute("UPDATE import_runs SET summary_json=? WHERE id=?", (json.dumps(summary, ensure_ascii=False), run_id))


def create_import_run():
    with closing(connect()) as conn:
        summary = {"sources": {}, "source_details": {}, "warnings": []}
        run_id = conn.execute(
            "INSERT INTO import_runs(status,summary_json) VALUES ('RUNNING',?) RETURNING id",
            (json.dumps(summary, ensure_ascii=False),),
        ).fetchone()[0]
        conn.commit()
        return run_id


def latest_open_run():
    with closing(connect()) as conn:
        row = conn.execute("SELECT id FROM import_runs WHERE status='RUNNING' ORDER BY id DESC LIMIT 1").fetchone()
        return row[0] if row else None


def _clear_source(conn, run_id, source):
    source_ids = "SELECT id FROM source_records WHERE run_id=? AND source=?"
    conn.execute(
        f"DELETE FROM reconciliations WHERE expected_id IN (SELECT id FROM expected_movements WHERE source_record_id IN ({source_ids})) "
        f"OR actual_id IN (SELECT id FROM actual_movements WHERE source_record_id IN ({source_ids}))",
        (run_id, source, run_id, source),
    )
    conn.execute(f"DELETE FROM expected_movements WHERE source_record_id IN ({source_ids})", (run_id, source))
    conn.execute(f"DELETE FROM actual_movements WHERE source_record_id IN ({source_ids})", (run_id, source))
    conn.execute("DELETE FROM source_records WHERE run_id=? AND source=?", (run_id, source))
    conn.execute("DELETE FROM audit_issues WHERE run_id=? AND reference=?", (run_id, source))
    for cache_key in list(RECIPE_CACHE):
        if cache_key == run_id or (isinstance(cache_key, tuple) and cache_key[0] == run_id):
            RECIPE_CACHE.pop(cache_key, None)


def _expected_values(run_id, record_id, source, data, manufacturer_lots):
    sap_lot = lot(field(data, "Lote"))
    manufacturer_lot = lot(field(data, "Lote Fabricante")) or manufacturer_lots.get(sap_lot, "")
    return (
        run_id, record_id, document(field(data, "Número de nota fiscal eletrônica")), _series(field(data, "Séries")),
        _expected_direction(source, field(data, "Direção do movimento")), iso_date(field(data, "Data documento")),
        text(field(data, "Texto breve material")), key(field(data, "Texto breve material")), sap_lot,
        manufacturer_lot, number(field(data, "Quantidade")), unit(field(data, "UMB")),
        text(field(data, "Centro")), identifier(field(data, "CNPJ")),
    )


def _actual_values(run_id, record_id, data):
    movement_quantity = number(field(data, "QNT"))
    product = _product_name(field(data, "PRODUTO"))
    return (
        run_id, record_id, document(field(data, "Nº NF")), _series(field(data, "SÉRIE NF")),
        text(field(data, "TIPO MOVIMENTO")), iso_date(field(data, "DATA MOVIMENTO")), product, key(product),
        lot(field(data, "LOTE")), abs(movement_quantity) if movement_quantity is not None else None,
        number(field(data, "VOLUME")), unit(field(data, "U.M.")), identifier(field(data, "CPF/CNPJ REVENDA")),
        text(field(data, "SITUAÇÃO")),
    )


def import_source(run_id, source, path, batch_size=1000, cursor=0, max_rows=None, progress_callback=None):
    """Parse one source once and persist it in deterministic database batches.

    ``progress_callback`` receives a progress dictionary after every committed
    batch.  A workflow retry from cursor zero is idempotent because it replaces
    only this source inside the shared run.
    """
    if source not in SOURCE_BY_NAME:
        raise ValueError(f"Fonte não suportada: {source}")
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(path)
    rows = _read_source(source, path)
    total_rows = len(rows)
    cursor = max(0, int(cursor or 0))
    end = total_rows if max_rows is None else min(total_rows, cursor + max(0, int(max_rows)))
    selected = rows[cursor:end]

    conn = connect()
    try:
        manufacturer_lots = _mapping_dict(conn, "manufacturer_lot", lot)
        if cursor == 0:
            _clear_source(conn, run_id, source)
            conn.commit()

        existing_rows = {row[0] for row in conn.execute("SELECT row_number FROM source_records WHERE run_id=? AND source=?", (run_id, source))}
        fingerprints = {row[0] for row in conn.execute("SELECT fingerprint FROM source_records WHERE run_id=? AND source=?", (run_id, source))} if source == "sisdev_movement" else set()
        batch_size = max(1, int(batch_size or 1000))
        imported = 0
        duplicate_rows = 0

        for start in range(0, len(selected), batch_size):
            source_chunk = selected[start:start + batch_size]
            new_records = []
            for row_number, data in source_chunk:
                if row_number in existing_rows:
                    continue
                raw = json.dumps(data, ensure_ascii=False, sort_keys=True)
                fingerprint = hashlib.sha256((source + raw).encode("utf-8")).hexdigest()
                if source == "sisdev_movement" and fingerprint in fingerprints:
                    duplicate_rows += 1
                    continue
                new_records.append((row_number, data, fingerprint, raw))
                existing_rows.add(row_number)
                fingerprints.add(fingerprint)

            if new_records:
                conn.executemany(
                    "INSERT INTO source_records(run_id,source,source_file,row_number,fingerprint,raw_json) VALUES (?,?,?,?,?,?)",
                    [(run_id, source, path.name, row_number, fingerprint, raw)
                     for row_number, _, fingerprint, raw in new_records],
                )
                placeholders = ",".join("?" for _ in new_records)
                identifiers = conn.execute(
                    f"SELECT id,row_number FROM source_records WHERE run_id=? AND source=? AND row_number IN ({placeholders})",
                    [run_id, source, *[record[0] for record in new_records]],
                ).fetchall()
                record_ids = {record["row_number"]: record["id"] for record in identifiers}
                if source.startswith("sap_") and source != "sap_stock":
                    conn.executemany(
                        """INSERT INTO expected_movements(run_id,source_record_id,nf,series,direction,doc_date,
                        sap_material,material_key,lot,manufacturer_lot,quantity,unit,center,cnpj)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        [_expected_values(run_id, record_ids[row_number], source, data, manufacturer_lots)
                         for row_number, data, _, _ in new_records],
                    )
                elif source == "sisdev_movement":
                    conn.executemany(
                        """INSERT INTO actual_movements(run_id,source_record_id,nf,series,movement_type,movement_date,
                        product,product_key,lot,quantity,volume,unit,cnpj,status)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        [_actual_values(run_id, record_ids[row_number], data)
                         for row_number, data, _, _ in new_records],
                    )
                imported += len(new_records)
            conn.commit()
            processed = min(end, cursor + start + len(source_chunk))
            if progress_callback:
                progress_callback({
                    "processed_rows": processed, "total_rows": total_rows,
                    "imported_rows": imported, "duplicate_rows": duplicate_rows, "warnings": [],
                })
        # Serialize the read/merge/write so parallel source workflows cannot
        # overwrite one another's summary entries.
        summary = _summary_for_run(conn, run_id, lock=True)
        imported_total = conn.execute("SELECT COUNT(*) FROM source_records WHERE run_id=? AND source=?", (run_id, source)).fetchone()[0]
        if cursor == 0:
            summary["source_details"][source] = {}
        details = summary["source_details"].setdefault(source, {})
        details.update({
            "file": path.name, "total_rows": total_rows, "processed_rows": end,
            "duplicate_rows": (0 if cursor == 0 else int(details.get("duplicate_rows", 0))) + duplicate_rows,
            "done": end >= total_rows,
        })
        summary["sources"][source] = imported_total
        if details["duplicate_rows"]:
            conn.execute(
                "DELETE FROM audit_issues WHERE run_id=? AND category='DUPLICIDADE_EXPORTACAO' AND reference=?",
                (run_id, source),
            )
            conn.execute(
                "INSERT INTO audit_issues(run_id,severity,category,reference,message,details_json) VALUES (?,?,?,?,?,?)",
                (run_id, "ALTA", "DUPLICIDADE_EXPORTACAO", source,
                 f"{details['duplicate_rows']} cópias idênticas do relatório SISDEV foram removidas.",
                 json.dumps({"duplicate_rows": details["duplicate_rows"]})),
            )
        _save_summary(conn, run_id, summary, "RUNNING")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {
        "run_id": run_id, "source": source, "file": path.name, "processed_rows": end, "total_rows": total_rows,
        "next_cursor": end, "done": end >= total_rows, "imported_rows": imported,
        "duplicate_rows": duplicate_rows, "warnings": [],
    }


def import_source_batch(run_id, source, source_path, cursor=0, batch_size=1000):
    return import_source(run_id, source, source_path, batch_size=batch_size, cursor=cursor, max_rows=batch_size)


def import_and_reconcile(only_source=None, source_path=None, run_id=None, reconcile=None):
    """Compatibility wrapper; source jobs accumulate in one RUNNING run."""
    if run_id is None:
        run_id = latest_open_run() if only_source else None
        run_id = run_id or create_import_run()
    reconcile = (only_source is None) if reconcile is None else bool(reconcile)
    if only_source:
        cloud = {} if source_path else _cloud_sources(only_source)
        path = Path(source_path) if source_path else cloud.get(only_source, SOURCE_BY_NAME[only_source][0])
        result = import_source(run_id, only_source, path)
        if reconcile:
            result["reconciliation"] = reconcile_run(run_id)
        return {"run_id": run_id, "sources": {only_source: result["imported_rows"]}, **result}

    cloud = _cloud_sources()
    results = {}
    for source, default_path, _ in SOURCES:
        path = cloud.get(source, default_path)
        if not path.exists():
            raise FileNotFoundError(f"Arquivo obrigatório ausente para {source}: {path.name}")
        results[source] = import_source(run_id, source, path)
    final = reconcile_run(run_id) if reconcile else {}
    return {"run_id": run_id, "sources": {name: value["imported_rows"] for name, value in results.items()}, **final}


def _product_matches(left, right, mappings=None):
    left, right = key(_product_name(left)), key(_product_name(right))
    if not left or not right:
        return False
    if left == right or left in right or right in left:
        return True
    mapped = (mappings or {}).get(left)
    if mapped and (mapped == right or mapped in right or right in mapped):
        return True
    ignored = {"REG", "MAPA", "SC", "EC", "WG", "FS", "SL", "BR"}
    left_terms = {term for term in left.split() if len(term) > 2 and term not in ignored}
    right_terms = {term for term in right.split() if len(term) > 2 and term not in ignored}
    return bool(left_terms and right_terms and left_terms == right_terms)


def _actual_metadata(conn, actual_rows):
    metadata = {}
    if not actual_rows:
        return metadata
    run_id = actual_rows[0]["run_id"]
    center_by_cnpj = _center_by_cnpj(conn, run_id)
    for row in conn.execute(
        "SELECT a.id,s.raw_json FROM actual_movements a JOIN source_records s ON s.id=a.source_record_id WHERE a.run_id=?",
        (run_id,),
    ):
        raw = json.loads(row["raw_json"])
        raw_cnpj = identifier(field(raw, "CPF/CNPJ REVENDA", "CNPJ"))
        metadata[row["id"]] = {
            "doc_date": iso_date(field(raw, "DATA NF")) or iso_date(field(raw, "DATA MOVIMENTO")),
            "center": text(field(raw, "CENTRO", "UNIDADE", "URE")) or center_by_cnpj.get(raw_cnpj, center_by_cnpj.get("", "")),
            "direction": _movement_direction(field(raw, "TIPO MOVIMENTO")),
        }
    return metadata


def _expected_match_group(expected_row, product_mappings):
    """Stable group used to reconcile SAP split lines against one SISDEV lot row."""

    product_key = key(_product_name(expected_row["sap_material"]))
    product_key = (product_mappings or {}).get(product_key, product_key)
    return (
        expected_row["nf"], expected_row["series"], product_key,
        expected_row["manufacturer_lot"] or expected_row["lot"],
        expected_row["direction"], expected_row["doc_date"],
        key(expected_row["center"]), expected_row["unit"],
    )


def _exact_actual_candidate(expected_row, actual_row, metadata, product_mappings):
    preferred_lot = expected_row["manufacturer_lot"] or expected_row["lot"]
    if not preferred_lot or actual_row["lot"] != preferred_lot:
        return False
    if not _product_matches(expected_row["sap_material"], actual_row["product"], product_mappings):
        return False
    actual_meta = metadata.get(actual_row["id"], {})
    if actual_meta.get("direction") and actual_meta["direction"] != expected_row["direction"]:
        return False
    if actual_meta.get("doc_date") and expected_row["doc_date"] and actual_meta["doc_date"] != expected_row["doc_date"]:
        return False
    if actual_meta.get("center") and expected_row["center"] and key(actual_meta["center"]) != key(expected_row["center"]):
        return False
    return True


def _exact_group_assignments(expected, actual_by_document, metadata, product_mappings):
    """Reserve exact lot matches and aggregate SAP lines when SISDEV consolidates them.

    SISDEV commonly exports one row per NF/product/lot while SAP can split the
    same lot into multiple lines.  The aggregate is safe only when exactly one
    SISDEV row equals the summed SAP quantity.  Reservations also stop the
    fallback matcher from stealing an actual row that belongs to a later lot.
    """

    groups = defaultdict(list)
    for expected_row in expected:
        if expected_row["nf"] and (expected_row["manufacturer_lot"] or expected_row["lot"]):
            groups[_expected_match_group(expected_row, product_mappings)].append(expected_row)

    reserved_for = {}
    candidates_by_group = {}
    for group_key, expected_rows in groups.items():
        lead = expected_rows[0]
        candidates = [
            actual_row
            for actual_row in actual_by_document.get((lead["nf"], lead["series"]), [])
            if _exact_actual_candidate(lead, actual_row, metadata, product_mappings)
        ]
        candidates_by_group[group_key] = candidates
        for actual_row in candidates:
            reserved_for.setdefault(actual_row["id"], group_key)

    assignments = {}
    assigned_actual_ids = set()
    for group_key, expected_rows in groups.items():
        quantities = [row["quantity"] for row in expected_rows]
        if any(value is None for value in quantities):
            continue
        expected_total = sum(quantities)
        tolerance = max(0.001, abs(expected_total) * 0.000001)
        exact_totals = []
        for actual_row in candidates_by_group.get(group_key, []):
            if actual_row["id"] in assigned_actual_ids:
                continue
            if reserved_for.get(actual_row["id"]) != group_key:
                continue
            if actual_row["quantity"] is None or actual_row["volume"] is None:
                continue
            actual_total = abs(actual_row["quantity"] * actual_row["volume"])
            if abs(expected_total - actual_total) <= tolerance:
                exact_totals.append(actual_row)
        if len(exact_totals) != 1:
            continue
        chosen = exact_totals[0]
        assigned_actual_ids.add(chosen["id"])
        for expected_row in expected_rows:
            assignments[expected_row["id"]] = {
                "actual": chosen,
                "expected_total": expected_total,
                "expected_rows": len(expected_rows),
            }
    return assignments, reserved_for, assigned_actual_ids


def _reconcile(conn, run_id):
    expected = conn.execute("SELECT * FROM expected_movements WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
    actual = conn.execute("SELECT * FROM actual_movements WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
    metadata = _actual_metadata(conn, actual)
    product_mappings = _mapping_dict(conn, "material_product")
    actual_by_document = defaultdict(list)
    for actual_row in actual:
        actual_by_document[(actual_row["nf"], actual_row["series"])].append(actual_row)
    preassigned, reserved_for, used = _exact_group_assignments(
        expected, actual_by_document, metadata, product_mappings
    )
    reconciliation_rows = []

    for expected_row in expected:
        current_group = _expected_match_group(expected_row, product_mappings)
        aggregate_assignment = preassigned.get(expected_row["id"])
        doc_candidates = [] if aggregate_assignment else [
            row for row in actual_by_document.get((expected_row["nf"], expected_row["series"]), [])
            if row["id"] not in used
            and reserved_for.get(row["id"], current_group) == current_group
        ]
        chosen = None
        status = "NAO_LANCADO"
        diagnosis = "NF e série não encontrados no SISDEV."
        confidence = "ALTA"

        if aggregate_assignment:
            chosen = aggregate_assignment["actual"]
            status = "CORRETO"
            diagnosis = (
                "Documento, produto, direção, data, lote fabricante e quantidade agregada compatíveis."
                if aggregate_assignment["expected_rows"] > 1
                else "Documento, produto, direção, data, lote fabricante e quantidade compatíveis."
            )
            confidence = "ALTA"
        elif not expected_row["nf"]:
            status, diagnosis, confidence = "PENDENTE_DADOS", "Linha SAP sem número de NF para conciliação.", "BAIXA"
        elif doc_candidates:
            product_candidates = [row for row in doc_candidates if _product_matches(expected_row["sap_material"], row["product"], product_mappings)]
            candidates = product_candidates or doc_candidates
            direction_candidates = [
                row for row in candidates
                if not metadata.get(row["id"], {}).get("direction")
                or metadata[row["id"]]["direction"] == expected_row["direction"]
            ]
            if direction_candidates:
                candidates = direction_candidates
            dated = [
                row for row in candidates
                if not metadata.get(row["id"], {}).get("doc_date")
                or not expected_row["doc_date"]
                or metadata[row["id"]]["doc_date"] == expected_row["doc_date"]
            ]
            if dated:
                candidates = dated
            centered = [
                row for row in candidates
                if not metadata.get(row["id"], {}).get("center")
                or not expected_row["center"]
                or key(metadata[row["id"]]["center"]) == key(expected_row["center"])
            ]
            if centered:
                candidates = centered

            preferred_lot = expected_row["manufacturer_lot"] or expected_row["lot"]
            candidates.sort(key=lambda row: (
                row["lot"] != preferred_lot,
                row["lot"] != expected_row["lot"],
                abs((expected_row["quantity"] or 0) - abs((row["quantity"] or 0) * (row["volume"] or 0))),
                row["id"],
            ))
            chosen = candidates[0]
            used.add(chosen["id"])
            actual_meta = metadata.get(chosen["id"], {})

            if not product_candidates:
                status, diagnosis, confidence = "DIVERGENCIA_MATERIAL", "NF encontrada, mas o produto SAP não corresponde ao produto SISDEV.", "MEDIA"
            elif actual_meta.get("direction") and actual_meta["direction"] != expected_row["direction"]:
                status, diagnosis, confidence = "DIVERGENCIA_DIRECAO", "Documento e produto encontrados em direção de movimento diferente.", "MEDIA"
            elif actual_meta.get("doc_date") and expected_row["doc_date"] and actual_meta["doc_date"] != expected_row["doc_date"]:
                status, diagnosis, confidence = "DIVERGENCIA_DATA", "Documento e produto encontrados em data fiscal diferente.", "MEDIA"
            elif actual_meta.get("center") and expected_row["center"] and key(actual_meta["center"]) != key(expected_row["center"]):
                status, diagnosis, confidence = "DIVERGENCIA_CENTRO", "Documento encontrado em centro/URE diferente.", "MEDIA"
            elif expected_row["manufacturer_lot"] and chosen["lot"] != expected_row["manufacturer_lot"]:
                if chosen["lot"] == expected_row["lot"]:
                    status, diagnosis, confidence = "DIVERGENCIA_LOTE_FABRICANTE", "Lote SAP corresponde, mas o lote fabricante prioritário diverge.", "MEDIA"
                else:
                    status, diagnosis, confidence = "DIVERGENCIA_LOTE", "Documento encontrado, porém lote fabricante não corresponde.", "MEDIA"
            elif not expected_row["manufacturer_lot"] and expected_row["lot"] and chosen["lot"] != expected_row["lot"]:
                status, diagnosis, confidence = "DIVERGENCIA_LOTE", "Documento encontrado, porém lote SAP não corresponde.", "MEDIA"
            elif expected_row["quantity"] is None or chosen["quantity"] is None or chosen["volume"] is None:
                status, diagnosis, confidence = "PENDENTE_QUANTIDADE", "Quantidade ou volume ausente para validar o documento.", "BAIXA"
            else:
                actual_total = abs(chosen["quantity"] * chosen["volume"])
                tolerance = max(0.001, abs(expected_row["quantity"]) * 0.000001)
                if abs(expected_row["quantity"] - actual_total) > tolerance:
                    status, diagnosis, confidence = "DIVERGENCIA_QUANTIDADE", "Lote corresponde, mas a quantidade SAP difere do total SISDEV (embalagens × volume).", "MEDIA"
                elif expected_row["unit"] and chosen["unit"] and expected_row["unit"] != chosen["unit"]:
                    status, diagnosis, confidence = "DIVERGENCIA_UNIDADE", "Quantidade confere, mas a unidade SAP difere da unidade SISDEV.", "MEDIA"
                else:
                    status, diagnosis, confidence = "CORRETO", "Documento, produto, direção, data, lote fabricante e quantidade compatíveis.", "ALTA"

        details = {
            "nf": expected_row["nf"], "series": expected_row["series"], "sap_material": expected_row["sap_material"],
            "sap_lot": expected_row["lot"], "manufacturer_lot": expected_row["manufacturer_lot"],
        }
        if aggregate_assignment:
            details.update({
                "aggregated_expected_rows": aggregate_assignment["expected_rows"],
                "aggregated_expected_quantity": aggregate_assignment["expected_total"],
            })
        reconciliation_rows.append(
            (run_id, expected_row["id"], chosen["id"] if chosen else None, status, diagnosis, json.dumps(details), confidence)
        )

    unmatched = 0
    for actual_row in actual:
        if actual_row["id"] not in used:
            unmatched += 1
            reconciliation_rows.append(
                (run_id, None, actual_row["id"], "SEM_ORIGEM_SAP", "Movimentação SISDEV sem origem SAP encontrada.",
                 json.dumps({"nf": actual_row["nf"]}), "BAIXA")
            )
    if reconciliation_rows:
        conn.executemany(
            """INSERT INTO reconciliations(run_id,expected_id,actual_id,status,diagnosis,details_json,confidence)
            VALUES (?,?,?,?,?,?,?)""",
            reconciliation_rows,
        )
    if unmatched:
        conn.execute(
            "INSERT INTO audit_issues(run_id,severity,category,reference,message,details_json) VALUES (?,?,?,?,?,?)",
            (run_id, "MEDIA", "SEM_ORIGEM_SAP", "sisdev_movement", f"{unmatched} movimentos SISDEV não encontraram origem SAP.", json.dumps({"rows": unmatched})),
        )


def _source_completion(conn, run_id, summary):
    persisted = {
        row["source"]: row["rows"]
        for row in conn.execute(
            "SELECT source,COUNT(*) rows FROM source_records WHERE run_id=? GROUP BY source", (run_id,)
        )
    }
    latest_jobs = {}
    for row in conn.execute(
        "SELECT id,source,status FROM import_jobs WHERE run_id=? ORDER BY id", (run_id,)
    ):
        latest_jobs[row["source"]] = row["status"]
    details = summary.get("source_details", {})
    known = set(persisted) | set(latest_jobs) | set(details)
    successful_job_statuses = {"COMPLETED", "COMPLETED_WITH_WARNINGS", "SUCCESS", "SUCCEEDED"}
    completed = set()
    for source in known:
        if source in latest_jobs:
            if latest_jobs[source] in successful_job_statuses:
                completed.add(source)
        elif details.get(source, {}).get("done") or source in persisted:
            completed.add(source)
    return known, completed


def reconcile_run(run_id, require_complete=True):
    with closing(connect()) as conn:
        summary = _summary_for_run(conn, run_id)
        known, completed = _source_completion(conn, run_id, summary)
        missing = sorted(REQUIRED_SOURCES - known)
        unfinished = sorted((REQUIRED_SOURCES & known) - completed)
        if require_complete and (missing or unfinished):
            parts = []
            if missing:
                parts.append("fontes ausentes: " + ", ".join(missing))
            if unfinished:
                parts.append("fontes incompletas: " + ", ".join(unfinished))
            raise ValueError("Não é possível conciliar; " + "; ".join(parts) + ".")
        try:
            conn.execute("DELETE FROM reconciliations WHERE run_id=?", (run_id,))
            conn.execute("DELETE FROM audit_issues WHERE run_id=? AND category<>'DUPLICIDADE_EXPORTACAO'", (run_id,))
            _reconcile(conn, run_id)
            summary["reconciled_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            summary["expected_rows"] = conn.execute("SELECT COUNT(*) FROM expected_movements WHERE run_id=?", (run_id,)).fetchone()[0]
            summary["actual_rows"] = conn.execute("SELECT COUNT(*) FROM actual_movements WHERE run_id=?", (run_id,)).fetchone()[0]
            conn.execute(
                "UPDATE import_runs SET status='SUCCESS',finished_at=CURRENT_TIMESTAMP,summary_json=? WHERE id=?",
                (json.dumps(summary, ensure_ascii=False), run_id),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return {"run_id": run_id, **summary}


def _latest_success(conn):
    return conn.execute(
        "SELECT id,started_at,finished_at,summary_json FROM import_runs WHERE status='SUCCESS' ORDER BY id DESC LIMIT 1"
    ).fetchone()


def _filter_sql(filters, alias="e"):
    filters = filters or {}
    clauses = []
    params = []
    for request_key, column in (
        ("from", f"{alias}.doc_date >= ?"), ("to", f"{alias}.doc_date <= ?"),
        ("center", f"{alias}.center = ?"), ("direction", f"{alias}.direction = ?"),
        ("nf", f"{alias}.nf = ?"), ("series", f"{alias}.series = ?"),
        ("cnpj", f"{alias}.cnpj = ?"),
    ):
        if filters.get(request_key):
            clauses.append(column)
            params.append(filters[request_key])
    allowed_centers = filters.get("allowed_centers")
    if allowed_centers is not None:
        allowed_centers = [text(value) for value in allowed_centers if text(value)]
        if not allowed_centers:
            clauses.append("1=0")
        else:
            placeholders = ",".join("?" for _ in allowed_centers)
            clauses.append(f"{alias}.center IN ({placeholders})")
            params.extend(allowed_centers)
    if filters.get("product"):
        clauses.append(f"{alias}.material_key = ?")
        params.append(key(filters["product"]))
    if filters.get("lot"):
        clauses.append(f"({alias}.manufacturer_lot = ? OR {alias}.lot = ?)")
        requested_lot = lot(filters["lot"])
        params.extend((requested_lot, requested_lot))
    if filters.get("lot_search"):
        requested_lot = lot(filters["lot_search"])
        if requested_lot:
            clauses.append(f"({alias}.manufacturer_lot LIKE ? OR {alias}.lot LIKE ?)")
            params.extend((f"%{requested_lot}%", f"%{requested_lot}%"))
    return (" AND " + " AND ".join(clauses) if clauses else ""), params


def _page_spec(filters):
    try:
        page = max(1, int((filters or {}).get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    try:
        per_page = int((filters or {}).get("per_page", 50))
    except (TypeError, ValueError):
        per_page = 50
    if per_page not in PAGE_SIZES:
        per_page = 50
    return page, per_page


def _sort_rows(rows, filters):
    requested = text((filters or {}).get("sort"))
    if not requested or not rows or requested not in rows[0]:
        return rows
    reverse = key((filters or {}).get("order")) == "DESC"

    def sortable(row):
        value = row.get(requested)
        if isinstance(value, (int, float)):
            return (0, value)
        return (1, key(value))

    return sorted(rows, key=sortable, reverse=reverse)


def _paginate_rows(rows, filters):
    rows = _sort_rows(list(rows), filters)
    total = len(rows)
    if str((filters or {}).get("export", "")) == "1":
        return rows, {
            "page": 1, "per_page": total or 50, "total": total,
            "total_pages": 1 if total else 0, "from": 1 if total else 0, "to": total,
        }
    page, per_page = _page_spec(filters)
    total_pages = (total + per_page - 1) // per_page if total else 0
    if total_pages and page > total_pages:
        page = total_pages
    start = (page - 1) * per_page
    paged = rows[start:start + per_page]
    return paged, {
        "page": page, "per_page": per_page, "total": total, "total_pages": total_pages,
        "from": start + 1 if paged else 0, "to": start + len(paged),
    }


LOG_SORT_COLUMNS = {
    "id": "id",
    "usuario": "user_email",
    "data_hora": "created_at",
    "acao": "action",
    "modulo": "module",
    "entidade": "entity_type",
    "identificador": "entity_id",
    "resultado": "result",
    "justificativa": "justification",
}


def _sql_page(conn, select_sql, count_sql, params, filters, sort_columns, default_order):
    """Paginate a query in the database, mirroring ``_paginate_rows`` output.

    ``sort_columns`` whitelists the public column names that may be used for
    ordering and maps them to SQL expressions, so user input never reaches the
    ORDER BY clause directly.
    """

    filters = filters or {}
    total = int(conn.execute(count_sql, params).fetchone()[0] or 0)
    requested = text(filters.get("sort"))
    if requested in sort_columns:
        direction = "DESC" if key(filters.get("order")) == "DESC" else "ASC"
        order = f"{sort_columns[requested]} {direction}, id DESC"
    else:
        order = default_order
    query = f"{select_sql} ORDER BY {order}"
    if str(filters.get("export", "")) == "1":
        rows = [dict(row) for row in conn.execute(query, params)]
        return rows, {
            "page": 1, "per_page": total or 50, "total": total,
            "total_pages": 1 if total else 0, "from": 1 if total else 0, "to": total,
        }
    page, per_page = _page_spec(filters)
    total_pages = (total + per_page - 1) // per_page if total else 0
    if total_pages and page > total_pages:
        page = total_pages
    start = (page - 1) * per_page
    rows = [dict(row) for row in conn.execute(
        query + " LIMIT ? OFFSET ?", [*params, per_page, start],
    )]
    return rows, {
        "page": page, "per_page": per_page, "total": total, "total_pages": total_pages,
        "from": start + 1 if rows else 0, "to": start + len(rows),
    }


# Situações que não exigem mais ação do auditor; o filtro "ABERTAS" as oculta.
CLOSED_PENDING_STATUSES = {"REGULARIZADO", "TRATADO"}

TREATMENT_ACTION_LABELS = {
    "REGISTER_NOTE": "Observação",
    "REQUEST_REVIEW": "Revisão solicitada",
    "CONFIRM_REGULARIZED": "Regularização confirmada",
}


def _attach_last_treatment(conn, run_id, rows):
    """Annotate pending rows with the most recent treatment of each item.

    A confirmed regularization marks the row as ``TRATADO`` until the next
    reconciliation proves it (or not) with fresh source data.
    """

    if not rows:
        return rows
    latest = {}
    for entry in conn.execute(
        """SELECT h.reconciliation_id,h.action,h.user_name,h.reason,h.created_at
           FROM action_history h JOIN reconciliations r ON r.id=h.reconciliation_id
           WHERE r.run_id=? ORDER BY h.id""",
        (run_id,),
    ):
        latest[entry["reconciliation_id"]] = entry
    for row in rows:
        entry = latest.get(row.get("reconciliation_id"))
        if not entry:
            continue
        row["tratamento_acao"] = TREATMENT_ACTION_LABELS.get(entry["action"], entry["action"])
        row["tratamento_por"] = entry["user_name"]
        row["tratamento_em"] = _json_value(entry["created_at"])
        row["tratamento_motivo"] = entry["reason"]
        if entry["action"] == "CONFIRM_REGULARIZED" and row.get("status") != "REGULARIZADO":
            row["status"] = "TRATADO"
            row["situacao_descricao"] = SITUATION_DESCRIPTIONS["TRATADO"]
            row["acao_recomendada"] = RECOMMENDED_ACTIONS["TRATADO"]
    return rows


def _operational_status(status, diagnosis):
    status_code, diagnosis_code = key(status), key(diagnosis)
    if status_code == "CORRETO":
        return "REGULARIZADO"
    if "MATERIAL" in diagnosis_code and ("MAP" in diagnosis_code or "DESCONHEC" in diagnosis_code):
        return "MATERIAL_NAO_MAPEADO"
    if "LOTE" in diagnosis_code and ("MAP" in diagnosis_code or "DIVERG" in diagnosis_code):
        return "LOTE_NAO_MAPEADO"
    if status_code == "NAO_LANCADO":
        return "PENDENTE"
    if "DIVERG" in status_code or "DIVERG" in diagnosis_code or "QUANTIDADE" in status_code:
        return "DIVERGENTE"
    if "PENDENTE" in status_code:
        return "PENDENTE"
    return "ERRO_CONCILIACAO"


def dashboard_v2(filters=None):
    filters = filters or {}
    with closing(connect()) as conn:
        run = _latest_success(conn)
        if not run:
            return {"ready": False}
        where, params = _filter_sql(filters)
        doc_query = """WITH linhas AS (
          SELECT e.nf,e.series,MAX(CASE WHEN r.status='NAO_LANCADO' THEN 4
            WHEN r.status IN ('PENDENTE_DADOS','PENDENTE_QUANTIDADE') THEN 2
            WHEN r.status<>'CORRETO' THEN 3 ELSE 1 END) prioridade
          FROM expected_movements e JOIN reconciliations r ON r.expected_id=e.id WHERE e.run_id=?""" + where + """
          GROUP BY e.nf,e.series), docs AS (SELECT CASE prioridade WHEN 4 THEN 'NAO_LANCADO'
            WHEN 3 THEN 'DIVERGENTE' WHEN 2 THEN 'PENDENTE' ELSE 'CORRETO' END status FROM linhas)
          SELECT status,COUNT(*) n FROM docs GROUP BY status"""
        statuses = {row["status"]: row["n"] for row in conn.execute(doc_query, [run["id"], *params])}
        for status_name in ("CORRETO", "PENDENTE", "DIVERGENTE", "NAO_LANCADO"):
            statuses.setdefault(status_name, 0)
        rows_query = """SELECT r.status,r.diagnosis,e.nf,e.series,e.doc_date,e.center,e.direction,e.sap_material,
          e.lot sap_lot,e.manufacturer_lot,e.quantity,a.product sisdev_product,a.lot sisdev_lot,
          ABS(a.quantity*a.volume) actual_quantity FROM reconciliations r JOIN expected_movements e ON e.id=r.expected_id
          LEFT JOIN actual_movements a ON a.id=r.actual_id WHERE e.run_id=?""" + where + """
          AND r.status!='CORRETO' ORDER BY e.doc_date DESC,r.id DESC LIMIT 100"""
        rows = [dict(row) for row in conn.execute(rows_query, [run["id"], *params])]
        option_where, option_params = _filter_sql({
            "allowed_centers": filters.get("allowed_centers")
        } if filters.get("allowed_centers") is not None else {})
        options = {
            "centers": [row[0] for row in conn.execute(
                "SELECT DISTINCT e.center FROM expected_movements e WHERE e.run_id=? AND e.center<>''" + option_where + " ORDER BY 1",
                [run["id"], *option_params],
            )],
            "directions": [{"value": row[0], "label": "Entrada" if row[0] == "1" else "Saída" if row[0] == "2" else row[0]}
                           for row in conn.execute(
                               "SELECT DISTINCT e.direction FROM expected_movements e WHERE e.run_id=?" + option_where + " ORDER BY 1",
                               [run["id"], *option_params],
                           )],
            "range": dict(conn.execute(
                "SELECT MIN(e.doc_date) min_date,MAX(e.doc_date) max_date FROM expected_movements e WHERE e.run_id=?" + option_where,
                [run["id"], *option_params],
            ).fetchone()),
        }
        # audit_issues does not carry a center. Do not expose a global issue to a
        # center-scoped user until the schema can prove ownership of that issue.
        issues = [] if filters.get("allowed_centers") is not None else [
            dict(row) for row in conn.execute(
                "SELECT severity,category,message FROM audit_issues WHERE run_id=? ORDER BY id DESC LIMIT 8",
                (run["id"],),
            )
        ]
        total = sum(statuses.values())
        correct = statuses["CORRETO"]
        launched = total - statuses["NAO_LANCADO"]
        return {
            "ready": True, "run": dict(run), "total": total, "correct": correct,
            "efficacy": round(correct / total * 100, 1) if total else 0, "launched": launched,
            "adherence": round(launched / total * 100, 1) if total else 0, "statuses": statuses,
            "issues": issues, "pending": rows, "options": options,
        }


def dashboard():
    return dashboard_v2()


def page_records(page, filters=None):
    return page_records_v2(page, filters)


def _recipe_number(value):
    return number(value)


def _recipes_for_regularization(conn, run_id, accepted_dates=None):
    accepted_dates = tuple(sorted({text(value)[:10] for value in (accepted_dates or []) if text(value)}))
    cache_key = (run_id, accepted_dates) if accepted_dates else run_id
    if cache_key in RECIPE_CACHE:
        return RECIPE_CACHE[cache_key]
    recipes = []
    query = "SELECT id,row_number,raw_json FROM source_records WHERE run_id=? AND source='agrotis_recipe'"
    params = [run_id]
    if accepted_dates and getattr(conn, "postgres", False):
        placeholders = ",".join("?" for _ in accepted_dates)
        query += f""" AND EXISTS (
            SELECT 1 FROM jsonb_each_text(raw_json::jsonb) entry
            WHERE entry.key ILIKE 'Data de Emiss%%'
              AND LEFT(entry.value,10) IN ({placeholders})
        )"""
        params.extend(accepted_dates)
    query += " ORDER BY row_number"
    for record in conn.execute(query, params):
        raw = json.loads(record["raw_json"])
        normalized = {key(column): value for column, value in raw.items()}

        def recipe_field(*names, _normalized=normalized):
            for name in names:
                if key(name) in _normalized:
                    return _normalized[key(name)]
            return None

        recipes.append({
            "source_record_id": record.get("id"),
            "row_number": record.get("row_number"),
            "data_emissao": iso_date(recipe_field("Data de Emissão", "Data de Emiss�o")),
            "produto": text(recipe_field("Produto")),
            "material": text(recipe_field("Material", "Código Material")),
            "lote": lot(recipe_field("Lote", "Lote Fabricante")),
            "numero_receita": text(recipe_field("Número do receituário", "N�mero do receitu�rio")),
            "nota_fiscal": document(recipe_field("Nota Fiscal")),
            "art": text(recipe_field("ART")),
            "nome_rt": text(recipe_field("Nome RT")),
            "cultura": text(recipe_field("Cultura")),
            "diagnostico": text(recipe_field("Diagnóstico", "Diagn�stico")),
            "dose_recomendada": _recipe_number(recipe_field("Dose")),
            "tipo_dosagem": text(recipe_field("Tipo de Dosagem")),
            "area_receita": _recipe_number(recipe_field("Área", "�rea")),
            "quantidade_receita": _recipe_number(recipe_field("Quantidade")),
            "unidade_receita": unit(recipe_field("Unidade Quantidade")),
            "volume_embalagem": _recipe_number(recipe_field("Volume da Embalagem", "Volume da Embalagens")),
            "quantidade_embalagem": _recipe_number(recipe_field("Quantidade de Embalagem", "Quantidade de Embalagens")),
            "ure": text(recipe_field("URE", "Unidade recebimento de embalagem", "Unidade de Recebimento de Embalagem")),
            "nome_propriedade": text(recipe_field("Nome da Propriedade")),
            "nome_produtor": text(recipe_field("Nome Produtor")),
        })
    RECIPE_CACHE[cache_key] = recipes
    return recipes


def preferred_rt(conn):
    row = conn.execute("SELECT value FROM app_settings WHERE key='preferred_rt'").fetchone()
    return row["value"] if row else "KARLA DANIELLY GARCIA DE LIMA"


def set_preferred_rt(value):
    with closing(connect()) as conn:
        conn.execute(
            "INSERT INTO app_settings(key,value,updated_at) VALUES ('preferred_rt',?,CURRENT_TIMESTAMP) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=CURRENT_TIMESTAMP", (text(value),),
        )
        conn.commit()


def rt_preference_options():
    with closing(connect()) as conn:
        run = _latest_success(conn)
        options = sorted({recipe["nome_rt"] for recipe in _recipes_for_regularization(conn, run["id"]) if recipe["nome_rt"]}) if run else []
        value = preferred_rt(conn)
        return {"preferred_rt": value, "options": options}


def _normalized_dose(value, dosage_type):
    dose = value if isinstance(value, (int, float)) else _recipe_number(value)
    normalized_type = "".join(char for char in key(dosage_type).lower() if char.isalpha())
    if dose is None:
        return None, text(dosage_type)
    if normalized_type == "gha":
        return dose / 1000, "kg/ha"
    if normalized_type == "mlha":
        return dose / 1000, "L/ha"
    return dose, text(dosage_type)


def _format_dose(dose, dosage_type):
    if dose is None:
        return None
    shown = f"{dose:.6f}".rstrip("0").rstrip(".")
    return f"{shown} {dosage_type}" if dosage_type else shown


def _recipe_date_index(recipes):
    by_date = defaultdict(list)
    by_date_product = defaultdict(list)
    for recipe in recipes:
        by_date[recipe["data_emissao"]].append(recipe)
        by_date_product[(recipe["data_emissao"], key(_product_name(recipe["produto"])))].append(recipe)
    return {"by_date": by_date, "by_date_product": by_date_product}


def _select_recipe(recipes, expected_row, preferred_name=None, product_mappings=None, property_cnpj=None):
    document_date = expected_row.get("doc_date")
    if not document_date:
        return None, []
    try:
        parsed_date = datetime.strptime(document_date, "%Y-%m-%d").date()
    except ValueError:
        return None, []
    accepted_dates = (parsed_date.isoformat(), (parsed_date - timedelta(days=1)).isoformat())
    pool = recipes
    if isinstance(recipes, dict) and "by_date" in recipes:
        expected_product = key(_product_name(expected_row.get("sap_material")))
        expected_product = (product_mappings or {}).get(expected_product, expected_product)
        exact_pool = [recipe for accepted_date in accepted_dates
                      for recipe in recipes["by_date_product"].get((accepted_date, expected_product), [])]
        pool = exact_pool or [recipe for accepted_date in accepted_dates
                              for recipe in recipes["by_date"].get(accepted_date, [])]
    candidates = [recipe for recipe in pool
                  if recipe["data_emissao"] in accepted_dates
                  and _product_matches(expected_row.get("sap_material"), recipe["produto"], product_mappings)]
    exact_document = [recipe for recipe in candidates if recipe["nota_fiscal"] and recipe["nota_fiscal"] == expected_row.get("nf")]
    if exact_document:
        candidates = exact_document
    expected_cnpj = identifier(expected_row.get("cnpj"))
    same_property = [recipe for recipe in candidates
                     if expected_cnpj and (property_cnpj or {}).get(key(recipe["nome_propriedade"])) == expected_cnpj]
    if same_property:
        candidates = same_property
    exact_quantity = [
        recipe for recipe in candidates
        if recipe["quantidade_receita"] is not None and expected_row.get("quantity") is not None
        and abs(recipe["quantidade_receita"] - expected_row["quantity"]) <= max(0.001, abs(expected_row["quantity"]) * 0.000001)
    ]
    if exact_quantity:
        candidates = exact_quantity
    preferred = [recipe for recipe in candidates if preferred_name and key(recipe["nome_rt"]) == key(preferred_name)]
    if len(preferred) == 1:
        return preferred[0], candidates
    if len(candidates) == 1:
        return candidates[0], candidates
    return None, candidates


def _recipe_compatibility(recipe, expected_row, preferred_name=None, product_mappings=None, property_cnpj=None):
    """Return an explainable suggestion score; it is never an automatic decision."""

    score = 0.0
    reasons = []
    if _product_matches(expected_row.get("sap_material"), recipe.get("produto"), product_mappings):
        score += 30
        reasons.append("produto compatível")
    if recipe.get("nota_fiscal") and recipe.get("nota_fiscal") == expected_row.get("nf"):
        score += 25
        reasons.append("NF informada na receita")
    document_date = expected_row.get("doc_date")
    if recipe.get("data_emissao") == document_date:
        score += 15
        reasons.append("emissão no mesmo dia")
    elif document_date:
        try:
            previous = (datetime.strptime(document_date, "%Y-%m-%d").date() - timedelta(days=1)).isoformat()
        except ValueError:
            previous = ""
        if recipe.get("data_emissao") == previous:
            score += 10
            reasons.append("emissão em D-1")
    required = abs(float(expected_row.get("quantity") or 0))
    supplied = abs(float(recipe.get("quantidade_receita") or 0))
    if required and supplied:
        distance = abs(required - supplied) / required
        quantity_score = max(0.0, 20.0 * (1.0 - min(distance, 1.0)))
        score += quantity_score
        if distance <= 0.000001:
            reasons.append("quantidade exata")
        elif quantity_score >= 10:
            reasons.append("quantidade próxima")
    expected_cnpj = identifier(expected_row.get("cnpj"))
    recipe_cnpj = (property_cnpj or {}).get(key(recipe.get("nome_propriedade")))
    if expected_cnpj and recipe_cnpj == expected_cnpj:
        score += 10
        reasons.append("propriedade/CNPJ compatível")
    if preferred_name and key(recipe.get("nome_rt")) == key(preferred_name):
        score += 5
        reasons.append("RT preferencial")
    return min(100, int(round(score))), reasons


def _sap_launch_status(raw):
    value = field(
        raw,
        "Status de lançamento", "Status Lançamento", "Status", "Situação",
        "Ícone", "Icone", "Semáforo", "Semaforo",
    )
    token = identifier(value)
    return {
        "A0": "LANCADO_MANUALMENTE",
        "0V": "LANCADO_AUTOMATICAMENTE",
        "1A": "DOCUMENTO_PENDENTE",
    }.get(token, "NAO_INFORMADO")


def _entry_origin(raw, fallback_cnpj=""):
    """Classify an SAP entry by its issuer without involving recipe data."""

    issuer = text(field(
        raw, "Nome", "Fornecedor", "Nome fornecedor", "Nome do fornecedor",
        "Emitente", "Nome emitente", "Razão Social", "Razao Social",
    ))
    issuer_cnpj = identifier(field(
        raw, "CNPJ", "CNPJ fornecedor", "CNPJ Emitente", "CNPJ do emitente",
    ) or fallback_cnpj)
    internal = (
        BOA_ESPERANCA_NAME in key(issuer)
        or issuer_cnpj.startswith(BOA_ESPERANCA_CNPJ_ROOT)
    )
    return {
        "emitente": issuer,
        "cnpj_emitente": issuer_cnpj,
        "tipo_entrada": "TRANSFERENCIA_RETORNO" if internal else "ENTRADA_FORNECEDOR",
    }


def _document_key(row):
    direction_value = row.get("direcao") or row.get("direction")
    direction_code = _expected_direction("", direction_value) or key(direction_value)
    identity = "|".join((
        document(row.get("numero_nf") or row.get("numero_nfe") or row.get("nf")),
        _series(row.get("serie") or row.get("series")),
        identifier(row.get("cnpj")),
        direction_code,
        key(row.get("centro") or row.get("center")),
    ))
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]


def _return_chain_context(conn, run_id):
    """Load possible original exits once, avoiding one query per entry row."""

    exits_by_material = defaultdict(list)
    actual_ids = set()
    for item in conn.execute(
        """SELECT e.id,e.nf,e.series,e.doc_date,e.cnpj,e.center,e.sap_material,e.material_key,
                  e.lot,e.manufacturer_lot,e.quantity,e.unit,
                  r.id reconciliation_id,r.status reconciliation_status,r.actual_id
           FROM expected_movements e
           LEFT JOIN reconciliations r ON r.run_id=e.run_id AND r.expected_id=e.id
           WHERE e.run_id=? AND e.direction='2'
           ORDER BY e.doc_date DESC,e.id DESC""",
        (run_id,),
    ):
        candidate = dict(item)
        exits_by_material[candidate.get("material_key")].append(candidate)
        if candidate.get("actual_id"):
            actual_ids.add(int(candidate["actual_id"]))
    actuals = {}
    if actual_ids:
        ordered = sorted(actual_ids)
        placeholders = ",".join("?" for _ in ordered)
        actuals = {
            int(item["id"]): dict(item)
            for item in conn.execute(
                f"SELECT * FROM actual_movements WHERE id IN ({placeholders})", ordered,
            )
        }
    return {"exits_by_material": exits_by_material, "actuals": actuals}


def _return_chain_for_item(conn, run_id, row, context=None):
    if row.get("direction") != "1":
        return None
    if context is None:
        context = _return_chain_context(conn, run_id)
    document_date = row.get("doc_date") or ""
    candidates = [
        candidate
        for candidate in context["exits_by_material"].get(row.get("material_key"), [])
        if (not document_date or not candidate.get("doc_date") or candidate["doc_date"] <= document_date)
        and candidate.get("nf") != row.get("nf")
    ]
    expected_lot = lot(row.get("manufacturer_lot") or row.get("lot"))
    expected_cnpj = identifier(row.get("cnpj"))
    expected_unit = unit(row.get("unit"))
    compatible = [candidate for candidate in candidates if (
        (not expected_lot or lot(candidate.get("manufacturer_lot") or candidate.get("lot")) == expected_lot)
        and (not expected_unit or not candidate.get("unit") or unit(candidate.get("unit")) == expected_unit)
    )]
    # The context is already newest-first. A stable sort keeps that order while
    # prioritizing exits associated with the same resale CNPJ.
    compatible.sort(key=lambda candidate: (
        0 if expected_cnpj and identifier(candidate.get("cnpj")) == expected_cnpj else 1
    ))
    compatible = compatible[:100]
    originals, movements, seen_movements = [], [], set()
    for candidate in compatible:
        linked = dict(candidate)
        movement = None
        if candidate.get("actual_id"):
            movement = context["actuals"].get(int(candidate["actual_id"]))
        linked.update({
            "movement_id": (movement or {}).get("id"),
            "movement_status": (movement or {}).get("status"),
            "movement_nf": (movement or {}).get("nf"),
        })
        originals.append(linked)
        if movement and int(movement["id"]) not in seen_movements:
            movement = dict(movement)
            movement["quantidade_total"] = round(
                abs(float(movement.get("quantity") or 0) * float(movement.get("volume") or 0)), 6,
            )
            movements.append(movement)
            seen_movements.add(int(movement["id"]))
    original = originals[0] if originals else None
    movement = movements[0] if movements else None
    required_quantity = abs(float(row.get("quantity") or 0))
    matched_quantity = round(sum(abs(float(item.get("quantity") or 0)) for item in originals), 6)
    return {
        "status": "PENDENTE_ESTORNO" if movement else "MOVIMENTACAO_NAO_LOCALIZADA",
        "original": original,
        "movement": movement,
        "originals": originals,
        "movements": movements,
        "required_quantity": round(required_quantity, 6),
        "matched_quantity": matched_quantity,
        "remaining_quantity": round(max(0.0, required_quantity - matched_quantity), 6),
        "candidate_count": len(originals),
        "truncated": len(compatible) >= 100,
    }


def _merge_return_chains(chains):
    chains = [chain for chain in chains if chain]
    if not chains:
        return None
    originals, movements = {}, {}
    for chain in chains:
        for item in chain.get("originals") or ([chain.get("original")] if chain.get("original") else []):
            originals[int(item.get("id") or len(originals) + 1)] = item
        for item in chain.get("movements") or ([chain.get("movement")] if chain.get("movement") else []):
            movements[int(item.get("id") or len(movements) + 1)] = item
    original_rows = list(originals.values())
    movement_rows = list(movements.values())
    required = round(sum(float(chain.get("required_quantity") or 0) for chain in chains), 6)
    matched = round(sum(abs(float(item.get("quantity") or 0)) for item in original_rows), 6)
    return {
        "status": "PENDENTE_ESTORNO" if movement_rows else "MOVIMENTACAO_NAO_LOCALIZADA",
        "original": original_rows[0] if original_rows else None,
        "movement": movement_rows[0] if movement_rows else None,
        "originals": original_rows,
        "movements": movement_rows,
        "required_quantity": required,
        "matched_quantity": matched,
        "remaining_quantity": round(max(0.0, required - matched), 6),
        "candidate_count": len(original_rows),
        "items": chains,
        "truncated": any(chain.get("truncated") for chain in chains),
    }


def _stock_lookup(conn, run_id):
    index = {}
    for row in _stock_rows(conn, run_id):
        center = text(row.get("centro"))
        product = key(row.get("material"))
        product_lot = lot(row.get("lote_fabricante") or row.get("lote"))
        measure = unit(row.get("unidade"))
        index[(center, product, product_lot, measure)] = row
        index.setdefault((center, product, product_lot, ""), row)
    return index


def _quantity_label(value, measure):
    shown = f"{float(value or 0):,.3f}".replace(",", "_").replace(".", ",").replace("_", ".")
    shown = shown.rstrip("0").rstrip(",")
    return f"{shown} {measure}".strip()


def _balance_diagnostic(stock_row, required, measure):
    available = float((stock_row or {}).get("quantidade_sisdev") or 0)
    required = abs(float(required or 0))
    after = available - required
    missing = max(0.0, -after)
    if available <= 0:
        code = "SEM_SALDO"
    elif after < -0.000001:
        code = "SALDO_PARCIAL"
    else:
        code = "OK"
    if code == "OK":
        message = f"Saldo disponível: {_quantity_label(available, measure)} — Após lançamento: {_quantity_label(after, measure)} — OK"
    else:
        message = (
            f"Saldo disponível: {_quantity_label(available, measure)} — "
            f"Necessário: {_quantity_label(required, measure)} — Falta: {_quantity_label(missing, measure)}"
        )
    return {
        "status_saldo_codigo": code,
        "status_saldo": message,
        "saldo_disponivel": round(available, 6),
        "saldo_necessario": round(required, 6),
        "saldo_apos_lancamento": round(after, 6),
        "falta_saldo": round(missing, 6),
        "saldo_unidade": measure,
    }


def _regularization_rows(conn, run_id, preferred_name=None, filters=None):
    where, params = _filter_sql(filters)
    expected = list(conn.execute(
        """SELECT e.id expected_id,e.source_record_id,e.doc_date,e.cnpj,e.nf,e.series,e.direction,
        e.sap_material,e.material_key,e.lot,e.manufacturer_lot,e.quantity,e.unit,e.center,
        r.id reconciliation_id,r.actual_id,r.status reconciliation_status,r.diagnosis,r.details_json,
        r.confidence,s.source sap_source,s.raw_json FROM reconciliations r
        JOIN expected_movements e ON e.id=r.expected_id JOIN source_records s ON s.id=e.source_record_id
        WHERE r.run_id=? AND r.status='NAO_LANCADO'""" + where +
        " ORDER BY e.doc_date DESC,e.nf,e.id", [run_id, *params],
    ))
    accepted_recipe_dates = set()
    for item in expected:
        if item.get("direction") == "1" or not item.get("doc_date"):
            continue
        try:
            document_date = datetime.strptime(str(item["doc_date"])[:10], "%Y-%m-%d").date()
        except ValueError:
            continue
        accepted_recipe_dates.update((
            document_date.isoformat(),
            (document_date - timedelta(days=1)).isoformat(),
        ))
    recipes = _recipes_for_regularization(conn, run_id, accepted_recipe_dates)
    recipe_index = _recipe_date_index(recipes)
    product_mappings = _mapping_dict(conn, "material_product")
    property_cnpj = _property_cnpj_map(conn)
    stock = _stock_lookup(conn, run_id)
    # A cadeia de estorno é cara e só se aplica a entradas por transferência.
    # Carregá-la antecipadamente fazia toda abertura da fila percorrer a
    # conciliação completa, inclusive quando não havia retorno a analisar.
    return_context = None
    rows = []
    for item in expected:
        row = dict(item)
        raw = json.loads(row.pop("raw_json"))
        direction = "Entrada" if row["direction"] == "1" else "Saída" if row["direction"] == "2" else row["direction"]
        base = {
            "expected_id": row["expected_id"], "reconciliation_id": row["reconciliation_id"],
            "actual_id": row["actual_id"], "sap_source": row["sap_source"],
            "material_key": row["material_key"],
            "direcao": direction, "data_documento": row["doc_date"], "cnpj": row["cnpj"],
            "numero_nf": row["nf"], "numero_nfe": row["nf"], "serie": row["series"], "produto": row["sap_material"],
            "lote": row["manufacturer_lot"] or row["lot"], "lote_sap": row["lot"],
            "quantidade_sap": row["quantity"], "quantidade": row["quantity"],
            "unidade_sap": row["unit"], "ure": row["center"],
            "volume_embalagem": number(field(raw, "Volume da Embalagens", "Volume da Embalagem")),
            "quantidade_embalagens": number(field(raw, "Quantidade de Embalagens", "Quantidade de Embalagem")),
            "fornecedor": text(field(raw, "Fornecedor", "Nome fornecedor")),
            "centro": row["center"],
            "status_conciliacao": row["reconciliation_status"],
            "status_lancamento_sap": _sap_launch_status(raw),
            "confianca": row["confidence"],
        }
        base["quantidade_embalagem"] = base["quantidade_embalagens"]
        if direction == "Entrada":
            origin = _entry_origin(raw, row.get("cnpj"))
            base.update(origin)
            if origin["tipo_entrada"] == "TRANSFERENCIA_RETORNO":
                if return_context is None:
                    return_context = _return_chain_context(conn, run_id)
                return_chain = _return_chain_for_item(conn, run_id, row, return_context)
            else:
                return_chain = None
            situation = return_chain["status"] if return_chain else "ENTRADA_FORNECEDOR"
            base.update({
                "situacao": situation,
                "situacao_descricao": SITUATION_DESCRIPTIONS[situation],
                "status_saldo_codigo": "NAO_APLICAVEL",
                "status_saldo": "Não aplicável à regularização de entrada.",
                "acao_recomendada": RECOMMENDED_ACTIONS[situation],
                "status_operacional": situation,
                "retorno_original_encontrado": bool(return_chain and return_chain.get("originals")),
                "movimentacao_sugerida_id": ((return_chain or {}).get("movement") or {}).get("id"),
                "movimentacoes_sugeridas_count": len((return_chain or {}).get("movements") or []),
                "receitas_candidatas_count": 0,
                "compatibilidade_melhor": 0,
                "classificacao_automacao": "REVISAO_HUMANA",
                "pendencia": SITUATION_DESCRIPTIONS[situation],
            })
            rows.append(base)
            continue
        preferred_product = product_mappings.get(key(_product_name(row["sap_material"])), key(_product_name(row["sap_material"])))
        preferred_lot = lot(row["manufacturer_lot"] or row["lot"])
        stock_row = stock.get((text(row["center"]), preferred_product, preferred_lot, unit(row["unit"])))
        if stock_row is None:
            stock_row = stock.get((text(row["center"]), preferred_product, preferred_lot, ""))
        base.update(_balance_diagnostic(stock_row, row["quantity"], unit(row["unit"])))
        recipe, candidates = _select_recipe(recipe_index, row, preferred_name, product_mappings, property_cnpj)
        candidate_scores = [
            _recipe_compatibility(candidate, row, preferred_name, product_mappings, property_cnpj)[0]
            for candidate in candidates
        ]
        base["receitas_candidatas_count"] = len(candidates)
        base["compatibilidade_melhor"] = max(candidate_scores, default=0)
        if recipe:
            emission_window = "D" if recipe["data_emissao"] == row["doc_date"] else "D-1"
            dose, dose_type = _normalized_dose(recipe["dose_recomendada"], recipe["tipo_dosagem"])
            calculated_area = round((row["quantity"] or 0) / dose, 6) if dose else None
            base.update({
                "numero_receita": recipe["numero_receita"], "numero_receituario": recipe["numero_receita"],
                "art": recipe["art"], "nome_rt": recipe["nome_rt"],
                "cultura": recipe["cultura"], "diagnostico": recipe["diagnostico"],
                "nome_propriedade": recipe["nome_propriedade"], "dose_recomendada": _format_dose(dose, dose_type),
                "tipo_dosagem": dose_type, "area_receita": recipe["area_receita"],
                "area_calculada": calculated_area, "area": calculated_area,
                "janela_receita": emission_window,
                "pendencia": "Conferir dados e efetuar o lançamento de saída.",
            })
        if not row["sap_material"]:
            situation = "MATERIAL_NAO_MAPEADO"
        elif not preferred_lot:
            situation = "LOTE_NAO_MAPEADO"
        elif candidates and recipe is None:
            situation = "RECEITAS_MULTIPLAS"
            base.update({"janela_receita": "D/D-1", "pendencia": f"Selecionar uma entre {len(candidates)} receitas candidatas."})
        elif recipe is None:
            situation = "SEM_RECEITA"
            base.update({"janela_receita": "D/D-1", "pendencia": "Localizar receita compatível emitida em D ou D-1."})
        elif base["status_saldo_codigo"] in {"SEM_SALDO", "SALDO_PARCIAL"}:
            situation = base["status_saldo_codigo"]
        elif key(row["reconciliation_status"]) not in {"NAO_LANCADO", "CORRETO"}:
            situation = "DIVERGENTE"
        else:
            situation = "OK"
        base.update({
            "situacao": situation,
            "situacao_descricao": SITUATION_DESCRIPTIONS[situation],
            "acao_recomendada": RECOMMENDED_ACTIONS[situation],
            "status_operacional": situation,
            "classificacao_automacao": "CANDIDATO_AUTOMACAO" if situation == "OK" and key(row["confidence"]) == "ALTA" else "REVISAO_HUMANA",
        })
        rows.append(base)
    requested_status = key((filters or {}).get("status"))
    if requested_status and requested_status != "TODOS":
        rows = [row for row in rows if key(row.get("situacao")) == requested_status or key(row.get("status_saldo_codigo")) == requested_status]
    allowed_properties = (filters or {}).get("allowed_properties")
    if allowed_properties is not None:
        allowed = {key(value) for value in allowed_properties if text(value)}
        rows = [row for row in rows if key(row.get("nome_propriedade")) in allowed] if allowed else []
    return rows


def _priority(situation):
    return REGULARIZATION_PRIORITY.get(
        key(situation), (40, "MEDIA", "A situação requer análise operacional."),
    )


def _group_regularization_documents(conn, run_id, rows):
    groups = defaultdict(list)
    for row in rows:
        groups[_document_key(row)].append(row)

    decision_status = {
        row["document_key"]: (
            "TRATADO" if row["status"] == "CONFIRMED"
            else "EM_ANALISE" if row["status"] == "SAVED"
            else "PENDENTE"
        )
        for row in conn.execute(
            "SELECT document_key,status FROM document_decisions WHERE run_id=? ORDER BY updated_at",
            (run_id,),
        )
    }
    queue = []
    balance_rank = {"SEM_SALDO": 3, "SALDO_PARCIAL": 2, "OK": 1, "NAO_APLICAVEL": 0}
    for document_key, items in groups.items():
        lead = max(items, key=lambda item: _priority(item.get("situacao"))[0])
        priority_weight, priority, priority_reason = _priority(lead.get("situacao"))
        worst_balance = max(
            items, key=lambda item: balance_rank.get(key(item.get("status_saldo_codigo")), -1)
        )
        products = sorted({text(item.get("produto")) for item in items if text(item.get("produto"))})
        lots = sorted({lot(item.get("lote")) for item in items if lot(item.get("lote"))})
        volumes = sorted({float(item["volume_embalagem"]) for item in items if item.get("volume_embalagem") is not None})
        package_quantity = sum(float(item.get("quantidade_embalagem") or 0) for item in items)
        candidate_count = max(int(item.get("receitas_candidatas_count") or 0) for item in items)
        diagnosis = lead.get("situacao_descricao") or lead.get("pendencia") or lead.get("status_conciliacao")
        if lead.get("situacao") == "RECEITAS_MULTIPLAS":
            diagnosis = f"Foram encontradas {candidate_count} receitas possíveis. Verifique a compatibilidade antes de confirmar."
        elif len(items) > 1:
            diagnosis = f"{diagnosis} Documento consolidado com {len(items)} itens e {len(lots)} lotes."
        product_summary = products[0] if len(products) == 1 else f"{len(items)} itens / {len(products)} produtos"
        volume_summary = volumes[0] if len(volumes) == 1 else ("Múltiplos" if volumes else None)
        queue.append({
            "document_id": document_key,
            "prioridade": priority,
            "prioridade_peso": priority_weight,
            "motivo_prioridade": priority_reason,
            "situacao": lead.get("situacao"),
            "diagnostico_situacao": diagnosis,
            "situacao_descricao": diagnosis,
            "status_saldo": worst_balance.get("status_saldo"),
            "status_saldo_codigo": worst_balance.get("status_saldo_codigo"),
            "acao_recomendada": lead.get("acao_recomendada"),
            "numero_nfe": lead.get("numero_nfe"),
            "numero_nf": lead.get("numero_nf"),
            "serie": lead.get("serie"),
            "data_documento": lead.get("data_documento"),
            "cnpj": lead.get("cnpj"),
            "produto": product_summary,
            "volume_embalagem": volume_summary,
            "quantidade_embalagem": round(package_quantity, 6),
            "direcao": lead.get("direcao"),
            "centro": lead.get("centro"),
            "itens_count": len(items),
            "lotes_count": len(lots),
            "produtos_count": len(products),
            "itens_resumo": f"{len(items)} itens / {len(lots)} lotes" if len(items) > 1 else "1 item",
            "compatibilidade": max(float(item.get("compatibilidade_melhor") or 0) for item in items),
            "status_lancamento_sap": lead.get("status_lancamento_sap"),
            "status_operacional": lead.get("status_operacional"),
            "status_conciliacao": lead.get("status_conciliacao"),
            "tratamento_status": decision_status.get(document_key, "PENDENTE"),
            "emitente": lead.get("emitente"),
            "tipo_entrada": lead.get("tipo_entrada"),
        })
    return queue


def _regularization_queue_rows(conn, run_id, preferred_name=None, filters=None):
    detailed_filters = dict(filters or {})
    detailed_filters["status"] = ""
    detailed = _regularization_rows(conn, run_id, preferred_name, detailed_filters)
    rows = _group_regularization_documents(conn, run_id, detailed)
    requested_status = key((filters or {}).get("status"))
    if requested_status and requested_status != "TODOS":
        rows = [row for row in rows if requested_status in {
            key(row.get("situacao")), key(row.get("status_saldo_codigo")),
            key(row.get("status_operacional")), key(row.get("status_conciliacao")),
            key(row.get("tratamento_status")),
        }]
    return rows


def _regularization_lot_options(conn, run_id, filters=None):
    option_filters = dict(filters or {})
    option_filters.pop("product", None)
    option_filters.pop("lot", None)
    option_filters.pop("lot_search", None)
    option_filters.pop("status", None)
    option_filters.pop("nf", None)
    where, params = _filter_sql(option_filters)
    rows = conn.execute(
        """SELECT DISTINCT e.sap_material,e.material_key,
                  COALESCE(NULLIF(e.manufacturer_lot,''),e.lot) preferred_lot
           FROM reconciliations r
           JOIN expected_movements e ON e.id=r.expected_id
           WHERE r.run_id=? AND r.status='NAO_LANCADO'""" + where +
        " ORDER BY e.sap_material,preferred_lot",
        [run_id, *params],
    )
    return [
        {
            "label": f"{text(row['sap_material'])} & {lot(row['preferred_lot'])}",
            "product": text(row["material_key"]),
            "lot": lot(row["preferred_lot"]),
        }
        for row in rows if text(row["sap_material"]) and lot(row["preferred_lot"])
    ]


def _safe_json(value, fallback=None):
    if value in (None, ""):
        return fallback
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return fallback


def _regularization_document_filters(conn, run_id, document_key, filters=None):
    """Resolve an opaque queue key using only indexed document columns."""

    where, params = _filter_sql(filters)
    candidates = conn.execute(
        """SELECT DISTINCT e.nf,e.series,e.cnpj,e.direction,e.center
           FROM reconciliations r
           JOIN expected_movements e ON e.id=r.expected_id
           WHERE r.run_id=? AND r.status='NAO_LANCADO'""" + where,
        [run_id, *params],
    )
    for candidate in candidates:
        identity = dict(candidate)
        if _document_key(identity) == document_key:
            targeted = dict(filters or {})
            # Produto/lote servem para localizar a nota na fila, não para
            # recortar seus itens quando o usuário abre o detalhe completo.
            targeted.pop("product", None)
            targeted.pop("lot", None)
            targeted.pop("lot_search", None)
            targeted.update({
                "nf": identity.get("nf") or "",
                "series": identity.get("series") or "",
                "cnpj": identity.get("cnpj") or "",
                "direction": identity.get("direction") or "",
                "center": identity.get("center") or "",
                "status": "",
            })
            return targeted
    return None


def regularization_document_detail(document_key, filters=None):
    """Build the traceability tree for one NF only, on demand."""

    conn = connect()
    try:
        run = _latest_success(conn)
        if not run:
            return None
        preference = (filters or {}).get("preferred_rt") or preferred_rt(conn)
        targeted_filters = _regularization_document_filters(conn, run["id"], document_key, filters)
        if targeted_filters is None:
            return None
        rows = _regularization_rows(conn, run["id"], preference, targeted_filters)
        items = [row for row in rows if _document_key(row) == document_key]
        if not items:
            return None
        document_summary = _group_regularization_documents(conn, run["id"], items)[0]
        recipes = _recipes_for_regularization(conn, run["id"])
        recipe_index = _recipe_date_index(recipes)
        product_mappings = _mapping_dict(conn, "material_product")
        property_cnpj = _property_cnpj_map(conn)
        recipe_options = {}
        for item in (item for item in items if item.get("direcao") == "Saída"):
            expected = {
                "doc_date": item.get("data_documento"), "sap_material": item.get("produto"),
                "nf": item.get("numero_nf"), "quantity": item.get("quantidade_sap"),
                "cnpj": item.get("cnpj"),
            }
            _selected, candidates = _select_recipe(
                recipe_index, expected, preference, product_mappings, property_cnpj,
            )
            for recipe in candidates:
                score, reasons = _recipe_compatibility(
                    recipe, expected, preference, product_mappings, property_cnpj,
                )
                recipe_id = str(recipe.get("source_record_id") or recipe.get("numero_receita") or recipe.get("row_number"))
                option = dict(recipe)
                option.update({
                    "recipe_id": recipe_id,
                    "compatibilidade": score,
                    "compatibilidade_motivos": reasons,
                    "volume_relacionado": recipe.get("quantidade_receita"),
                })
                current = recipe_options.get(recipe_id)
                if current is None or score > current["compatibilidade"]:
                    recipe_options[recipe_id] = option
        recipe_options = sorted(
            recipe_options.values(), key=lambda item: (-item["compatibilidade"], item.get("numero_receita") or ""),
        )
        if recipe_options:
            recipe_options[0]["mais_compativel"] = True

        actual_ids = sorted({int(item["actual_id"]) for item in items if item.get("actual_id")})
        actuals = []
        if actual_ids:
            placeholders = ",".join("?" for _ in actual_ids)
            actuals = [dict(row) for row in conn.execute(
                f"SELECT * FROM actual_movements WHERE id IN ({placeholders}) ORDER BY movement_date,id",
                actual_ids,
            )]
        reconciliations = []
        reconciliation_ids = sorted({int(item["reconciliation_id"]) for item in items if item.get("reconciliation_id")})
        if reconciliation_ids:
            placeholders = ",".join("?" for _ in reconciliation_ids)
            reconciliations = [dict(row) for row in conn.execute(
                f"SELECT * FROM reconciliations WHERE id IN ({placeholders}) ORDER BY id", reconciliation_ids,
            )]
            for reconciliation in reconciliations:
                reconciliation["details"] = _safe_json(reconciliation.pop("details_json", None), {})

        return_chains = []
        for entry in (
            item for item in items
            if item.get("direcao") == "Entrada" and item.get("tipo_entrada") == "TRANSFERENCIA_RETORNO"
        ):
            return_chains.append(_return_chain_for_item(conn, run["id"], {
                "direction": "1", "material_key": entry.get("material_key"),
                "doc_date": entry.get("data_documento"), "nf": entry.get("numero_nf"),
                "manufacturer_lot": entry.get("lote"), "lot": entry.get("lote_sap"),
                "quantity": entry.get("quantidade_sap"), "unit": entry.get("unidade_sap"),
                "cnpj": entry.get("cnpj"),
            }))
        return_chain = _merge_return_chains(return_chains)

        decisions = [dict(row) for row in conn.execute(
            """SELECT decision_type,selected_ids_json,status,justification,user_id,created_at,updated_at
               FROM document_decisions WHERE run_id=? AND document_key=? ORDER BY updated_at DESC""",
            (run["id"], document_key),
        )]
        for decision in decisions:
            decision["selected_ids"] = _safe_json(decision.pop("selected_ids_json", None), [])
        history = []
        if reconciliation_ids:
            placeholders = ",".join("?" for _ in reconciliation_ids)
            history.extend(dict(row) for row in conn.execute(
                f"""SELECT action,user_name usuario,reason justificativa,created_at data_hora
                    FROM action_history WHERE reconciliation_id IN ({placeholders}) ORDER BY created_at DESC""",
                reconciliation_ids,
            ))
        history.extend(dict(row) for row in conn.execute(
            """SELECT action,user_email usuario,justification justificativa,result,created_at data_hora
               FROM audit_log WHERE module='REGULARIZATION' AND entity_id=? ORDER BY created_at DESC LIMIT 100""",
            (document_key,),
        ))
        required = round(sum(abs(float(item.get("quantidade_sap") or 0)) for item in items), 6)
        single_match = any(
            abs(float(recipe.get("quantidade_receita") or 0) - required) <= max(0.001, required * 0.000001)
            for recipe in recipe_options
        )
        selection_mode = "SINGLE" if single_match or len(recipe_options) <= 1 else "MULTIPLE"
        return {
            "run_id": run["id"], "document_id": document_key, "document": document_summary,
            "items": items, "recipes": recipe_options, "sap": items, "sisdev": actuals,
            "reconciliation": reconciliations,
            "balance": [{key_name: item.get(key_name) for key_name in (
                "produto", "lote", "status_saldo_codigo", "status_saldo", "saldo_disponivel",
                "saldo_necessario", "saldo_apos_lancamento", "falta_saldo", "saldo_unidade",
            )} for item in items],
            "return_chain": return_chain, "decisions": decisions, "history": history,
            "recipe_selection": {"mode": selection_mode, "required": required},
        }
    finally:
        conn.close()


def regularization_export_rows(filters=None):
    filters = filters or {}
    with closing(connect()) as conn:
        run = _latest_success(conn)
        if not run:
            return []
        preference = filters.get("preferred_rt") or preferred_rt(conn)
        rows = _regularization_rows(conn, run["id"], preference, filters)
        columns = {
            "Data documento": "data_documento", "CNPJ": "cnpj", "Número de nota fiscal eletrônica": "numero_nf",
            "Séries": "serie", "Produto": "produto", "Lote": "lote", "Quantidade": "quantidade_sap",
            "Volume da embalagem": "volume_embalagem", "Quantidade de embalagem": "quantidade_embalagens",
            "Número de receituário": "numero_receita", "ART": "art", "Nome RT": "nome_rt", "Cultura": "cultura",
            "Diagnóstico": "diagnostico", "Unidade recebimento de embalagem (URE)": "ure",
            "Dose recomendada": "dose_recomendada", "Área (quantidade do lote/dose)": "area_calculada",
        }
        result = []
        for row in rows:
            if row.get("direcao") == "Entrada":
                entry_columns = {
                    "Data documento": "data_documento", "CNPJ": "cnpj",
                    "Número de nota fiscal eletrônica": "numero_nf", "Séries": "serie",
                    "Emitente": "emitente", "Tipo de entrada": "tipo_entrada",
                    "Produto": "produto", "Lote": "lote", "Quantidade": "quantidade_sap",
                    "Volume da embalagem": "volume_embalagem",
                    "Quantidade de embalagem": "quantidade_embalagens",
                }
                selected = {name: row.get(source_name) for name, source_name in entry_columns.items()}
            else:
                selected = {name: row.get(source_name) for name, source_name in columns.items()}
            selected["Situação"] = row.get("situacao")
            selected["Status saldo"] = row.get("status_saldo")
            selected["Ação recomendada"] = row.get("acao_recomendada")
            if row.get("data_documento"):
                selected["Data documento"] = datetime.strptime(row["data_documento"], "%Y-%m-%d").strftime("%d/%m/%Y")
            result.append(selected)
        return result


def _setting_map(conn, setting_key):
    row = conn.execute("SELECT value FROM app_settings WHERE key=?", (setting_key,)).fetchone()
    if not row:
        return {}
    try:
        value = json.loads(row["value"])
        return value if isinstance(value, dict) else {}
    except (TypeError, json.JSONDecodeError):
        return {}


def _mapping_dict(conn, mapping_type, normalizer=key):
    return {
        normalizer(row["source_value"]): normalizer(row["target_value"])
        for row in conn.execute(
            "SELECT source_value,target_value FROM reconciliation_mappings WHERE mapping_type=? AND status='ACTIVE'",
            (mapping_type,),
        )
        if normalizer(row["source_value"])
    }


def _property_cnpj_map(conn):
    configured = {key(name): identifier(cnpj) for name, cnpj in _setting_map(conn, "property_cnpj_map").items()}
    # property names are textual keys while the targets are CNPJ identifiers.
    configured.update({
        key(row["source_value"]): identifier(row["target_value"])
        for row in conn.execute(
            "SELECT source_value,target_value FROM reconciliation_mappings WHERE mapping_type='property_cnpj' AND status='ACTIVE'"
        )
    })
    return configured


def _center_by_cnpj(conn, run_id):
    configured = {identifier(cnpj): text(center) for cnpj, center in _setting_map(conn, "stock_center_map").items()}
    configured.update({
        identifier(row["source_value"]): text(row["target_value"])
        for row in conn.execute(
            "SELECT source_value,target_value FROM reconciliation_mappings WHERE mapping_type='cnpj_center_ure' AND status='ACTIVE'"
        )
    })
    grouped = defaultdict(set)
    for row in conn.execute("SELECT cnpj,center FROM expected_movements WHERE run_id=? AND cnpj<>'' AND center<>''", (run_id,)):
        grouped[identifier(row["cnpj"])].add(text(row["center"]))
    for cnpj, centers in grouped.items():
        if len(centers) == 1:
            configured.setdefault(cnpj, next(iter(centers)))
    all_centers = {center for centers in grouped.values() for center in centers if center}
    if len(all_centers) == 1:
        configured.setdefault("", next(iter(all_centers)))
    return configured


def _stock_rows(conn, run_id):
    center_map = _center_by_cnpj(conn, run_id)
    product_mappings = _mapping_dict(conn, "material_product")
    manufacturer_lots = _mapping_dict(conn, "manufacturer_lot", lot)
    sap = {}
    for record in conn.execute("SELECT raw_json FROM source_records WHERE run_id=? AND source='sap_stock' ORDER BY row_number", (run_id,)):
        raw = json.loads(record["raw_json"])
        center, product = text(field(raw, "Centro")), text(field(raw, "Texto breve material"))
        sap_lot, manufacturer_lot = lot(field(raw, "Lote")), lot(field(raw, "Lote Fabricante"))
        preferred_lot = manufacturer_lot or manufacturer_lots.get(sap_lot, "") or sap_lot
        measure = unit(field(raw, "UMB"))
        stock_key = (key(product), preferred_lot, measure, center)
        current = sap.setdefault(stock_key, {
            "centro": center, "depositos": set(), "material": product, "lote": sap_lot,
            "lote_fabricante": manufacturer_lot, "quantidade_sap": 0.0, "unidade": measure,
        })
        current["depositos"].add(text(field(raw, "Depósito")))
        current["quantidade_sap"] += number(field(raw, "Utilização livre")) or 0

    sisdev = {}
    for record in conn.execute("SELECT raw_json FROM source_records WHERE run_id=? AND source='sisdev_stock' ORDER BY row_number", (run_id,)):
        raw = json.loads(record["raw_json"])
        cnpj = identifier(field(raw, "CNPJ"))
        center = text(field(raw, "CENTRO")) or center_map.get(cnpj, center_map.get("", cnpj))
        product, product_lot, measure = text(field(raw, "PRODUTO")), lot(field(raw, "LOTE")), unit(field(raw, "U.M."))
        stock_key = (key(product), product_lot, measure, center)
        current = sisdev.setdefault(stock_key, {
            "centro": center, "cnpj_sisdev": cnpj, "material": product, "lote": product_lot,
            "quantidade_sisdev": 0.0, "unidade": measure,
        })
        current["quantidade_sisdev"] += number(field(raw, "VOLUME")) or 0

    rows, used_sisdev = [], set()
    for stock_key, sap_row in sap.items():
        _, preferred_lot, measure, center = stock_key
        candidates = [
            (candidate_key, candidate) for candidate_key, candidate in sisdev.items()
            if candidate_key not in used_sisdev and candidate_key[1:] == (preferred_lot, measure, center)
            and _product_matches(sap_row["material"], candidate["material"], product_mappings)
        ]
        candidate_key, sisdev_row = candidates[0] if candidates else (None, None)
        if candidate_key:
            used_sisdev.add(candidate_key)
        sap_quantity = round(sap_row["quantidade_sap"], 6)
        sisdev_quantity = round(sisdev_row["quantidade_sisdev"], 6) if sisdev_row else 0.0
        difference = round(sisdev_quantity - sap_quantity, 6)
        rows.append({
            "centro": center, "deposito": ", ".join(sorted(value for value in sap_row["depositos"] if value)),
            "material": sap_row["material"], "lote": sap_row["lote"], "lote_fabricante": sap_row["lote_fabricante"],
            "quantidade_sap": sap_quantity, "quantidade_sisdev": sisdev_quantity, "diferenca": difference,
            "diferenca_sisdev_menos_sap": difference,
            "unidade": measure, "necessidade": "Saída" if difference > 0 else "Entrada" if difference < 0 else "Equilibrado",
            "status_mapeamento": "Conciliado" if sisdev_row else "Sem saldo SISDEV correspondente",
        })
    for candidate_key, sisdev_row in sisdev.items():
        if candidate_key in used_sisdev:
            continue
        quantity = round(sisdev_row["quantidade_sisdev"], 6)
        rows.append({
            "centro": sisdev_row["centro"], "deposito": "", "material": sisdev_row["material"],
            "lote": sisdev_row["lote"], "lote_fabricante": sisdev_row["lote"], "quantidade_sap": 0.0,
            "quantidade_sisdev": quantity, "diferenca": quantity,
            "diferenca_sisdev_menos_sap": quantity, "unidade": sisdev_row["unidade"],
            "necessidade": "Saída" if quantity > 0 else "Equilibrado", "status_mapeamento": "Sem saldo SAP correspondente",
        })
    return sorted(rows, key=lambda row: (row["centro"], key(row["material"]), row["lote_fabricante"]))


def _trace_product_aliases(conn, product):
    aliases = {key(product)} if text(product) else set()
    mappings = [
        (key(row["source_value"]), key(row["target_value"]))
        for row in conn.execute(
            """SELECT source_value,target_value FROM reconciliation_mappings
               WHERE mapping_type='material_product' AND status='ACTIVE'"""
        )
    ]
    changed = True
    while changed:
        changed = False
        for source_value, target_value in mappings:
            if source_value in aliases or target_value in aliases:
                before = len(aliases)
                aliases.update((source_value, target_value))
                changed = changed or len(aliases) != before
    return aliases


def lot_trace_options(filters=None, search="", limit=200):
    """Return searchable product/lot pairs from the latest consolidated run."""

    filters = filters or {}
    with closing(connect()) as conn:
        run = _latest_success(conn)
        if not run:
            return []
        run_id = run["id"]
        requested_center = text(filters.get("center"))
        allowed_centers = filters.get("allowed_centers")
        allowed = {text(value) for value in allowed_centers or []}
        pairs = {}

        for row in conn.execute(
            """SELECT sap_material product,lot,manufacturer_lot,center
               FROM expected_movements WHERE run_id=?""",
            (run_id,),
        ):
            center = text(row["center"])
            if allowed_centers is not None and center not in allowed:
                continue
            if requested_center and center != requested_center:
                continue
            product_lot = lot(row["manufacturer_lot"] or row["lot"])
            if text(row["product"]) and product_lot:
                pairs.setdefault((key(row["product"]), product_lot), (text(row["product"]), product_lot))

        center_by_cnpj = _center_by_cnpj(conn, run_id)
        for row in conn.execute(
            "SELECT product,lot,cnpj FROM actual_movements WHERE run_id=?",
            (run_id,),
        ):
            center = center_by_cnpj.get(identifier(row["cnpj"]), center_by_cnpj.get("", ""))
            if allowed_centers is not None and center not in allowed:
                continue
            if requested_center and center != requested_center:
                continue
            product_lot = lot(row["lot"])
            if text(row["product"]) and product_lot:
                pairs.setdefault((key(row["product"]), product_lot), (text(row["product"]), product_lot))

        needle = key(search)
        options = [
            {"label": f"{product} & {product_lot}", "product": product, "lot": product_lot}
            for product, product_lot in pairs.values()
            if not needle or needle in key(f"{product} {product_lot}")
        ]
        return sorted(options, key=lambda item: key(item["label"]))[:max(1, min(int(limit or 200), 500))]


def lot_timeline(product, product_lot, filters=None):
    """Build an explainable SAP/SISDEV/Agrotis timeline for one lot.

    Running balances are deliberately separated by system and represent only
    imported movements. Official snapshot balances come from the stock files.
    """

    filters = filters or {}
    selected_lot = lot(product_lot)
    if not selected_lot:
        raise ValueError("Informe o lote para consultar a rastreabilidade.")
    with closing(connect()) as conn:
        run = _latest_success(conn)
        if not run:
            return {"ready": False, "events": [], "stock": [], "summary": {}}
        run_id = run["id"]
        aliases = _trace_product_aliases(conn, product)
        requested_center = text(filters.get("center"))
        allowed_centers = filters.get("allowed_centers")
        allowed = {text(value) for value in allowed_centers or []}

        def product_matches(value):
            return not aliases or key(value) in aliases

        def center_allowed(value):
            value = text(value)
            if allowed_centers is not None and value not in allowed:
                return False
            return not requested_center or value == requested_center

        expected = []
        for row in conn.execute("SELECT * FROM expected_movements WHERE run_id=?", (run_id,)):
            preferred_lot = lot(row["manufacturer_lot"] or row["lot"])
            if preferred_lot == selected_lot and product_matches(row["sap_material"]) and center_allowed(row["center"]):
                expected.append(dict(row))

        center_by_cnpj = _center_by_cnpj(conn, run_id)
        actual = []
        for row in conn.execute("SELECT * FROM actual_movements WHERE run_id=?", (run_id,)):
            center = center_by_cnpj.get(identifier(row["cnpj"]), center_by_cnpj.get("", ""))
            if lot(row["lot"]) == selected_lot and product_matches(row["product"]) and center_allowed(center):
                item = dict(row)
                item["center"] = center
                actual.append(item)

        expected_ids = {row["id"] for row in expected}
        actual_ids = {row["id"] for row in actual}
        reconciliation_by_expected = {}
        reconciliation_by_actual = {}
        for row in conn.execute("SELECT * FROM reconciliations WHERE run_id=? ORDER BY id DESC", (run_id,)):
            item = dict(row)
            if row["expected_id"] in expected_ids:
                reconciliation_by_expected.setdefault(row["expected_id"], item)
            if row["actual_id"] in actual_ids:
                reconciliation_by_actual.setdefault(row["actual_id"], item)

        events = []
        selected_documents = {document(row["nf"]) for row in expected if row.get("nf")}
        for row in expected:
            raw_direction = text(row["direction"])
            direction = raw_direction if raw_direction in {"1", "2"} else _movement_direction(raw_direction)
            quantity = abs(number(row["quantity"]) or 0)
            signed = quantity if direction == "1" else -quantity if direction == "2" else 0
            reconciliation = reconciliation_by_expected.get(row["id"], {})
            events.append({
                "date": iso_date(row["doc_date"]), "origin": "SAP", "event_type": "Entrada" if direction == "1" else "Saída" if direction == "2" else "Movimento",
                "document": row["nf"], "series": row["series"], "center": row["center"],
                "product": row["sap_material"], "lot": row["manufacturer_lot"] or row["lot"],
                "quantity": quantity, "signed_quantity": signed, "unit": row["unit"],
                "status": reconciliation.get("status") or row.get("status"),
                "details": reconciliation.get("diagnosis") or "Movimento esperado importado do SAP.",
            })
        for row in actual:
            direction = _movement_direction(row["movement_type"])
            quantity = abs((number(row["quantity"]) or 0) * (number(row["volume"]) or 0))
            signed = quantity if direction == "1" else -quantity if direction == "2" else 0
            reconciliation = reconciliation_by_actual.get(row["id"], {})
            events.append({
                "date": iso_date(row["movement_date"]), "origin": "SISDEV", "event_type": "Entrada" if direction == "1" else "Saída" if direction == "2" else text(row["movement_type"]) or "Movimento",
                "document": row["nf"], "series": row["series"], "center": row["center"],
                "product": row["product"], "lot": row["lot"], "quantity": quantity,
                "signed_quantity": signed, "unit": row["unit"], "status": reconciliation.get("status") or row.get("status"),
                "details": reconciliation.get("diagnosis") or "Movimento efetivamente localizado no SISDEV.",
            })

        allowed_properties = filters.get("allowed_properties")
        properties = {key(value) for value in allowed_properties or []}
        for recipe in _recipes_for_regularization(conn, run_id):
            recipe_lot = lot(recipe.get("lote"))
            same_document = recipe.get("nota_fiscal") and document(recipe["nota_fiscal"]) in selected_documents
            if not product_matches(recipe.get("produto") or recipe.get("material")):
                continue
            if recipe_lot != selected_lot and not (not recipe_lot and same_document):
                continue
            if allowed_properties is not None and key(recipe.get("nome_propriedade")) not in properties:
                continue
            events.append({
                "date": iso_date(recipe.get("data_emissao")), "origin": "AGROTIS", "event_type": "Receita",
                "document": recipe.get("numero_receita"), "series": "", "center": "",
                "product": recipe.get("produto"), "lot": recipe_lot or selected_lot,
                "quantity": recipe.get("quantidade_receita"), "signed_quantity": 0,
                "unit": recipe.get("unidade_receita"), "status": "INFORMATIVO",
                "details": f"RT: {recipe.get('nome_rt') or 'Não informado'} · Propriedade: {recipe.get('nome_propriedade') or 'Não informada'}",
            })

        if expected_ids:
            placeholders = ",".join("?" for _ in expected_ids)
            for action in conn.execute(
                f"""SELECT h.*,e.nf,e.series,e.sap_material,e.manufacturer_lot,e.lot,e.center
                    FROM action_history h JOIN reconciliations r ON r.id=h.reconciliation_id
                    JOIN expected_movements e ON e.id=r.expected_id
                    WHERE e.id IN ({placeholders}) ORDER BY h.created_at""",
                list(expected_ids),
            ):
                events.append({
                    "date": iso_date(action["created_at"]), "origin": "AUDITORIA", "event_type": text(action["action"]) or "Tratamento",
                    "document": action["nf"], "series": action["series"], "center": action["center"],
                    "product": action["sap_material"], "lot": action["manufacturer_lot"] or action["lot"],
                    "quantity": None, "signed_quantity": 0, "unit": "", "status": "REGISTRADO",
                    "details": f"{text(action['reason']) or 'Sem justificativa'} · Usuário: {text(action['user_name']) or 'Não informado'}",
                })

        origin_order = {"SAP": 0, "SISDEV": 1, "AGROTIS": 2, "AUDITORIA": 3}
        events.sort(key=lambda item: (item["date"] or "9999-12-31", origin_order.get(item["origin"], 9), text(item["document"])))
        measures = {unit(event.get("unit")) for event in events if unit(event.get("unit"))}
        default_measure = next(iter(measures)) if len(measures) == 1 else ""
        sap_balances = defaultdict(float)
        sisdev_balances = defaultdict(float)
        for event in events:
            measure = unit(event.get("unit")) or default_measure
            if event["origin"] == "SAP":
                sap_balances[measure] += event["signed_quantity"]
            elif event["origin"] == "SISDEV":
                sisdev_balances[measure] += event["signed_quantity"]
            event["balance_unit"] = measure
            event["sap_running_balance"] = round(sap_balances[measure], 6)
            event["sisdev_running_balance"] = round(sisdev_balances[measure], 6)

        stock = [
            row for row in _stock_rows(conn, run_id)
            if lot(row.get("lote_fabricante") or row.get("lote")) == selected_lot
            and product_matches(row.get("material")) and center_allowed(row.get("centro"))
        ]
        display_product = text(product) or next((event["product"] for event in events if event.get("product")), "")
        return {
            "ready": True, "run": dict(run), "product": display_product, "lot": selected_lot,
            "events": events, "stock": stock,
            "summary": {
                "events": len(events), "sap_movements": sum(event["origin"] == "SAP" for event in events),
                "sisdev_movements": sum(event["origin"] == "SISDEV" for event in events),
                "recipes": sum(event["origin"] == "AGROTIS" for event in events),
                "audit_actions": sum(event["origin"] == "AUDITORIA" for event in events),
            },
            "balance_note": "Os acumulados representam somente os movimentos importados. O saldo oficial é o exibido no quadro de estoque.",
        }


def validation_rows(limit=None, filters=None):
    with closing(connect()) as conn:
        run = _latest_success(conn)
        if not run:
            return []
        where, params = _filter_sql(filters)
        query = """SELECT e.*,r.status reconciliation_status,a.product sisdev_product,a.movement_date,
          a.quantity actual_packages,a.volume actual_volume,s.raw_json
          FROM expected_movements e JOIN reconciliations r ON r.expected_id=e.id
          JOIN source_records s ON s.id=e.source_record_id LEFT JOIN actual_movements a ON a.id=r.actual_id
          WHERE e.run_id=?""" + where + " ORDER BY e.doc_date,e.nf,e.id"
        expected_rows = conn.execute(query, [run["id"], *params]).fetchall()
        recipes = _recipes_for_regularization(conn, run["id"])
        recipe_index = _recipe_date_index(recipes)
        product_mappings = _mapping_dict(conn, "material_product")
        property_cnpj = _property_cnpj_map(conn)
        preference = preferred_rt(conn)
        rows = []
        for item in expected_rows:
            data = dict(item)
            raw = json.loads(data.pop("raw_json"))
            recipe, _ = _select_recipe(recipe_index, data, preference, product_mappings, property_cnpj) if data["direction"] == "2" else (None, [])
            dose, dose_type = _normalized_dose(recipe["dose_recomendada"], recipe["tipo_dosagem"]) if recipe else (None, None)
            rows.append({
                "Data": data["movement_date"],
                "Tipo movimento": "Entrada" if data["direction"] == "1" else "Saída" if data["direction"] == "2" else data["direction"],
                "Centro": data["center"], "Data documento": data["doc_date"], "CNPJ": data["cnpj"],
                "Carta de Correção": field(raw, "Carta de Correção"), "Nº documento": field(raw, "Nº documento"),
                "Número de nota fiscal eletrônica": data["nf"], "Séries": data["series"],
                "Texto breve material": data["sap_material"], "Lote": data["lot"], "Lote Fabricante": data["manufacturer_lot"],
                "Quantidade": data["quantity"], "Volume da Embalagens": number(field(raw, "Volume da Embalagens")),
                "Quantidade de Embalagens": number(field(raw, "Quantidade de Embalagens")), "PROD. SISDEV": data["sisdev_product"],
                "Nome da Propriedade": recipe["nome_propriedade"] if recipe else None,
                "Número do receituário": recipe["numero_receita"] if recipe else None,
                "ART": recipe["art"] if recipe else None, "Cultura": recipe["cultura"] if recipe else None,
                "Diagnóstico": recipe["diagnostico"] if recipe else None, "Área": recipe["area_receita"] if recipe else None,
                "Dose": _format_dose(dose, dose_type) if recipe else None, "Tipo de Dosagem": dose_type,
                "Quantidade.1": recipe["quantidade_receita"] if recipe else None, "Nome RT": recipe["nome_rt"] if recipe else None,
                "URE": data["center"], "Essa nota tem lançamento?": "Sim" if data["reconciliation_status"] == "CORRETO" else "Não",
                "Status auditoria": data["reconciliation_status"],
            })
            if limit and len(rows) >= limit:
                break
        return rows


def _recipe_page_rows(conn, run_id):
    cnpj_map = _property_cnpj_map(conn)
    return [{
        "data_emissao": recipe["data_emissao"], "produto": recipe["produto"],
        "volume_receita": recipe["quantidade_receita"], "unidade": recipe["unidade_receita"],
        "emitido_por": recipe["nome_rt"], "art": recipe["art"], "numero_receita": recipe["numero_receita"],
        "diagnostico": recipe["diagnostico"], "nome_propriedade": recipe["nome_propriedade"],
        "cnpj": cnpj_map.get(key(recipe["nome_propriedade"]), "Não mapeado"),
    } for recipe in _recipes_for_regularization(conn, run_id)]


def _date_in_filters(value, filters):
    value = iso_date(value)
    lower = iso_date((filters or {}).get("from"))
    upper = iso_date((filters or {}).get("to"))
    return not ((lower and (not value or value < lower)) or (upper and (not value or value > upper)))


def _direction_in_filter(value, filters):
    requested = text((filters or {}).get("direction"))
    if not requested:
        return True
    actual = _movement_direction(value)
    requested_code = requested if requested in {"1", "2"} else _movement_direction(requested)
    return actual == requested_code


def page_records_v2(page, filters=None):
    filters = filters or {}
    pagination_filters = filters
    data = dashboard_v2(filters)
    filter_options = {}
    if not data.get("ready"):
        return data
    with closing(connect()) as conn:
        run_id = data["run"]["id"]
        expected_where, expected_params = _filter_sql(filters)
        summary = None

        if page == "pending":
            rows = [dict(row) for row in conn.execute(
                """SELECT r.id reconciliation_id,r.status,r.diagnosis,r.confidence,e.nf,e.series,e.doc_date,e.center,
                CASE e.direction WHEN '1' THEN 'Entrada' WHEN '2' THEN 'Saída' ELSE e.direction END direcao,
                e.sap_material,e.lot lote_sap,e.manufacturer_lot lote_fabricante,e.quantity quantidade_sap,e.unit unidade_sap,
                a.product produto_sisdev,a.lot lote_sisdev,ABS(a.quantity*a.volume) quantidade_sisdev
                FROM reconciliations r JOIN expected_movements e ON e.id=r.expected_id LEFT JOIN actual_movements a ON a.id=r.actual_id
                WHERE r.run_id=?""" + expected_where + " ORDER BY e.doc_date DESC,r.id DESC",
                [run_id, *expected_params],
            )]
            for row in rows:
                original = row["status"]
                operational = _operational_status(original, row.get("diagnosis"))
                row["status_original"] = original
                row["status"] = operational
                row["situacao_descricao"] = SITUATION_DESCRIPTIONS.get(operational, operational)
                row["acao_recomendada"] = RECOMMENDED_ACTIONS.get(operational, "Revisar a conciliação.")
                row["classificacao_automacao"] = (
                    "CANDIDATO_AUTOMACAO"
                    if operational == "REGULARIZADO" and key(row.get("confidence")) == "ALTA"
                    else "REVISAO_HUMANA"
                )
            _attach_last_treatment(conn, run_id, rows)
            requested_status = key(filters.get("status"))
            detailed_statuses = {
                "SEM_RECEITA", "RECEITAS_MULTIPLAS", "SEM_SALDO", "SALDO_PARCIAL",
                "MATERIAL_NAO_MAPEADO", "LOTE_NAO_MAPEADO",
            }
            if requested_status in detailed_statuses:
                detail_filters = dict(filters)
                detail_filters["status"] = ""
                detailed = _regularization_rows(
                    conn, run_id, filters.get("preferred_rt") or preferred_rt(conn), detail_filters
                )
                situations = {
                    (
                        item.get("numero_nf"), item.get("serie"), key(item.get("produto")),
                        lot(item.get("lote")),
                    ): item.get("situacao")
                    for item in detailed
                }
                for row in rows:
                    situation = situations.get((
                        row.get("nf"), row.get("series"), key(row.get("sap_material")),
                        lot(row.get("lote_fabricante") or row.get("lote_sap")),
                    ))
                    if situation:
                        row["status"] = situation
                        row["situacao_descricao"] = SITUATION_DESCRIPTIONS.get(situation, situation)
                        row["acao_recomendada"] = RECOMMENDED_ACTIONS.get(situation, "Revisar a conciliação.")
            if requested_status == "ABERTAS":
                rows = [row for row in rows if key(row.get("status")) not in CLOSED_PENDING_STATUSES]
            elif requested_status and requested_status != "TODOS":
                rows = [row for row in rows if key(row.get("status")) == requested_status]
        elif page == "regularization":
            rows = _regularization_queue_rows(conn, run_id, filters.get("preferred_rt") or preferred_rt(conn), filters)
            filter_options["product_lots"] = _regularization_lot_options(conn, run_id, filters)
            summary = {
                "total": len(rows), "entries": sum(row["direcao"] == "Entrada" for row in rows),
                "exits": sum(row["direcao"] == "Saída" for row in rows),
                "recipes_suggested": sum(row["situacao"] == "RECEITAS_MULTIPLAS" for row in rows),
            }
            pagination_filters = dict(filters)
            sort_map = {
                "prioridade": "prioridade_peso", "data": "data_documento",
                "nf": "numero_nfe", "status": "situacao",
                "compatibilidade": "compatibilidade", "centro": "centro",
            }
            requested_sort = text(filters.get("sort"))
            if requested_sort:
                pagination_filters["sort"] = sort_map.get(requested_sort, requested_sort)
            else:
                pagination_filters.update({"sort": "prioridade_peso", "order": "desc"})
        elif page == "recipes":
            rows = _recipe_page_rows(conn, run_id)
            rows = [row for row in rows if _date_in_filters(row["data_emissao"], filters)]
            if filters.get("preferred_rt"):
                rows = [row for row in rows if key(row["emitido_por"]) == key(filters["preferred_rt"])]
            if filters.get("allowed_properties") is not None:
                allowed = {key(value) for value in filters.get("allowed_properties") or []}
                rows = [row for row in rows if key(row.get("nome_propriedade")) in allowed] if allowed else []
        elif page == "stocks":
            rows = _stock_rows(conn, run_id)
            if filters.get("allowed_centers") is not None:
                allowed = {text(value) for value in filters.get("allowed_centers") or []}
                rows = [row for row in rows if text(row.get("centro")) in allowed]
            if filters.get("center"):
                rows = [row for row in rows if key(row["centro"]) == key(filters["center"])]
        elif page == "reports":
            rows = validation_rows(filters=filters)
            rows, pagination = _paginate_rows(rows, filters)
            return {"page": page, "rows": rows, "summary": None, "pagination": pagination}
        elif page == "invoices":
            rows = [dict(row) for row in conn.execute(
                """SELECT e.nf,e.series,e.doc_date,e.center,CASE e.direction WHEN '1' THEN 'Entrada' WHEN '2' THEN 'Saída' ELSE e.direction END direcao,
                COUNT(*) linhas,SUM(e.quantity) quantidade_sap FROM expected_movements e WHERE e.run_id=?""" + expected_where +
                " GROUP BY e.nf,e.series,e.doc_date,e.center,e.direction ORDER BY e.doc_date DESC", [run_id, *expected_params],
            )]
            for row in rows:
                row["quantidade_sap"] = round(row["quantidade_sap"] or 0, 3)
        elif page == "movements":
            rows = [dict(row) for row in conn.execute(
                """SELECT nf,series,CASE lower(movement_type) WHEN 'entrada' THEN 'Entrada' WHEN 'saida' THEN 'Saída' ELSE movement_type END direcao,
                movement_date,product,lot,quantity embalagens,volume volume_embalagem,ABS(quantity*volume) quantidade_total,unit,status,cnpj
                FROM actual_movements WHERE run_id=? ORDER BY movement_date DESC""", (run_id,),
            )]
            center_map = _center_by_cnpj(conn, run_id)
            for row in rows:
                direction_code = _movement_direction(row["direcao"])
                row["direcao"] = "Entrada" if direction_code == "1" else "Saída" if direction_code == "2" else row["direcao"]
                row["centro"] = center_map.get(identifier(row.get("cnpj")), center_map.get("", ""))
            if filters.get("allowed_centers") is not None:
                allowed = {text(value) for value in filters.get("allowed_centers") or []}
                rows = [row for row in rows if text(row.get("centro")) in allowed]
            rows = [row for row in rows if _date_in_filters(row["movement_date"], filters)
                    and _direction_in_filter(row["direcao"], filters)]
        elif page == "analysis":
            rows = [dict(row) for row in conn.execute(
                """SELECT r.status,r.diagnosis,r.confidence,COUNT(*) ocorrencias FROM reconciliations r
                JOIN expected_movements e ON e.id=r.expected_id WHERE r.run_id=?""" + expected_where +
                " GROUP BY r.status,r.diagnosis,r.confidence ORDER BY ocorrencias DESC",
                [run_id, *expected_params],
            )]
        elif page == "materials":
            rows = [dict(row) for row in conn.execute(
                "SELECT e.sap_material material_sap,e.material_key normalizado,COUNT(*) ocorrencias FROM expected_movements e WHERE e.run_id=?" +
                expected_where + " GROUP BY e.sap_material,e.material_key ORDER BY ocorrencias DESC", [run_id, *expected_params],
            )]
        elif page == "lots":
            rows = [dict(row) for row in conn.execute(
                "SELECT e.sap_material material,e.lot lote_sap,e.manufacturer_lot lote_fabricante,COUNT(*) ocorrencias FROM expected_movements e WHERE e.run_id=?" +
                expected_where + " GROUP BY e.sap_material,e.lot,e.manufacturer_lot ORDER BY ocorrencias DESC", [run_id, *expected_params],
            )]
        elif page == "units":
            rows = [dict(row) for row in conn.execute(
                "SELECT e.center centro,e.cnpj,COUNT(*) ocorrencias FROM expected_movements e WHERE e.run_id=?" + expected_where +
                " GROUP BY e.center,e.cnpj ORDER BY ocorrencias DESC", [run_id, *expected_params],
            )]
        elif page == "movement_types":
            rows = [dict(row) for row in conn.execute(
                "SELECT e.direction codigo,CASE e.direction WHEN '1' THEN 'Entrada' WHEN '2' THEN 'Saída' ELSE e.direction END tipo,COUNT(*) ocorrencias FROM expected_movements e WHERE e.run_id=?" +
                expected_where + " GROUP BY e.direction", [run_id, *expected_params],
            )]
        elif page == "units_measure":
            measures = [dict(row) for row in conn.execute(
                "SELECT unit,cnpj FROM actual_movements WHERE run_id=?", (run_id,),
            )]
            if filters.get("allowed_centers") is not None:
                allowed = {text(value) for value in filters.get("allowed_centers") or []}
                center_map = _center_by_cnpj(conn, run_id)
                measures = [
                    row for row in measures
                    if text(center_map.get(identifier(row.get("cnpj")), center_map.get("", ""))) in allowed
                ]
            counts = defaultdict(int)
            for row in measures:
                counts[text(row.get("unit"))] += 1
            rows = [
                {"unidade": measure, "ocorrencias": count}
                for measure, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
            ]
        elif page == "history":
            if filters.get("allowed_centers") is None:
                rows = [dict(row) for row in conn.execute(
                    "SELECT source,source_file,COUNT(*) linhas FROM source_records WHERE run_id=? GROUP BY source,source_file ORDER BY source", (run_id,),
                )]
            else:
                rows = [dict(row) for row in conn.execute(
                    """SELECT s.source,s.source_file,COUNT(*) linhas
                       FROM source_records s
                       JOIN expected_movements e ON e.source_record_id=s.id
                       WHERE s.run_id=?""" + expected_where +
                    " GROUP BY s.source,s.source_file ORDER BY s.source",
                    [run_id, *expected_params],
                )]
        elif page == "logs":
            # audit_log grows without bound: count, sort and slice in SQL
            # instead of loading every row into memory.
            log_where, log_params = "", []
            if filters.get("actor_user_id") is not None:
                log_where, log_params = " WHERE user_id=?", [int(filters["actor_user_id"])]
            rows, pagination = _sql_page(
                conn,
                """SELECT id,user_email usuario,created_at data_hora,action acao,module modulo,
                   entity_type entidade,entity_id identificador,result resultado,justification justificativa
                   FROM audit_log""" + log_where,
                "SELECT COUNT(*) FROM audit_log" + log_where,
                log_params,
                pagination_filters,
                LOG_SORT_COLUMNS,
                default_order="id DESC",
            )
            return {
                "page": page, "rows": rows, "summary": summary,
                "pagination": pagination, "filter_options": filter_options,
            }
        elif page == "rules":
            rows = [
                {"indicador": "Documento", "valor": "NF + série + produto + direção + data; centro quando disponível"},
                {"indicador": "Lote", "valor": "Lote fabricante prioritário"},
                {"indicador": "Quantidade", "valor": "SAP comparado ao valor absoluto de embalagens × volume SISDEV"},
                {"indicador": "Receita", "valor": "Produto e quantidade, emissão em D ou D-1, preferência de RT"},
                {"indicador": "Estoque", "valor": "Centro + produto + lote fabricante + unidade"},
            ]
            configured = [
                {"indicador": row["source_value"], "valor": row["target_value"]}
                for row in conn.execute(
                    "SELECT source_value,target_value FROM reconciliation_mappings "
                    "WHERE mapping_type='reconciliation_rule' AND status='ACTIVE' ORDER BY source_value"
                )
            ]
            if configured:
                rows.extend(configured)
        else:
            rows = [
                {"indicador": "Documentos SAP distintos", "valor": data["total"]},
                {"indicador": "Eficácia", "valor": f"{data['efficacy']}%"},
                {"indicador": "Divergências", "valor": data["statuses"].get("DIVERGENTE", 0)},
            ]
        requested_status = key(filters.get("status"))
        if requested_status and requested_status != "TODOS" and page not in {"pending", "regularization"}:
            rows = [row for row in rows if key(row.get("status") or row.get("situacao")) == requested_status]
        rows, pagination = _paginate_rows(rows, pagination_filters)
        return {
            "page": page, "rows": rows, "summary": summary,
            "pagination": pagination, "filter_options": filter_options,
        }
