#!/usr/bin/env python3
"""Build a compact product deck as OOXML. Does not need Pillow."""

from __future__ import annotations

import struct
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parent
IMG = ROOT / "截图" / "成稿"
OUT = ROOT / "高光谱拼图平台产品介绍.pptx"

SW, SH = 12192000, 6858000
NAVY = "1B3348"
INK = "1A2332"
MUTED = "5C6770"
LINE = "D5DCE3"
WHITE = "FFFFFF"
PALE = "F4F6F8"
PLATE = "000000"
RULE = "1B3348"


def emu(inches: float) -> int:
    return int(inches * 914400)


def png_size(path: Path) -> tuple[int, int]:
    data = path.read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError(f"not a png: {path}")
    return struct.unpack(">II", data[16:24])


def solid(color: str) -> str:
    return f'<a:solidFill><a:srgbClr val="{color}"/></a:solidFill>'


def fit(path: Path, x: int, y: int, w: int, h: int) -> tuple[int, int, int, int]:
    iw, ih = png_size(path)
    scale = min(w / iw, h / ih)
    nw, nh = int(iw * scale), int(ih * scale)
    return x + (w - nw) // 2, y + (h - nh) // 2, nw, nh


class Slide:
    def __init__(self, bg: str = WHITE) -> None:
        self.bg = bg
        self.parts: list[str] = []
        self.images: list[tuple[str, Path]] = []
        self.oid = 2
        self.rid = 2

    def _id(self) -> int:
        self.oid += 1
        return self.oid

    def rect(
        self,
        x: int,
        y: int,
        w: int,
        h: int,
        fill: str | None,
        text: str = "",
        size: int = 12,
        color: str = INK,
        bold: bool = False,
        align: str = "l",
        anchor: str = "ctr",
        stroke: str | None = None,
        pad: int = 70000,
    ) -> None:
        fill_xml = solid(fill) if fill else "<a:noFill/>"
        ln = (
            f'<a:ln w="6350"><a:solidFill><a:srgbClr val="{stroke}"/></a:solidFill></a:ln>'
            if stroke
            else "<a:ln><a:noFill/></a:ln>"
        )
        bold_xml = ' b="1"' if bold else ""
        paragraphs = []
        lines = text.split("\n") if text else [""]
        for i, line in enumerate(lines):
            after = 20 if i < len(lines) - 1 else 0
            paragraphs.append(
                "<a:p>"
                f'<a:pPr algn="{align}">'
                '<a:lnSpc><a:spcPct val="100000"/></a:lnSpc>'
                f'<a:spcAft><a:spcPts val="{after}"/></a:spcAft>'
                "</a:pPr>"
                "<a:r>"
                f'<a:rPr lang="zh-CN" sz="{size * 100}"{bold_xml} dirty="0">'
                f"{solid(color)}"
                '<a:latin typeface="Microsoft YaHei"/>'
                '<a:ea typeface="Microsoft YaHei"/>'
                "</a:rPr>"
                f"<a:t>{escape(line)}</a:t>"
                "</a:r>"
                "</a:p>"
            )
        self.parts.append(
            f"""
<p:sp>
  <p:nvSpPr>
    <p:cNvPr id="{self._id()}" name="shape"/>
    <p:cNvSpPr txBox="1"/>
    <p:nvPr/>
  </p:nvSpPr>
  <p:spPr>
    <a:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{w}" cy="{h}"/></a:xfrm>
    <a:prstGeom prst="rect"><a:avLst/></a:prstGeom>
    {fill_xml}
    {ln}
  </p:spPr>
  <p:txBody>
    <a:bodyPr wrap="square" lIns="{pad}" tIns="18000" rIns="{pad}" bIns="14000" anchor="{anchor}"/>
    <a:lstStyle/>
    {''.join(paragraphs)}
  </p:txBody>
</p:sp>
"""
        )

    def pic(
        self,
        path: Path,
        x: int,
        y: int,
        w: int,
        h: int,
        plate: str | None = None,
        cover: bool = False,
        valign: str = "ctr",
        border: bool = True,
    ) -> tuple[int, int, int, int]:
        if plate:
            self.rect(x, y, w, h, plate, pad=0)
        src = ""
        if cover:
            iw, ih = png_size(path)
            box_aspect = w / h
            img_aspect = iw / ih
            px, py, pw, ph = x, y, w, h
            if img_aspect > box_aspect:
                keep = box_aspect / img_aspect
                side = int((1 - keep) * 50000)
                src = f'<a:srcRect l="{side}" r="{side}"/>'
            elif img_aspect < box_aspect:
                keep = img_aspect / box_aspect
                side = int((1 - keep) * 50000)
                src = f'<a:srcRect t="{side}" b="{side}"/>'
        else:
            px, py, pw, ph = fit(path, x, y, w, h)
            if valign == "t":
                py = y
            elif valign == "b":
                py = y + h - ph
        rid = f"rId{self.rid}"
        self.rid += 1
        self.images.append((rid, path))
        ln = (
            f'<a:ln w="6350"><a:solidFill><a:srgbClr val="{LINE}"/></a:solidFill></a:ln>'
            if border
            else "<a:ln><a:noFill/></a:ln>"
        )
        self.parts.append(
            f"""
<p:pic>
  <p:nvPicPr>
    <p:cNvPr id="{self._id()}" name="{escape(path.name)}"/>
    <p:cNvPicPr><a:picLocks noChangeAspect="1"/></p:cNvPicPr>
    <p:nvPr/>
  </p:nvPicPr>
  <p:blipFill>
    <a:blip r:embed="{rid}"/>
    {src}
    <a:stretch><a:fillRect/></a:stretch>
  </p:blipFill>
  <p:spPr>
    <a:xfrm><a:off x="{px}" y="{py}"/><a:ext cx="{pw}" cy="{ph}"/></a:xfrm>
    <a:prstGeom prst="rect"><a:avLst/></a:prstGeom>
    {ln}
  </p:spPr>
</p:pic>
"""
        )
        return px, py, pw, ph

    def chrome(self, title: str, page: int, total: int) -> None:
        self.rect(emu(0.32), emu(0.14), emu(10.2), emu(0.34), None, title, 20, INK, True, pad=0)
        self.rect(emu(10.6), emu(0.16), emu(2.4), emu(0.3), None, f"{page} / {total}", 11, MUTED, align="r", pad=0)
        self.rect(emu(0.32), emu(0.52), emu(12.68), emu(0.015), RULE, pad=0)
        self.rect(emu(0.32), emu(7.26), emu(12.68), emu(0.01), LINE, pad=0)
        self.rect(emu(0.32), emu(7.28), emu(6.5), emu(0.18), None, "高光谱拼图平台", 10, MUTED, pad=0)

    def xml(self) -> str:
        return f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
       xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"
       xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">
  <p:cSld>
    <p:bg><p:bgPr>{solid(self.bg)}<a:effectLst/></p:bgPr></p:bg>
    <p:spTree>
      <p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>
      <p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="{SW}" cy="{SH}"/><a:chOff x="0" y="0"/><a:chExt cx="{SW}" cy="{SH}"/></a:xfrm></p:grpSpPr>
      {''.join(self.parts)}
    </p:spTree>
  </p:cSld>
  <p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr>
