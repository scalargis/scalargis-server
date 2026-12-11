import logging
import os
import re
import json
from pathlib import Path
from collections import OrderedDict
import uuid
import base64
import io
from flask import Request, request, send_file, render_template, render_template_string
from flask_restx import abort
from sqlalchemy import text
from werkzeug.wsgi import ClosingIterator
from pyexcel_xls import save_data as save_xls
from pyexcel_io import save_data as save_csv
from reportlab.pdfgen import canvas
from reportlab.lib import colors
from reportlab.lib.utils import ImageReader
from xhtml2pdf import pisa
from PIL import Image as PILImage
import fitz
from shapely import wkt, geometry

import geopandas as gpd
import pandas as pd

from app.database import db
from app.database.schema import db_schema
from app.utils.pdf_layout import get_image
from instance import settings
from app.utils.settings import get_config_value
from app.models.portal import Viewer, PrintGroup, Print
from app.api.v1.portal.dao.app import get_user, filter_print_group, fill_layouts_from_print_group
from app.modules.print.controllers import viewer_generate_pdf, viewer_merge_pdf
from app.utils.geo import getGeometryFromWKT, transformGeom
from app.utils.wms import (calculate_bbox, calculate_bbox_geom, getmap_url)

from app.utils.constants import ROLE_ADMIN


logger = logging.getLogger(__name__)


def parse_ewkt(ewkt):
    """
    Converte EWKT em:
      - geometria Shapely
      - SRID
    """
    if ewkt is None:
        return None, None

    srid = None
    wkt_text = ewkt

    if ewkt.startswith("SRID="):
        srid_part, wkt_text = ewkt.split(";", 1)
        srid = int(srid_part.replace("SRID=", ""))

    return wkt.loads(wkt_text), srid


def table_to_gdf(table):
    geom_field = table.get("geom_field", "geom")

    rows = []
    geoms = []
    srids = []

    for r in table["results"]:
        r = r.copy()

        geom, srid = parse_ewkt(r.pop(geom_field, None))

        rows.append(r)
        geoms.append(geom)
        srids.append(srid)

    df = pd.DataFrame(rows)

    # CRS de origem: usa o primeiro SRID válido encontrado
    source_srid = next((s for s in srids if s is not None), 4326)

    gdf = gpd.GeoDataFrame(
        df,
        geometry=geoms,
        crs=f"EPSG:{source_srid}"
    )

    return gdf


def reproject_gdf(gdf, target_crs):
    """
    Reprojeta apenas se necessário
    """
    if gdf.crs is None:
        gdf.set_crs(target_crs, inplace=True)
        return gdf

    if str(gdf.crs).lower() != str(target_crs).lower():
        return gdf.to_crs(target_crs)

    return gdf


def build_geopackage(json_payload, filename, target_crs="EPSG:4326"):
    """
    Cria GeoPackage com reprojeção automática
    """
    for table in json_payload:

        if not table.get("results"):
            continue

        layer_name = table.get("table_output", None) or table["table"]

        gdf = table_to_gdf(table)

        # 🔁 conversão CRS
        gdf = reproject_gdf(gdf, target_crs)

        gdf.to_file(
            filename,
            layer=layer_name,
            driver="GPKG"
            )


def get_localized_value_as_text(value, lang="default"):
    if not value:
        return ''
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        if value.get(lang):
            return value[lang]
        elif value.get('default'):
            return value['default']

    return ''


def converter_field(obj, field, lang=None):
    if isinstance(obj, dict):
        return {
            k: get_localized_value_as_text(v, lang) if k == field else converter_field(v, field)
            for k, v in obj.items()
        }
    elif isinstance(obj, list):
        return [converter_field(item, field) for item in obj]
    else:
        return obj


