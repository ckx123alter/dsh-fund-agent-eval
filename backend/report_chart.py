"""Embed native Word charts with editable worksheet data."""
from io import BytesIO

from docx.opc.constants import CONTENT_TYPE as CT, RELATIONSHIP_TYPE as RT
from docx.opc.part import Part
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT
from docx.oxml import OxmlElement
from docx.oxml.ns import nsmap, qn
from docx.shared import Inches, Pt, RGBColor
from lxml import etree
from openpyxl import Workbook
from openpyxl.chart import BarChart, DoughnutChart
from openpyxl.chart.data_source import AxDataSource, NumData, NumDataSource, NumRef, NumVal, StrData, StrRef, StrVal
from openpyxl.chart.label import DataLabelList
from openpyxl.chart.layout import Layout, ManualLayout
from openpyxl.chart.shapes import GraphicalProperties
from openpyxl.chart.series import DataPoint, Series
from openpyxl.drawing.text import CharacterProperties, Font


STAGE_COLORS = {"工具调用": "477DAF", "意图理解": "8775AA", "任务规划": "CA7454",
                "数据查询": "237D80", "结果生成": "C5973E", "待核": "87959B"}


def add_bar_chart(document, points, unit, *, percent=False):
    number_format = "0.0%" if percent else "0"
    chart = BarChart()
    chart.type = "bar"
    chart.legend = None
    chart.roundedCorners = False
    chart.x_axis.delete = False
    chart.x_axis.tickLblPos = "low"
    chart.y_axis.delete = False
    chart.y_axis.tickLblPos = "none"
    chart.y_axis.majorGridlines = None
    chart.y_axis.scaling.min = 0
    if percent:
        # The last tick is 100%; the remaining space fits its outside label.
        chart.y_axis.scaling.max = 1.14
        chart.y_axis.majorUnit = 0.2
    chart.y_axis.numFmt = number_format
    chart.x_axis.scaling.orientation = "maxMin"
    chart.y_axis.crosses = "max"
    series = Series()
    series.graphicalProperties.solidFill = "28677A" if percent else "946044"
    series.graphicalProperties.line.noFill = True
    chart.dLbls = DataLabelList(dLblPos="outEnd", showVal=True, numFmt=number_format, showLegendKey=False,
                                showCatName=False, showSerName=False, showPercent=False)
    embed_chart(document.add_paragraph(), chart, series, points, unit, number_format,
                width=6.35, height=0.35 + 0.29 * len(points))


def add_attribution_chart(document, stages):
    counts = {stage["stage"]: stage["count"] for stage in stages}
    points = [(name, counts[name]) for name in dict.fromkeys([*STAGE_COLORS, *counts]) if counts.get(name)]
    total = sum(count for _, count in points)
    layout = document.add_table(rows=1, cols=2)
    layout.autofit = False
    ring, legend = layout.rows[0].cells
    for column, cell, width in zip(layout.columns, (ring, legend), (2.15, 4.35)):
        column.width = cell.width = Inches(width)
        cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
    layout.rows[0]._tr.get_or_add_trPr().append(OxmlElement("w:cantSplit"))
    chart = DoughnutChart()
    chart.holeSize = 69
    chart.legend = None
    chart.graphical_properties = GraphicalProperties()
    chart.graphical_properties.line.noFill = True
    chart.title = f"{total}\n归因次数"
    chart.title.overlay = True
    # Word positions the two-line title by its upper-left corner in chart coordinates.
    chart.title.layout = Layout(manualLayout=ManualLayout(xMode="edge", yMode="edge", x=0.34, y=0.30))
    for text, size, bold in zip(chart.title.tx.rich.p, (2200, 850), (True, False)):
        text.pPr.algn = "ctr"
        text.r[0].rPr = CharacterProperties(sz=size, b=bold, solidFill="20384B",
                                           latin=Font(typeface="Segoe UI"), ea=Font(typeface="Microsoft YaHei"))
    series = Series()
    for idx, (stage, _) in enumerate(points):
        point = DataPoint(idx=idx)
        point.graphicalProperties.solidFill = STAGE_COLORS.get(stage, "64748B")
        point.graphicalProperties.line.noFill = True
        series.dPt.append(point)
    p = ring.paragraphs[0]
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_after = Pt(0)
    embed_chart(p, chart, series, points, "归因次数", "0", width=1.8, height=1.8)
    for idx, (stage, count) in enumerate(points):
        p = legend.add_paragraph() if idx else legend.paragraphs[0]
        fmt = p.paragraph_format
        fmt.space_before = fmt.space_after = Pt(3)
        fmt.tab_stops.add_tab_stop(Inches(3.25), WD_TAB_ALIGNMENT.RIGHT)
        fmt.tab_stops.add_tab_stop(Inches(4.1), WD_TAB_ALIGNMENT.RIGHT)
        p.add_run("● ").font.color.rgb = RGBColor.from_string(STAGE_COLORS.get(stage, "64748B"))
        p.add_run(stage)
        p.add_run(f"\t{count} 次\t")
        share = f"{count / total * 100:.2f}".rstrip("0").rstrip(".")
        p.add_run(share + "%").bold = True
        if idx < len(points) - 1:
            borders = OxmlElement("w:pBdr")
            for edge in ("bottom", "between"):
                line = OxmlElement("w:" + edge)
                for key, value in (("val", "single"), ("sz", "4"), ("color", "E3EBEF")):
                    line.set(qn("w:" + key), value)
                borders.append(line)
            p._p.get_or_add_pPr().append(borders)