</p:sld>
"""

    def rels(self) -> str:
        rels = [
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>'
        ]
        for rid, path in self.images:
            rels.append(
                f'<Relationship Id="{rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="../media/{path.name}"/>'
            )
        body = "\n  ".join(rels)
        return f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  {body}
</Relationships>
"""


def img(name: str) -> Path:
    path = IMG / name
    if not path.exists():
        raise FileNotFoundError(path)
    return path


def spec_table(
    slide: Slide,
    x: float,
    y: float,
    w: float,
    rows: list[tuple[str, str]],
    label_w: float = 1.45,
    rh: float = 0.4,
) -> float:
    for i, (left, right) in enumerate(rows):
        yy = y + i * rh
        fill = PALE if i % 2 else WHITE
        slide.rect(emu(x), emu(yy), emu(label_w), emu(rh), fill, left, 12, INK, True, stroke=LINE, pad=60000)
        slide.rect(
            emu(x + label_w),
            emu(yy),
            emu(w - label_w),
            emu(rh),
            fill,
            right,
            12,
            INK,
            stroke=LINE,
            pad=60000,
        )
    return y + len(rows) * rh


def list_table(slide: Slide, x: float, y: float, w: float, rows: list[str], rh: float = 0.36) -> float:
    for i, line in enumerate(rows):
        fill = PALE if i % 2 else WHITE
        slide.rect(emu(x), emu(y + i * rh), emu(w), emu(rh), fill, line, 12, INK, stroke=LINE, pad=60000)
    return y + len(rows) * rh


def caption(slide: Slide, x: float, y: float, w: float, text: str) -> None:
    slide.rect(emu(x), emu(y), emu(w), emu(0.24), None, text, 11, MUTED, align="ctr", pad=0)


def section_head(slide: Slide, x: float, y: float, w: float, text: str) -> None:
    slide.rect(emu(x), emu(y), emu(w), emu(0.32), NAVY, text, 13, WHITE, True, pad=70000)