def get_intersect_results(config_code, geom_wkt, geom_srid, buffer, buffer_srid, out_srid):

    iewkt = "SRID={0};{1}".format(geom_srid or 4326, geom_wkt)
    outsrid = out_srid or 4326
    ibuffer = buffer or 0
    ibuffer_srid = buffer_srid or 3857

    # get layers def
    sql = "select * from {0}.site_settings where code = :code".format(db_schema)
    result = db.session.execute(text(sql), {"code": config_code or 'config_intersect'}).fetchall()
    layers = []
    if len(result) > 0:
        layers = result[0].setting_value

    # parse confrontation config to json object
    json_cfg = json.loads(layers)

    record = None

    _function = json_cfg.get('function','intersects_layers')

    if json_cfg.get('bind_key', None):
        _bind_key = json_cfg.get('bind_key')
        _bind_schema = json_cfg.get('bind_schema', db_schema)

        sql = "select * from {0}.{1}(:layers, :ewkt, :outsrid, :buffer, :buffer_srid)".format(_bind_schema, _function)
        params = {"layers": layers, "ewkt": iewkt, "outsrid": outsrid, "buffer": ibuffer, "buffer_srid": ibuffer_srid}

        engine = db.get_engine(_bind_key)
        with engine.begin() as conn:  # faz commit automático
            result = conn.execute(text(sql), params).fetchall()
    else:
        sql = "select * from {0}.{1}(:layers, :ewkt, :outsrid, :buffer, :buffer_srid)".format(db_schema, _function)
        params = {"layers": layers, "ewkt": iewkt, "outsrid": outsrid, "buffer": ibuffer, "buffer_srid": ibuffer_srid}
        result = db.session.execute(text(sql), params).fetchall()

    if len(result) > 0:
        record = getattr(result[0], _function)

    # Filter empty layers
    record_filtered = OrderedDict()
    record_filtered['groups'] = record.get('groups', [])
    record_filtered['layers'] = []
    record_filtered['output_geom'] = record['output_geom']

    for row in record['layers']:
        if len(row['results']):
            record_filtered['layers'].append(row)

    if 'title' in json_cfg:
        record_filtered['title'] = json_cfg['title']

    if 'description' in json_cfg:
        record_filtered['description'] = json_cfg['description']

    if 'pdf_template' in json_cfg:
        record_filtered['pdf_template'] = json_cfg['pdf_template']

    if 'pdf_template_code' in json_cfg:
        record_filtered['pdf_template_code'] = json_cfg['pdf_template_code']

    if 'maps' in json_cfg:
        record_filtered['maps'] = json_cfg['maps']

    if 'attachments' in json_cfg:
        record_filtered['attachments'] = json_cfg['attachments']

    return record_filtered


def _unique_name(name, taken, limit=None):
    """Returns a name that is not in taken, cut in the middle to the limit."""
    used = {t.lower() for t in taken}
    number = 1
    while True:
        suffix = '' if number == 1 else '_{0}'.format(number)
        base = name
        room = limit - len(suffix) if limit else None
        if room and len(base) > room:
            tail = room // 2
            base = base[:room - tail - 1] + '…' + base[-tail:]
        candidate = base + suffix
        if candidate.lower() not in used:
            return candidate
        number += 1


def _xls_sheets(data):
    """Returns the sheets with names that Excel accepts."""
    sheets = OrderedDict()
    for name, rows in data.items():
        clean = re.sub(r"[\[\]:\\/?*\x00]", '', name).strip("'") or 'Folha'
        sheets[_unique_name(clean, sheets, 31)] = rows
    return sheets


