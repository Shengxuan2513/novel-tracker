"""Check all EPUB resources before a text-only rewrite, including non-spine files."""
import posixpath
import re
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile


_RESOURCE_ERROR = ("EPUB 含批注、链接、媒体或附加资源，纯文本重建会丢失内容。"
                   "请另存原版后再处理，原文件未修改。")
_MARKUP = {"img", "picture", "image", "audio", "video", "svg", "aside", "math",
           "object", "embed", "iframe", "script", "canvas", "ruby"}
_NOTES = {"footnote", "footnotes", "endnote", "endnotes", "noteref", "annotation",
          "doc-footnote", "doc-endnote", "doc-endnotes", "doc-noteref"}
_CSS_RESOURCE = re.compile(r"(?:url\s*\(|@import\b)", re.I)


def _resource_name(package, href):
    parts = urlsplit(href)
    if parts.scheme or parts.netloc or parts.query or parts.fragment:
        raise ValueError(_RESOURCE_ERROR)
    name = posixpath.normpath(posixpath.join(posixpath.dirname(package), unquote(parts.path)))
    if name.startswith(("/", "../")) or "\\" in name:
        raise ValueError(_RESOURCE_ERROR)
    return name


def _check_document(data, navigation=False):
    document = ET.fromstring(data)
    body = document.find("{*}body")
    if body is None:
        raise ValueError(_RESOURCE_ERROR)
    if navigation:
        # A nav item will be skipped by the text reader. Do not omit a preface
        # or notes which share an XHTML document with its contents list.
        if (not len(body) or (body.text or "").strip() or len(body.findall("{*}nav")) != len(body)
                or any((node.tail or "").strip() for node in body)
                or body.find(".//{*}p") is not None):
            raise ValueError(_RESOURCE_ERROR)
    for node in document.iter():
        tag = node.tag.rsplit("}", 1)[-1].lower()
        if tag in _MARKUP or (tag == "style" and _CSS_RESOURCE.search(node.text or "")):
            raise ValueError(_RESOURCE_ERROR)
        for key, value in node.attrib.items():
            attr = key.rsplit("}", 1)[-1].lower()
            # Ordinary HTML note links need not have epub:type or an <aside>.
            if attr == "href" and not (tag == "link" or (navigation and tag == "a")):
                raise ValueError(_RESOURCE_ERROR)
            if attr in ("type", "role") and _NOTES.intersection(value.lower().split()):
                raise ValueError(_RESOURCE_ERROR)
            if attr == "style" and _CSS_RESOURCE.search(value):
                raise ValueError(_RESOURCE_ERROR)
    return body


def _exported_title(body):
    # Automatic updates and re-export require the dedicated formatter's layout.
    if (not len(body) or body.find("{*}h1") is not body[0] or (body.text or "").strip()
            or body.attrib or len(body.findall("{*}p")) != len(body) - 1
            or any(len(node) or node.attrib or (node.tail or "").strip() for node in body)):
        raise ValueError("EPUB 含无法保留的版式或前言")
    return body[0].text


def _inspect(path, *, dedicated):
    with ZipFile(path) as archive:
        container = ET.fromstring(archive.read("META-INF/container.xml"))
        roots = container.findall(".//{*}rootfile")
        if len(roots) != 1:
            raise ValueError(_RESOURCE_ERROR)
        package = roots[0].attrib["full-path"]
        if dedicated and package != "OEBPS/content.opf":
            raise ValueError("无法核实 EPUB 的专用导出格式。")
        opf = ET.fromstring(archive.read(package))
        allowed = {"mimetype", "META-INF/container.xml", package}
        manifest = {}
        items = opf.findall(".//{*}manifest/{*}item")
        for item in items:
            name = _resource_name(package, item.attrib["href"])
            key = item.attrib["id"]
            if key in manifest or name in allowed:
                raise ValueError(_RESOURCE_ERROR)
            manifest[key] = name
            allowed.add(name)

        names = [entry.filename for entry in archive.infolist() if not entry.is_dir()]
        if len(names) != len(allowed) or set(names) != allowed:
            raise ValueError(_RESOURCE_ERROR)

        spine = [manifest[ref.attrib["idref"]] for ref in opf.findall(".//{*}spine/{*}itemref")
                 if ref.get("linear", "yes") != "no"]
        reading = set(spine)
        if len(reading) != len(spine):
            raise ValueError(_RESOURCE_ERROR)
        chapters = {}
        for item in items:
            name = manifest[item.attrib["id"]]
            kind = item.attrib["media-type"]
            if kind in ("application/xhtml+xml", "text/html"):
                nav = "nav" in item.get("properties", "").split()
                if name not in reading and not nav:
                    raise ValueError(_RESOURCE_ERROR)
                body = _check_document(archive.read(name), navigation=nav)
                if not nav:
                    chapters[name] = _exported_title(body) if dedicated else None
            elif kind == "text/css" and name not in reading:
                if _CSS_RESOURCE.search(archive.read(name).decode("utf-8", "replace")):
                    raise ValueError(_RESOURCE_ERROR)
            elif kind != "application/x-dtbncx+xml" or name in reading:
                raise ValueError(_RESOURCE_ERROR)

        if not chapters:
            raise ValueError(_RESOURCE_ERROR)
        if dedicated and allowed - chapters.keys() - {
            "mimetype", "META-INF/container.xml", "OEBPS/content.opf",
            "OEBPS/nav.xhtml", "OEBPS/style.css", "OEBPS/toc.ncx",
        }:
            raise ValueError(_RESOURCE_ERROR)
        return opf, {name: chapters[name] for name in spine if name in chapters}


def inspect_text_epub(path, *, dedicated=False):
    """Return package metadata and ordered text documents after a loss check."""
    try:
        return _inspect(path, dedicated=dedicated)
    except (BadZipFile, ET.ParseError, LookupError) as error:
        raise ValueError("无法核实 EPUB 的正文与资源，未进行纯文本重建。") from error