def build() -> list[Slide]:
    slides: list[Slide] = []
    total = 25

    # 1 cover
    s = Slide(NAVY)
    s.rect(emu(0.4), emu(1.15), emu(4.3), emu(0.5), None, "高光谱拼图平台", 28, WHITE, True, pad=0)
    s.rect(
        emu(0.4),
        emu(1.72),
        emu(4.3),
        emu(0.7),
        None,
        "装在客户机器上的拼图软件\n框幅多光谱与推扫高光谱，一次任务交出可验收成果",
        13,
        "D5DEE6",
        pad=0,
        anchor="t",
    )
    s.rect(emu(0.4), emu(2.52), emu(4.3), emu(0.012), "3D5368", pad=0)
    s.rect(
        emu(0.4),
        emu(2.7),
        emu(4.3),
        emu(1.7),
        None,
        "商业交付\n私有化部署，按机器许可\n试用与正式使用同一套软件\n\n成果口径\n正射、光谱波段、DSM、质量报告\n推扫另交 ENVI 立方体和真彩色图",
        14,
        WHITE,
        pad=0,
        anchor="t",
    )
    s.rect(emu(0.4), emu(5.55), emu(4.3), emu(0.012), "3D5368", pad=0)
    s.rect(
        emu(0.4),
        emu(5.72),
        emu(4.3),
        emu(0.9),
        None,
        "航片和成果留在本机\n页面在本机或局域网打开\n许可绑定指定机器",
        13,
        "D5DEE6",
        pad=0,
        anchor="t",
    )
    s.rect(emu(4.9), 0, emu(8.44), SH, PLATE, pad=0)
    s.pic(img("ortho_rgb.png"), emu(4.9), 0, emu(8.44), SH, border=False)
    slides.append(s)

    # 2 contents
    s = Slide()
    s.chrome("目录", 2, total)
    chapters = [
        ("01", "客户问题与适用对象", "现在卡在哪里，谁会买，买来解决什么事", "03 – 05"),
        ("02", "产品定位与商业价值", "卖的是本机拼图服务，以及各方能拿到的结果", "06 – 08"),
        ("03", "功能介绍", "界面、框幅成果、任务、质量报告、拼接线、推扫", "09 – 18"),
        ("04", "交付、部署与验收", "交付文件、本机部署、许可、交付后使用、试用验收", "19 – 22"),
        ("05", "合作方式与下一步", "报价口径、常见问题、试用怎么开始", "23 – 25"),
    ]
    s.rect(emu(0.32), emu(0.64), emu(1.1), emu(0.4), NAVY, "章节", 12, WHITE, True, align="ctr", pad=40000)
    s.rect(emu(1.42), emu(0.64), emu(3.3), emu(0.4), NAVY, "内容", 12, WHITE, True, pad=60000)
    s.rect(emu(4.72), emu(0.64), emu(6.5), emu(0.4), NAVY, "这一章讲什么", 12, WHITE, True, pad=60000)
    s.rect(emu(11.22), emu(0.64), emu(1.78), emu(0.4), NAVY, "页码", 12, WHITE, True, align="ctr", pad=40000)
    for i, (num, title, desc, pages) in enumerate(chapters):
        y = 1.04 + i * 1.22
        fill = PALE if i % 2 else WHITE
        s.rect(emu(0.32), emu(y), emu(1.1), emu(1.22), fill, num, 20, NAVY, True, align="ctr", stroke=LINE, pad=40000)
        s.rect(emu(1.42), emu(y), emu(3.3), emu(1.22), fill, title, 16, INK, True, stroke=LINE, pad=80000)
        s.rect(emu(4.72), emu(y), emu(6.5), emu(1.22), fill, desc, 14, INK, stroke=LINE, pad=80000)
        s.rect(emu(11.22), emu(y), emu(1.78), emu(1.22), fill, pages, 14, INK, align="ctr", stroke=LINE, pad=40000)
    slides.append(s)

    # 3 pain points
    s = Slide()
    s.chrome("客户现在卡在哪里", 3, total)
    section_head(s, 0.32, 0.64, 12.68, "已经在飞、并且要按项目交出正射或光谱成果的单位，常见卡点如下")
    spec_table(
        s,
        0.32,
        1.08,
        12.68,
        [
            ("出图工具", "仍在用可见光软件硬拼多光谱或高光谱，波段成果不完整"),
            ("数据管控", "航片外送处理，测区数据和成果不好留在本单位"),
            ("交付口径", "一个测区要正射、光谱图、DSM 和质量报告，分散在多套工具里"),
            ("局部修补", "整幅已经能用，某一块拼接发虚或错位，需要改这一块用哪张照片"),
            ("设备交付", "相机已经卖出或交付，客户还缺能出正射和光谱成果的处理软件"),
            ("复算归档", "作业和调查项目要自己能复算，成果要能打开、归档、对照验收"),
        ],
        1.7,
        1.02,
    )
    slides.append(s)

    # 4 audience
    s = Slide()
    s.chrome("适用对象", 4, total)
    s.rect(emu(0.32), emu(0.64), emu(2.3), emu(0.4), NAVY, "对象", 12, WHITE, True, pad=60000)
    s.rect(emu(2.62), emu(0.64), emu(5.3), emu(0.4), NAVY, "为什么需要这套软件", 12, WHITE, True, pad=60000)
    s.rect(emu(7.92), emu(0.64), emu(5.08), emu(0.4), NAVY, "讲解时先对齐的事", 12, WHITE, True, pad=60000)
    audience = [
        ("相机厂商和代理商", "相机卖出后，客户卡在出图", "设备交付后能否一起装上出图软件"),
        ("测绘和无人机作业公司", "按单交付正射，自己要能复算", "一个测区现在用什么软件、要几天"),
        ("矿山、地质、环保承包商", "成果要归档，数据不宜外送", "航片能否留在本单位机器上处理"),
        ("农业、林业技术服务", "要地块级正射和光谱图", "要不要全波段正射，成果给谁用"),
        ("高校和科研院所", "能采购，适合作为样板测区", "先确认飞行任务和成果用途"),
    ]
    for i, (a, b, c) in enumerate(audience):
        y = 1.04 + i * 0.92
        fill = PALE if i % 2 else WHITE
        s.rect(emu(0.32), emu(y), emu(2.3), emu(0.92), fill, a, 13, INK, True, stroke=LINE, pad=70000)
        s.rect(emu(2.62), emu(y), emu(5.3), emu(0.92), fill, b, 13, INK, stroke=LINE, pad=70000)
        s.rect(emu(7.92), emu(y), emu(5.08), emu(0.92), fill, c, 13, INK, stroke=LINE, pad=70000)
    s.rect(
        emu(0.32),
        emu(5.72),
        emu(12.68),
        emu(1.42),
        PALE,
        "接触范围\n适合已经在飞、并且要按项目交出正射或光谱成果的单位。\n相机厂商、作业公司、调查承包商、农业林业服务、高校样板测区均可沟通。\n已有设备商完成 Windows 私有化交付。",
        13,
        INK,
        stroke=LINE,
        anchor="t",
        pad=90000,
    )
    slides.append(s)

    # 5 scenarios
    s = Slide()
    s.chrome("典型应用场景", 5, total)
    section_head(s, 0.32, 0.64, 12.68, "按项目交出成果的单位，常见用法如下")
    scenarios = [
        ("设备随附出图", "相机交付后，客户在本机装上拼图软件，直接开始出正射和光谱成果。\n试用与正式使用同一套软件，差别在许可期限和是否开启推扫。"),
        ("测绘按单交付", "作业公司用自己的航片复算，交出带坐标的正射、DSM 和质量报告。\n项目可以自己复算，成果便于打开、归档和对照验收。"),
        ("调查项目归档", "矿山、地质、环保测区数据留在本单位，成果打开后对照验收并归档。\n航片不外送处理，页面在本机或局域网打开。"),
        ("农业林业地块", "按地块查看彩色正射和光谱图，成果给业务人员继续使用。\n光谱波段保持原始级数，便于按约定波段核对。"),
        ("推扫架次镶嵌", "完整 FigSpec 架次交出 ENVI 立方体、真彩色图、预览和质量报告。\n同一架次可保留多次处理记录。未开启推扫时页面不显示该菜单。"),
        ("局部拼接修补", "整幅已经能用时，用拼接线改某一块地面用哪张照片，原成果保留。\n拼接线用于修补局部拼接，整测区几何问题仍回到任务参数检查。"),
    ]
    for i, (k, v) in enumerate(scenarios):
        x = 0.32 + (i % 2) * 6.44
        y = 1.08 + (i // 2) * 1.28
        s.rect(emu(x), emu(y), emu(6.24), emu(0.34), NAVY, k, 14, WHITE, True, pad=80000)
        s.rect(emu(x), emu(y + 0.34), emu(6.24), emu(0.86), WHITE, v, 13, INK, stroke=LINE, anchor="t", pad=80000)
    thumbs = [
        (0.32, "ortho_rgb_zoom.png", "彩色正射局部"),
        (4.56, "ortho_band_zoom.png", "光谱波段局部"),
        (8.80, "dsm_zoom.png", "DSM 局部"),
    ]
    for x, name, label in thumbs:
        s.pic(img(name), emu(x), emu(5.02), emu(4.08), emu(1.72), cover=True, border=False)
        caption(s, x, 6.78, 4.08, label)
    slides.append(s)

    # 6 positioning and value
    s = Slide()
    s.chrome("产品定位与商业价值", 6, total)
    section_head(s, 0.32, 0.64, 12.68, "卖的是装在客户机器上的拼图服务，按私有化部署和许可交付")
    values = [
        ("对相机厂商", "设备交付之后，客户拿到的是能出正射和光谱成果的处理软件，可以随设备一起装。"),
        ("对作业公司", "航片留在本机。提交一次任务，得到正射、DSM 和质量报告，项目可以自己复算。"),
        ("对调查承包商", "测区数据不出本单位。成果带坐标，便于打开、归档，并按当次质量报告验收。"),
        ("对采购和交付", "试用与正式交付使用同一套软件。差别在许可期限，以及是否开启推扫。"),
    ]
    for i, (k, v) in enumerate(values):
        x = 0.32 + (i % 2) * 6.44
        y = 1.12 + (i // 2) * 1.28
        s.rect(emu(x), emu(y), emu(6.24), emu(0.34), NAVY, k, 14, WHITE, True, pad=80000)
        s.rect(emu(x), emu(y + 0.34), emu(6.24), emu(0.86), PALE, v, 13, INK, stroke=LINE, anchor="t", pad=80000)
    s.rect(
        emu(0.32),
        emu(3.78),
        emu(12.68),
        emu(0.92),
        WHITE,
        "商务口径\n按私有化部署加许可报价，不按处理张数临时计价。具体金额由商务确定。\n标准许可包含安装、启动和操作手册。新相机、新文件名规则、新坐标系，单独立项。",
        14,
        INK,
        stroke=LINE,
        anchor="t",
        pad=80000,
    )
    thumbs = [
        (0.32, "ortho_rgb_zoom.png", "彩色正射局部"),
        (4.56, "ortho_band_zoom.png", "光谱波段局部"),
        (8.80, "dsm_zoom.png", "DSM 局部"),
    ]
    for x, name, label in thumbs:
        s.pic(img(name), emu(x), emu(4.84), emu(4.08), emu(1.9), cover=True, border=False)
        caption(s, x, 6.78, 4.08, label)
    slides.append(s)

    # 7 why local
    s = Slide()
    s.chrome("为什么装在客户机器上", 7, total)
    section_head(s, 0.32, 0.64, 6.28, "客户得到什么")
    section_head(s, 6.76, 0.64, 6.24, "交付时同时说清的边界")
    list_table(
        s,
        0.32,
        0.96,
        6.28,
        [
            "航片放到本机目录，页面填写路径后提交",
            "数据库、网页和计算服务在同一台机器上",
            "成果写入本次任务输出目录，不覆盖上一次",
            "页面在本机或局域网打开，便于现场查看",
            "许可绑定机器指纹，只在该机器上有效",
            "卸载只去掉程序，航片、成果、数据库和许可保留",
            "有 NVIDIA 显卡时，特征提取可以使用显卡",
            "没有显卡时走 CPU，成果口径一致，耗时增加",
        ],
        0.76,
    )
    list_table(
        s,
        6.76,
        0.96,
        6.24,
        [
            "像对匹配在 CPU 上执行",
            "同一时间执行一条计算任务",
            "全波段处理通常以小时计",
            "新的相机和文件格式，先看样例数据",
            "已支持的框幅目录和 FigSpec 架次可直接试",
            "其他格式先做接入评估，不承诺即插即用",
            "精度以当次质量报告和检查点结果为准",
            "不预先承诺固定像素误差",
        ],
        0.76,
    )
    slides.append(s)

    # 8 workflow
    s = Slide()
    s.chrome("从测区到验收", 8, total)
    section_head(s, 0.32, 0.64, 12.68, "一次项目按下面顺序推进。航片和成果都留在客户机器上")
    steps = [
        ("01", "放置数据", "框幅航片放到本机目录。推扫准备完整架次，含 hdr、spe、gps。"),
        ("02", "提交任务", "浏览器打开本机页面，填写路径，选择方案后提交计算。"),
        ("03", "查看成果", "查看彩色正射、光谱波段和 DSM。推扫另看立方体和真彩色图。"),
        ("04", "对照报告", "用当次质量报告核对测区、波段和可交付项。有检查点时一并对照。"),
        ("05", "局部修补", "某一块拼接需要改用哪张照片时，用拼接线处理，原成果保留。"),
        ("06", "下载归档", "下载 GeoTIFF、DSM、报告和推扫文件，写入本次输出目录后归档。"),
    ]
    for i, (num, title, desc) in enumerate(steps):
        y = 1.12 + i * 1.0
        fill = PALE if i % 2 else WHITE
        s.rect(emu(0.32), emu(y), emu(1.1), emu(0.92), NAVY, num, 18, WHITE, True, align="ctr", pad=40000)
        s.rect(emu(1.42), emu(y), emu(2.4), emu(0.92), fill, title, 15, INK, True, stroke=LINE, pad=80000)
        s.rect(emu(3.82), emu(y), emu(9.18), emu(0.92), fill, desc, 14, INK, stroke=LINE, pad=80000)
    slides.append(s)

    # 9 section: features
    s = Slide()
    s.chrome("功能介绍", 9, total)
    s.rect(emu(0.32), emu(0.64), emu(12.68), emu(0.7), PALE, "这一章只讲平台怎么用、交出什么。前面几章讲客户问题、商业价值和作业流程。", 14, INK, stroke=LINE, pad=90000)
    feature_index = [
        ("产品界面", "框幅拼图、推扫拼图、成果查看、系统管理。\n页面在本机或局域网打开。\n计算节点、监控、账号和权限在系统管理里。"),
        ("框幅成果", "彩色正射、光谱波段正射、DSM。\n光谱波段保持原始级数，不做匀色。\n成果带坐标，便于打开和归档。"),
        ("提交任务", "放置数据、选择方案、提交计算、下载成果。\n同一时间执行一条计算任务。\n全波段处理通常以小时计。"),
        ("任务与查看", "任务记录、状态筛选、按波段查看正射。\n可从记录进入质量报告和下载。\n成功、失败、进行中都可按任务号和日期筛选。"),
        ("质量报告", "页面汇总和 PDF，数字来自当次计算。\n验收时对照检查点和约定波段。\n任务完成后可下载 PDF，随成果一并归档。"),
        ("拼接线", "局部改用哪张照片，原任务成果保留。\n用于修补局部拼接，不代替外业检查。\n重算结果另存一份，原来的任务文件保留。"),
        ("推扫拼图", "FigSpec 架次、立方体、真彩色预览。\n未开启推扫时，页面不显示该菜单。\n完整架次需包含 hdr、spe、gps。"),
        ("交付文件", "框幅和推扫各自交出的文件清单。\n文件写在本次任务输出目录。\n不覆盖上一次结果。"),
    ]
    for i, (k, v) in enumerate(feature_index):
        x = 0.32 + (i % 2) * 6.44
        y = 1.5 + (i // 2) * 1.4
        s.rect(emu(x), emu(y), emu(6.24), emu(0.4), NAVY, k, 14, WHITE, True, pad=80000)
        s.rect(emu(x), emu(y + 0.4), emu(6.24), emu(0.92), WHITE, v, 13, INK, stroke=LINE, anchor="t", pad=80000)
    slides.append(s)

    # 8 product
    s = Slide()
    s.chrome("产品界面", 10, total)
    s.pic(img("ui-home.png"), emu(0.32), emu(0.64), emu(5.67), emu(6.5))
    spec_table(
        s,
        6.16,
        0.64,
        6.84,
        [
            ("框幅拼图", "提交任务、照片删减、任务记录、参数方案、拼接线、增量测区"),
            ("推扫拼图", "架次任务、任务方案、全局参数、安装标定"),
            ("成果查看", "按波段查看正射，下载 GeoTIFF、DSM 和质量报告"),
            ("系统管理", "计算节点、监控、账号和权限。页面在本机或局域网打开"),
        ],
        1.28,
        0.48,
    )
    s.pic(img("ortho_rgb_zoom.png"), emu(6.16), emu(2.68), emu(6.84), emu(3.92), cover=True, border=False)
    caption(s, 6.16, 6.64, 6.84, "彩色正射局部")
    slides.append(s)

    # 3 results
    s = Slide()
    s.chrome("框幅成果", 11, total)
    plates = [
        (0.32, "ortho_rgb.png", "彩色正射"),
        (4.56, "ortho_band.png", "光谱波段正射"),
        (8.80, "dsm.png", "DSM"),
    ]
    for x, name, label in plates:
        s.rect(emu(x), emu(0.64), emu(4.08), emu(5.95), PLATE, pad=0)
        s.pic(img(name), emu(x), emu(0.64), emu(4.08), emu(5.95), border=False)
        caption(s, x, 6.64, 4.08, label)
    slides.append(s)

    # 4 submit
    s = Slide()
    s.chrome("提交任务", 12, total)
    s.pic(img("ui-execute.png"), emu(0.32), emu(0.64), emu(5.67), emu(6.5))
    spec_table(
        s,
        6.16,
        0.64,
        6.84,
        [
            ("放置数据", "测区航片放到本机目录，页面填写路径"),
            ("选择方案", "正式成果用全波段。只检查几何时用彩色预览"),
            ("提交计算", "同一时间执行一条任务。全波段通常以小时计"),
            ("下载成果", "正射、DSM、质量报告写入本次输出目录"),
        ],
        1.28,
        0.48,
    )
    s.pic(img("ortho_band_zoom.png"), emu(6.16), emu(2.68), emu(6.84), emu(3.92), cover=True, border=False)
    caption(s, 6.16, 6.64, 6.84, "光谱波段正射局部")
    slides.append(s)

    # 5 jobs + viewer
    s = Slide()
    s.chrome("任务记录与拼图查看", 13, total)
    _, jy, _, jh = s.pic(img("ui-jobs.png"), emu(0.32), emu(0.64), emu(6.69), emu(5.2), valign="t")
    s.pic(img("ui-mosaic.png"), emu(7.17), emu(0.64), emu(5.67), emu(6.5), valign="t")
    jobs_bottom = (jy + jh) / 914400
    spec_table(
        s,
        0.32,
        jobs_bottom + 0.12,
        6.69,
        [
            ("状态", "成功、失败、进行中，可按任务号和日期筛选"),
            ("成果", "从记录进入拼图查看、质量报告和下载"),
            ("查看", "拼图页可切换波段，并下载当前或全部文件"),
        ],
        1.1,
        0.42,
    )
    slides.append(s)

    # 6 quality
    s = Slide()
    s.chrome("质量报告", 14, total)
    _, qy, _, qh = s.pic(img("ui-quality-kpi.png"), emu(0.32), emu(0.64), emu(6.28), emu(2.7), valign="t")
    s.pic(img("quality_report_crop.png"), emu(6.76), emu(0.64), emu(6.24), emu(6.5), valign="t")
    notes_y = (qy + qh) / 914400 + 0.1
    spec_table(
        s,
        0.32,
        notes_y,
        6.28,
        [
            ("页面汇总", "曝光数、测区面积、地面分辨率、连接点"),
            ("PDF 报告", "概述表、正射预览、DSM 预览，来自当次计算"),
            ("下载", "任务完成后可下载 PDF，随成果一并归档"),
            ("验收", "精度以当次质量报告和检查点结果为准"),
        ],
        1.28,
        0.58,
    )
    note_top = notes_y + 2.44
    s.rect(
        emu(0.32),
        emu(note_top),
        emu(6.28),
        emu(0.5),
        PALE,
        "报告数字来自当次计算。验收时对照检查点和约定波段。",
        12,
        INK,
        stroke=LINE,
        anchor="ctr",
        pad=70000,
    )
    slides.append(s)

    # 7 seam
    s = Slide()
    s.chrome("拼接线", 15, total)
    s.pic(img("ui-seam-editor.png"), emu(0.32), emu(0.64), emu(5.67), emu(6.5))
    spec_table(
        s,
        6.16,
        0.64,
        6.84,
        [
            ("用途", "在已有正射上调整某一块地面使用哪张照片"),
            ("操作", "点选一块地面，或绘制范围，查看能拍到该处的原始照片后重算"),
            ("成果", "处理结果另存一份，原来的任务文件保留"),
            ("范围", "拼接线用于修补局部拼接，不代替外业检查"),
        ],
        1.15,
        0.5,
    )
    list_table(
        s,
        6.16,
        2.76,
        6.84,
        [
            "打开已完成任务的拼接线页面",
            "放大到需要修补的地面，点选或绘制范围",
            "查看能拍到该处的原始照片",
            "确认后重算，新成果单独保存",
        ],
        0.5,
    )
    s.rect(
        emu(6.16),
        emu(4.88),
        emu(6.84),
        emu(0.96),
        PALE,
        "适用情况\n局部拼接发虚、错位或纹理跳变时，先改这一块再用。\n整测区几何问题仍回到任务参数和原始航片检查。",
        13,
        INK,
        stroke=LINE,
        anchor="t",
        pad=80000,
    )
    spec_table(
        s,
        6.16,
        5.96,
        6.84,
        [
            ("保留", "原任务成果不动，重算结果另存"),
            ("下载", "新成果同样可查看正射并下载"),
        ],
        1.15,
        0.48,
    )
    slides.append(s)

    # 8 pushbroom
    s = Slide()
    s.chrome("推扫拼图", 16, total)
    s.pic(img("ui-pushbroom.png"), emu(0.32), emu(0.64), emu(5.42), emu(5.5))
    s.pic(img("pushbroom_preview_zoom.png"), emu(5.9), emu(0.64), emu(7.1), emu(5.5), cover=True, border=False)
    spec_table(
        s,
        0.32,
        6.26,
        12.68,
        [
            ("输入", "完整架次需包含 figspec.hdr、figspec.spe、figspec.gps"),
            ("输出", "ENVI 立方体、真彩色 GeoTIFF、预览图、质量报告。未开启推扫时页面不显示该菜单"),
        ],
        1.1,
        0.4,
    )
    slides.append(s)

    # 9 pushbroom result
    s = Slide()
    s.chrome("推扫架次与成果", 17, total)
    s.pic(img("ui-pushbroom-flight.png"), emu(0.32), emu(0.64), emu(6.28), emu(6.22), valign="t")
    s.rect(emu(6.76), emu(0.64), emu(6.24), emu(6.22), PLATE, pad=0)
    s.pic(img("pushbroom_strip.png"), emu(6.76), emu(0.64), emu(6.24), emu(6.22), border=False)
    caption(s, 0.32, 6.9, 6.28, "同一架次可保留多次处理记录")
    caption(s, 6.76, 6.9, 6.24, "真彩色预览，用于查看镶嵌结果")
    slides.append(s)

    # 10 deliverables
    s = Slide()
    s.chrome("交付文件", 18, total)
    s.rect(emu(0.32), emu(0.64), emu(12.68), emu(0.3), NAVY, "框幅任务", 13, WHITE, True, pad=70000)
    frame_rows = [
        ("彩色正射", "GeoTIFF，带坐标"),
        ("光谱波段正射", "各波段单独成图，保持原始级数，不做匀色"),
        ("DSM", "GeoTIFF"),
        ("质量报告", "PDF，来自当次计算"),
        ("拼接线", "可另存一份成果，原任务文件保留"),
    ]
    for i, (a, b) in enumerate(frame_rows):
        y = 0.94 + i * 0.34
        fill = PALE if i % 2 else WHITE
        s.rect(emu(0.32), emu(y), emu(2.3), emu(0.34), fill, a, 12, INK, True, stroke=LINE, pad=60000)
        s.rect(emu(2.62), emu(y), emu(10.38), emu(0.34), fill, b, 12, INK, stroke=LINE, pad=60000)
    s.rect(emu(0.32), emu(2.72), emu(12.68), emu(0.3), NAVY, "推扫任务", 13, WHITE, True, pad=70000)
    push_rows = [
        ("高光谱立方体", "ENVI 格式，带地理坐标"),
        ("真彩色图", "GeoTIFF"),
        ("预览与范围", "显示用预览、航带范围"),
        ("质量报告", "与该次架次处理对应"),
        ("任务记录", "同一架次可保留多次处理"),
    ]
    for i, (a, b) in enumerate(push_rows):
        y = 3.02 + i * 0.34
        fill = PALE if i % 2 else WHITE
        s.rect(emu(0.32), emu(y), emu(2.3), emu(0.34), fill, a, 12, INK, True, stroke=LINE, pad=60000)
        s.rect(emu(2.62), emu(y), emu(10.38), emu(0.34), fill, b, 12, INK, stroke=LINE, pad=60000)
    s.rect(
        emu(0.32),
        emu(4.8),
        emu(12.68),
        emu(0.46),
        PALE,
        "文件写在本次任务输出目录，不覆盖上一次结果。有 NVIDIA 显卡时，特征提取可以使用显卡。没有显卡时走 CPU，像对匹配在 CPU 上执行。",
        12,
        INK,
        stroke=LINE,
        anchor="ctr",
        pad=70000,
    )
    thumbs = [
        (0.32, "ortho_rgb_zoom.png", "彩色正射局部"),
        (4.56, "ortho_band_zoom.png", "光谱波段局部"),
        (8.80, "dsm_zoom.png", "DSM 局部"),
    ]
    for x, name, label in thumbs:
        s.pic(img(name), emu(x), emu(5.38), emu(4.08), emu(1.42), cover=True, border=False)
        caption(s, x, 6.82, 4.08, label)
    slides.append(s)

    # 17 section: delivery
    s = Slide()
    s.chrome("交付、部署与验收", 19, total)
    s.rect(emu(0.32), emu(0.64), emu(12.68), emu(0.7), PALE, "功能介绍之后，对齐交付文件、本机部署、许可、交付后使用和试用验收。", 14, INK, stroke=LINE, pad=90000)
    delivery_index = [
        ("交付文件", "框幅交出正射、DSM、质量报告。推扫交出立方体、真彩色图、预览和报告。"),
        ("本机部署", "64 位 Windows 或 Linux，通过 Docker 启动。网页、数据库和计算在同一台机器上。"),
        ("许可与使用", "绑定机器指纹。交付后按手册安装、提交任务、查看成果并下载归档。"),
        ("验收", "用对方自己的测区。看正射位置、约定波段、DSM 和当次质量报告。"),
    ]
    for i, (k, v) in enumerate(delivery_index):
        y = 1.52 + i * 1.42
        s.rect(emu(0.32), emu(y), emu(2.3), emu(1.32), NAVY, k, 16, WHITE, True, pad=80000)
        s.rect(emu(2.62), emu(y), emu(10.38), emu(1.32), WHITE, v, 15, INK, stroke=LINE, pad=90000)
    slides.append(s)

    # 20 deploy
    s = Slide()
    s.chrome("部署、许可与数据留存", 20, total)
    section_head(s, 0.32, 0.64, 6.28, "部署与许可")
    section_head(s, 6.76, 0.64, 6.24, "数据留存")
    list_table(
        s,
        0.32,
        0.96,
        6.28,
        [
            "64 位 Windows 或 Linux，通过 Docker 启动",
            "数据库、网页和计算服务在同一台机器上",
            "许可绑定机器指纹，只在该机器上有效",
            "试用与正式交付使用同一套软件",
            "差别在许可期限，以及是否开启推扫",
            "含安装说明、启动方法和操作手册",
            "对方提供机器指纹后，签发绑定该机器的许可",
            "卸载只去掉程序，航片、成果、数据库和许可保留",
        ],
        0.76,
    )
    list_table(
        s,
        6.76,
        0.96,
        6.24,
        [
            "航片放在客户本机目录，不上传到外部云上处理",
            "成果写在本次任务输出目录",
            "质量报告来自当次计算，随成果一并归档",
            "拼接线重算另存一份，原来的任务文件保留",
            "页面在本机或局域网打开",
            "数据库和任务记录留在本机",
            "许可文件留在本机，到期后按许可约定处理",
            "客户数据、成果和许可不随程序卸载一起清掉",
        ],
        0.76,
    )
    slides.append(s)

    # 21 after delivery
    s = Slide()
    s.chrome("交付后怎么用", 21, total)
    section_head(s, 0.32, 0.64, 12.68, "标准许可包含安装、启动和操作手册。客户按手册在本机完成日常出图")
    after_rows = [
        ("安装启动", "按私有部署手册在客户指定机器上安装并启动。网页、数据库和计算在同一台机器上。"),
        ("日常出图", "按 WEB 操作手册放置数据、提交任务、查看正射和波段、下载成果。"),
        ("成果归档", "正射、DSM、质量报告和推扫文件写在本次输出目录，随项目归档。"),
        ("局部修补", "整幅可用、局部需要改照片时，用拼接线另存一份成果。"),
        ("试用转正式", "试用通过后签正式许可。许可仍绑定该机器，写明期限和是否含推扫。"),
        ("超出范围", "新相机、新文件名规则、新坐标系，先看样例数据，再单独立项。"),
    ]
    for i, (k, v) in enumerate(after_rows):
        y = 1.12 + i * 1.0
        fill = PALE if i % 2 else WHITE
        s.rect(emu(0.32), emu(y), emu(2.3), emu(0.92), NAVY, k, 15, WHITE, True, pad=80000)
        s.rect(emu(2.62), emu(y), emu(10.38), emu(0.92), fill, v, 14, INK, stroke=LINE, pad=80000)
    slides.append(s)

    # 22 acceptance
    s = Slide()
    s.chrome("试用与验收", 22, total)
    section_head(s, 0.32, 0.64, 12.68, "一次试用只推进一个测区。用对方自己的数据，装在准备正式使用的那台机器上")
    spec_table(
        s,
        0.32,
        1.08,
        12.68,
        [
            ("先问三句", "现在用什么软件拼，一个测区要几天，成果要不要全波段正射"),
            ("演示数据", "框幅按对方现有目录放置。推扫必须是完整架次，含 hdr、spe、gps"),
            ("试用许可", "签发短期许可，装在对方将要正式使用的那台机器上"),
            ("验收四项", "正射能打开并落到正确位置，波段齐全，DSM 可交付，质量报告来自当次计算"),
            ("通过之后", "验收通过后签正式许可。未通过的项写成问题清单"),
            ("现场不做", "不在现场改算法口径，不拿演示数据代替对方测区"),
        ],
        1.7,
        1.02,
    )
    slides.append(s)

    # 23 cooperation
    s = Slide()
    s.chrome("合作方式", 23, total)
    cols = [
        ("试用", "一个真实测区。装在正式使用的机器上，按事先写好的验收项检查。"),
        ("正式许可", "绑定机器。写明期限和是否含推扫，含安装说明和操作手册。"),
        ("随设备交付", "相机厂商把软件装进交付流程。客户拿到设备后即可开始出图。"),
    ]
    for i, (k, v) in enumerate(cols):
        x = 0.32 + i * 4.24
        s.rect(emu(x), emu(0.64), emu(4.1), emu(0.36), NAVY, k, 14, WHITE, True, pad=80000)
        s.rect(emu(x), emu(1.00), emu(4.1), emu(1.15), PALE, v, 13, INK, stroke=LINE, anchor="t", pad=80000)
    section_head(s, 0.32, 2.32, 12.68, "报价里写清的四件事")
    spec_table(
        s,
        0.32,
        2.64,
        12.68,
        [
            ("部署范围", "部署在客户指定的 Windows 或 Linux 机器上，含安装、启动和操作手册"),
            ("许可内容", "许可绑定该机器。到期日、是否含推扫，写进许可和交付说明"),
            ("试用范围", "试用期用对方一个真实测区验收，不另做免费定制"),
            ("另立项", "新相机、新文件名规则、新坐标系，单独立项，不包含在标准许可里"),
            ("计价方式", "按私有化部署加许可报价，不按处理张数临时计价。具体金额由商务确定"),
        ],
        1.7,
        0.88,
    )
    slides.append(s)

    # 24 FAQ
    s = Slide()
    s.chrome("常见问题与承诺边界", 24, total)
    s.rect(emu(0.32), emu(0.64), emu(3.3), emu(0.4), NAVY, "对方问", 12, WHITE, True, pad=60000)
    s.rect(emu(3.62), emu(0.64), emu(9.38), emu(0.4), NAVY, "回答", 12, WHITE, True, pad=60000)
    faqs = [
        ("能不能处理我们的相机", "先看样例数据。已支持的框幅目录和 FigSpec 推扫架次可以直接试；其他格式先做接入评估。"),
        ("数据要不要上传", "私有化部署时，航片和成果都在客户机器上。"),
        ("没有显卡能不能用", "能用。没有可用显卡时走 CPU，耗时增加。像对匹配在 CPU 上执行。"),
        ("精度怎么验收", "有野外检查点时，以当次质量报告和检查点结果为准。"),
        ("能不能先免费做完一个项目", "可以试用一个测区。正式项目按许可交付，不按免费加工。"),
        ("合同里不写什么", "不把未验收的精度、任意格式、全自动替代人工检查写进合同。"),
    ]
    for i, (q, a) in enumerate(faqs):
        y = 1.04 + i * 1.02
        fill = PALE if i % 2 else WHITE
        s.rect(emu(0.32), emu(y), emu(3.3), emu(1.02), fill, q, 13, INK, True, stroke=LINE, pad=70000)
        s.rect(emu(3.62), emu(y), emu(9.38), emu(1.02), fill, a, 13, INK, stroke=LINE, pad=70000)
    slides.append(s)

    # 25 close
    s = Slide()
    s.chrome("下一步", 25, total)
    spec_table(
        s,
        0.32,
        0.64,
        12.68,
        [
            ("对方准备", "提供一个测区，或一个完整推扫架次"),
            ("双方确认", "验收项、试用机器，以及是否需要推扫"),
            ("签发许可", "按该机器指纹签发试用许可，写明期限"),
            ("现场演示", "软件提前装好。现场不临时编译，不现场改算法参数"),
            ("验收之后", "通过后进入正式许可。未通过项写成问题清单"),
        ],
        1.7,
        0.62,
    )
    thumbs = [
        (0.32, "ortho_rgb_zoom.png", "彩色正射局部"),
        (4.56, "ortho_band_zoom.png", "光谱波段局部"),
        (8.80, "dsm_zoom.png", "DSM 局部"),
    ]
    for x, name, label in thumbs:
        s.pic(img(name), emu(x), emu(3.86), emu(4.08), emu(2.7), cover=True, border=False)
        caption(s, x, 6.6, 4.08, label)
    slides.append(s)

    assert len(slides) == total
    return slides


THEME = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="Mosaic">
  <a:themeElements>
    <a:clrScheme name="Mosaic">
      <a:dk1><a:srgbClr val="1A2332"/></a:dk1>
      <a:lt1><a:srgbClr val="FFFFFF"/></a:lt1>
      <a:dk2><a:srgbClr val="1B3348"/></a:dk2>
      <a:lt2><a:srgbClr val="F4F6F8"/></a:lt2>
      <a:accent1><a:srgbClr val="1B3348"/></a:accent1>
      <a:accent2><a:srgbClr val="5C6770"/></a:accent2>
      <a:accent3><a:srgbClr val="D5DCE3"/></a:accent3>
      <a:accent4><a:srgbClr val="1B3348"/></a:accent4>
      <a:accent5><a:srgbClr val="5C6770"/></a:accent5>
      <a:accent6><a:srgbClr val="D5DCE3"/></a:accent6>
      <a:hlink><a:srgbClr val="1B3348"/></a:hlink>
      <a:folHlink><a:srgbClr val="5C6770"/></a:folHlink>
    </a:clrScheme>
    <a:fontScheme name="Mosaic">
      <a:majorFont><a:latin typeface="Microsoft YaHei"/><a:ea typeface="Microsoft YaHei"/><a:cs typeface="Microsoft YaHei"/></a:majorFont>
      <a:minorFont><a:latin typeface="Microsoft YaHei"/><a:ea typeface="Microsoft YaHei"/><a:cs typeface="Microsoft YaHei"/></a:minorFont>
    </a:fontScheme>
    <a:fmtScheme name="Mosaic">
      <a:fillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:fillStyleLst>
      <a:lnStyleLst><a:ln w="12700"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln><a:ln w="12700"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln><a:ln w="12700"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:ln></a:lnStyleLst>
      <a:effectStyleLst><a:effectStyle><a:effectLst/></a:effectStyle><a:effectStyle><a:effectLst/></a:effectStyle><a:effectStyle><a:effectLst/></a:effectStyle></a:effectStyleLst>
      <a:bgFillStyleLst><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:solidFill><a:schemeClr val="phClr"/></a:solidFill></a:bgFillStyleLst>
    </a:fmtScheme>
  </a:themeElements>
</a:theme>
"""

MASTER = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:sldMaster xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
             xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"
             xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">
  <p:cSld>
    <p:bg><p:bgPr>{solid(WHITE)}<a:effectLst/></p:bgPr></p:bg>
    <p:spTree>
      <p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>
      <p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="{SW}" cy="{SH}"/><a:chOff x="0" y="0"/><a:chExt cx="{SW}" cy="{SH}"/></a:xfrm></p:grpSpPr>
    </p:spTree>
  </p:cSld>
  <p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" accent3="accent3" accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" folHlink="folHlink"/>
  <p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/></p:sldLayoutIdLst>
</p:sldMaster>
"""

LAYOUT = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:sldLayout xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
             xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"
             xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" type="blank" preserve="1">
  <p:cSld name="Blank">
    <p:spTree>
      <p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>
      <p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="{SW}" cy="{SH}"/><a:chOff x="0" y="0"/><a:chExt cx="{SW}" cy="{SH}"/></a:xfrm></p:grpSpPr>
    </p:spTree>
  </p:cSld>
  <p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr>
</p:sldLayout>
"""


def main() -> None:
    slides = build()
    n = len(slides)
    media: dict[str, Path] = {}
    for slide in slides:
        for _, path in slide.images:
            media[path.name] = path

    overrides = "\n".join(
        f'<Override PartName="/ppt/slides/slide{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>'
        for i in range(1, n + 1)
    )
    content_types = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Default Extension="png" ContentType="image/png"/>
  <Override PartName="/ppt/presentation.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>
  <Override PartName="/ppt/slideMasters/slideMaster1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideMaster+xml"/>
  <Override PartName="/ppt/slideLayouts/slideLayout1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideLayout+xml"/>
  <Override PartName="/ppt/theme/theme1.xml" ContentType="application/vnd.openxmlformats-officedocument.theme+xml"/>
  {overrides}
</Types>
"""
    slds = "\n".join(f'<p:sldId id="{255 + i}" r:id="rId{i}"/>' for i in range(1, n + 1))
    presentation = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:presentation xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"
                xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"
                xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">
  <p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId{n + 1}"/></p:sldMasterIdLst>
  <p:sldIdLst>{slds}</p:sldIdLst>
  <p:sldSz cx="{SW}" cy="{SH}"/>
  <p:notesSz cx="6858000" cy="9144000"/>
</p:presentation>
"""
    rels = "\n".join(
        f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide{i}.xml"/>'
        for i in range(1, n + 1)
    )
    presentation_rels = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  {rels}
  <Relationship Id="rId{n + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" Target="slideMasters/slideMaster1.xml"/>
</Relationships>
"""

    with zipfile.ZipFile(OUT, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", content_types)
        z.writestr(
            "_rels/.rels",
            """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="ppt/presentation.xml"/>
</Relationships>
""",
        )
        z.writestr("ppt/presentation.xml", presentation)
        z.writestr("ppt/_rels/presentation.xml.rels", presentation_rels)
        z.writestr("ppt/theme/theme1.xml", THEME)
        z.writestr("ppt/slideMasters/slideMaster1.xml", MASTER)
        z.writestr(
            "ppt/slideMasters/_rels/slideMaster1.xml.rels",
            """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme" Target="../theme/theme1.xml"/>
</Relationships>
""",
        )
        z.writestr("ppt/slideLayouts/slideLayout1.xml", LAYOUT)
        z.writestr(
            "ppt/slideLayouts/_rels/slideLayout1.xml.rels",
            """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster" Target="../slideMasters/slideMaster1.xml"/>
</Relationships>
""",
        )
        for name, path in media.items():
            z.write(path, f"ppt/media/{name}")
        for i, slide in enumerate(slides, start=1):
            z.writestr(f"ppt/slides/slide{i}.xml", slide.xml())
            z.writestr(f"ppt/slides/_rels/slide{i}.xml.rels", slide.rels())
    print(f"{OUT} slides={n} images={len(media)} size={OUT.stat().st_size}")


if __name__ == "__main__":
    main()