def export_intersect_results(record, out_format, geom_wkt=None, geom_srid=4326, out_srid=4326):

    normalized_record = converter_field(record, "title")

    # Build tabular data
    data = OrderedDict()

    if 'description' in record:
        data['Descricao'] = []
        data['Descricao'].append([record['description']])

    data['Resultados'] = []
    data['Resultados'].append(['Grupo', 'Título', 'Área', 'Comprimento', '%', 'Campos'])
    for row in normalized_record['layers']:
        records = []
        group = row.get("title_alias", "").replace(" ", "") if row.get('title_alias') else row.get("title", "").replace(" ", "")
        column_names = ['Grupo', 'Título']
        column_names.append('Área')
        column_names.append('Comprimento')
        column_names.append('%')

        for field in row['fields']:
            column_names.append(field['alias'])

        records.append(column_names)

        group_name = row['group']
        group_item = next((g for g in normalized_record.get('groups', []) if g['name'] == group_name), None)
        group_title = group_item.get('title', '') if group_item else ''

        for item in row['results']:
            l = []
            #l.append(row['group'])
            l.append(group_title or row['group'])
            l.append(row['title'])
            l.append(round(item['area'], 3))
            l.append(round(item['length'], 3))
            l.append(round(item['percent'], 3))
            for field in row['fields']:
                l.append(item[field['field']])
            records.append(l)

            # Build main result
            rl = []
            #rl.append(row['group'])
            rl.append(group_title or row['group'])
            rl.append(row['title'])
            rl.append(round(item['area'], 3))
            rl.append(round(item['length'], 3))
            rl.append(round(item['percent'], 3))

            # Build row summary
            summary = []
            joiner = " | "
            if 'fields_report' in row:
                for rfield in row['fields_report']:
                    summary.append(item[rfield])
            else:
                for rfield in row['fields']:
                    summary.append(item[rfield['field']])

            rl.append(joiner.join(str(elem) for elem in summary))
            data['Resultados'].append(rl)

        data[_unique_name(group, data)] = records

    made_files = []
    try:
        return _write_and_send_export(record, out_format, data, made_files, out_srid)
    except Exception:
        _remove_files(made_files)
        raise


def _remove_files(paths):
    """Deletes the files of a list and logs the ones that cannot be deleted."""
    for path in paths:
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError as err:
            logger.warning("Could not delete export file %s: %s", path, err)


def _send_and_remove(path, download_name, made_files):
    """Sends a file and deletes the files of the export when the response closes."""
    response = send_file(path, download_name=download_name)
    response.response = ClosingIterator(response.response, [lambda: _remove_files(made_files)])
    return response


def _write_and_send_export(record, out_format, data, made_files, out_srid):
    """Writes the export of an intersect result to a new file in tmp and sends it."""
    base_name = "intersect_layers"
    extension = 'csvz' if out_format not in ('xls', 'pdf', 'gpkg') else out_format
    file_name = "{0}-{1}.{2}".format(base_name, uuid.uuid4(), extension)
    filename = os.path.join(settings.APP_TMP_DIR, file_name)
    made_files.append(filename)

    # Send XLS file
    if out_format == 'xls':
        save_xls(filename, _xls_sheets(data))
        return _send_and_remove(filename, base_name + ".xls", made_files)
    # Send PDF file
    if out_format == 'pdf':
        if create_pdf_intersect_results(record, filename):
            prints_filename = create_intersect_attachments(record, file_name, made_files)
            return _send_and_remove(prints_filename or filename, base_name + ".pdf", made_files)
        abort(500, custom='value')
    # Send GeoPackage file
    elif out_format == 'gpkg':
        _layers = record.get("layers", [])
        if record.get("output_geom", None):
            _layers.append({
                "geom_field": "geom",
                "group": "GEOMETRIA",
                "group_title": "Geometria de análise",
                "title": "Geometria de análise",
                "table": "_geometria_analise",
                "fields": [],
                "results": [
                    { "geom": record.get("output_geom")}
                ]
            })
        build_geopackage(
            json_payload=_layers,
            filename=filename,
            target_crs="EPSG:{0}".format(out_srid)
        )
        return _send_and_remove(filename, base_name + ".gpkg", made_files)
    # Send CSV file
    else:
        save_csv(filename, data)
        return _send_and_remove(filename, base_name + ".zip", made_files)


def _format_number(value):
    """Format a numeric result value with 2 decimals, tolerating None/non-numeric."""
    try:
        return '{0:.2f}'.format(float(value))
    except (TypeError, ValueError):
        return '' if value is None else str(value)