def embed_chart(paragraph, chart, series, points, unit, number_format, *, width, height):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "统计"
    sheet.append(["项目", unit])
    for label, value in points:
        sheet.append([label, value])
        sheet.cell(sheet.max_row, 2).number_format = number_format
    sheet.column_dimensions["A"].width = 26
    sheet.column_dimensions["B"].width = 16
    stream = BytesIO()
    workbook.save(stream)
    series.cat = AxDataSource(strRef=StrRef(f=f"'统计'!$A$2:$A${sheet.max_row}",
        strCache=StrData(ptCount=len(points), pt=[StrVal(idx=i, v=k) for i, (k, _) in enumerate(points)])))
    series.val = NumDataSource(numRef=NumRef(f=f"'统计'!$B$2:$B${sheet.max_row}"))
    series.val.numRef.numCache = NumData(formatCode=number_format, ptCount=len(points),
        pt=[NumVal(idx=i, v=v) for i, (_, v) in enumerate(points) if v is not None])
    chart.series.append(series)

    package = paragraph.part.package
    sheet_part = Part(package.next_partname("/word/embeddings/data%d.xlsx"), CT.SML_SHEET, stream.getvalue(), package)
    # openpyxl serializes the same DrawingML chart format Word consumes.
    root = chart._write()
    partname = package.next_partname("/word/charts/chart%d.xml")
    part = Part(partname, CT.DML_CHART, package=package)
    external = etree.SubElement(root, qn("c:externalData"))
    external.set(qn("r:id"), part.relate_to(sheet_part, RT.PACKAGE))
    part._blob = etree.tostring(root, encoding="UTF-8", xml_declaration=True)
    rel = paragraph.part.relate_to(part, RT.CHART)

    drawing = paragraph.add_run()._r.add_drawing(OxmlElement("wp:inline"))
    inline = drawing[0]
    extent = etree.SubElement(inline, qn("wp:extent"))
    extent.set("cx", str(Inches(width)))
    extent.set("cy", str(Inches(height)))
    props = etree.SubElement(inline, qn("wp:docPr"))
    props.set("id", str(paragraph.part.next_id))
    props.set("name", unit)
    props.set("descr", "，".join(f"{label} {value:.1%}" if number_format.endswith("%") else f"{label} {value}次"
                               for label, value in points if value is not None))
    graphic = etree.SubElement(inline, qn("a:graphic"))
    data = etree.SubElement(graphic, qn("a:graphicData"), uri=nsmap["c"])
    etree.SubElement(data, qn("c:chart")).set(qn("r:id"), rel)
