import csv
import io
import json
import re
import zipfile
from datetime import datetime
from xml.etree import ElementTree as ET

from reports import ReportLimitExceeded


def export_report(report, source, format, form_id=""):
    if source == "chats":
        columns = ["thread_id", "chat_id", "customer_id", "group_name", "agent_name", "created_at", "closed_at",
                   "customer_messages", "agent_messages", "first_response_seconds", "duration_seconds",
                   "missed", "available_at_start", "tags"]
        rows = report["rows"]
    elif source == "tags":
        columns = ["thread_id", "chat_id", "group_name", "created_at", "tag"]
        rows = [{**row, "tag": tag} for row in report["rows"] for tag in row["tags"]]
    elif source == "forms":
        columns = ["form_id", "thread_id", "chat_id", "group_name", "created_at", "question", "answer"]
        rows = [row for row in report["form_rows"] if not form_id or row["form_id"] == form_id]
    elif source == "activity":
        columns = ["date", "id", "name", "state", "start", "end", "duration_seconds"]
        rows = [{**segment, "date": day["date"], "id": agent["id"], "name": agent["name"],
                 "duration_seconds": (datetime.fromisoformat(segment["end"]) - datetime.fromisoformat(segment["start"])).total_seconds()}
                for day in report["status_activity"]["days"] for agent in day["agents"] for segment in agent["segments"]]
    else:
        raise ValueError("Sumber ekspor tidak didukung")
    if len(rows) > 100000:
        raise ReportLimitExceeded("Ekspor melebihi 100.000 baris. Persempit periode/filter.")
    values = [[json.dumps(row.get(key), ensure_ascii=False) if isinstance(row.get(key), list) else row.get(key)
               for key in columns] for row in rows]
    if format == "csv":
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)
        writer.writerow(columns)
        for row in values:
            writer.writerow("'" + value if isinstance(value, str) and re.match(r"^\s*[=+\-@]|^[\t\r\n]", value)
                            else value for value in row)
        return stream.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8"
    if format != "xlsx":
        raise ValueError("Format ekspor tidak didukung")
    return spreadsheet([columns, *values]), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def spreadsheet(rows):
    namespace = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    sheet = ET.Element("worksheet", xmlns=namespace)
    body = ET.SubElement(sheet, "sheetData")
    for index, values in enumerate(rows, 1):
        row = ET.SubElement(body, "row", r=str(index))
        for value in values:
            if value is None:
                ET.SubElement(row, "c")
            elif isinstance(value, bool):
                cell = ET.SubElement(row, "c", t="b")
                ET.SubElement(cell, "v").text = str(int(value))
            elif isinstance(value, (int, float)):
                cell = ET.SubElement(row, "c", t="n")
                ET.SubElement(cell, "v").text = str(value)
            else:
                cell = ET.SubElement(row, "c", t="inlineStr")
                text = re.sub(r"_x[0-9A-Fa-f]{4}_", lambda match: "_x005F_" + match[0][1:], str(value))
                text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]",
                              lambda match: f"_x{ord(match[0]):04X}_", text)
                ET.SubElement(ET.SubElement(cell, "is"), "t",
                              {"{http://www.w3.org/XML/1998/namespace}space": "preserve"}).text = text
    parts = {
        "[Content_Types].xml": (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '</Types>'),
        "_rels/.rels": (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>'),
        "xl/workbook.xml": (
            f'<workbook xmlns="{namespace}" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Report" sheetId="1" r:id="rId1"/></sheets></workbook>'),
        "xl/_rels/workbook.xml.rels": (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            '</Relationships>'),
        "xl/worksheets/sheet1.xml": ET.tostring(sheet, encoding="utf-8", xml_declaration=True),
    }
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, content in parts.items():
            archive.writestr(path, content)
    return output.getvalue()