def build_simple_intersect_pdf(record, filename):
    """Fallback PDF for the intersect export.

    Used when the config has no print map/template configured (no `maps`,
    `pdf_template` or `pdf_template_code`), so the templated/map-image path in
    `create_pdf_intersect_results` cannot run. Builds a plain, self-contained
    tabular PDF straight from the result groups/layers/fields, reusing exactly
    the same fields the csv/xls exports emit: each field's alias as the column
    header, plus Area / Comprimento / Percentagem per intersection row.
    Rendered with ReportLab Platypus (already a project dependency).
    """
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.units import mm
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle('IntersectTitle', parent=styles['Title'], fontSize=16, alignment=1)
    group_style = ParagraphStyle('IntersectGroup', parent=styles['Heading1'], fontSize=13)
    layer_style = ParagraphStyle('IntersectLayer', parent=styles['Heading2'], fontSize=11)
    cell_style = ParagraphStyle('IntersectCell', parent=styles['Normal'], fontSize=8, leading=10)
    header_style = ParagraphStyle('IntersectHeaderCell', parent=styles['Normal'], fontSize=8,
                                  leading=10, textColor=colors.white)

    doc = SimpleDocTemplate(filename, pagesize=landscape(A4),
                            leftMargin=15 * mm, rightMargin=15 * mm,
                            topMargin=15 * mm, bottomMargin=15 * mm)
    avail_width = doc.width

    elements = []

    report_title = get_localized_value_as_text(record.get('title')) or "Relatório de Interseção de Temas"
    elements.append(Paragraph(report_title, title_style))
    elements.append(Spacer(1, 6 * mm))

    description = get_localized_value_as_text(record.get('description'))
    if description:
        elements.append(Paragraph(description, styles['Normal']))
        elements.append(Spacer(1, 4 * mm))

    layers = record.get('layers', []) or []
    groups = record.get('groups', []) or []

    def render_layer(layer):
        fields = layer.get('fields', []) or []
        results = layer.get('results', []) or []
        if not results:
            return

        layer_title = get_localized_value_as_text(layer.get('title_alias') or layer.get('title'))
        if layer_title:
            elements.append(Paragraph(layer_title, layer_style))

        header = [Paragraph(str(f.get('alias') or f.get('title') or f.get('field') or ''), header_style)
                  for f in fields]
        header.append(Paragraph('Área (m2)', header_style))
        header.append(Paragraph('Comprimento (m)', header_style))
        header.append(Paragraph('Percentagem (%)', header_style))

        table_data = [header]
        for item in results:
            row = []
            for f in fields:
                val = item.get(f.get('field'))
                row.append(Paragraph('' if val is None else str(val), cell_style))
            row.append(Paragraph(_format_number(item.get('area')), cell_style))
            row.append(Paragraph(_format_number(item.get('length')), cell_style))
            row.append(Paragraph(_format_number(item.get('percent')), cell_style))
            table_data.append(row)

        ncols = len(fields) + 3
        col_widths = [avail_width / ncols] * ncols
        table = Table(table_data, colWidths=col_widths, repeatRows=1)
        table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.grey),
            ('GRID', (0, 0), (-1, -1), 0.5, colors.black),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('LEFTPADDING', (0, 0), (-1, -1), 3),
            ('RIGHTPADDING', (0, 0), (-1, -1), 3),
            ('TOPPADDING', (0, 0), (-1, -1), 2),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
        ]))
        elements.append(table)
        elements.append(Spacer(1, 6 * mm))

    header_count = len(elements)

    if groups:
        for group in groups:
            group_name = group.get('name') if isinstance(group, dict) else group
            group_title = get_localized_value_as_text(group.get('title') if isinstance(group, dict) else None) \
                or (group_name or '')
            group_layers = [l for l in layers if l.get('group') == group_name and l.get('results')]
            if not group_layers:
                continue
            elements.append(Paragraph(group_title, group_style))
            elements.append(Spacer(1, 2 * mm))
            for layer in group_layers:
                render_layer(layer)
    else:
        for layer in layers:
            render_layer(layer)

    if len(elements) == header_count:
        elements.append(Paragraph("Sem resultados de interseção.", styles['Normal']))

    doc.build(elements)

    return True


