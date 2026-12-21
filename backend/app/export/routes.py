"""Owner-only downloads of finite, explicitly selected records."""

import csv
from io import StringIO
import json
import re
from string import punctuation
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from sqlalchemy.orm import Session

from app.analytics.service import build_report
from app.export.service import COLLECTIONS, collection_page, owner_zone
from app.knowledge.routes import session_for_request
from app.knowledge.service import acquire_core_lock
from app.scheduling.calendar import local_dates
from app.scheduling.schemas import LocalDate
from app.security import configured_secret_redactor, owner_execution


DOWNLOAD_HEADERS = {'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'}


class ExportRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                return await handle(request)
            except RequestValidationError:
                return JSONResponse({'detail': 'Invalid export query parameters'}, status_code=422,
                                    headers=DOWNLOAD_HEADERS)

        return handler


router = APIRouter(prefix='/api/export', tags=['export'], dependencies=[Depends(owner_execution)],
                   route_class=ExportRoute)
FORMATS = {'json': ('json', 'application/json'), 'csv': ('csv', 'text/csv'),
           'markdown': ('md', 'text/markdown')}
MAX_BYTES = 2 * 1024 * 1024
MAX_OFFSET = 100_000
_FORMULA_START = re.compile(r'^[\s\ufeff\u200b]*[=+\-@＝＋－＠]')


def _metrics(value, path=''):
    if isinstance(value, (dict, list)) and value:
        children = value.items() if isinstance(value, dict) else enumerate(value)
        for key, child in children:
            yield from _metrics(child, f'{path}.{key}' if path else str(key))
    else:
        yield {'metric': path, 'value': value}


def _cell(value):
    if value is None:
        return ''
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _csv_cell(value):
    cell = _cell(value)
    if isinstance(value, str) and cell and (
        cell[0] in '\t\r\n' or _FORMULA_START.match(cell)
    ):
        return "'" + cell
    return cell


_MARKDOWN_ESCAPES = str.maketrans({character: f'&#{ord(character)};' for character in punctuation + '\t\r\n'})


def _tabular(dataset, columns, rows, format):
    if format == 'csv':
        output = StringIO(newline='')
        writer = csv.writer(output)
        writer.writerow(columns)
        writer.writerows([_csv_cell(row.get(column)) for column in columns] for row in rows)
        return output.getvalue()

    def line(values):
        return '| ' + ' | '.join(values) + ' |'

    lines = [f'# {dataset.title()}', '', line(columns), line(['---'] * len(columns))]
    lines.extend(line(_cell(row.get(column)).translate(_MARKDOWN_ESCAPES) for column in columns) for row in rows)
    return '\n'.join(lines) + '\n'


@router.get('/{dataset}')
def export(dataset: str, session: Annotated[Session, Depends(session_for_request)],
           format: str = 'json', start_date: LocalDate | None = None, end_date: LocalDate | None = None,
           limit: Annotated[int | None, Query(ge=1, le=200)] = None,
           offset: Annotated[int | None, Query(ge=0, le=MAX_OFFSET)] = None) -> Response:
    if dataset not in COLLECTIONS and dataset != 'analytics':
        raise HTTPException(404, 'Unknown export dataset')
    if format not in FORMATS:
        raise HTTPException(422, 'Use json, csv, or markdown')
    if start_date is not None and end_date is not None:
        days = local_dates(start_date, end_date)
    elif dataset == 'tasks' and start_date is None and end_date is None:
        days = []
    else:
        raise HTTPException(422, 'Supply start_date and end_date')
    if dataset == 'analytics' and (limit is not None or offset is not None):
        raise HTTPException(422, 'Analytics returns one report without pagination')

    acquire_core_lock(session, shared=True)
    clean = configured_secret_redactor()
    extension, mime = FORMATS[format]
    headers = DOWNLOAD_HEADERS | {'Content-Disposition': f'attachment; filename="lifeos-{dataset}.{extension}"'}
    if dataset == 'analytics':
        payload = clean(build_report(session, start_date=days[0], end_date=days[-1]))
        columns, rows = ('metric', 'value'), _metrics(payload)
    else:
        zone = owner_zone(session)
        page_size, page_at = limit or 50, offset or 0
        columns, selected, has_more = collection_page(session, dataset, days, zone, limit=page_size, offset=page_at)
        rows = clean(selected)
        payload = {'dataset': dataset, 'timezone': clean(zone.key), 'rows': rows}
        if has_more and page_at + page_size <= MAX_OFFSET:
            headers['X-Next-Offset'] = str(page_at + page_size)

    body = (json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(',', ':')) if format == 'json'
            else _tabular(dataset, columns, rows, format)).encode('utf-8')
    if len(body) > MAX_BYTES:
        raise HTTPException(413, 'Export exceeds 2 MiB. Use a smaller page or date range.')
    return Response(content=body, media_type=mime, headers=headers)