def create_pdf_intersect_results(record, filename):
    # No print map/template configured (e.g. the base IntersectLayers deploys): the
    # templated + map-image path below cannot run, so fall back to a plain tabular PDF
    # built straight from the results. When a print map/template IS configured (e.g.
    # MapasPT) the existing templated path stays intact.
    if not (record.get('maps') or record.get('pdf_template') or record.get('pdf_template_code')):
        return build_simple_intersect_pdf(record, filename)

    # enable logging
    pisa.showLogging()

    template_file = record.get('pdf_template', 'intersect_pdf_report.html')

    output_geom = record.get('output_geom', None)

    if output_geom:
        maps = record.get('maps', [])

        for map in maps:
            img_str, img_width, img_height, bbox, scale = create_map_image(output_geom, map)
            if img_str:
                map_id = map.get('id', 'map')
                record[f'{map_id}_source'] = 'data:image/png;base64, {0}'.format(img_str)
                record[f'{map_id}_width'] = img_width
                record[f'{map_id}_height'] = img_height
                record[f'{map_id}_extent'] = bbox
                record[f'{map_id}_scale'] = scale

    if record.get('pdf_template_code'):
        template_html = get_config_value(record.get('pdf_template_code'))
        if template_html:
            html_source = render_template_string(template_html, data=record)
        else:
            html_source = render_template(template_file, data=record)
    else:
        html_source = render_template(template_file, data=record)

    with open(filename, "w+b") as result_file:
        # convert HTML to PDF
        pisa_status = pisa.CreatePDF(
            html_source,  # page data
            dest=result_file,  # destination file
        )

        # Check for errors
        if pisa_status.err:
            print("An error occurred!")
            return False

    return True


def create_map_image(geom_ewkt, map_config):
    geom_srid = geom_ewkt.split(';')[0].split('=')[1]
    geom_wkt = geom_ewkt.split(';')[1]

    geom = getGeometryFromWKT(geom_wkt)

    out_srid = map_config.get('srid', geom_srid)

    geom = transformGeom(geom, f'EPSG:{geom_srid}', f'EPSG:{out_srid}')

    img_width = map_config.get('width')
    img_height = map_config.get('height')

    width = img_width #* mm
    height = img_height #* mm

    center = geom.centroid

    bbox, scale = calculate_bbox_geom(geom, width, height)

    if map_config.get('scale', None):
        scale = map_config.get('scale')
    elif not scale:
        scale = map_config.get('point_scale', 1000)

    bbox = calculate_bbox(scale, center.x, center.y, img_width, img_height)

    geom_wkt = str(geom)

    layers = map_config.get('layers', [])

    filepath = os.path.join(settings.APP_TMP_DIR, str(uuid.uuid4()) + ".pdf")
    try:
        img_str, map_extent = _draw_map_image(filepath, layers, bbox, width, height, geom, geom_wkt, out_srid,
                                              scale, center, map_config.get('style'))
    finally:
        _remove_files([filepath])

    return img_str, img_width, img_height, map_extent, scale


def _draw_map_image(filepath, layers, bbox, width, height, geom, geom_wkt, out_srid, scale, center, style):
    """Draws the map layers and the geometry to a PDF file and returns it as a base64 PNG with its extent."""
    img_str = None

    can = canvas.Canvas(filepath, pagesize=(width, height))

    map_extent = bbox

    for layer in layers:
        try:
            _url = layer.get('url')
            _version = layer.get('version')
            _layers = layer.get('layers')
            _styles = layer.get('styles')
            _transparent = layer.get('transparent', True)
            _format = layer.get('format')

            url, extent = getmap_url(_url, _layers, bbox, width, height, geom_wkt, out_srid,
                                     scale, version=_version, format=_format, styles=_styles, transparent=_transparent)

            map_extent = extent

            img = get_image(url)

            can.drawImage(img, 0, 0, width=width, height=height, mask='auto')
        except Exception as err:
            logger.warning(err)

    draw_geometry(can, scale, center.x, center.y, width, height, 0, 0, geom, style)

    can.showPage()

    can.save()

    doc = fitz.open(filepath)
    try:
        for page in doc:
            pix = page.get_pixmap()  # render page to an image

            img = PILImage.frombytes("RGB", [pix.width, pix.height], pix.samples)

            buffered = io.BytesIO()
            img.save(buffered, format="PNG")
            img_str = base64.b64encode(buffered.getvalue()).decode("utf-8")
    finally:
        doc.close()

    return img_str, map_extent


DEFAULT_GEOM_STYLE = {
    "vertice_size": 0.5,
    "point_size": 2,
    "point_stroke_color": [0.8, 0, 0, 0.1],
    "point_fill_color": [0.8, 0, 0, 1],
    "line_width": 3,
    "line_color": [0.8, 0, 0, 1],
    "line_dash": False,
    "line_vertice": False,
    "polygon_stroke_width": 3,
    "polygon_stroke_color": [0.85, 0, 0, 1],
    "polygon_stroke_dash": False,
    "polygon_vertice": False,
    "polygon_fill_color": [150, 150, 150, 0],
}


def draw_geometry(canvas, scale, mapcenter_x, mapcenter_y, width, height, ll_x, ll_y, geom, style,
                  draw_centroid=False, unit_factor=1):
    style = {**DEFAULT_GEOM_STYLE, **(style or {})}
    vertice_size = style["vertice_size"]
    point_size = style["point_size"]
    point_stroke_color = style["point_stroke_color"]
    point_fill_color = style["point_fill_color"]
    line_width = style["line_width"]
    line_color = style["line_color"]
    line_dash = style["line_dash"]
    line_vertice = style["line_vertice"]
    polygon_stroke_width = style["polygon_stroke_width"]
    polygon_stroke_color = style["polygon_stroke_color"]
    polygon_stroke_dash = style["polygon_stroke_dash"]
    polygon_vertice = style["polygon_vertice"]
    polygon_fill_color = style["polygon_fill_color"]

    mm = unit_factor

    xmin, ymin, xmax, ymax = calculate_bbox(scale, mapcenter_x, mapcenter_y, width, height)
    xfactor = abs(xmax - xmin) / width
    yfactor = abs(ymax - ymin) / height

    geoms = []
    if geom.geom_type == 'GeometryCollection':
        for gm in geom.geoms:
            geoms.append(gm)
    else:
        geoms.append(geom)

    for gm in geoms:
        if draw_centroid:
            gm = gm.centroid

        canvas.saveState()
        canvas.translate(ll_x * mm, ll_y * mm)

        if gm.geom_type == 'Point' or gm.geom_type == 'MultiPoint':
            my_stroke = colors.Color(point_stroke_color[0], point_stroke_color[1], point_stroke_color[2],
                                     point_stroke_color[3])
            canvas.setStrokeColor(my_stroke)
            myfill = colors.Color(point_fill_color[0], point_fill_color[1], point_fill_color[2], point_fill_color[3])
            canvas.setFillColor(myfill)

            if gm.geom_type == 'Point':
                gm = geometry.MultiPoint([gm])

            for i in range(len(gm.geoms)):
                #logger.debug(gm.geoms[i])
                x = (gm.geoms[i].x - xmin) / xfactor
                y = (gm.geoms[i].y - ymin) / yfactor
                canvas.circle(x * mm, y * mm, point_size * mm, fill=1)

        elif gm.geom_type == 'LineString' or gm.geom_type == 'MultiLineString':
            my_stroke = colors.Color(line_color[0], line_color[1], line_color[2], line_color[3])
            canvas.setStrokeColor(my_stroke)

            if gm.geom_type == 'LineString':
                gm = geometry.MultiLineString([gm])

            for i in range(len(gm.geoms)):
                #logger.debug(gm.geoms[i])
                path = canvas.beginPath()
                ox = (float(gm.geoms[i].coords[0][0]) - xmin) / xfactor
                oy = (float(gm.geoms[i].coords[0][1]) - ymin) / yfactor
                path.moveTo(ox * mm, oy * mm)
                for p in gm.geoms[i].coords:
                    x = (p[0] - xmin) / xfactor
                    y = (p[1] - ymin) / yfactor
                    if line_vertice:
                        canvas.circle(x * mm, y * mm, vertice_size * mm, fill=0)
                    path.lineTo(x * mm, y * mm)
                canvas.setLineWidth(line_width)
                if line_dash:
                    canvas.setDash(6, 3)
                canvas.drawPath(path, stroke=1, fill=0)

        elif gm.geom_type == 'Polygon' or gm.geom_type == 'MultiPolygon':
            my_stroke = colors.Color(polygon_stroke_color[0], polygon_stroke_color[1], polygon_stroke_color[2],
                                     polygon_stroke_color[3])
            canvas.setStrokeColor(my_stroke)
            myfill = colors.Color(polygon_fill_color[0], polygon_fill_color[1], polygon_fill_color[2],
                                  polygon_fill_color[3])
            canvas.setFillColor(myfill)

            if gm.geom_type == 'Polygon':
                gm = geometry.MultiPolygon([gm])

            if polygon_stroke_dash:
                canvas.setDash(6, 3)
            canvas.setLineWidth(polygon_stroke_width)

            def draw_geom_ring(ring):
                #logger.debug(ring)
                path = canvas.beginPath()
                start_x = (float(ring.coords[0][0]) - xmin) / xfactor
                start_y = (float(ring.coords[0][1]) - ymin) / xfactor
                path.moveTo(start_x * mm, start_y * mm)
                for p in ring.coords:
                    x = (p[0] - xmin) / xfactor
                    y = (p[1] - ymin) / yfactor
                    if polygon_vertice:
                        canvas.circle(x * mm, y * mm, vertice_size * mm, fill=0)
                    path.lineTo(x * mm, y * mm)
                canvas.drawPath(path, stroke=1, fill=1)

            for i in range(len(gm.geoms)): # draw exterior rings
                draw_geom_ring(gm.geoms[i].exterior)
                for ii in range(len(gm.geoms[i].interiors)):  # draw interior rings
                    draw_geom_ring(gm.geoms[i].interiors[ii])

        else:
            logger.warning("Bad geom type")

        canvas.restoreState()


def create_intersect_attachments(record, filename, made_files=None):
    if made_files is None:
        made_files = []

    viewer_id = None
    if request.args.get('viewerId', None):
        viewer_id = request.args.get('viewerId', None)
    else:
        viewer_id = request.json.get('viewerId', None) if request.json else None

    if viewer_id is None:
        return None

    viewer_id =int(viewer_id)

    geom_ewkt = record.get('output_geom', None)
    if geom_ewkt is None:
        return None

    geom_srid = int(geom_ewkt.split(';')[0].split('=')[1])
    geom_wkt = geom_ewkt.split(';')[1]

    user = get_user(request)

    viewer = db.session.query(Viewer).filter(Viewer.id == viewer_id).one_or_none()

    attachments = record.get("attachments", [])

    if len(attachments) == 0:
        return None

    files = []

    for att in attachments:
        attach_type = att.get('type', '').lower()
        if attach_type == 'print':
            print_id = att.get("id", None)

            if print_id is None:
                continue

            prt = db.session.query(Print).filter(Print.id == print_id).one_or_none()

            if prt is None:
                continue

            print_code = prt.code

            geom = getGeometryFromWKT(geom_wkt)

            out_srid = prt.srid or geom_srid

            geom = transformGeom(geom, f'EPSG:{geom_srid}', f'EPSG:{out_srid}')

            out_geom_wkt = str(geom)

            data = {
                "viewerId": viewer_id,
                "printId": print_id,
                "srid": out_srid,
                "layout": "A4|Retrato",
                "formFields": {},
                "geomWKT[]": out_geom_wkt
            }

            req = Request.from_values(data=data, method="POST")

            print_obj = viewer_generate_pdf(print_code, user, request=req)

            if print_obj is not None and print_obj.get('Success', False):
                prt_filename = print_obj.get('Data').get('filename')
                made_files.append(os.path.join(settings.APP_TMP_DIR, prt_filename))
                files.append(prt_filename)
            else:
                logger.warning("Attachments: could not generate print attachment (id: {0})".format(print_id))

        elif attach_type == "printgroup":
            group_id = att.get("id", None)

            if group_id is None:
                continue

            group = db.session.query(PrintGroup).filter(PrintGroup.id == group_id).one_or_none()

            if group is None:
                logger.warning("Attachments: print group not found (id: {0})".format(group_id))
                continue

            geom = getGeometryFromWKT(geom_wkt)
            group_cfg = filter_print_group(viewer, group, geom, geom_srid, [ROLE_ADMIN],
                                           group.show_all_prints or False)

            if not group_cfg:
                logger.warning("Attachments: print group has no print for the geometry (id: {0})".format(group_id))
                continue

            #-- Layouts --#
            groups_layouts = []
            for l in group.layouts:
                groups_layouts.append({'id': l.id, 'format': l.format, 'orientation': l.orientation})

            prints_layouts = []
            fill_layouts_from_print_group(group, prints_layouts)

            group_cfg['layouts'] = {'group': groups_layouts, 'prints': prints_layouts}
            # -- End Layouts --#

            for p in group_cfg.get('prints'):
                group_id = group_cfg.get('id')
                print_id = p.get('id')
                print_code = p.get('code')

                geom = getGeometryFromWKT(geom_wkt)

                out_srid = p.get('srid', geom_srid)

                geom = transformGeom(geom, f'EPSG:{geom_srid}', f'EPSG:{out_srid}')

                out_geom_wkt = str(geom)

                data = {
                    "viewerId": viewer_id,
                    "printId": print_id,
                    "groupId": group_id,
                    "srid": out_srid,
                    "layout": "A4|Retrato",
                    "formFields": {},
                    "geomWKT[]": out_geom_wkt
                }

                req = Request.from_values(data=data, method="POST")

                print_obj = viewer_generate_pdf(print_code, user, request=req)

                if print_obj is not None and print_obj.get('Success', False):
                    prt_filename = print_obj.get('Data').get('filename')
                    made_files.append(os.path.join(settings.APP_TMP_DIR, prt_filename))
                    files.append(prt_filename)
                else:
                    logger.warning("Attachments: could not generate print group attachment (id: {0})".format(group_id))

        elif attach_type == 'file':
            att_filepath = att.get('filepath', None)
            if not att_filepath:
                logger.warning("Attachments: filepath not defined")
                continue
            if not os.path.exists(att_filepath):
                logger.warning("Attachments filepath does not exists ({0})".format(att_filepath))
                continue
            files.append(att_filepath)

    if len(files) > 0:
        files.insert(0, filename)
        data = {
            "viewerId": viewer_id,
            "files": files
        }
        req = Request.from_values(headers={'Content-Type': 'application/json'}, data=json.dumps(data), method="POST")

        resp = viewer_merge_pdf(user, request=req, trusted_paths=True)

        if resp and resp.get('Success'):
            final_filename = resp.get('Data', {}).get('filename', None)
            if final_filename:
                final_path = os.path.join(settings.APP_TMP_DIR, final_filename)
                made_files.append(final_path)
                return final_path

    return None
